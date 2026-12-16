"""Persistent owner guidance and bounded proactive participation for the pilot only."""
import json,time,datetime,hashlib
from zoneinfo import ZoneInfo
import context_store as ctx
import group_config
import conversation_state as rules

BEIJING=ZoneInfo('Asia/Shanghai')

def setup(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS resident_settings(id INTEGER PRIMARY KEY CHECK(id=1),proactive INTEGER NOT NULL DEFAULT 0,after_seq INTEGER NOT NULL DEFAULT 0,revision INTEGER NOT NULL DEFAULT 0);
    INSERT OR IGNORE INTO resident_settings(id) VALUES(1);
    CREATE TABLE IF NOT EXISTS owner_guidance(id INTEGER PRIMARY KEY,text TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1,created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS proactive_attempts(job INTEGER PRIMARY KEY,kind TEXT NOT NULL,night TEXT,created REAL NOT NULL);
    ''');db.commit()

def revision(db,snapshot=None):
    n=db.execute('SELECT revision FROM resident_settings WHERE id=1').fetchone()[0]
    return (rules.revision() if snapshot is None else rules.revision(snapshot))+((':'+str(n)) if n else '')

def settings(db):return dict(db.execute('SELECT * FROM resident_settings WHERE id=1').fetchone())

def guidance(db):return [dict(r) for r in db.execute('SELECT id,text,created FROM owner_guidance WHERE active=1 ORDER BY id')]

def add_guidance(db,text):
    if not isinstance(text,str) or not 0<len(text.strip())<=2000:raise ValueError('指导请写1–2000字')
    if db.execute('SELECT count(*) FROM owner_guidance WHERE active=1').fetchone()[0]>=20:raise ValueError('已有20条持续指导，请先停用过时内容')
    if sum(len(x['text']) for x in guidance(db))+len(text)>8000:raise ValueError('持续指导总计已接近8000字，请先停用过时内容')
    db.execute('INSERT INTO owner_guidance(text,created) VALUES(?,?)',(text.strip(),time.time()))
    db.execute('UPDATE resident_settings SET revision=revision+1 WHERE id=1');db.commit()

def disable_guidance(db,ident):
    db.execute('UPDATE owner_guidance SET active=0 WHERE id=?',(ident,));db.execute('UPDATE resident_settings SET revision=revision+1 WHERE id=1');db.commit()

def set_proactive(db,enabled):
    if type(enabled)!=bool:raise ValueError('invalid setting')
    seq=db.execute('SELECT coalesce(max(seq),0) FROM context_messages WHERE chat=?',(ctx.PILOT,)).fetchone()[0]
    db.execute('UPDATE resident_settings SET proactive=?,after_seq=?,revision=revision+1 WHERE id=1',(int(enabled),seq));db.commit()

def has_followup(db, sent_at):
    """Only explicit replies/mentions count; unrelated group traffic is not engagement."""
    import bridge
    sent=db.execute("SELECT s.mid FROM proactive_attempts p JOIN bg_sends s ON s.job=p.job WHERE p.kind='ambient' AND p.created=? AND s.state='sent'",(sent_at,)).fetchone()
    if not sent or not sent[0]:return False
    for row in db.execute("SELECT payload FROM context_messages WHERE chat=? AND CAST(json_extract(payload,'$.time') AS REAL)>? AND CAST(json_extract(payload,'$.time') AS REAL)<=?",(ctx.PILOT,sent_at*1000,(sent_at+300)*1000)):
        msg=json.loads(row[0])
        if msg.get('parent_id')==sent[0]:return True
        if any(m.get('id') in (bridge.BOT,bridge.PROFILE) for m in msg.get('mentions',[])):return True
    return False

def ambient_limit(db,now):
    # Hourly cap: at most 2 ambient interjections per hour.
    recent_ambient=[r[0] for r in db.execute("SELECT created FROM proactive_attempts WHERE kind='ambient' AND created>? ORDER BY created DESC",(now-3600,))]
    if len(recent_ambient)>=2:return '主动插话已达每小时上限'
    # Backoff when previous ambient interjections got no follow-up within 5 minutes (10m -> 20m -> 40m).
    past=[r[0] for r in db.execute("SELECT created FROM proactive_attempts WHERE kind='ambient' ORDER BY created DESC LIMIT 3")]
    if past:
        ignored=0
        for ts in past:
            replied=has_followup(db,ts)
            if replied:break
            ignored+=1
        cooldown=min(2400,600*(2**min(max(ignored-1,0),2)))
        if now-past[0]<cooldown:return '主动发言冷却中'
    return None

def gate(db,job,result,now=None):
    now=time.time() if now is None else now
    cfg=settings(db)
    if not cfg['proactive'] or job['through_seq']<=cfg['after_seq']:return '主动发言未开启或属于启用前消息'
    if now-job['created']>600:return '候选已过时'
    kind=result.get('participation','ambient')
    latest=db.execute("SELECT coalesce(max(seq),0) FROM context_messages WHERE chat=? AND json_extract(payload,'$.backfill') IS NOT 1",(ctx.PILOT,)).fetchone()[0]
    if latest>job['through_seq']:
        fresh_count=db.execute("SELECT count(*) FROM context_messages WHERE chat=? AND seq>? AND json_extract(payload,'$.backfill') IS NOT 1",(ctx.PILOT,job['through_seq'])).fetchone()[0]
        if kind!='direct' or fresh_count>2 or now-job['created']>120:
            return '有新消息，等待下一批重新判断'
    dt=datetime.datetime.fromtimestamp(now,BEIJING);quiet=dt.hour>=23 and dt.minute>=30 or dt.hour<6
    if quiet and kind not in ('direct','rest'):return '夜间仅回应直接交流或适度提醒休息'
    night=(dt.date()-datetime.timedelta(days=1) if dt.hour<6 else dt.date()).isoformat()
    if kind=='rest' and (not quiet or db.execute('SELECT 1 FROM proactive_attempts WHERE kind=? AND night=?',('rest',night)).fetchone()):return '本夜已提醒或不在夜间'
    if kind=='direct':
        last=db.execute("SELECT max(created) FROM proactive_attempts WHERE kind='direct'").fetchone()[0]
        if last is not None and now-last<20:return '主动发言冷却中'
    elif kind=='ambient':
        if group_config.lively_chat():
            last=db.execute("SELECT max(created) FROM proactive_attempts WHERE kind='ambient'").fetchone()[0]
            if last is not None and now-last<45:return '主动发言冷却中'
            # In the small support group, let the model judge conversational fit.
            return None
        if ambient_throttled := ambient_limit(db,now):
            return ambient_throttled
        # Don't interrupt a tight two-person back-and-forth exchange.
        last4=db.execute('SELECT payload FROM context_messages WHERE chat=? AND seq<=? ORDER BY seq DESC LIMIT 4',(ctx.PILOT,job['through_seq'])).fetchall()
        if len(last4)==4:
            msgs=[json.loads(r[0]) for r in reversed(last4)]
            senders=[m.get('sender') for m in msgs]
            try:span=(int(msgs[-1].get('time') or 0)-int(msgs[0].get('time') or 0))/1000
            except (ValueError,TypeError):span=9999
            if len(set(senders))==2 and senders[0]==senders[2] and senders[1]==senders[3] and 0<=span<=300:
                return '两人连续对话中，不插话'
    return None

def record_attempt(db,job,result,now=None):
    now=time.time() if now is None else now;dt=datetime.datetime.fromtimestamp(now,BEIJING)
    night=(dt.date()-datetime.timedelta(days=1) if dt.hour<6 else dt.date()).isoformat()
    db.execute('INSERT OR IGNORE INTO proactive_attempts VALUES(?,?,?,?)',(job['id'],result.get('participation','ambient'),night,now))
