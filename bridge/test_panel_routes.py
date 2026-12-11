import unittest
from unittest.mock import patch,Mock
import background as b

class PanelRoutes(unittest.TestCase):
    def handler(self,path,host='127.0.0.1:18746',token=None):
        h=object.__new__(b.Handler);h.path=path;h.headers={'Host':host}
        if token:h.headers['X-Panel-Token']=token
        h.reply=Mock();h.send_response=Mock();h.send_header=Mock();h.end_headers=Mock()
        return h
    def test_manager_contains_only_fixed_local_frames(self):
        with patch.object(b,'PORT',18746):
            h=self.handler('/');h.do_GET()
            page=h.reply.call_args.args[0]
            self.assertIn('http://127.0.0.1:18747/panel',page)
            self.assertNotIn(b.TOKEN,page)
    def test_old_automation_entry_redirects(self):
        with patch.object(b,'PORT',18747):
            h=self.handler('/','127.0.0.1:18747');h.do_GET()
            h.send_header.assert_called_with('Location','http://127.0.0.1:18746/#automation')
    def test_cross_group_token_rejected(self):
        h=self.handler('/api/state',token='other-group-token');h.do_GET()
        self.assertEqual(h.reply.call_args.args[1],403)
    def test_foreign_host_rejected(self):
        h=self.handler('/','example.com');h.do_GET()
        self.assertEqual(h.reply.call_args.args[1],403)
