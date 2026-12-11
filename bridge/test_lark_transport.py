import unittest,json,subprocess
from unittest.mock import patch
import lark_transport as t
class TransportTests(unittest.TestCase):
 def response(self,message):return subprocess.CompletedProcess([],4,'',json.dumps({'error':{'type':'network','message':message}}))
 def test_token_failure_only_retry(self):
  bad=self.response('Post https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal: EOF');good=subprocess.CompletedProcess([],0,'{}','')
  with patch.object(t.subprocess,'run',side_effect=[bad,good]) as call,patch.object(t.time,'sleep'):
   self.assertEqual(t.run(['cli']).returncode,0);self.assertEqual(call.call_count,2)
 def test_ambiguous_write_never_retry(self):
  bad=self.response('Post https://open.feishu.cn/open-apis/task/v2/tasks: EOF')
  with patch.object(t.subprocess,'run',return_value=bad) as call:
   self.assertEqual(t.run(['cli']).returncode,4);self.assertEqual(call.call_count,1)
 def test_read_network_failure_can_retry(self):
  bad=self.response('Get https://open.feishu.cn/open-apis/task/v2/tasks/g: EOF');good=subprocess.CompletedProcess([],0,'{}','')
  with patch.object(t.subprocess,'run',side_effect=[bad,good]) as call,patch.object(t.time,'sleep'):
   self.assertEqual(t.run(['cli','--profile','p','task','tasks','get']).returncode,0);self.assertEqual(call.call_count,2)
 def test_diagnostic_prefix_preserves_error_envelope(self):
  self.assertEqual(t.envelope('diagnostic\n'+json.dumps({'ok':False,'error':{'type':'network'}}))['error']['type'],'network')
