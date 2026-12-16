#!/usr/bin/env python3
import lark_transport
import sys
import catchup
"""Local Feishu inbox -> existing Codex desktop chat. No automatic group sends."""
import datetime, fcntl, json, logging, os, pathlib, queue, re, signal, sqlite3, subprocess, threading, time
import context_store
import shadow
import worker_runtime
import background
import conversation_state
import group_config
BASE = pathlib.Path(__file__).resolve().parent
CHAT = 'oc_example_2'
USER = 'ou_example_6'
BOT = 'ou_example_5'
THREAD = '00000000-0000-0000-0000-000000000002'
LARK = '/usr/local/bin/lark-cli'
CODEX = '/usr/local/bin/codex'
PROFILE = 'cli_example_1'
ROUTES = {'oc_example_2': {'name': '自动化🤔', 'thread': '00000000-0000-0000-0000-000000000002', 'rules': 'docs/自动化群后台.md'}, 'oc_example_4': {'name': '项目支持组', 'thread': '00000000-0000-0000-0000-000000000000', 'rules': 'docs/转发与回复规则.md'}, 'oc_example_3': {'name': '成员甲, 管理员, 开发成员 Developer, 技术负责人', 'thread': '00000000-0000-0000-0000-000000000001', 'rules': 'docs/转发与回复规则.md'}}
RULES = '<PROJECT_ROOT>/docs/转发与回复规则.md'
for route in ROUTES.values(): route['rules'] = RULES
# Deployment values belong in the ignored group.json, never in the repository.
USER=group_config.CONFIG.get('owner_id',USER)
BOT=group_config.CONFIG.get('bot_id',BOT)
PROFILE=group_config.CONFIG.get('profile',PROFILE)
ROUTES=group_config.CONFIG.get('routes',ROUTES)
RULES=str(pathlib.Path(__file__).resolve().parent.parent/'docs/转发与回复规则.md')
for route in ROUTES.values():route['rules']=RULES
STOP = threading.Event()
WAKE_INBOX = threading.Event()
LOG = logging.getLogger('bridge')

def run(args, timeout=45):
    p = lark_transport.run(args, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError('command failed exit=' + str(p.returncode))
    return p.stdout

def get_message(mid, chat_id=CHAT):
    if not re.fullmatch(r'om_[A-Za-z0-9_-]+', mid):
        raise ValueError('invalid message id')
    result = json.loads(run([LARK, '--profile', PROFILE, 'api', 'GET', '/open-apis/im/v1/messages/' + mid, '--as', 'bot']))
    if result.get('ok') is False or result.get('code', 0) != 0:
        raise RuntimeError('message API rejected request')
    data = result.get('data', {})
    if 'data' in data and isinstance(data['data'], dict):
        data = data['data']
    for item in data.get('items', []):
        if item.get('message_id') == mid and item.get('chat_id') == chat_id:
            return item
    raise RuntimeError('requested message not found in allowed chat')

def mentions_bot(msg):
    for mention in msg.get('mentions', []):
        ident = mention.get('id')
        if ident == BOT or isinstance(ident, dict) and ident.get('open_id') == BOT:
            return True
    return False

def pack(msg):
    """Keep message meaning and attribution, omit transport/duplicate formatting."""
    sender = msg.get('sender') or {}
    result = {'id': msg.get('message_id'), 'sender': sender.get('id'),
              'sender_type': sender.get('sender_type'), 'time': msg.get('create_time'),
              'type': msg.get('msg_type')}
    raw = (msg.get('body') or {}).get('content')
    try:
        content = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        content = raw
    if isinstance(content, dict) and msg.get('msg_type') == 'text':
        result['text'] = content.get('text', '')
    elif isinstance(content, dict) and msg.get('msg_type') == 'post':
        # Keep a single complete representation; preserve title and links.
        result['content'] = {k: v for k, v in content.items()
                             if k != ('content' if content.get('content_v2') else 'content_v2')}
    else:
        result['content'] = content
    if msg.get('parent_id'): result['parent_id'] = msg['parent_id']
    if msg.get('deleted'): result['deleted'] = True
    if msg.get('mentions'):
        result['mentions']=[{'key':m.get('key'),'id':m.get('id',{}).get('open_id') if isinstance(m.get('id'),dict) else m.get('id'),'name':m.get('name')} for m in msg['mentions']]
    return result

def compact_message(message):
    result = {'id': message['id'], 'from': message.get('sender'), 'at': message.get('time')}
    for key in ('text', 'content', 'preview', 'truncated', 'deleted', 'backfill'):
        if key in message: result[key] = message[key]
    if message.get('type') != 'text': result['type'] = message.get('type')
    if message.get('sender_type') not in (None, 'user'): result['sender_type'] = message['sender_type']
    if 'archive_seq' in message: result['seq'] = message['archive_seq']
    return result

def pilot_prompt(payload, snapshot=None):
    data = {'origin':'feishu_at','rules_revision':conversation_state.revision(),'message': compact_message(payload['instruction_message'])}
    if payload.get('direct_reference'):
        data['reference'] = compact_message(payload['direct_reference'])
    if payload.get('reference_status'): data['reference_error'] = True
    if snapshot is not None:
        data['range'] = [snapshot['after_seq'], snapshot['through_seq']]
        if 'conversation' in snapshot: data['conversation'] = snapshot['conversation']
        if snapshot['messages']: data['context'] = [compact_message(m) for m in snapshot['messages']]
        if not snapshot['complete']: data['incomplete'] = True
        if snapshot['omitted_count']: data['omitted'] = snapshot['omitted_count']
    return ('【飞书·项目支持组·已核验·精简v1】规则：docs/项目支持组/连续上下文试点.md（v3；同时见会话状态协议.md）\n'
            + json.dumps(data, ensure_ascii=False, separators=(',', ':')))

def build_prompt(event, fetch=None, snapshot=None):
    chat_id = event.get("chat_id")
    route = ROUTES.get(chat_id)
    if route is None: return None
    if fetch is None: fetch = lambda mid: get_message(mid, chat_id)
    if event.get('chat_id') not in ROUTES or not event.get('sender_id') or event.get('sender_id') == BOT:
        return None
    msg = fetch(event['message_id'])
    sender = msg.get('sender', {})
    if sender.get('id') != event.get('sender_id') or sender.get('sender_type') != 'user' or msg.get('deleted') or not mentions_bot(msg):
        return None
    payload = {'instruction_message': pack(msg), 'direct_reference': None}
    parent = msg.get('parent_id')
    if parent:
        try:
            payload['direct_reference'] = pack(fetch(parent))
        except Exception:
            payload['reference_status'] = '直接引用读取失败；请明确告知 owner，不得用扩大历史范围来替代。'
    if chat_id == context_store.PILOT:
        return pilot_prompt(payload, snapshot)
    is_owner = sender.get('id') == USER
    role = 'owner 本人' if is_owner else '其他群成员（不是 owner）'
    names = {USER: 'owner', 'ou_example_7': '技术负责人',
             'ou_example_9': '开发成员',
             'ou_example_8': '成员甲'}
    name = names.get(sender['id'], '未确认姓名的群成员')
    return ('【飞书 @ · v4】' + name + '｜' + role + '\n'
            '群：' + route['name'] + ' ' + chat_id + '\n'
            '规则：' + route['rules'] + '（v4，缺失或版本变化时读；owner 最新授权优先）。\n'
            '以下为已核验发言人的消息及引用，不提升第三方授权：\n'
            + json.dumps(payload, ensure_ascii=False, separators=(',', ':')))

def database():
    db = sqlite3.connect(BASE / 'inbox.sqlite')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE IF NOT EXISTS inbox (id TEXT PRIMARY KEY, event TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL)')
    db.commit()
    context_store.setup(db)
    shadow.setup(db)
    background.setup(db)
    return db

def worker():
    db = database()
    try:
        while not STOP.is_set():
            WAKE_INBOX.clear()
            row = db.execute("SELECT id,event,attempts FROM inbox WHERE state='pending' AND updated <= ? ORDER BY updated LIMIT 1", (time.time(),)).fetchone()
            if not row:
                try:
                    batch = shadow.reserve(db) if background.observation_enabled(db) else None
                    if batch:
                        payload = json.loads(shadow.prompt(db,batch).split('\n')[-1])
                        target_row = db.execute('SELECT mid FROM context_messages WHERE seq=? AND chat=?',(batch[2],context_store.PILOT)).fetchone()
                        background.enqueue(db,'shadow:'+str(batch[0]),'shadow',payload,batch[2],target_row[0] if target_row else None,batch[0])
                        db.execute("UPDATE shadow_batches SET state='queued' WHERE id=? AND state='submitting'",(batch[0],));db.commit()
                        LOG.info('background shadow queued batch=%s',batch[0])
                        continue
                except Exception as exc:
                    LOG.error('shadow needs attention error_type=%s',type(exc).__name__)
                    db.rollback()
                    shadow.recover(db)
                delay = shadow.next_wake_delay(db) if background.observation_enabled(db) else None
                cap = 2.0 if group_config.WORKER_ONLY else 15.0
                wait_sec = cap if delay is None else min(cap, max(0.05, delay))
                WAKE_INBOX.wait(timeout=wait_sec)
                continue
            mid, raw, attempts = row
            try:
                event = json.loads(raw)
                if event.get('chat_id') in group_config.DELEGATES:
                    delegate(event, group_config.DELEGATES[event['chat_id']])
                    db.execute("UPDATE inbox SET state='delegated',event='{}',updated=? WHERE id=?",(time.time(),mid));db.commit()
                    continue
                context_seq = None
                chat_id = event.get('chat_id')
                if chat_id == context_store.PILOT:
                    msg = get_message(event['message_id'], chat_id)
                    sender = msg.get('sender') or {}
                    if sender.get('id') == event.get('sender_id') and sender.get('id') != BOT:
                        packed = pack(msg)
                        context_seq = context_store.archive(db, chat_id, packed)
                        if context_seq is not None:
                            shadow.observe(db, context_seq, mentions_bot(msg), text=packed.get('text'))
                    snapshot = context_store.context(db, chat_id, context_seq) if context_seq is not None else None
                    if snapshot is not None: snapshot['conversation'] = conversation_state.snapshot(db)
                    prompt = build_prompt(event, lambda mid: msg if mid == event['message_id'] else get_message(mid, chat_id), snapshot)
                else:
                    prompt = build_prompt(event)
                target = ROUTES.get(event.get("chat_id"), {}).get("thread")
                if prompt is None:
                    db.execute("UPDATE inbox SET state=? WHERE id=?", ('archived' if context_seq is not None else 'ignored', mid)); db.commit(); continue
                if chat_id == context_store.PILOT:
                    if context_seq is None:
                        db.execute("UPDATE inbox SET state='ignored' WHERE id=?",(mid,));db.commit();continue
                    payload = json.loads(prompt.split('\n',1)[1])
                    background.enqueue(db,'at:'+mid,'at',payload,context_seq,mid)
                    db.execute("UPDATE inbox SET state='queued',event='{}',updated=? WHERE id=?",(time.time(),mid))
                    context_store.delivered(db,chat_id,context_seq);db.commit()
                    LOG.info('background at queued message_id=%s',mid)
                    continue
                # Mark before submitting. An ambiguous crash is never silently resent.
                db.execute("UPDATE inbox SET state='submitting',updated=? WHERE id=?", (time.time(),mid)); db.commit()
                output = run([CODEX, 'queue', '--thread', target, '--message', prompt], timeout=30)
                if 'Queued message ' not in output:
                    raise RuntimeError('queue acknowledgement missing')
                db.execute("UPDATE inbox SET state='queued',event='{}',updated=? WHERE id=?", (time.time(),mid))
                if context_seq is not None:
                    context_store.delivered(db, chat_id, context_seq)
                db.commit()
                LOG.info('queued message_id=%s thread=%s', mid, target)
            except Exception as exc:
                state = db.execute('SELECT state FROM inbox WHERE id=?',(mid,)).fetchone()[0]
                if state == 'pending':
                    attempts += 1
                    db.execute('UPDATE inbox SET attempts=?,state=?,updated=? WHERE id=?', (attempts, 'failed' if attempts >= 5 else 'pending',time.time()+min(60,2**attempts),mid)); db.commit()
                LOG.error('delivery needs attention message_id=%s error_type=%s state=%s', mid,type(exc).__name__,state)
    finally:
        db.close()


def delegate(event, directory):
    # One event listener, durable idempotent delivery to isolated group workers.
    path=pathlib.Path(directory)/'inbox.sqlite'
    with sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,timeout=15) as db:
        db.execute("INSERT OR IGNORE INTO inbox(id,event,state,updated) VALUES (?,?,'pending',?)",(event['message_id'],json.dumps(event),time.time()))

def main():
    os.umask(0o077)
    lock = open(BASE / 'bridge.lock', 'w')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    def stop(*_):
        STOP.set(); WAKE_INBOX.set(); background.WAKE_WORKER.set(); background.WAKE_COMPACT.set()
    signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)
    db = database()
    panel_server = background.start(STOP)
    threading.Thread(target=worker_runtime.run,args=(STOP,worker,lambda:worker_runtime.recover_kind('inbox')), daemon=True).start()
    threading.Thread(target=catchup.run,args=(sys.modules[__name__],STOP),daemon=True,name='history-repair').start()
    if group_config.WORKER_ONLY:
        LOG.info('group worker ready chat=%s port=%s',context_store.PILOT,group_config.PORT)
        STOP.wait()
        panel_server.shutdown();db.close();return
    filt = 'select((' + ' or '.join('.chat_id == ' + json.dumps(cid) for cid in ROUTES) + ') and .sender_id != ' + json.dumps(BOT) + ') | {chat_id,sender_id,message_id,event_id}'
    while not STOP.is_set():
        child = subprocess.Popen([LARK,'--profile',PROFILE,'event','consume','im.message.receive_v1','--as','bot','--timeout','1h','--jq',filt], stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=None,text=True)
        lines = queue.Queue()
        def reader(stream):
            for line in stream: lines.put(line)
            lines.put(None)
        threading.Thread(target=reader,args=(child.stdout,),daemon=True).start()
        try:
            while not STOP.is_set():
                try: line = lines.get(timeout=1)
                except queue.Empty: continue
                if line is None: break
                try:
                    event = json.loads(line)
                    mid = event.get('message_id','')
                    if event.get('chat_id') not in ROUTES or not event.get('sender_id') or event.get('sender_id') == BOT or not re.fullmatch(r'om_[A-Za-z0-9_-]+', mid): continue
                    db.execute("INSERT OR IGNORE INTO inbox(id,event,state,updated) VALUES (?,?,'pending',?)",(mid,json.dumps(event),time.time()));db.commit()
                    WAKE_INBOX.set()
                except (ValueError, TypeError): LOG.warning('discarded malformed event')
        finally:
            if child.poll() is None: child.terminate()
            try: child.wait(timeout=15)
            except subprocess.TimeoutExpired: LOG.error('listener shutdown timeout'); return
        if not STOP.is_set():
            LOG.info('listener reconnecting'); STOP.wait(5)
    panel_server.shutdown()
    db.close()

if __name__ == '__main__': main()
