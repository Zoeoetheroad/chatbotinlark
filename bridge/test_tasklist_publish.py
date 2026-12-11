import unittest
from unittest.mock import patch
import artifacts as a

class TasklistPublish(unittest.TestCase):
    def test_verified_official_notification_without_duplicate_text(self):
        row=dict(kind='task',remote_id='task-guid')
        response={'messages':[dict(chat_id=a.ctx.PILOT,sender={'sender_type':'app','id':'cli_example_0'},content='list-guid task-guid',message_id='om_receipt')]}
        with patch.object(a,'command',side_effect=[{'tasklist_guid':'list-guid','successful_tasks':[{'guid':'task-guid'}]},response]) as cmd,patch.object(a,'verify_share') as verify:
            self.assertEqual(a.publish_to_tasklist(row,'list-guid'),'om_receipt')
            self.assertEqual(cmd.call_count,2);verify.assert_called_once_with('om_receipt')
    def test_missing_receipt_does_not_repeat_membership_write(self):
        row=dict(kind='task',remote_id='task-guid')
        with patch.object(a,'command',side_effect=[{'tasklist_guid':'list-guid','successful_tasks':[{'guid':'task-guid'}]}]+[{'messages':[]}]*3) as cmd,patch.object(a.time,'sleep'):
            with self.assertRaises(ValueError):a.publish_to_tasklist(row,'list-guid')
            self.assertEqual(sum('+tasklist-task-add' in c.args[0] for c in cmd.call_args_list),1)
