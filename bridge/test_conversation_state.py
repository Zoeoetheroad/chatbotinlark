import json,sqlite3,unittest
from unittest.mock import patch
import conversation_state as st
import context_store as c
import shadow

class StateTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');c.setup(self.db);shadow.setup(self.db)
        start=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
        for n in (1,2):c.archive(self.db,c.PILOT,{'id':'om_'+str(n),'sender':'ou_test','sender_type':'user','time':str(start),'type':'text','text':'test'})
        self.items=[{'root_seq':1,'summary':'头像偏好'}]
        st.validate_questions(self.db,self.items,2);st.save_questions(self.db,self.items);self.db.commit()
    def tearDown(self):self.db.close()
    def receipt(self):
        return {'message_id':'om_sent','chat_id':c.PILOT,'parent_id':'om_2','sender':{'id':'cli_example_1','sender_type':'app'},'body':{'content':'{"text":"想换个头像"}'}}
    def test_draft_never_closes_question(self):
        s=st.snapshot(self.db);self.assertEqual(len(s['unanswered']),1);self.assertEqual(s['confirmed_sends'],[])
        st.save_questions(self.db,self.items);self.assertEqual(self.db.execute('SELECT count(*) FROM open_questions').fetchone()[0],1)
    def test_verified_receipt_closes_idempotently(self):
        for _ in range(2):st.confirm(self.db,'om_sent','om_2',[1],lambda _:self.receipt())
        self.assertEqual(st.snapshot(self.db)['unanswered'],[])
        self.assertEqual(self.db.execute('SELECT count(*) FROM send_receipts').fetchone()[0],1)
        st.save_questions(self.db,self.items)
        self.assertEqual(st.snapshot(self.db)['unanswered'],[])
    def test_wrong_group_sender_parent_does_not_close(self):
        for key,value in [('chat_id','other'),('parent_id','om_wrong'),('sender',{'id':'other','sender_type':'app'})]:
            msg=self.receipt();msg[key]=value
            with self.assertRaises(ValueError):st.confirm(self.db,'om_sent','om_2',[1],lambda _:msg)
        self.assertEqual(len(st.snapshot(self.db)['unanswered']),1)
    def test_revision_mismatch_rejected_without_progress(self):
        self.db.execute("INSERT INTO shadow_batches(after_seq,through_seq,created,state) VALUES (0,2,0,'queued')");self.db.commit()
        with self.assertRaises(ValueError):shadow.record(self.db,1,{'action':'silence','rules_revision':'outdated'})
        self.assertEqual(self.db.execute('SELECT state FROM shadow_batches').fetchone()[0],'queued')
    def test_future_question_rejected(self):
        with self.assertRaises(ValueError):st.validate_questions(self.db,[{'root_seq':2,'summary':'future'}],1)
