"""Group-scoped open questions, verified send receipts and rules revision."""
import hashlib,json,pathlib,time
import context_store as c
import group_config
ROOT=pathlib.Path(__file__).resolve().parent.parent
FILES=['AGENTS.md','docs/转发与回复规则.md','docs/项目支持组/协作规则.md','docs/项目支持组/影子模式.md','docs/项目支持组/主动参与草案.md','docs/项目支持组/连续上下文试点.md','docs/项目支持组/会话状态协议.md','docs/SOUL.example.md']
FILES.extend(['docs/项目支持组/后台运行.md','docs/项目支持组/工作交接.md','docs/项目支持组/本机常驻.md'])
FILES.extend(['docs/后台自动任务.md',group_config.BACKGROUND])

def runtime_files():
    background=('docs/项目支持组/后台背景.md' if group_config.BACKGROUND=='docs/项目支持组/协作规则.md' else group_config.BACKGROUND)
    return [group_config.CONFIG.get('soul','docs/SOUL.example.md'),'docs/后台有效规则.md',background]

def revision(snapshot=None):
    h=hashlib.sha256()
    h.update(json.dumps(group_config.CONFIG,sort_keys=True).encode())
    for name in dict.fromkeys(FILES+runtime_files()):
        h.update(name.encode());h.update((ROOT/name).read_bytes())
    import workspace_context
    ws_digest=workspace_context.snapshot_digest(snapshot=snapshot)
    if ws_digest:h.update(b'ws:');h.update(ws_digest.encode())
    return h.hexdigest()[:16]

def setup(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS open_questions (root_seq INTEGER PRIMARY KEY, summary TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', updated REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS send_receipts (mid TEXT PRIMARY KEY, reply_to TEXT NOT NULL, content TEXT NOT NULL, confirmed REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS question_receipts (root_seq INTEGER NOT NULL, mid TEXT NOT NULL, PRIMARY KEY(root_seq,mid));
    ''');db.commit()

def validate_questions(db,items,through):
    if not isinstance(items,list) or len(items)>10:raise ValueError('invalid questions')
    for item in items:
        if not isinstance(item,dict) or set(item)!={'root_seq','summary'}:raise ValueError('invalid question')
        seq=item['root_seq'];summary=item['summary']
        if type(seq)!=int or not 0<seq<=through:raise ValueError('question outside range')
        if not isinstance(summary,str) or not 0<len(summary)<=240:raise ValueError('invalid question summary')
        if not db.execute("SELECT 1 FROM context_messages WHERE chat=? AND seq=? AND json_extract(payload,'$.backfill') IS NOT 1",(c.PILOT,seq)).fetchone():raise ValueError('question source missing')

def save_questions(db,items):
    for item in items:
        # Updating a draft never reopens an answered question or closes an open one.
        db.execute('INSERT INTO open_questions(root_seq,summary,updated) VALUES (?,?,?) ON CONFLICT(root_seq) DO UPDATE SET summary=excluded.summary,updated=excluded.updated', (item['root_seq'],item['summary'],time.time()))

def snapshot(db,through=None):
    rows=db.execute("SELECT root_seq,summary FROM open_questions WHERE status='open' AND (? IS NULL OR root_seq<=?) ORDER BY updated DESC LIMIT 11",(through,through)).fetchall()
    if through is None:
        receipts=db.execute('SELECT mid,reply_to,content FROM send_receipts ORDER BY confirmed DESC LIMIT 3').fetchall()
    else:
        import memory_compaction
        receipts=[r[:3] for r in memory_compaction.bounded_receipts(db,None,through)][-3:][::-1]
    return {'unanswered':[{'root_seq':r[0],'summary':r[1]} for r in rows[:10]],'more_unanswered':len(rows)>10,
            'confirmed_sends':[{'message_id':r[0],'reply_to':r[1],'text':r[2][:800]} for r in receipts],
            'send_history_scope':'仅已核验回执；没有回执表示未知，不能断言未发送。影子草稿明确未发送。'}


def confirm(db,mid,reply_to,roots,fetch):
    if not isinstance(roots,list) or any(type(x)!=int for x in roots):raise ValueError('invalid roots')
    if reply_to:
        original=db.execute('SELECT seq FROM context_messages WHERE mid=? AND chat=?',(reply_to,c.PILOT)).fetchone()
        if not original:raise ValueError('trigger outside pilot archive')
        limit_seq=original[0]
    else:
        limit_seq=db.execute('SELECT coalesce(max(seq),0) FROM context_messages WHERE chat=?',(c.PILOT,)).fetchone()[0]
    for seq in roots:
        if seq>limit_seq or not db.execute('SELECT 1 FROM open_questions WHERE root_seq=?',(seq,)).fetchone():raise ValueError('unknown/future question')
    msg=fetch(mid)
    sender=msg.get('sender') or {}
    if msg.get('message_id')!=mid or msg.get('chat_id')!=c.PILOT or msg.get('deleted'):raise ValueError('invalid receipt')
    if sender.get('sender_type')!='app' or sender.get('id') not in (group_config.CONFIG.get('profile','cli_example_1'),group_config.CONFIG.get('bot_id','ou_example_5')):raise ValueError('not this bot')
    if reply_to:
        if msg.get('parent_id')!=reply_to:raise ValueError('reply target mismatch')
    elif msg.get('parent_id'):
        raise ValueError('unexpected reply target')
    raw=(msg.get('body') or {}).get('content','')
    db.execute('INSERT OR IGNORE INTO send_receipts VALUES (?,?,?,?)',(mid,reply_to or '',raw,time.time()))
    for seq in roots:
        db.execute('INSERT OR IGNORE INTO question_receipts VALUES (?,?)',(seq,mid))
        db.execute("UPDATE open_questions SET status='answered',updated=? WHERE root_seq=?",(time.time(),seq))
    db.commit()

if __name__=='__main__':
    import argparse,sqlite3,sys
    p=argparse.ArgumentParser();p.add_argument('command',choices=['rules','status','questions','confirm']);p.add_argument('--through',type=int);p.add_argument('--message-id');p.add_argument('--reply-to')
    a=p.parse_args()
    if a.command=='rules':
        print(json.dumps({'revision':revision(),'files':[str(ROOT/f) for f in FILES]},ensure_ascii=False));raise SystemExit()
    path=pathlib.Path(__file__).resolve().parent/'inbox.sqlite'
    db=sqlite3.connect(path.as_uri()+'?mode='+('ro' if a.command=='status' else 'rw'),uri=True)
    if a.command=='status':print(json.dumps(snapshot(db),ensure_ascii=False))
    elif a.command=='questions':
        data=json.loads(sys.stdin.read(12000))
        if data.get('rules_revision')!=revision():raise ValueError('rules changed; read latest files first')
        if a.through is None:p.error('--through required')
        items=data.get('questions',[]);validate_questions(db,items,a.through);save_questions(db,items);db.commit();print('questions saved; no sends')
    else:
        import bridge
        if not a.message_id or not a.reply_to:p.error('message IDs required')
        data=json.loads(sys.stdin.read(12000))
        if data.get('rules_revision')!=revision():raise ValueError('rules changed; read latest files first')
        confirm(db,a.message_id,a.reply_to,data.get('answered_roots',[]),lambda mid:bridge.get_message(mid,c.PILOT))
        print('receipt verified; answered roots recorded')
