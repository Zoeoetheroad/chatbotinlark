"""Pluggable heavy-work dispatcher (hands off coding/deep tasks to Codex, Antigravity, etc.)."""
import json, os, pathlib, signal, subprocess, tempfile, selectors, threading, queue, time, urllib.request, uuid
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


def _kill_group(proc):
    # Descendants may still hold the output pipe after the leader exits.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def _consume(proc, prompt, timeout, interrupted, started):
    deadline = time.monotonic() + timeout
    remaining = memoryview(prompt.encode())
    pending = bytearray()
    thread = answer = None
    completed = False
    total = 0
    with selectors.DefaultSelector() as selector:
        for pipe, event in ((proc.stdin, selectors.EVENT_WRITE), (proc.stdout, selectors.EVENT_READ)):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, event)
        while selector.get_map() or proc.poll() is None:
            if interrupted() or time.monotonic() >= deadline:
                raise RuntimeError('工作会话已中断或执行超时')
            for key, _ in selector.select(min(.1, max(0, deadline - time.monotonic()))):
                pipe = key.fileobj
                if pipe is proc.stdin:
                    if remaining:
                        size = os.write(pipe.fileno(), remaining[:4096])
                        remaining = remaining[size:]
                    if not remaining:
                        selector.unregister(pipe)
                        pipe.close()
                    continue
                chunk = os.read(pipe.fileno(), 65536)
                if not chunk:
                    selector.unregister(pipe)
                    if not pending:
                        continue
                    chunk = b'\n'
                total += len(chunk)
                if total > 16 * 1024 * 1024:
                    raise ValueError('工作会话输出超过上限')
                pending.extend(chunk)
                lines = pending.split(b'\n')
                pending = lines.pop()
                if len(pending) > 1024 * 1024 or any(len(line)>1024*1024 for line in lines):
                    raise ValueError('工作会话单行输出超过上限')
                for line in lines:
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    kind = event['type']
                    if completed:
                        raise ValueError('完成事件后出现额外输出')
                    if kind == 'thread.started':
                        candidate = str(uuid.UUID(event['thread_id']))
                        if thread and thread != candidate:
                            raise ValueError('工作线程标识冲突')
                        if thread is None:
                            thread = candidate
                            started(thread)
                    elif kind == 'item.completed' and event['item']['type'] == 'agent_message':
                        answer = event['item']['text']
                    elif kind == 'turn.completed':
                        if not thread or answer is None:
                            raise ValueError('缺少工作线程或结果')
                        completed = True
                    elif kind in ('turn.failed', 'error'):
                        raise RuntimeError('工作会话报告失败')
        if proc.wait() or not thread or not completed or not isinstance(answer, str):
            raise RuntimeError('工作会话缺少已确认的最终结果')
        return thread, json.loads(answer)


def _dispatch_codex(instructions, root, cfg, sandbox='read-only', on_thread=None, timeout=300,
                    on_result=None, stop=None):
    if sandbox not in ('read-only', 'workspace-write'):
        raise ValueError('未知沙箱')
    args = [cfg.get('binary', '/usr/local/bin/codex'), 'exec', '--skip-git-repo-check',
            '--ignore-user-config', '--ignore-rules', '-c', 'web_search="disabled"',
            '-c', 'mcp_servers={}', '-c', 'approval_policy="never"',
            '-c', 'sandbox_workspace_write.network_access=false',
            '-c', 'sandbox_workspace_write.exclude_tmpdir_env_var=true',
            '-c', 'sandbox_workspace_write.exclude_slash_tmp=true', '-s', sandbox, '--json']
    args[2:2] = group_config.codex_options(cfg)
    features = ['apps', 'plugins', 'computer_use', 'browser_use', 'in_app_browser',
                'multi_agent', 'multi_agent_v2', 'hooks', 'skill_search']
    if sandbox == 'read-only':
        args.extend(['--ephemeral','--enable','skip_host_skill_discovery','-c','project_doc_max_bytes=0'])
        features.extend(['shell_tool', 'unified_exec', 'view_image', 'code_mode_host',
                         'image_generation', 'shell_snapshot', 'tool_suggest'])
    for feature in features:
        args.extend(['--disable', feature])
    # Read-only sessions receive approved material in the prompt, with no project
    # discovery, project instructions or tools for reading the host filesystem.
    with tempfile.TemporaryDirectory(prefix='group-work-') as empty:
        cwd = empty if sandbox == 'read-only' else str(root)
        schema_path=pathlib.Path(empty)/'work-result-schema.json'
        fields={'summary':{'type':'string'},'publish':{'type':'boolean','enum':[False]}}
        fields.update({key:{'type':'array','items':{'type':'string'}} for key in ('links','lessons','followups')})
        schema_path.write_text(json.dumps({'type':'object','properties':fields,'required':list(fields),
                                           'additionalProperties':False}))
        args.extend(['--output-schema',str(schema_path)])
        proc = subprocess.Popen(args + ['-C', cwd, '-'], cwd=cwd, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        events=queue.SimpleQueue()
        cancelled=threading.Event()

        def pump():
            try:
                value=_consume(proc,instructions,timeout,lambda:cancelled.is_set() or (stop and stop.is_set()),
                               lambda tid:events.put(('started',tid)))
                outcome=('completed',value)
            except Exception as exc:
                outcome=('failed',exc)
            finally:
                try:
                    _kill_group(proc)
                except Exception as exc:
                    outcome=('failed',exc)
                proc.stdin.close()
                proc.stdout.close()
                events.put(outcome)

        reader=threading.Thread(target=pump,name='work-session-io')
        reader.start()
        try:
            while True:
                kind,value=events.get()
                if kind=='started':
                    if on_thread:
                        on_thread(value)
                elif kind=='failed':
                    raise value
                else:
                    thread,result=value
                    break
        finally:
            cancelled.set()
            reader.join()
    if on_result:
        on_result(thread, result)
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


def dispatch(instructions, root, title='群聊工作交接', config=None, sandbox='read-only', on_thread=None, on_result=None, stop=None):
    cfg = _dispatcher_config(config)
    backend = cfg['backend']
    if backend == 'codex':
        return _dispatch_codex(instructions, root, cfg, sandbox=sandbox, on_thread=on_thread, on_result=on_result, stop=stop)
    if backend == 'antigravity':
        raise ValueError('Antigravity 工作交回协议尚未验收，暂不派发；请使用 codex')
    raise ValueError(f'未知的 dispatcher 后端: {backend}')
