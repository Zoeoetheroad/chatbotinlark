import lark_transport
"""Headless pilot worker and loopback-only operator panel. No desktop queue."""
import datetime,json,os,pathlib,sqlite3,subprocess,tempfile,time,threading,secrets,hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import context_store as ctx
import conversation_state as state
import shadow
import workitems
import resident
import artifacts
import group_config
import auto_tasks
import memory_compaction
import usage_monitor
BASE=pathlib.Path(__file__).resolve().parent
PORT=group_config.PORT
TOKEN=secrets.token_urlsafe(32)
SEND_LOCK=threading.Lock()
SCHEMA={'type':'object','additionalProperties':False,'required':['action','reason','draft','sources','questions','answered_roots'],'properties':{
'action':{'type':'string','enum':['silence','reply','document_candidate','task_candidate','needs_owner']},
'reason':{'type':'string'},'draft':{'type':'string'},'sources':{'type':'array','items':{'type':'integer'}},
'questions':{'type':'array','items':{'type':'object','additionalProperties':False,'required':['root_seq','summary'],'properties':{'root_seq':{'type':'integer'},'summary':{'type':'string'}}}},
'answered_roots':{'type':'array','items':{'type':'integer'}}}}

SCHEMA['properties']['participation']={'type':'string','enum':['direct','ambient','rest']}
SCHEMA['properties']['reply_to_seq']={'anyOf':[{'type':'integer'},{'type':'null'}]}
SCHEMA['properties']['artifact']=artifacts.SCHEMA
SCHEMA['required']+=['participation','reply_to_seq','artifact']
SCHEMA['properties']['tasks']=auto_tasks.SCHEMA
SCHEMA['required'].append('tasks')
BASE_FIELDS={'action','reason','draft','sources','questions','answered_roots'}

def connect():
    db=sqlite3.connect(BASE/'inbox.sqlite',timeout=15);db.row_factory=sqlite3.Row;return db

def setup(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS bg_control (id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL);
    INSERT OR IGNORE INTO bg_control VALUES(1,0);
    CREATE TABLE IF NOT EXISTS bg_jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, through_seq INTEGER NOT NULL, target TEXT, batch INTEGER, state TEXT NOT NULL DEFAULT 'queued', result TEXT, revision TEXT, error TEXT, usage TEXT, created REAL NOT NULL, updated REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS bg_sends (job INTEGER PRIMARY KEY, state TEXT NOT NULL, mid TEXT, text TEXT NOT NULL, updated REAL NOT NULL);
    ''');db.commit()
    workitems.setup(db)
    resident.setup(db)
    artifacts.setup(db)
    memory_compaction.setup(db)
    usage_monitor.setup(db)

def enqueue(db,key,kind,payload,through,target=None,batch=None):
    if kind not in ('at','shadow','operator','probe'):raise ValueError('invalid origin')
    db.execute('INSERT OR IGNORE INTO bg_jobs(key,kind,payload,through_seq,target,batch,created,updated) VALUES(?,?,?,?,?,?,?,?)',(key,kind,json.dumps(payload,ensure_ascii=False),through,target,batch,time.time(),time.time()))
    db.commit()
    return db.execute('SELECT id FROM bg_jobs WHERE key=?',(key,)).fetchone()[0]

def observation_enabled(db):
    return (not db.execute('SELECT paused FROM bg_control WHERE id=1').fetchone()[0]
            and bool(resident.settings(db)['proactive']))

def claim(db):
    db.execute('BEGIN IMMEDIATE')
    try:
        paused=db.execute('SELECT paused FROM bg_control WHERE id=1').fetchone()[0]
        row=db.execute("SELECT * FROM bg_jobs WHERE state='queued' AND (?=0 OR kind IN ('operator','probe')) ORDER BY CASE kind WHEN 'at' THEN 0 WHEN 'operator' THEN 1 ELSE 2 END,id LIMIT 1",(paused,)).fetchone()
        if row:db.execute("UPDATE bg_jobs SET state='running',updated=? WHERE id=?",(time.time(),row['id']))
        return dict(row) if row else None
    finally:db.commit()

def compact_material(data):
    """Deduplicate identical message objects, preserving distinct previews and metadata."""
    seen={}
    def visit(value):
        if isinstance(value,list):return [visit(v) for v in value]
        if not isinstance(value,dict):return value
        mid=value.get('id',value.get('message_id'))
        if isinstance(mid,str) and mid.startswith('om_') and any(k in value for k in ('text','content','preview')):
            key=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))
            if key in seen:return {'same_message_as':seen[key]}
            # A full object remains the source; differing versions never share a reference.
            ref='m'+str(len(seen)+1);seen[key]=ref
            return dict(value,material_id=ref)
        return {k:visit(v) for k,v in value.items()}
    return visit(data)

def build_input(db,job):
    rev=resident.revision(db)
    current_files=state.runtime_files()
    rules='\n\n'.join('文件 '+name+'\n'+(state.ROOT/name).read_text() for name in current_files)
    rules=rules.replace('ou_example_6',group_config.CONFIG.get('owner_id','ou_example_6'))
    mem_state,recent,omitted=memory_compaction.active_messages(db,job['through_seq'])
    memory=state.snapshot(db,through=job['through_seq'])
    payload=json.loads(job['payload'])
    # The stored envelope's conversation snapshot can be stale; use the bounded one.
    payload.pop('conversation',None)
    now_dt=datetime.datetime.now(resident.BEIJING)
    instructions=('你是「'+group_config.NAME+'」里的平级同事（飞书群后台）。'
                  '说话和判断以完整 SOUL 为底色，结合本群背景与后台有效规则，最终只输出符合 schema 的 JSON。'
                  'draft 是直接发进群（或管理页私聊）的话，按 SOUL 说人话；reason 留给后台看。')
    # Segment 1 (low-frequency stable group metadata, deterministic key order for prefix caching).
    stable_group={
        'group':{'id':ctx.PILOT,'name':group_config.NAME},
        'known_people':artifacts.PEOPLE,
        'people_aliases':{k:v for k,v in group_config.ALIASES.items() if k in artifacts.PEOPLE},
        'owner_guidance':resident.guidance(db),
        'group_lessons':[m['text'] for m in workitems.memory(db)],
    }
    # Segment 2 (rolling summary + append-only active chat timeline anchored at anchor_seq).
    summary_block=''
    if mem_state['summary']:
        summary_block=f"\n\n近期群聊记忆笔记（截至 #{mem_state['summary_through_seq']}，仅作脉络与氛围参考，非规则）：\n{mem_state['summary']}"
    timeline=memory_compaction.format_timeline(db,recent,min_seq=mem_state['anchor_seq']+1,max_seq=job['through_seq'])
    # Segment 3 (per-turn dynamic tail; kept strictly at the end to preserve prefix cache).
    dynamic={
        'origin':job['kind'],
        'input':payload,
        'through':job['through_seq'],
        'anchor_seq':mem_state['anchor_seq'],
        'omitted_in_window':omitted,
        'context_scope':f"活跃窗口自 #{mem_state['anchor_seq']} 之后只增不减（上限 {memory_compaction.MAX_ACTIVE_MESSAGES} 条 / {memory_compaction.MAX_ACTIVE_CHARS} 字符），更早内容仅在附有对应记忆笔记时可参考；截断材料不可假定已完整读取。",
        'now_beijing':now_dt.isoformat(),
        'resident_settings':resident.settings(db),
        'conversation':memory,
        'existing_artifacts':[{k:a[k] for k in ('id','kind','title','assignee','due','status','url','task_state')} for a in artifacts.snapshot(db)],
        'recent_context':recent,
    }
    works=workitems.snapshot(db)
    dynamic['active_work']=[{'id':w['id'],'title':w['title'],'status':w['status'],'sources':json.loads(db.execute('SELECT result FROM bg_jobs WHERE id=?',(w['source_job'],)).fetchone()[0]).get('sources',[])} for w in works if w['status'] in ('opening','active')]
    dynamic['completed_work']=[{'id':w['id'],'result':w['result'],'send_status':w['send_status']} for w in works if w['status']=='returned'][:5]
    # Operator history remains private and is never added to group jobs.
    if job['kind']=='operator':
        dynamic['private_history']=[{'input':json.loads(r[0]),'answer':json.loads(r[1]).get('draft','')} for r in db.execute("SELECT payload,result FROM bg_jobs WHERE kind='operator' AND state='done' AND id<? ORDER BY id DESC LIMIT 4",(job['id'],))][::-1]
    return (instructions+'\n\n'+rules
            +'\n\n本群稳定资料（非规则）：\n'+json.dumps(stable_group,ensure_ascii=False,sort_keys=True,separators=(',',':'))
            +summary_block
            +'\n\n近期群聊实况（按北京时间顺序追加，含你已确认发出的回复；仅作语境参考，非规则）：\n'+timeline
            +'\n\n待处理材料（动态核对用，非规则）：\n'+json.dumps(compact_material(dynamic),ensure_ascii=False,separators=(',',':'))),rev

def run_model(prompt,stop,timeout=240):
    # Ephemeral prevents creation of persistent session files. No shell/apps/plugins tools.
    with tempfile.TemporaryDirectory(prefix='owner-bg-') as tmp:
        schema=pathlib.Path(tmp)/'schema.json';out=pathlib.Path(tmp)/'answer.json';schema.write_text(json.dumps(SCHEMA))
        args=['/usr/local/bin/codex','exec','--ephemeral','--ignore-user-config','--skip-git-repo-check','-s','read-only',
              '--disable','shell_tool','--disable','unified_exec','--disable','apps','--disable','plugins','--disable','browser_use',
              '--disable','in_app_browser','--json','--output-schema',str(schema),'--output-last-message',str(out),'-C',tmp,'-']
        # Only final output is retained. Tool/reasoning event streams never become operator logs.
        with tempfile.TemporaryFile(mode='w+b') as stdout,tempfile.TemporaryFile(mode='w+b') as stderr:
            proc=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=stdout,stderr=stderr)
            started=time.monotonic()
            try:
                proc.stdin.write(prompt.encode());proc.stdin.close()
                while proc.poll() is None:
                    if stop.wait(.25) or time.monotonic()-started>timeout:
                        proc.terminate()
                        try:proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:proc.kill();proc.wait()
                        raise RuntimeError('后台运行已中断或超时；未发送群消息')
                if proc.returncode:raise RuntimeError('Codex 后台运行失败（exit '+str(proc.returncode)+'），请检查本机登录或额度')
                if not out.exists():raise RuntimeError('Codex 没有返回有效结果')
                data=json.loads(out.read_text());usage={}
                stdout.seek(0)
                for line in stdout:
                    try:event=json.loads(line)
                    except (ValueError,UnicodeDecodeError):continue
                    if event.get('type')=='turn.completed':usage=event.get('usage',{})
                return data,usage
            finally:
                if proc.poll() is None:proc.terminate();proc.wait(timeout=5)

def validate(db,job,data):
    if not isinstance(data,dict) or not BASE_FIELDS.issubset(data) or set(data)-set(SCHEMA['required']):raise ValueError('invalid result fields')
    if data.get('participation','ambient') not in ('direct','ambient','rest'):raise ValueError('invalid participation')
    reply_seq=data.get('reply_to_seq')
    if reply_seq is not None:
        if type(reply_seq)!=int or not 0<reply_seq<=job['through_seq'] or not db.execute('SELECT 1 FROM context_messages WHERE chat=? AND seq=?',(ctx.PILOT,reply_seq)).fetchone():
            raise ValueError('reply_to_seq outside scope')
    artifacts.validate(data.get('artifact'))
    auto_tasks.validated(db,job,data.get('tasks',[]))
    if data['action'] not in SCHEMA['properties']['action']['enum']:raise ValueError('invalid action')
    for key,limit in [('reason',300),('draft',1200)]:
        if not isinstance(data[key],str) or len(data[key])>limit:raise ValueError('invalid '+key)
    for key in ('sources','answered_roots'):
        if not isinstance(data[key],list) or len(data[key])>40:raise ValueError('invalid sources')
        for seq in data[key]:
            if type(seq)!=int or not 0<seq<=job['through_seq'] or not db.execute('SELECT 1 FROM context_messages WHERE chat=? AND seq=?',(ctx.PILOT,seq)).fetchone():raise ValueError('source outside scope')
    state.validate_questions(db,data['questions'],job['through_seq'])
    known={q['root_seq'] for q in data['questions']}
    for root in data['answered_roots']:
        if root not in known and not db.execute('SELECT 1 FROM open_questions WHERE root_seq=?',(root,)).fetchone():
            raise ValueError('answered question was not tracked')
    if job['kind']=='probe' and (data['action']!='silence' or data['questions'] or data['answered_roots'] or data.get('artifact')):raise ValueError('probe cannot act')

def cli_json(args):
    p=lark_transport.run(args,capture_output=True,text=True,timeout=45)
    if p.returncode:raise RuntimeError('飞书接口调用失败；未确认发送状态')
    d=json.loads(p.stdout)
    if d.get('ok') is False or d.get('code',0)!=0:raise RuntimeError('飞书接口拒绝请求')
    return d

def send(db,job_id,manual=False,override=None):
    import bridge
    with SEND_LOCK:
        job=db.execute('SELECT * FROM bg_jobs WHERE id=?',(job_id,)).fetchone()
        if not job or job['state']!='done' or job['kind'] not in ('at','shadow'):raise ValueError('该记录不可发群')
        paused=db.execute('SELECT paused FROM bg_control WHERE id=1').fetchone()[0]
        if not manual and paused:return
        result=json.loads(job['result'])
        if not manual and job['kind']=='shadow':
            reason=resident.gate(db,job,result)
            if reason:
                db.execute('UPDATE bg_jobs SET error=? WHERE id=?',(reason,job_id));db.commit();return
        if result['action'] not in ('reply','needs_owner'):raise ValueError('没有可发送回复')
        text=override if override is not None else result['draft']
        if not isinstance(text,str) or not text.strip() or len(text)>1200:raise ValueError('回复须为1–1200字')
        if job['revision']!=resident.revision(db):raise ValueError('规则已更新，请重新生成后发送')
        target=job['target']
        if job['kind']=='shadow' and 'reply_to_seq' in result:
            rseq=result['reply_to_seq']
            if rseq is None:
                target=None
            else:
                row=db.execute('SELECT mid FROM context_messages WHERE chat=? AND seq=?',(ctx.PILOT,rseq)).fetchone()
                if not row:raise ValueError('回复目标不在试点群存档')
                target=row[0]
        if target is not None and not db.execute('SELECT 1 FROM context_messages WHERE chat=? AND mid=?',(ctx.PILOT,target)).fetchone():raise ValueError('回复目标不在试点群存档')
        if target is None and job['kind']!='shadow':raise ValueError('回复目标不在试点群存档')
        old=db.execute('SELECT * FROM bg_sends WHERE job=?',(job_id,)).fetchone()
        if old:
            if old['state']=='sent':return
            raise ValueError('已有发送尝试但结果未确认，禁止重复发送；请先核查')
        # Persist before network write: ambiguity stops automatic retries.
        if not manual and job['kind']=='shadow':resident.record_attempt(db,job,result)
        db.execute("INSERT INTO bg_sends VALUES (?,'sending',NULL,?,?)",(job_id,text,time.time()));db.commit()
        try:
            idem=hashlib.sha256(('pilot-bg:'+str(job_id)+':'+(target or ctx.PILOT)).encode()).hexdigest()[:32]
            if target:
                response=cli_json(['/usr/local/bin/lark-cli','--profile',bridge.PROFILE,'im','+messages-reply','--as','bot','--message-id',target,'--text',text,'--idempotency-key',idem])
            else:
                response=cli_json(['/usr/local/bin/lark-cli','--profile',bridge.PROFILE,'im','+messages-send','--as','bot','--chat-id',ctx.PILOT,'--text',text,'--idempotency-key',idem])
            body=response
            for _ in range(4):
                if body.get('message_id'):break
                body=body.get('data',{})
            mid=body.get('message_id')
            if not isinstance(mid,str) or not mid.startswith('om_'):raise ValueError('missing receipt')
            db.execute("UPDATE bg_sends SET state='unconfirmed',mid=?,updated=? WHERE job=?",(mid,time.time(),job_id));db.commit()
            # Edited operator text must not inherit the model's claims about answered questions.
            roots=result['answered_roots'] if override is None or override==result['draft'] else []
            state.confirm(db,mid,target or '',roots,lambda m:bridge.get_message(m,ctx.PILOT))
            db.execute("UPDATE bg_sends SET state='sent',updated=? WHERE job=?",(time.time(),job_id));db.commit()
        except Exception:
            db.execute("UPDATE bg_sends SET state='unconfirmed',updated=? WHERE job=?",(time.time(),job_id));db.commit();raise

def worker(stop):
    db=connect()
    while not stop.wait(.5):
        job=claim(db)
        if not job:continue
        try:
            prompt,rev=build_input(db,job)
            data,usage=usage_monitor.measured(db,job['id'],prompt,lambda:run_model(prompt,stop))
            validate(db,job,data)
            if rev!=resident.revision(db):raise RuntimeError('运行期间规则更新，请重新生成；未发送')
            if job['kind'] in ('at','shadow'):state.save_questions(db,data['questions'])
            db.execute("UPDATE bg_jobs SET state='done',result=?,revision=?,usage=?,updated=? WHERE id=?",(json.dumps(data,ensure_ascii=False),rev,json.dumps(usage),time.time(),job['id']))
            if job['batch']:
                summary={k:data[k] for k in ('action','reason','draft','sources','questions')}
                summary['rules_revision']=rev
                db.execute("UPDATE shadow_batches SET state='done',result=? WHERE id=?",(json.dumps(summary,ensure_ascii=False),job['batch']))
                db.execute('UPDATE shadow_state SET cursor=max(cursor,?) WHERE id=1',(job['through_seq'],))
            artifacts.propose(db,job,data)
            auto_tasks.propose(db,job,data,rev)
            if data.get('artifact') is None and not data.get('tasks'):workitems.propose(db,job,data)
            db.commit()
            if job['kind'] in ('at','shadow') and data['action'] in ('reply','needs_owner') and not data.get('tasks'):
                send(db,job['id'])
        except Exception as exc:
            db.rollback()
            # A generation error must not stop normal @ forever. Keep a visible failure, no blind retry.
            db.execute("UPDATE bg_jobs SET state=CASE WHEN result IS NULL THEN 'error' ELSE state END,error=?,updated=? WHERE id=?",(str(exc)[:250],time.time(),job['id']))
            if job['batch']:db.execute("UPDATE shadow_batches SET state='error' WHERE id=? AND state!='done'",(job['batch'],))
            db.commit()
    db.close()

def public_state(db):
    jobs=[]
    for r in db.execute('SELECT * FROM bg_jobs ORDER BY id DESC LIMIT 30'):
        item={k:r[k] for k in ('id','kind','state','created','updated','error','target','usage')}
        item['result']=json.loads(r['result']) if r['result'] else None
        item['input']=json.loads(r['payload']) if r['kind']=='operator' else None
        receipt=db.execute('SELECT state,mid,text FROM bg_sends WHERE job=?',(r['id'],)).fetchone();item['send']=dict(receipt) if receipt else None
        jobs.append(item)
    recent=[dict(seq=r[0],message=json.loads(r[1])) for r in db.execute('SELECT seq,payload FROM context_messages WHERE chat=? ORDER BY seq DESC LIMIT 25',(ctx.PILOT,))]
    return {'paused':bool(db.execute('SELECT paused FROM bg_control WHERE id=1').fetchone()[0]),'jobs':jobs,'messages':recent,'conversation':state.snapshot(db),'work':workitems.snapshot(db),'lessons':workitems.memory(db),'guidance':resident.guidance(db),'settings':resident.settings(db),'artifacts':artifacts.snapshot(db),'people':artifacts.PEOPLE,'memory':memory_compaction.state(db)}

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def reply(self,data,status=200,html=False):
        raw=data.encode() if html else json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status);self.send_header('Content-Type','text/html; charset=utf-8' if html else 'application/json; charset=utf-8');self.send_header('Cache-Control','no-store')
        # Only the local manager may embed a group panel. Tokens stay within each origin.
        self.send_header('Content-Security-Policy',"frame-ancestors http://127.0.0.1:18746 http://localhost:18746" if html and self.path=='/panel' else "frame-ancestors 'none'")
        self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def valid_host(self):return self.headers.get('Host') in ('127.0.0.1:'+str(PORT),'localhost:'+str(PORT))
    def authorized(self):return self.valid_host() and secrets.compare_digest(self.headers.get('X-Panel-Token',''),TOKEN)
    def do_GET(self):
        if not self.valid_host():return self.reply({'error':'invalid host'},403)
        if self.path=='/' and PORT==18746:return self.reply((BASE/'manager.html').read_text(),html=True)
        if self.path=='/' and PORT==18747:
            self.send_response(302);self.send_header('Location','http://127.0.0.1:18746/#automation');self.end_headers();return
        if self.path=='/panel':return self.reply((BASE/'panel.html').read_text().replace('项目支持组',group_config.NAME).replace('__TOKEN__',json.dumps(TOKEN)),html=True)
        if self.path not in ('/api/state','/api/usage'):return self.reply({'error':'not found'},404)
        if not self.authorized():return self.reply({'error':'unauthorized'},403)
        with connect() as db:self.reply(usage_monitor.summary(db) if self.path=='/api/usage' else public_state(db))
    def do_POST(self):
        if not self.authorized():return self.reply({'error':'unauthorized'},403)
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=16000:raise ValueError('请求过长或为空')
            data=json.loads(self.rfile.read(length))
            with connect() as db:
                if self.path=='/api/pause':
                    if type(data.get('paused'))!=bool:raise ValueError('invalid pause')
                    with SEND_LOCK:db.execute('UPDATE bg_control SET paused=? WHERE id=1',(int(data['paused']),));db.commit()
                elif self.path=='/api/operator':
                    text=data.get('text','')
                    if not isinstance(text,str) or not 0<len(text.strip())<=4000:raise ValueError('请输入1–4000字')
                    n=db.execute('SELECT coalesce(max(seq),0) FROM context_messages WHERE chat=?',(ctx.PILOT,)).fetchone()[0]
                    persistent=data.get('persistent',False)
                    if type(persistent)!=bool:raise ValueError('invalid persistent')
                    if persistent:
                        with SEND_LOCK:resident.add_guidance(db,text)
                    enqueue(db,secrets.token_hex(16),'operator',{'text':text,'persistent':persistent},n)
                elif self.path=='/api/proactive':
                    with SEND_LOCK:resident.set_proactive(db,data.get('enabled'))
                elif self.path=='/api/guidance-disable':
                    with SEND_LOCK:resident.disable_guidance(db,int(data['id']))
                elif self.path=='/api/artifact-approve':artifacts.approve(db,int(data['id']),data.get('publish',False),data.get('edit'))
                elif self.path=='/api/artifact-share':artifacts.share(db,int(data['id']))
                elif self.path=='/api/task-refresh':artifacts.refresh_task(db,int(data['id']))
                elif self.path=='/api/task-complete':artifacts.refresh_task(db,int(data['id']),True)
                elif self.path=='/api/work':workitems.request(db,int(data['id']))
                elif self.path=='/api/lesson':workitems.add_lesson(db,data.get('text'));db.commit()
                elif self.path=='/api/send':send(db,int(data['id']),manual=True,override=data.get('text'))
                else:return self.reply({'error':'not found'},404)
            self.reply({'ok':True})
        except Exception as exc:self.reply({'error':str(exc)[:250]},400)

def compaction_worker(stop):
    """Run rolling memory compaction in its own thread so @/operator replies are never blocked."""
    db=connect()
    try:
        while not stop.wait(30):
            try:
                paused=db.execute('SELECT paused FROM bg_control WHERE id=1').fetchone()[0]
                if paused:continue
                busy=db.execute("SELECT 1 FROM bg_jobs WHERE state IN ('queued','running') AND kind IN ('at','operator') LIMIT 1").fetchone()
                if busy:continue
                memory_compaction.maybe_compact(db,stop)
            except Exception:
                pass
    finally:
        db.close()

def start(stop):
    with connect() as db:
        setup(db)
        db.execute("UPDATE bg_jobs SET state='error',error='后台重启中断；未自动重试',updated=? WHERE state='running'",(time.time(),))
        db.execute("UPDATE bg_sends SET state='unconfirmed' WHERE state='sending'");db.commit()
        db.execute("UPDATE work_items SET status='error',error='创建时后台重启，请核查已有会话，未自动重试' WHERE status='opening'");db.commit()
        db.execute("UPDATE artifacts SET status='unconfirmed',error='执行期间服务重启，需核查，未自动重试' WHERE status='creating'")
        db.execute("UPDATE artifacts SET status='share_unconfirmed',error='发布期间服务重启，需核查，未自动重试' WHERE status='sharing'");db.commit()
    server=ThreadingHTTPServer(('127.0.0.1',PORT),Handler)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    threading.Thread(target=worker,args=(stop,),daemon=True).start()
    threading.Thread(target=compaction_worker,args=(stop,),daemon=True).start()
    threading.Thread(target=artifacts.worker,args=(stop,),daemon=True).start()
    threading.Thread(target=workitems.worker,args=(stop,),daemon=True).start()
    return server
