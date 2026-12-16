import unittest,json,time,datetime,tempfile,pathlib,sqlite3
from unittest.mock import patch
import test_background as tb
import auto_tasks as a
import artifacts,context_store as c,resident,background as b
import bridge

class AutoTaskTests(unittest.TestCase):
    setUp=tb.BackgroundTests.setUp;tearDown=tb.BackgroundTests.tearDown
    job=tb.BackgroundTests.job
    def fixture(self):
        resident.set_proactive(self.db,True)
        quote='成员甲负责整理材料，2026年12月15日下午5点提交。'
        stamp=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
        seq=c.archive(self.db,c.PILOT,dict(id='om_assignment',sender=bridge.USER,sender_type='user',time=str(stamp),type='text',text=quote))
        j=self.job('shadow');j['through_seq']=seq;j['created']=time.time()
        self.db.execute('UPDATE bg_jobs SET through_seq=?,created=? WHERE id=?',(seq,j['created'],j['id']));self.db.commit()
        item=dict(title='整理材料',body='整理材料并提交',assignee='ou_example_8',due='2026-12-15T17:00+08:00',evidence=[dict(seq=seq,quote=quote)])
        return j,item
    def test_no_task_from_backfill(self):
        j,item=self.fixture()
        self.db.execute("UPDATE context_messages SET payload=json_set(payload,'$.backfill',1) WHERE mid='om_assignment'")
        with self.assertRaisesRegex(ValueError,'历史补收'):
            a.validated(self.db,j,[item])

    def test_assignment_auto_queued_and_idempotent_across_titles(self):
        j,item=self.fixture();rev=resident.revision(self.db)
        a.propose(self.db,j,{'tasks':[item]},rev)
        item['title']='准备材料';a.propose(self.db,j,{'tasks':[item]},rev)
        rows=artifacts.snapshot(self.db);self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['status'],'queued');self.assertEqual(rows[0]['publish'],1)
        with patch.object(artifacts,'create',return_value=('guid','https://example.com/task')),patch.object(artifacts,'verify',return_value='todo'),patch.object(artifacts,'publish',return_value='om_receipt'):
            artifacts.execute(self.db,rows[0]['id'])
        self.assertEqual(artifacts.snapshot(self.db)[0]['status'],'shared')
    def test_private_input_never_auto_assigns(self):
        j,item=self.fixture();j['kind']='operator'
        with self.assertRaises(ValueError):a.validated(self.db,j,[item])
    def test_wrong_deadline_owner_and_fabricated_quote_rejected(self):
        for field,value in [('due','2026-12-16'),('assignee',bridge.USER),('evidence',[{'seq':2,'quote':'fake'}])]:
            j,item=self.fixture();item[field]=value
            with self.assertRaises(ValueError):a.validated(self.db,j,[item])
    def test_foreign_group_evidence_rejected(self):
        j,item=self.fixture();self.db.execute("UPDATE context_messages SET chat='other' WHERE seq=?",(j['through_seq'],))
        with self.assertRaises(ValueError):a.validated(self.db,j,[item])
    def test_new_rules_stop_queued_assignment(self):
        j,item=self.fixture();a.propose(self.db,j,{'tasks':[item]},resident.revision(self.db));self.db.commit()
        resident.add_guidance(self.db,'先确认');ident=artifacts.snapshot(self.db)[0]['id']
        with patch.object(artifacts,'create') as create:artifacts.execute(self.db,ident);create.assert_not_called()
        self.assertEqual(artifacts.snapshot(self.db)[0]['status'],'draft')
    def test_dates_relative_to_message_and_preserve_time(self):
        stamp=datetime.datetime(2026,12,11,12,tzinfo=a.TZ).timestamp()*1000
        self.assertEqual(a.deadline('下周一下午3点提交',stamp),'2026-12-14T15:00+08:00')
        self.assertEqual(a.deadline('明天提交',stamp),'2026-12-12')
        self.assertIsNone(a.deadline('之后提交',stamp))
    def test_single_listener_delegates_exact_event_once(self):
        with tempfile.TemporaryDirectory() as d:
            path=pathlib.Path(d)/'inbox.sqlite'
            with sqlite3.connect(path) as db:db.execute('CREATE TABLE inbox(id TEXT PRIMARY KEY,event TEXT,state TEXT,updated REAL)')
            event=dict(message_id='om_route',chat_id='auto',sender_id=bridge.USER)
            bridge.delegate(event,d);bridge.delegate(event,d)
            with sqlite3.connect(path) as db:
                rows=db.execute('SELECT event FROM inbox').fetchall()
                self.assertEqual(len(rows),1);self.assertEqual(json.loads(rows[0][0]),event)
    def test_group_namespace_used_for_external_idempotency(self):
        row={'id':1,'kind':'task','title':'test','body':'test','assignee':bridge.USER,'due':''}
        with patch.object(artifacts,'require_member'),patch.object(artifacts,'command',return_value={'guid':'g','url':'https://example.com'}) as call:
            artifacts.create(row);one=call.call_args[0][0]
            with patch.object(c,'PILOT','another'):artifacts.create(row)
            two=call.call_args[0][0];self.assertNotEqual(one[-1],two[-1])
    def test_known_created_task_reconciles_without_recreation(self):
        j,item=self.fixture();a.propose(self.db,j,{'tasks':[item]},resident.revision(self.db));self.db.commit()
        ident=artifacts.snapshot(self.db)[0]['id']
        self.db.execute("UPDATE artifacts SET status='created',remote_id='g',url='https://example.com',error='read EOF' WHERE id=?",(ident,));self.db.commit()
        with patch.object(artifacts,'create') as create,patch.object(artifacts,'verify',return_value='todo'),patch.object(artifacts,'publish',return_value='om_sent'):
            artifacts.reconcile(self.db,ident);create.assert_not_called()
        self.assertEqual(artifacts.snapshot(self.db)[0]['status'],'shared')
    def test_known_sent_message_reconciles_without_resending(self):
        j,item=self.fixture();a.propose(self.db,j,{'tasks':[item]},resident.revision(self.db));self.db.commit()
        ident=artifacts.snapshot(self.db)[0]['id']
        self.db.execute("UPDATE artifacts SET status='share_unconfirmed',share_mid='om_known' WHERE id=?",(ident,));self.db.commit()
        with patch.object(artifacts,'publish') as pub,patch.object(artifacts,'verify_share'):
            artifacts.reconcile(self.db,ident);pub.assert_not_called()
        self.assertEqual(artifacts.snapshot(self.db)[0]['status'],'shared')

if __name__=='__main__':unittest.main()
