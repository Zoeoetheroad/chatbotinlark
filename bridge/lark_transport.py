"""Retry only tenant-token acquisition failures, never ambiguous resource writes."""
import json,subprocess,time

def envelope(raw):
    """Accept the CLI envelope even when a diagnostic precedes the JSON."""
    if not isinstance(raw,str):return {}
    try:return json.loads(raw)
    except ValueError:pass
    decoder=json.JSONDecoder()
    for pos,char in enumerate(raw):
        if char!='{':continue
        try:value,_=decoder.raw_decode(raw[pos:])
        except ValueError:continue
        if isinstance(value,dict) and ('ok' in value or 'error' in value):return value
    return {}

def run(args,**kwargs):
    operation=args[3:] if len(args)>3 and args[1]=='--profile' else args[1:]
    reads=[('task','tasks','get'),('task','+search'),('im','chat.members','get'),('docs','+fetch'),('api','GET'),('im','+chat-messages-list')]
    readonly=any(tuple(operation[:len(prefix)])==prefix for prefix in reads)
    for attempt in range(3):
        result=subprocess.run(args,**kwargs)
        if result.returncode==0:return result
        retry=False
        for raw in (result.stderr,result.stdout):
            try:
                error=envelope(raw).get('error',{})
                retry=(error.get('type')=='network' and (readonly or any(endpoint in error.get('message','') for endpoint in ('/auth/v3/tenant_access_token/internal','/oauth/v3/token'))))
            except (ValueError,TypeError):continue
            if retry:break
        if not retry or attempt==2:return result
        time.sleep(attempt+1)
    return result
