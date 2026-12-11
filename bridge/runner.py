"""Pluggable agent/model runner interface for lightweight group turns and memory compaction.

Supported backends (configured via group.json "runner" dict or string, default "codex"):
- "codex": local `codex exec --ephemeral --output-schema` (zero-config default)
- "openai_http": any OpenAI-compatible Chat Completions endpoint with native multi-turn messages & json_schema
- "anthropic_http": native Anthropic Messages API with prompt caching breakpoints on system + history tail
- "antigravity": official `google-antigravity` Python SDK (read-only LocalAgentConfig)
"""
import asyncio, json, os, pathlib, subprocess, tempfile, time, urllib.request, urllib.error
import group_config


def _runner_config(override=None):
    raw = override if override is not None else group_config.CONFIG.get('runner', 'codex')
    if isinstance(raw, str):
        return {'backend': raw}
    if isinstance(raw, dict):
        cfg = dict(raw)
        cfg.setdefault('backend', 'codex')
        return cfg
    return {'backend': 'codex'}


def render_flat_prompt(system_prompt, messages):
    """Deterministically flatten (system, multi-turn messages) for CLI runners while preserving prefix stability."""
    parts = [system_prompt]
    for msg in messages:
        role = msg.get('role', 'user')
        content = msg.get('content', '')
        if role == 'assistant':
            parts.append('【你刚才的回复】\n' + content)
        else:
            parts.append(content)
    return '\n\n'.join(p for p in parts if p)


def _run_codex(system_prompt, messages, schema, stop, timeout, cfg):
    prompt = render_flat_prompt(system_prompt, messages)
    binary = cfg.get('binary', '/usr/local/bin/codex')
    with tempfile.TemporaryDirectory(prefix='owner-bg-') as tmp:
        schema_path = pathlib.Path(tmp) / 'schema.json'
        out_path = pathlib.Path(tmp) / 'answer.json'
        schema_path.write_text(json.dumps(schema))
        args = [
            binary, 'exec', '--ephemeral', '--ignore-user-config', '--skip-git-repo-check', '-s', 'read-only',
            '--disable', 'shell_tool', '--disable', 'unified_exec', '--disable', 'apps', '--disable', 'plugins',
            '--disable', 'browser_use', '--disable', 'in_app_browser', '--json',
            '--output-schema', str(schema_path), '--output-last-message', str(out_path), '-C', tmp, '-',
        ]
        if cfg.get('model'):
            args[2:2] = ['-m', str(cfg['model'])]
        with tempfile.TemporaryFile(mode='w+b') as stdout, tempfile.TemporaryFile(mode='w+b') as stderr:
            proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr)
            started = time.monotonic()
            try:
                proc.stdin.write(prompt.encode())
                proc.stdin.close()
                while proc.poll() is None:
                    if stop.wait(0.25) or time.monotonic() - started > timeout:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                        raise RuntimeError('后台运行已中断或超时；未发送群消息')
                if proc.returncode:
                    raise RuntimeError('Codex 后台运行失败（exit ' + str(proc.returncode) + '），请检查本机登录或额度')
                if not out_path.exists():
                    raise RuntimeError('Codex 没有返回有效结果')
                data = json.loads(out_path.read_text())
                usage = {}
                stdout.seek(0)
                for line in stdout:
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if event.get('type') == 'turn.completed':
                        usage = event.get('usage', {})
                return data, usage
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)


def _http_post_json(url, headers, body, timeout):
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json', **headers},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _run_openai_http(system_prompt, messages, schema, stop, timeout, cfg):
    base_url = (cfg.get('base_url') or os.environ.get('OPENAI_BASE_URL') or 'https://api.openai.com/v1').rstrip('/')
    api_key = cfg.get('api_key') or os.environ.get(cfg.get('api_key_env', 'OPENAI_API_KEY'), '')
    if not api_key:
        raise RuntimeError('缺少 OpenAI 兼容 API Key')
    model = cfg.get('model') or os.environ.get('OPENAI_MODEL', 'gpt-4o-mini')
    payload = {
        'model': model,
        'messages': [{'role': 'system', 'content': system_prompt}] + list(messages),
        'response_format': {
            'type': 'json_schema',
            'json_schema': {'name': 'group_turn', 'strict': True, 'schema': schema},
        },
    }
    resp = _http_post_json(
        base_url + '/chat/completions',
        {'Authorization': 'Bearer ' + api_key},
        payload,
        timeout=min(timeout, 120),
    )
    content = resp['choices'][0]['message']['content']
    data = json.loads(content)
    u = resp.get('usage') or {}
    details = u.get('prompt_tokens_details') or {}
    usage = {
        'input_tokens': u.get('prompt_tokens', 0),
        'output_tokens': u.get('completion_tokens', 0),
        'cached_input_tokens': details.get('cached_tokens', 0),
    }
    return data, usage


def _run_anthropic_http(system_prompt, messages, schema, stop, timeout, cfg):
    base_url = (cfg.get('base_url') or os.environ.get('ANTHROPIC_BASE_URL') or 'https://api.anthropic.com').rstrip('/')
    api_key = cfg.get('api_key') or os.environ.get(cfg.get('api_key_env', 'ANTHROPIC_API_KEY'), '')
    if not api_key:
        raise RuntimeError('缺少 Anthropic API Key')
    model = cfg.get('model') or 'claude-sonnet-4-5'
    # Build cache breakpoints: BP1 on frozen system prompt, BP2 on history tail before final turn.
    system_blocks = [{'type': 'text', 'text': system_prompt, 'cache_control': {'type': 'ephemeral'}}]
    anth_msgs = []
    for idx, m in enumerate(messages):
        block = {'type': 'text', 'text': m['content']}
        if len(messages) >= 2 and idx == len(messages) - 2:
            block['cache_control'] = {'type': 'ephemeral'}
        anth_msgs.append({'role': m['role'], 'content': [block]})
    # Enforce JSON schema via tool_choice for strict structured output.
    payload = {
        'model': model,
        'max_tokens': int(cfg.get('max_tokens', 2048)),
        'system': system_blocks,
        'messages': anth_msgs,
        'tools': [{'name': 'emit_turn', 'description': 'Output structured JSON response', 'input_schema': schema}],
        'tool_choice': {'type': 'tool', 'name': 'emit_turn'},
    }
    resp = _http_post_json(
        base_url + '/v1/messages',
        {'x-api-key': api_key, 'anthropic-version': '2023-06-01'},
        payload,
        timeout=min(timeout, 120),
    )
    data = None
    for block in resp.get('content', []):
        if block.get('type') == 'tool_use' and block.get('name') == 'emit_turn':
            data = block.get('input')
            break
    if not isinstance(data, dict):
        raise RuntimeError('Anthropic 未返回结构化结果')
    u = resp.get('usage') or {}
    cached = u.get('cache_read_input_tokens', 0)
    total_in = u.get('input_tokens', 0) + u.get('cache_creation_input_tokens', 0) + cached
    usage = {
        'input_tokens': total_in,
        'output_tokens': u.get('output_tokens', 0),
        'cached_input_tokens': cached,
    }
    return data, usage


def _run_antigravity(system_prompt, messages, schema, stop, timeout, cfg):
    try:
        from google.antigravity import Agent, LocalAgentConfig
    except ImportError as exc:
        raise RuntimeError('未安装官方 google-antigravity Python SDK（pip install google-antigravity）') from exc

    turn_text = render_flat_prompt(
        '请只输出严格符合以下 JSON Schema 的单段 JSON，不要包含 Markdown 代码块或多余文字：\n'
        + json.dumps(schema, ensure_ascii=False),
        messages,
    )

    async def _invoke():
        config = LocalAgentConfig(system_instructions=system_prompt)
        async with Agent(config) as agent:
            resp = await agent.chat(turn_text)
            chunks = []
            async for token in resp:
                chunks.append(token)
            return ''.join(chunks).strip()

    raw = asyncio.run(asyncio.wait_for(_invoke(), timeout=timeout))
    if raw.startswith('```'):
        raw = raw.split('\n', 1)[-1].rsplit('```', 1)[0].strip()
    return json.loads(raw), {}


BACKENDS = {
    'codex': _run_codex,
    'openai_http': _run_openai_http,
    'anthropic_http': _run_anthropic_http,
    'antigravity': _run_antigravity,
}


def run_json(system_prompt, messages, schema, stop, timeout=240, config=None):
    """Execute a structured-JSON agent turn via the configured pluggable backend."""
    cfg = _runner_config(config)
    backend = cfg['backend']
    fn = BACKENDS.get(backend)
    if fn is None:
        raise ValueError(f'未知的 runner 后端: {backend}')
    return fn(system_prompt, messages, schema, stop, timeout, cfg)
