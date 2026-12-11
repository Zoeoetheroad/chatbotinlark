"""Offline routing and payload regressions; no Feishu/Codex/network sends."""
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('bridge', Path(__file__).with_name('bridge.py'))
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)

class BridgeTests(unittest.TestCase):
    def message(self, sender=None, **kwargs):
        return dict(message_id='om_test', sender={'id': sender or b.USER, 'sender_type': 'user'},
                    create_time='1795075000000', msg_type='text',
                    body={'content': '{"text":"测试正文"}'}, mentions=[{'id': b.BOT}], **kwargs)

    def test_routes_and_reference_scope(self):
        self.assertEqual(len({r['thread'] for r in b.ROUTES.values()}), 3)
        for chat in b.ROUTES:
            calls = []
            def fetch(mid):
                calls.append(mid)
                return self.message(parent_id='om_parent') if mid == 'om_test' else self.message(parent_id='om_grandparent')
            prompt = b.build_prompt({'chat_id': chat, 'sender_id': b.USER, 'message_id': 'om_test'}, fetch)
            self.assertIn('精简v1' if chat == b.context_store.PILOT else 'v4', prompt)
            self.assertIn('测试正文', prompt)
            self.assertEqual(calls, ['om_test', 'om_parent'])

    def test_identity_and_allowlist(self):
        event = {'chat_id': b.CHAT, 'sender_id': b.USER, 'message_id': 'om_test'}
        self.assertIsNone(b.build_prompt(dict(event, chat_id='unknown'), lambda _: self.message()))
        self.assertIsNone(b.build_prompt(event, lambda _: self.message(sender='someone_else')))
        self.assertIsNone(b.build_prompt(dict(event, sender_id=b.BOT), lambda _: self.message()))
        msg = self.message(); msg['mentions'] = []
        self.assertIsNone(b.build_prompt(event, lambda _: msg))
        msg = self.message(); msg['sender']['sender_type'] = 'app'
        self.assertIsNone(b.build_prompt(event, lambda _: msg))

    def test_compact_preserves_identity_and_context_boundaries(self):
        event = {'chat_id': b.context_store.PILOT, 'sender_id': b.USER, 'message_id':'om_test'}
        snapshot = {'after_seq':1,'through_seq':3,'messages':[dict(b.pack(self.message()), archive_seq=2)], 'omitted_count':5,'complete':False}
        prompt = b.build_prompt(event, lambda _: self.message(), snapshot)
        import json
        data = json.loads(prompt.split('\n',1)[1])
        self.assertEqual(data['message']['from'], b.USER)
        self.assertEqual(data['message']['id'], 'om_test')
        self.assertEqual(data['context'][0]['seq'], 2)
        self.assertEqual(data['range'], [1,3])
        self.assertEqual(data['omitted'], 5)
        self.assertTrue(data['incomplete'])
        self.assertNotIn('reference', data)
        self.assertNotIn('context_store.py', prompt)

    def test_posts_and_files(self):
        msg = self.message(); msg.update(msg_type='post', body={'content':'{"title":"标题","content":["旧格式"],"content_v2":["完整正文"]}'})
        content = b.pack(msg)['content']
        self.assertEqual(content, {'title':'标题', 'content_v2':['完整正文']})
        msg.update(msg_type='file', body={'content':'{"file_key":"test-key","file_name":"test.html"}'})
        self.assertEqual(b.pack(msg)['content']['file_key'], 'test-key')

if __name__ == '__main__': unittest.main()
