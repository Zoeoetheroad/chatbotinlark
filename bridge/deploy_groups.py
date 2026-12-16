"""Configuration helpers only. No production deployment scripts."""
import os,json,pathlib,tempfile

def preserve_settings(config, previous):
    if previous and previous.get('chat') != config['chat']:
        raise ValueError('已有配置所属群不匹配')
    for key in ('tasklist_guid','tasklist_subscription','runner','dispatcher'):
        if key in previous:
            config[key]=previous[key]
    if 'workspace' in previous:
        raw = previous['workspace']
        if not isinstance(raw, str):
            raise ValueError('无效工作区配置')
        config['workspace'] = raw
        if raw and 'workspace_docs' in previous:
            config['workspace_docs'] = previous['workspace_docs']


def write_config(folder, config):
    with tempfile.NamedTemporaryFile(mode='w',dir=folder,delete=False,encoding='utf-8') as staged:
        path=pathlib.Path(staged.name)
        try:
            json.dump(config,staged,ensure_ascii=False,indent=2)
            staged.flush()
            os.replace(path,folder/'group.json')
        finally:
            path.unlink(missing_ok=True)
