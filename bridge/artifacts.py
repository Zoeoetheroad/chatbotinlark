import lark_transport
"""Reviewable Feishu document/task creation, verification and publication ledger."""
import json,time,hashlib,html,datetime,subprocess,uuid
import context_store as ctx
import group_config
from zoneinfo import ZoneInfo

PEOPLE=group_config.PEOPLE
CLI='/usr/local/bin/lark-cli';PROFILE=group_config.CONFIG.get('profile','cli_example_profile')

SCHEMA={'anyOf':[{'type':'null'},{'type':'object','additionalProperties':False,'required':['kind','title','body','assignee','due'], 'properties':{'kind':{'type':'string','enum':['document','task']},'title':{'type':'string'},'body':{'type':'string'},'assignee':{'type':'string'},'due':{'type':'string'}}}]}

def setup(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS artifacts(id INTEGER PRIMARY KEY,job INTEGER NOT NULL,kind TEXT NOT NULL,title TEXT NOT NULL,body TEXT NOT NULL,assignee TEXT NOT NULL,due TEXT NOT NULL,dedupe TEXT UNIQUE NOT NULL,status TEXT NOT NULL DEFAULT 'draft',publish INTEGER NOT NULL DEFAULT 0,remote_id TEXT,url TEXT,error TEXT,task_state TEXT,checked REAL,share_mid TEXT,created REAL NOT NULL,updated REAL NOT NULL);''');db.commit()
    columns={r[1] for r in db.execute('PRAGMA table_info(artifacts)')}
    for name in ('auto_revision','evidence'):
        if name not in columns:db.execute('ALTER TABLE artifacts ADD COLUMN '+name+' TEXT')
    db.commit()

def validate(data):
    if data is None:return
    if not isinstance(data,dict) or set(data)!={'kind','title','body','assignee','due'}:raise ValueError('invalid artifact')
    if data['kind'] not in ('document','task'):raise ValueError('invalid artifact kind')
    for key,limit in [('title',100),('body',3000)]:
        if not isinstance(data[key],str) or not 0<len(data[key].strip())<=limit:raise ValueError('invalid artifact '+key)
    if not isinstance(data['assignee'],str):raise ValueError('invalid assignee')
    if data['assignee'] and data['assignee'] not in PEOPLE:raise ValueError('负责人尚未核验')
    if not isinstance(data['due'],str):raise ValueError('invalid due')
    if data['due']:
        if 'T' in data['due']:
            due=datetime.datetime.fromisoformat(data['due'])
            if due.utcoffset()!=datetime.timedelta(hours=8):raise ValueError('截止时间须使用北京时间')
        else:datetime.date.fromisoformat(data['due'])
    if data['kind']=='document' and (data['assignee'] or data['due']):raise ValueError('文档不设置负责人或截止日期')

def propose(db,job,data):
    art=data.get('artifact');validate(art)
    if art is None or job['kind'] not in ('at','shadow','operator'):return
    # An unchanged topic yields one draft, never one external object per batch.
    key=hashlib.sha256((art['kind']+'\0'+art['title']+'\0'+art['assignee']).encode()).hexdigest()
    scope='private' if job['kind']=='operator' else 'group'
    scoped_key=scope+':'+key
    old=db.execute("SELECT a.id,a.status FROM artifacts a JOIN bg_jobs j ON j.id=a.job WHERE a.dedupe IN (?,?) AND (j.kind='operator')=?",(scoped_key,key,int(scope=='private'))).fetchone()
    key=scoped_key
    if old:
        if old['status']=='draft':db.execute('UPDATE artifacts SET body=?,due=?,updated=? WHERE id=?',(art['body'],art['due'],time.time(),old['id']))
        return
    db.execute('INSERT INTO artifacts(job,kind,title,body,assignee,due,dedupe,created,updated) VALUES(?,?,?,?,?,?,?,?,?)',(job['id'],art['kind'],art['title'],art['body'],art['assignee'],art['due'],key,time.time(),time.time()))

def snapshot(db):return [dict(r) for r in db.execute('SELECT * FROM artifacts ORDER BY id DESC LIMIT 40')]

def approve(db,ident,publish,edit=None):
    if type(publish)!=bool:raise ValueError('invalid publish')
    row=db.execute('SELECT * FROM artifacts WHERE id=?',(ident,)).fetchone()
    if not row or row['status']!='draft':raise ValueError('只有草稿可确认；已执行的事项不重复创建')
    data=edit if edit is not None else {k:row[k] for k in ('kind','title','body','assignee','due')};validate(data)
    if data['kind']!=row['kind']:raise ValueError('不能更改对象类型')
    if data['kind']=='task' and not data['assignee']:raise ValueError('请先明确负责人')
    db.execute("UPDATE artifacts SET title=?,body=?,assignee=?,due=?,publish=?,status='queued',auto_revision=NULL,error=NULL,updated=? WHERE id=?",(data['title'],data['body'],data['assignee'],data['due'],int(publish),time.time(),ident));db.commit()

def command(args,stdin=None):
    p=lark_transport.run([CLI,'--profile',PROFILE]+args,capture_output=True,text=True,input=stdin,timeout=60)
    if p.returncode:
        detail=None
        for raw in (p.stderr,p.stdout):
            try:
                obj=lark_transport.envelope(raw);detail=obj.get('error') or detail
            except ValueError:pass
        msg=(detail or {}).get('message','接口未返回可核验结果')
        raise RuntimeError('飞书操作未确认（exit %s）：%s；不自动重试'%(p.returncode,msg[:190]))
    d=json.loads(p.stdout)
    if d.get('ok') is False or d.get('code',0)!=0:raise RuntimeError('飞书拒绝操作；请检查权限')
    while isinstance(d,dict) and 'data' in d:d=d['data']
    return d

def xml(row):
    e=html.escape;lines=[x.strip() for x in row['body'].splitlines() if x.strip()]
    content='<title>'+e(row['title'])+'</title><callout emoji="📝" background-color="light-blue"><p>'+e(lines[0])+'</p></callout>'
    if len(lines)>1:content+='<ul>'+''.join('<li>'+e(x)+'</li>' for x in lines[1:])+'</ul>'
    return content

def create(row):
    if row['kind']=='document':
        d=command(['docs','+create','--api-version','v2','--as','bot','--content','-'],xml(row))
        doc=d.get('document',d);return doc['document_id'],doc['url']
    require_member(row['assignee'])
    args=['task','+create','--as','bot','--summary',row['title'],'--description',row['body'],'--assignee',row['assignee'],'--idempotency-key',str(uuid.uuid5(uuid.NAMESPACE_URL,'owner-artifact:'+ctx.PILOT+':'+str(row['id']))) ]
    if row['due']:args+=['--due',row['due']]
    d=command(args);task=d.get('task',d);return task['guid'],task['url']

def require_member(ident):
    token='';seen=set()
    while True:
        params={'chat_id':ctx.PILOT,'member_id_type':'open_id','page_size':100}
        if token:params['page_token']=token
        d=command(['im','chat.members','get','--as','bot','--params',json.dumps(params)])
        if any(m.get('member_id')==ident and m.get('member_id_type')=='open_id' for m in d.get('items',[])):return
        if not d.get('has_more'):raise ValueError('负责人不在当前群成员列表，未创建任务')
        token=d.get('page_token')
        if not token or token in seen:raise ValueError('群成员核验不完整，未创建任务')
        seen.add(token)

def verify(row):
    if row['kind']=='document':
        d=command(['docs','+fetch','--api-version','v2','--as','bot','--doc',row['remote_id'],'--detail','simple'])
        doc=d.get('document',d)
        if doc.get('document_id')!=row['remote_id'] or row['title'] not in html.unescape(doc.get('content','')):raise ValueError('文档回读校验失败')
        return 'document'
    d=command(['task','tasks','get','--as','bot','--params',json.dumps({'task_guid':row['remote_id'],'user_id_type':'open_id'})]);task=d.get('task',d)
    if task.get('guid')!=row['remote_id'] or task.get('summary')!=row['title']:raise ValueError('任务回读校验失败')
    if not any(m.get('id')==row['assignee'] and m.get('role')=='assignee' for m in task.get('members',[])):raise ValueError('任务负责人核验失败')
    if row['due']:
        from zoneinfo import ZoneInfo
        expected=row['due'];actual=task.get('due') or {}
        stamp=datetime.datetime.fromtimestamp(int(actual.get('timestamp','0'))/1000,ZoneInfo('Asia/Shanghai'))
        if 'T' in expected:
            if stamp!=datetime.datetime.fromisoformat(expected) or actual.get('is_all_day'):raise ValueError('任务截止时间核验失败')
        elif stamp.date().isoformat()!=expected or not actual.get('is_all_day'):raise ValueError('任务截止日期核验失败')
    return task.get('status','done' if task.get('completed_at') not in (None,'','0') else 'todo')

def publish(row,on_sent=None):
    tasklist=group_config.CONFIG.get('tasklist_guid')
    if row['kind']=='task' and tasklist:
        return publish_to_tasklist(row,tasklist,on_sent)
    if row['kind']=='document':
        # Only after the owner reviewed the explicit group-view permission in the panel.
        d=command(['drive','permission.members','create','--as','bot','--params',json.dumps({'token':row['remote_id'],'type':'docx','need_notification':False}),'--data',json.dumps({'member_type':'openchat','member_id':ctx.PILOT,'perm':'view','type':'chat'}),'--yes'])
        member=d.get('member',d)
        if member.get('member_id')!=ctx.PILOT or member.get('perm')!='view':raise ValueError('本群查看权限未确认')
    text=('整理成文档了：' if row['kind']=='document' else '已建飞书任务：')+row['title']+'\n'+row['url']
    if row['kind']=='task':text='已建任务：'+row['title']+'\n负责人：'+PEOPLE[row['assignee']]+' · 截止：'+(row['due'] or '未设置')+'\n'+row['url']
    d=command(['im','+messages-send','--as','bot','--chat-id',ctx.PILOT,'--text',text,'--idempotency-key',hashlib.sha256(('artifact:'+ctx.PILOT+':'+str(row['id'])).encode()).hexdigest()[:32]])
    mid=d.get('message_id')
    if not mid:raise ValueError('群消息回执缺失')
    if on_sent:on_sent(mid)
    verify_share(mid)
    return mid

def verify_share(mid):
    import bridge
    msg=bridge.get_message(mid,ctx.PILOT)
    allowed=[bridge.BOT,PROFILE]
    if group_config.CONFIG.get('tasklist_guid'):allowed+=[group_config.CONFIG.get('task_assistant_app_id','cli_example_0'),group_config.CONFIG.get('task_assistant_bot_id','ou_example_10')]
    if msg.get('sender',{}).get('id') not in allowed or msg.get('sender',{}).get('sender_type')!='app':raise ValueError('群发送者核验失败')

def publish_to_tasklist(row,tasklist,on_sent=None):
    """Publish via the verified group subscription; never also send a text link."""
    started=datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(seconds=10)
    d=command(['task','+tasklist-task-add','--as','bot','--tasklist-id',tasklist,'--task-id',row['remote_id']])
    if d.get('tasklist_guid')!=tasklist or not any(t.get('guid')==row['remote_id'] for t in d.get('successful_tasks',[]) or []):
        raise ValueError('任务加入群清单未确认；不重复执行')
    # Only read retries. An absent notification is not permission to repeat the write.
    for attempt in range(3):
        if attempt:time.sleep(2)
        d=command(['im','+chat-messages-list','--as','bot','--chat-id',ctx.PILOT,'--start',started.isoformat(),'--order','desc','--page-size','50','--no-reactions'])
        for m in d.get('messages',[]):
            sender=m.get('sender',{})
            content=m.get('content','')
            if (m.get('chat_id')==ctx.PILOT and not m.get('deleted') and sender.get('sender_type')=='app'
                and sender.get('id')==group_config.CONFIG.get('task_assistant_app_id','cli_example_0') and isinstance(content,str)
                and tasklist in content and row['remote_id'] in content):
                mid=m.get('message_id')
                if not mid:continue
                if on_sent:on_sent(mid)
                verify_share(mid)
                return mid
    raise ValueError('任务已入群清单，任务助手通知尚未确认；请核查，未重复发送')

def execute(db,ident):
    row=db.execute('SELECT * FROM artifacts WHERE id=?',(ident,)).fetchone()
    if not row or row['status']!='queued':return
    if db.execute('SELECT paused FROM bg_control WHERE id=1').fetchone()[0]:return
    import auto_tasks
    blocked=auto_tasks.stale(db,row)
    if blocked:
        db.execute("UPDATE artifacts SET status='draft',error=? WHERE id=?",(blocked,ident));db.commit();return
    if db.execute("UPDATE artifacts SET status='creating',updated=? WHERE id=? AND status='queued'",(time.time(),ident)).rowcount!=1:return
    db.commit()
    try:
        rid,url=create(row)
        from urllib.parse import urlsplit
        if urlsplit(url).scheme!='https':raise ValueError('非法产物链接')
        db.execute("UPDATE artifacts SET status='created',remote_id=?,url=?,updated=? WHERE id=?",(rid,url,time.time(),ident));db.commit()
        row=db.execute('SELECT * FROM artifacts WHERE id=?',(ident,)).fetchone();status=verify(row)
        db.execute("UPDATE artifacts SET status='verified',task_state=?,checked=?,updated=? WHERE id=?",(status,time.time(),time.time(),ident));db.commit()
        if row['publish'] and not db.execute('SELECT paused FROM bg_control WHERE id=1').fetchone()[0]:share(db,ident)
    except Exception as exc:
        db.execute("UPDATE artifacts SET status=CASE WHEN status='creating' THEN 'unconfirmed' ELSE status END,error=?,updated=? WHERE id=?",(str(exc)[:250],time.time(),ident));db.commit()

def share(db,ident):
    row=db.execute('SELECT * FROM artifacts WHERE id=?',(ident,)).fetchone()
    if not row or row['status']!='verified':raise ValueError('产物尚未核验或已有发布尝试')
    if db.execute("UPDATE artifacts SET status='sharing',updated=? WHERE id=? AND status='verified'",(time.time(),ident)).rowcount!=1:raise ValueError('已有发布尝试')
    db.commit()
    try:
        def persist(mid):
            db.execute('UPDATE artifacts SET share_mid=? WHERE id=?',(mid,ident));db.commit()
        mid=publish(row,persist);db.execute("UPDATE artifacts SET status='shared',share_mid=?,error=NULL,updated=? WHERE id=?",(mid,time.time(),ident));db.commit()
    except Exception as exc:
        db.execute("UPDATE artifacts SET status='share_unconfirmed',error=?,updated=? WHERE id=?",(str(exc)[:250],time.time(),ident));db.commit()

def reconcile(db,ident):
    """Retry only reads of known remote IDs; never repeat an uncertain write."""
    row=db.execute('SELECT * FROM artifacts WHERE id=?',(ident,)).fetchone()
    try:
        if row['status']=='created' and row['remote_id']:
            status=verify(row)
            db.execute("UPDATE artifacts SET status='verified',task_state=?,checked=?,error=NULL WHERE id=?",(status,time.time(),ident));db.commit()
            import resident
            same_policy=not row['auto_revision'] or row['auto_revision']==resident.revision(db)
            if row['publish'] and same_policy and not db.execute('SELECT paused FROM bg_control WHERE id=1').fetchone()[0]:share(db,ident)
        elif row['status']=='share_unconfirmed' and row['share_mid']:
            verify_share(row['share_mid'])
            db.execute("UPDATE artifacts SET status='shared',checked=?,error=NULL WHERE id=?",(time.time(),ident));db.commit()
    except Exception as exc:
        db.execute('UPDATE artifacts SET checked=?,error=? WHERE id=?',(time.time(),str(exc)[:250],ident));db.commit()

def refresh_task(db,ident,complete=False):
    row=db.execute('SELECT * FROM artifacts WHERE id=?',(ident,)).fetchone()
    if not row or row['kind']!='task' or not row['remote_id']:raise ValueError('任务尚未创建')
    if complete:command(['task','+complete','--as','bot','--task-id',row['remote_id']])
    status=verify(row)
    if complete and status!='done':raise ValueError('完成状态未确认')
    db.execute('UPDATE artifacts SET task_state=?,checked=?,error=NULL WHERE id=?',(status,time.time(),ident));db.commit()
    return status

def daily_check_cutoff(now=None):
    """One read per task per weekday, after 10:00 Beijing; no missed-day replay."""
    local=datetime.datetime.fromtimestamp(time.time() if now is None else now,ZoneInfo('Asia/Shanghai'))
    if local.weekday()>=5 or local.hour<10:return None
    return local.replace(hour=0,minute=0,second=0,microsecond=0).timestamp()

def worker(stop):
    import background as b
    db=b.connect()
    try:
        while not stop.wait(1):
            row=db.execute("SELECT id FROM artifacts WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if row:execute(db,row[0])
            pending=db.execute("SELECT id FROM artifacts WHERE (status='created' AND remote_id IS NOT NULL OR status='share_unconfirmed' AND share_mid IS NOT NULL) AND coalesce(checked,0)<? ORDER BY checked LIMIT 1",(time.time()-60,)).fetchone()
            if pending:reconcile(db,pending[0])
            cutoff=daily_check_cutoff()
            tracked=None if cutoff is None else db.execute("SELECT id FROM artifacts WHERE kind='task' AND remote_id IS NOT NULL AND status IN ('verified','shared') AND coalesce(task_state,'')!='done' AND coalesce(checked,0)<? ORDER BY checked LIMIT 1",(cutoff,)).fetchone()
            if tracked:
                try:refresh_task(db,tracked[0])
                except Exception as exc:
                    db.execute('UPDATE artifacts SET checked=?,error=? WHERE id=?',(time.time(),str(exc)[:250],tracked[0]));db.commit()
    finally:
        db.close()
