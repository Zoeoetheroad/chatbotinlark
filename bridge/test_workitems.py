import json,unittest,uuid
from unittest.mock import patch
import test_background as tb
import workitems as w
import background as b

class WorkTests(unittest.TestCase):
    setUp=tb.BackgroundTests.setUp
    tearDown=tb.BackgroundTests.tearDown
    job=tb.BackgroundTests.job
    result=tb.BackgroundTests.result
    done=tb.BackgroundTests.done
    def work(self):
        j=self.done();r=self.result();r['action']='needs_owner'
        w.propose(self.db,j,r);self.db.commit()
        return self.db.execute('SELECT id FROM work_items').fetchone()[0]
    def result_packet(self):return dict(summary='工作结论',links=[],followups=['继续跟进'],lessons=['先接完整个话题'],publish=False)
    def active(self):
        i=self.work();thread=str(uuid.uuid4());w.request(self.db,i)
        self.db.execute("UPDATE work_items SET status='active',thread=? WHERE id=?",(thread,i));self.db.commit();return i,thread
    def test_request_is_idempotent_and_does_not_pause_group(self):
        i=self.work();w.request(self.db,i);w.request(self.db,i)
        r=self.db.execute('SELECT * FROM work_items').fetchone()
        self.assertEqual(r['status'],'opening');self.assertIn('想换头像吗',r['packet'])
        self.assertEqual(self.db.execute('SELECT paused FROM bg_control').fetchone()[0],0)
    def test_active_work_does_not_get_duplicate_candidate(self):
        self.active();j=self.job('at','another');r=self.result();r['action']='needs_owner'
        w.propose(self.db,j,r);self.db.commit()
        self.assertEqual(self.db.execute('SELECT count(*) FROM work_items').fetchone()[0],1)
    def test_wrong_thread_cannot_return(self):
        i,t=self.active()
        with self.assertRaises(ValueError):w.deliver(self.db,i,self.result_packet(),'other')
        self.assertEqual(self.db.execute('SELECT status FROM work_items').fetchone()[0],'active')
    def test_return_records_growth_once_and_does_not_send(self):
        i,t=self.active();data=self.result_packet()
        with patch.object(b,'send') as send:
            a=w.deliver(self.db,i,data,t);z=w.deliver(self.db,i,data,t);send.assert_not_called()
        self.assertEqual(a,z);self.assertEqual(len(w.memory(self.db)),1)
        self.assertEqual(w.snapshot(self.db)[0]['status'],'returned')
        self.assertEqual(w.snapshot(self.db)[0]['send_status'],'not_sent')
    def test_publish_uses_existing_receipt_path(self):
        i,t=self.active();data=self.result_packet();data['publish']=True
        with patch.object(b,'send') as send:
            result=w.deliver(self.db,i,data,t);send.assert_called_once_with(self.db,result)
    def test_invalid_result_and_conflicting_return(self):
        i,t=self.active();data=self.result_packet();data['links']=['file:///private/path']
        with self.assertRaises(ValueError):w.deliver(self.db,i,data,t)
        data=self.result_packet();w.deliver(self.db,i,data,t);data['summary']='different'
        with self.assertRaises(ValueError):w.deliver(self.db,i,data,t)
    def test_active_work_is_visible_to_background_without_full_packet(self):
        self.active();prompt,_=b.build_input(self.db,self.job('operator','query'))
        self.assertIn('active_work',prompt);self.assertIn('active',prompt)
        self.assertEqual(self.db.execute('SELECT status FROM work_items').fetchone()[0],'active')

if __name__=='__main__':unittest.main()
