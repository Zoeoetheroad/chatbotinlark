"""Trusted local configuration; each group has its own process and database."""
import json
import os
import stat
from pathlib import Path

BASE = Path(__file__).resolve().parent
SERVICE_ROOT = Path.home()/'Library/Application Support/ExampleFeishuBridge'
DEPLOYED_CHATS = {SERVICE_ROOT:'oc_example_4',
                  SERVICE_ROOT/'groups/automation':'oc_example_2'}


def read_config(folder):
    try:
        fd=os.open(folder/'group.json',os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if folder in DEPLOYED_CHATS:
            raise ValueError('后台缺少群绑定配置')
        return {}
    with os.fdopen(fd,'rb') as config:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('群配置必须为普通文件')
        raw=config.read(262145)
    if len(raw)>262144:
        raise ValueError('群配置超长')
    data=json.loads(raw)
    if not isinstance(data,dict) or (folder in DEPLOYED_CHATS and data.get('chat')!=DEPLOYED_CHATS[folder]):
        raise ValueError('群配置与后台目录不匹配')
    return data


CONFIG = read_config(BASE)
CHAT = CONFIG.get('chat', 'oc_example_4')
NAME = CONFIG.get('name', '项目支持组')
PORT = int(CONFIG.get('port', 18746))
WORKER_ONLY = CONFIG.get('worker_only', False)
DELEGATES = CONFIG.get('delegates', {})
BACKGROUND = CONFIG.get('background', 'docs/项目支持组/协作规则.md')
OWNER = CONFIG.get('owner_id','ou_example_6')
WORKSPACE = CONFIG.get('workspace', '')
PEOPLE = CONFIG.get('people', {
    'ou_example_6': 'owner',
    'ou_example_8': '成员甲',
    'ou_example_11': '成员乙',
})
ALIASES = {
    'ou_example_6': ['owner','管理员'],
    'ou_example_7': ['技术负责人'],
    'ou_example_9': ['开发成员','Developer'],
}


ALIASES=CONFIG.get('aliases',ALIASES)
if CONFIG.get('chat') and BASE not in DEPLOYED_CHATS:
    DEPLOYED_CHATS[BASE]=CHAT

def lively_chat():
    if 'lively_chat' in CONFIG:return CONFIG['lively_chat'] is True
    return CONFIG.get('chat') == DEPLOYED_CHATS[SERVICE_ROOT] == CHAT


def codex_options(cfg):
    args = ['-m', str(cfg['model'])] if cfg.get('model') else []
    if cfg.get('effort'):
        args.extend(['-c', 'model_reasoning_effort=' + json.dumps(str(cfg['effort']))])
    return args
