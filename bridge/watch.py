"""Read-only remote checks. Never replay a group action."""
import json
import time
import context_store as ctx
import conversation_state as state


def reason(error):
    # Never render command lines, paths or credentials from exception strings.
    error=error or ''
    if 'lively_chat' in error:return '当时的群配置缺少闲聊设置'
    if '超时' in error or 'timeout' in error.lower():return '处理超时或中断'
    if 'Codex' in error:return '模型调用失败，具体原因未确认'
    if '权限' in error:return '权限检查未通过'
    return '处理未完成，请查看对应记录'


def report(db):
    now=time.time()
    groups=dict(active=[],review=[],history=[])
    def add(section,title,stamp,note):
        groups[section].append(dict(title=title,time=stamp,note=note))
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'inbox' in tables:
        for stamp,status in db.execute("""SELECT updated,state FROM inbox
            WHERE (state='failed' OR (state IN ('pending','submitting') AND updated<?))
            AND json_extract(CASE WHEN json_valid(event) THEN event END,'$.chat_id')=?""",(now-180,ctx.PILOT)):
            add('active','收件异常',stamp,'接收失败' if status=='failed' else '已等待超过 3 分钟')
        if 'history_cursor' not in tables:add('active','补收检查',None,'尚未启动')
    if 'history_cursor' in tables:
        r=db.execute('SELECT through_sec FROM history_cursor WHERE chat=?',(ctx.PILOT,)).fetchone()
        if not r or r[0]<now-720:add('active','补收延迟',r[0] if r else None,'超过 12 分钟未更新检查进度')
    for job,stamp,tries,status in db.execute("""SELECT s.job,s.updated,coalesce(c.tries,0),s.state
        FROM bg_sends s LEFT JOIN send_checks c ON c.job=s.job
        WHERE s.state='unconfirmed' OR (s.state='sending' AND s.updated<?)""",(now-120,)):
        note='发送时间较长，结果未知' if status=='sending' else (
            f'已尝试核验 {tries} 次，仍无法确认是否送达。'+('自动核验已结束' if tries>=5 else '将继续核验'))
        add('review',f'发送记录 #{job}',stamp,note+'，未重发')
    for wid,stamp in db.execute("""SELECT w.id,j.updated FROM work_items w JOIN bg_jobs j ON w.result_job=j.id
        WHERE j.state='done' AND json_extract(j.result,'$.action')='needs_owner' AND j.updated>?
        AND NOT EXISTS(SELECT 1 FROM bg_sends WHERE job=j.id)""",(now-86400,)):
        add('review',f'外派 #{wid}',stamp,'结论已交回，请在外派记录查看')
    names={'shadow':'主动判断','at':'群内提问','operator':'后台交代','compact':'记忆整理','review':'交回整理'}
    latest=dict(db.execute("SELECT kind,max(created) FROM bg_jobs WHERE state='done' AND created>? AND key NOT LIKE 'work-return:%' GROUP BY kind",(now-86400,)))
    for jid,kind,stamp,status,error in db.execute("""SELECT id,kind,updated,state,error FROM bg_jobs
        WHERE (state IN ('queued','running') AND updated<?) OR (state='error' AND updated>?)""",(now-600,now-86400)):
        title=names.get(kind,'后台处理')+f' #{jid}'
        if status!='error':
            add('active',title,stamp,'等待或运行超过 10 分钟')
        elif latest.get(kind,0)>stamp:
            add('history',title,stamp,reason(error)+'。后续同类处理已成功，原记录仍为失败')
        else:
            add('active',title,stamp,reason(error)+'。尚未观察到同类处理成功')
    for wid,stamp,status,error in db.execute("""SELECT id,updated,status,error FROM work_items
        WHERE (status IN ('opening','launching','active') AND updated<?)
        OR (status='error' AND updated>?)""",(now-1200,now-86400)):
        add('review' if status=='error' else 'active',f'外派 #{wid}',stamp,
            reason(error) if status=='error' else '超过 20 分钟没有更新')
    for rows in groups.values():rows.sort(key=lambda x:x['time'] or 0,reverse=True)
    return groups


def alerts(db,groups=None):
    groups=report(db) if groups is None else groups
    return [row['title'] for key in ('active','review') for row in groups[key]]


def matching(bridge,row,target,start,read):
    if row['mid']:
        items=[bridge.get_message(row['mid'],ctx.PILOT)]
    else:
        items=[]
        token=None
        for _ in range(5):
            page=read(bridge,int(start)-5,int(start)+65,token)
            items.extend(page['items'])
            if page.get('has_more') is False:break
            token=page.get('page_token')
            if not token:return
        else:return
    candidates={}
    for m in items:
        sender=m.get('sender') or {}
        mid=m.get('message_id')
        if (not mid or row['mid'] and mid!=row['mid'] or m.get('deleted') or m.get('chat_id')!=ctx.PILOT
            or sender.get('sender_type')!='app' or sender.get('id') not in (bridge.PROFILE,bridge.BOT)
            or (m.get('parent_id') or '')!=(target or '') or m.get('msg_type')!='text'
            or not -5<=int(m.get('create_time') or 0)/1000-start<=64):continue
        if json.loads(m['body']['content']).get('text')==row['text']:
            candidates[mid]=m
    if len(candidates)==1:return next(iter(candidates.values()))


def reconcile(db,bridge,now,read):
    rows=db.execute("""SELECT s.*,j.kind,j.target AS original,j.result,c.target,c.started,c.roots
        FROM bg_sends s JOIN bg_jobs j ON j.id=s.job LEFT JOIN send_checks c ON c.job=s.job
        WHERE s.state='unconfirmed' AND s.updated<? AND coalesce(c.tries,0)<5 AND coalesce(c.due,0)<=?
        ORDER BY s.updated LIMIT 3""",(now-90,now)).fetchall()
    for r in rows:
        jid=r['job']
        start=r['started'] or r['updated']
        target=r['target'] if r['started'] else r['original']
        roots=json.loads(r['roots'] or '[]')
        data=json.loads(r['result'] or '{}')
        if not r['started'] and r['kind'] in ('operator','shadow') and data.get('reply_to_seq'):
            hit=db.execute('SELECT mid FROM context_messages WHERE chat=? AND seq=?',(ctx.PILOT,data['reply_to_seq'])).fetchone()
            if not hit:continue
            target=hit[0]
        with db:
            db.execute('INSERT OR IGNORE INTO send_checks(job,target,roots,started) VALUES(?,?,?,?)',(jid,target,'[]',start))
            db.execute('UPDATE send_checks SET tries=tries+1,due=? WHERE job=?',(now+600,jid))
        m=matching(bridge,r,target,start,read)
        if not m:continue
        mid=m['message_id']
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("""SELECT 1 FROM bg_sends WHERE job!=? AND (mid=? OR
                (mid IS NULL AND text=? AND abs(updated-?)<120))""",(jid,mid,r['text'],start)).fetchone():continue
            if not db.execute("""UPDATE bg_sends SET mid=?,state='sent',updated=? WHERE job=? AND state='unconfirmed'""",
                              (mid,now,jid)).rowcount:continue
            state.confirm(db,mid,target or '',roots,lambda _:m)
