"""Local-only model telemetry. Missing usage is unknown, never zero cost."""
import datetime,json,time
from zoneinfo import ZoneInfo
TZ=ZoneInfo('Asia/Shanghai')

def setup(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS model_usage(job INTEGER PRIMARY KEY,started REAL NOT NULL,seconds REAL,prompt_chars INTEGER NOT NULL,status TEXT NOT NULL,usage TEXT);
    CREATE INDEX IF NOT EXISTS bg_jobs_created ON bg_jobs(created);''');db.commit()

def measured(db,job,prompt,run):
    db.execute("INSERT INTO model_usage(job,started,prompt_chars,status) VALUES(?,?,?,'running')",(job,time.time(),len(prompt)));db.commit()
    started=time.monotonic()
    try:
        result,usage=run()
    except Exception:
        db.execute("UPDATE model_usage SET seconds=?,status='failed' WHERE job=?",(time.monotonic()-started,job));db.commit()
        raise
    db.execute("UPDATE model_usage SET seconds=?,status='returned',usage=? WHERE job=?",(time.monotonic()-started,json.dumps(usage),job));db.commit()
    return result,usage

def decode(raw):
    try:
        x=json.loads(raw or '{}')
        return x if isinstance(x,dict) else {}
    except (ValueError,TypeError):return {}

def number(x,key):
    value=x.get(key)
    return value if type(value)==int and value>=0 else None

def summary(db,now=None):
    now=time.time() if now is None else now
    today=datetime.datetime.fromtimestamp(now,TZ).replace(hour=0,minute=0,second=0,microsecond=0)
    start=(today-datetime.timedelta(days=6)).timestamp()
    rows=db.execute('''SELECT j.id,j.kind,j.state,j.result,j.error,j.usage old_usage,coalesce(m.started,j.created) created, s.state send_state,
        m.started,m.seconds,m.status model_status,m.usage,m.prompt_chars
        FROM bg_jobs j LEFT JOIN model_usage m ON m.job=j.id LEFT JOIN bg_sends s ON s.job=j.id
        WHERE coalesce(m.started,j.created)>=? ORDER BY j.id DESC''',(start,)).fetchall()
    def aggregate(items):
        out=dict(calls=0,metered=0,missing_usage=0,legacy_unknown=0,input_tokens=0,output_tokens=0,cached_input_tokens=0,cache_known_input=0,cache_samples=0,failed=0,running=0,silence=0,unsent_replies=0,timed=0,mean_seconds=None)
        seconds=0
        for r in items:
            u=decode(r['usage'] if r['started'] is not None else r['old_usage'])
            inp=number(u,'input_tokens');output=number(u,'output_tokens');cached=number(u,'cached_input_tokens')
            if r['started'] is None and inp is None:
                if r['state'] not in ('queued','running'):out['legacy_unknown']+=1
                continue
            out['calls']+=1
            if inp is None or output is None:out['missing_usage']+=1
            else:
                out['metered']+=1;out['input_tokens']+=inp;out['output_tokens']+=output
            if inp is not None and cached is not None and cached<=inp:
                out['cached_input_tokens']+=cached;out['cache_known_input']+=inp;out['cache_samples']+=1
            if r['seconds'] is not None:
                out['timed']+=1;seconds+=r['seconds']
            out['running']+=r['model_status']=='running' and r['state']=='running'
            out['failed']+=r['model_status']=='failed' or r['state']=='error'
            result=decode(r['result']);out['silence']+=result.get('action')=='silence'
            # Drafts without a send are not automatically wasted calls.
            if r['kind'] in ('at','shadow') and result.get('action') in ('reply','needs_owner'):
                out['unsent_replies']+=r['send_state']!='sent'
        if out['timed']:out['mean_seconds']=round(seconds/out['timed'],1)
        out['cache_rate']=round(out['cached_input_tokens']/out['cache_known_input']*100,1) if out['cache_known_input'] else None
        return out
    return {'today':aggregate([r for r in rows if r['created']>=today.timestamp()]),'week':aggregate(rows),
            'by_kind':{k:aggregate([r for r in rows if r['kind']==k]) for k in ('at','shadow','operator','probe','compact')},
            'days':[{'date':(today-datetime.timedelta(days=i)).date().isoformat(),**aggregate([r for r in rows if datetime.datetime.fromtimestamp(r['created'],TZ).date()==(today-datetime.timedelta(days=i)).date()])} for i in range(6,-1,-1)],
            'updated':now}
