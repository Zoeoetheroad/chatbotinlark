"""Trusted local configuration; each group has its own process and database."""
import json
from pathlib import Path

BASE = Path(__file__).resolve().parent
path = BASE / 'group.json'
CONFIG = json.loads(path.read_text()) if path.exists() else {}
CHAT = CONFIG.get('chat', 'oc_example_4')
NAME = CONFIG.get('name', '项目支持组')
PORT = int(CONFIG.get('port', 18746))
WORKER_ONLY = CONFIG.get('worker_only', False)
DELEGATES = CONFIG.get('delegates', {})
BACKGROUND = CONFIG.get('background', 'docs/项目支持组/协作规则.md')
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

ALIASES=CONFIG.get("aliases",ALIASES)
