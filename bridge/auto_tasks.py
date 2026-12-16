"""Evidence-backed group task assignments. Never consumes private operator chat."""
import datetime, hashlib, json, re, time
from zoneinfo import ZoneInfo
import artifacts
import context_store as ctx
import resident
import group_config

TZ=ZoneInfo('Asia/Shanghai')
ITEM={'type':'object','additionalProperties':False,'required':['title','body','assignee','due','evidence'],
      'properties':{k:{'type':'string'} for k in ('title','body','assignee','due')}}
ITEM['properties']['evidence']={'type':'array','items':{'type':'object','additionalProperties':False,
    'required':['seq','quote'],'properties':{'seq':{'type':'integer'},'quote':{'type':'string'}}}}
SCHEMA={'type':'array','items':ITEM}

def deadline(quote, stamp):
    """Resolve explicit date expressions relative to the source, not processing time."""
    day=datetime.datetime.fromtimestamp(int(stamp)/1000,TZ).date()
    dates=[]
    for match in re.finditer(r'(?:(20\d{2})[-年/])?(\d{1,2})[-月/](\d{1,2})(?:日|号)?',quote):
        y,m,d=match.groups()
        dates.append(datetime.date(int(y or day.year),int(m),int(d)))
    for word,delta in [('今天',0),('今日',0),('明天',1),('明日',1),('后天',2)]:
        if word in quote:dates.append(day+datetime.timedelta(days=delta))
    for prefix,weekday in re.findall(r'(下周|本周|这周|周|星期)([一二三四五六日天])',quote):
        n='一二三四五六日天'.index(weekday);n=min(n,6)
        monday=day-datetime.timedelta(days=day.weekday())
        value=monday+datetime.timedelta(days=n+(7 if prefix=='下周' else 0))
        if prefix in ('周','星期') and value<day:value+=datetime.timedelta(days=7)
        dates.append(value)
    if len(set(dates))!=1:return None
    date=dates[0]
    tm=re.search(r'(?:(上午|下午|晚上|中午)\s*)?(\d{1,2})(?:[:：](\d{2})|点(?:(\d{1,2})分?)?)',quote)
    if tm:
        period,h,m,m2=tm.groups();h=int(h);minute=int(m or m2 or 0)
        if period in ('下午','晚上','中午') and h<12:h+=12
        return datetime.datetime.combine(date,datetime.time(h,minute),TZ).isoformat(timespec='minutes')
    return date.isoformat()

def validated(db,job,items):
    if not isinstance(items,list) or len(items)>8:raise ValueError('最多八项明确任务')
    if items and job['kind'] not in ('at','shadow'):raise ValueError('私聊和自检不能自动分配群任务')
    result=[]
    for item in items:
        if not isinstance(item,dict) or set(item)!={'title','body','assignee','due','evidence'}:raise ValueError('任务字段错误')
        art={k:item[k] for k in ('title','body','assignee','due')};art['kind']='task';artifacts.validate(art)
        if not art['assignee'] or not art['due']:raise ValueError('自动分配需要明确负责人及期限')
        evidence=item['evidence']
        if not isinstance(evidence,list) or not 1<=len(evidence)<=5:raise ValueError('任务缺少消息依据')
        owned=False;dated=False;refs=[]
        for ref in evidence:
            if set(ref)!={'seq','quote'} or type(ref['seq'])!=int or not 0<ref['seq']<=job['through_seq']:raise ValueError('任务来源越界')
            row=db.execute('SELECT mid,payload FROM context_messages WHERE chat=? AND seq=?',(ctx.PILOT,ref['seq'])).fetchone()
            if not row:raise ValueError('任务来源不属于本群')
            message=json.loads(row['payload']);quote=ref['quote']
            if message.get('backfill'):raise ValueError('历史补收不能触发自动任务')
            # Automatic execution currently requires plain-text evidence, not attachment instructions.
            if not isinstance(quote,str) or not 1<=len(quote)<=1500 or quote not in message.get('text',''):raise ValueError('任务依据必须是群消息原文')
            name=artifacts.PEOPLE[art['assignee']]
            mentions=message.get('mentions',[])
            aliases=[name]+group_config.ALIASES.get(art['assignee'],[])
            if any(alias.lower() in quote.lower() for alias in aliases) or art['assignee'] in quote or any(m.get('id')==art['assignee'] and m.get('key') and m['key'] in quote for m in mentions):owned=True
            if message.get('sender')==art['assignee'] and re.search(r'我来|我负责|我会|我做|我提交|我完成',quote):owned=True
            if deadline(quote,message['time'])==art['due']:dated=True
            refs.append({'message_id':row['mid'],'seq':ref['seq'],'quote':quote})
        if not owned or not dated:raise ValueError('负责人或截止时间缺少可核对的原话')
        result.append((art,refs))
    return result

def propose(db,job,data,revision):
    prepared=validated(db,job,data.get('tasks',[]))
    if not prepared:return
    cfg=resident.settings(db)
    if not cfg['proactive'] or job['through_seq']<=cfg['after_seq']:return
    if time.time()-job['created']>600:return
    latest=db.execute("SELECT coalesce(max(seq),0) FROM context_messages WHERE chat=? AND json_extract(payload,'$.backfill') IS NOT 1",(ctx.PILOT,)).fetchone()[0]
    if latest>job['through_seq']:return
    for art,refs in prepared:
        # Same original assignment cannot multiply because a model rewords its title.
        key=hashlib.sha256(json.dumps([ctx.PILOT,art['assignee'],[(r['message_id'],r['quote']) for r in refs]],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        existing=db.execute("SELECT id FROM artifacts WHERE dedupe=? OR (kind='task' AND title=? AND assignee=? AND due=?)",('auto:'+key,art['title'],art['assignee'],art['due'])).fetchone()
        if existing:continue
        db.execute("INSERT INTO artifacts(job,kind,title,body,assignee,due,dedupe,status,publish,created,updated,auto_revision,evidence) VALUES(?,'task',?,?,?,?,?,'queued',1,?,?,?,?)",
            (job['id'],art['title'],art['body'],art['assignee'],art['due'],'auto:'+key,time.time(),time.time(),revision,json.dumps(refs,ensure_ascii=False)))

def stale(db,row):
    if not row['auto_revision']:return None
    if row['auto_revision']!=resident.revision(db):return '规则已更新，自动任务等待重新核对'
    cfg=resident.settings(db)
    if not cfg['proactive']:return '自动参与已暂停'
    job=db.execute('SELECT * FROM bg_jobs WHERE id=?',(row['job'],)).fetchone()
    if not job or time.time()-job['created']>600:return '任务候选过时，需要重新核对'
    newest=db.execute("SELECT coalesce(max(seq),0) FROM context_messages WHERE chat=? AND json_extract(payload,'$.backfill') IS NOT 1",(ctx.PILOT,)).fetchone()[0]
    if newest>job['through_seq']:return '群里有更新，任务等待重新核对'
    return None
