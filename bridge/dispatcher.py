"""Pluggable heavy-work dispatcher (hands off coding/deep tasks to Codex, Antigravity, etc.)."""
import json, os, pathlib, subprocess, tempfile, urllib.request, uuid
import group_config


def _dispatcher_config(override=None):
    raw = override if override is not None else group_config.CONFIG.get('dispatcher', 'codex')
    if isinstance(raw, str):
        return {'backend': raw}
    if isinstance(raw, dict):
        cfg = dict(raw)
        cfg.setdefault('backend', 'codex')
        return cfg
    return {'backend': 'codex'}


def _dispatch_codex(instructions, root, cfg):
    binary = cfg.get('binary', '/usr/local/bin/codex')
    with tempfile.TemporaryFile(mode='w+b') as out, tempfile.TemporaryFile(mode='w+b') as err:
        p = subprocess.run(
            [binary, 'exec', '--skip-git-repo-check', '-s', 'workspace-write', '-C', str(root), '--json', '-'],
            input=instructions.encode(),
            stdout=out,
            stderr=err,
            timeout=240,
        )
        out.seek(0)
        thread = None
        for line in out:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get('type') == 'thread.started':
                thread = event.get('thread_id')
        if thread:
            uuid.UUID(thread)
        if p.returncode or not thread:
            raise RuntimeError('工作会话创建未确认，请核查后再试，未自动重试')
        return thread


def _dispatch_antigravity(instructions, root, cfg, title='群聊工作交接'):
    addr = cfg.get('ls_address') or os.environ.get('ANTIGRAVITY_LS_ADDRESS')
    csrf = cfg.get('csrf_token') or os.environ.get('ANTIGRAVITY_CSRF_TOKEN')
    if not addr or not csrf:
        raise RuntimeError('缺少 Antigravity 本地服务地址或 CSRF Token')
    body = {
        'title': title[:80],
        'model': cfg.get('model', 'flash'),
        'tags': ['feishu-handoff', group_config.NAME],
        'prompt': [{'text': instructions}],
    }
    project_id = cfg.get('project_id') or os.environ.get('ANTIGRAVITY_PROJECT_ID')
    if project_id:
        body['projectId'] = project_id
    req = urllib.request.Request(
        f'http://{addr}/product.v1.ConversationService/CreateConversation',
        data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers={
            'Content-Type': 'application/json',
            'Connect-Protocol-Version': '1',
            'x-antigravity-csrf-token': csrf,
        },
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode('utf-8'))
    conv = data.get('conversation') or {}
    cid = conv.get('id')
    if not cid:
        raise RuntimeError('Antigravity 工作会话创建未确认')
    return cid


BACKENDS = {
    'codex': _dispatch_codex,
    'antigravity': _dispatch_antigravity,
}


def dispatch(instructions, root, title='群聊工作交接', config=None):
    cfg = _dispatcher_config(config)
    backend = cfg['backend']
    if backend == 'codex':
        return _dispatch_codex(instructions, root, cfg)
    if backend == 'antigravity':
        return _dispatch_antigravity(instructions, root, cfg, title=title)
    raise ValueError(f'未知的 dispatcher 后端: {backend}')
