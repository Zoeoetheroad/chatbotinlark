import json, sqlite3, threading, time, unittest
from unittest.mock import patch
import background as b, bridge, catchup, context_store as c, group_config as g
import operator_commands as ops, resident, review_flow as rf, runner, shadow, watch, workitems as w
import test_review_flow, test_catchup, test_handoff_boundaries

URL='https://example.feishu.cn/docx/Abcd1234567890'
FINDINGS=dict(summary='核对后是三项',links=[],lessons=[],followups=[],publish=False)


class BothGroups(unittest.TestCase):
    def cycle(self,db):
        stop=threading.Event()
        def claim(conn):
            job=real(conn)
            if not job:stop.set();b.WAKE_WORKER.set()
            return job
        real=b.claim
        class Handle:
            def __getattr__(self,name):return getattr(db,name)
            def close(self):pass
            def __enter__(self):return db.__enter__()
            def __exit__(self,*a):return db.__exit__(*a)
        with patch.object(b,'connect',return_value=Handle()),patch.object(b,'claim',claim),patch.object(b,'run_model',side_effect=AssertionError):
            b.worker(stop)
        self.assertFalse(db.execute("SELECT error FROM bg_jobs WHERE error IS NOT NULL").fetchall())

    def run_flow(self,chat,hold):
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        self.addCleanup(db.close)
        c.setup(db);shadow.setup(db);b.setup(db)
        seq=c.archive(db,chat,dict(id='om_ask',sender='ou_person',sender_type='user',time=str(int(time.time()*1000)+1),
            type='text',text='@_user_1 请看看文档 '+URL+'?token=private'))
        b.enqueue(db,'at:om_ask','at',{},seq,'om_ask')
        def assistant(prompt,root,**kw):
            self.assertEqual(kw['sandbox'],'read-only')
            self.assertIn('三项正文',prompt);self.assertNotIn('token=private',prompt)
            kw['on_thread']('thread')
            kw['on_result']('thread',FINDINGS)
        response=json.dumps(dict(ok=True,identity='bot',data=dict(document=dict(content='三项正文'))))
        receipt=dict(message_id='om_out',chat_id=chat,parent_id='om_ask',sender=dict(sender_type='app',id=bridge.PROFILE),
                     body={'content':'{"text":"确认三项"}'})
        with patch.object(bridge,'run',return_value=response) as fetch,patch.object(w.dispatcher,'dispatch',assistant),patch.object(
                runner,'run_json',return_value=({'ready':True,'text':'确认三项'},{})),patch.object(
                b,'cli_json',return_value={'message_id':'om_out'}) as send,patch.object(bridge,'get_message',return_value=receipt):
            self.cycle(db)
            self.assertTrue(w.run_one(db,threading.Event()))
            self.assertEqual(w.snapshot(db)[0]['status'],'returned',w.snapshot(db))
            args=fetch.call_args.args[0]
            self.assertEqual(args[args.index('--as')+1],'bot')
            self.assertEqual(args[args.index('--doc')+1],URL)
            if hold=='before':
                jid=b.enqueue_operator(db,'先等等')
                db.execute("UPDATE bg_jobs SET state='done' WHERE id=?",(jid,));db.commit()
            self.cycle(db)
            if hold=='after':b.enqueue_operator(db,'这个先别发')
            self.assertEqual(w.publish_pending(db),not hold)
            self.assertFalse(w.publish_pending(db))
            if hold:
                self.assertTrue(w.snapshot(db)[0]['held']);send.assert_not_called()
            else:
                send.assert_called_once()
                self.assertIn('om_ask',send.call_args.args[0])
                self.assertEqual(w.snapshot(db)[0]['send_status'],'sent')

    def test_dual(self):
        for folder,chat in list(g.DEPLOYED_CHATS.items())[:2]:
            for hold in ('','before','after'):
                with self.subTest(chat=chat,hold=hold),patch.object(c,'PILOT',chat),patch.object(g,'CHAT',chat),patch.object(
                        g,'BACKGROUND','docs/自动化群后台.md' if folder.name=='automation' else 'docs/项目支持组/后台背景.md'),patch.object(
                        b.lark_transport,'run',side_effect=AssertionError('unexpected CLI')):
                    self.run_flow(chat,hold)


class Boundary(unittest.TestCase):
    setUp=test_review_flow.ReviewFlow.setUp
    def test_new(self):
        for text in ('这份飞书文档你去看看 https://example.invalid/doc，看完回复','再看看另一个版本','看看这份 '+URL+' '+URL):
            self.assertIsNone(rf.selection(self.db,dict(self.job,payload=json.dumps(dict(text=text)))))
        doc=rf.selection(self.db,dict(self.job,payload=json.dumps(dict(text='请看看这份 '+URL))))
        self.assertIsNone(doc['target'])
        self.assertEqual(doc['url'],URL)
        with patch.object(bridge,'run',return_value='{"identity":"user","ok":true,"data":{"document":{"content":"x"}}}'):
            with self.assertRaises(ValueError):rf.online(URL)

    def test_wrong_grants(self):
        for text in ('你觉得这段要发群里，还是先等等？','我刚才已经发群里了','这个没发出去，先留着','你去看这个文件，确认后再发群里'):
            self.assertFalse(ops.authorized(self.job,dict(text=text,can_send=True,send_policy=1,allow_send=True)),text)
        for text in ('不要改代码，查一下为什么报错','检查代码','帮我查下'):
            self.assertIsNone(w._write_grant(self.db,dict(self.job,payload=json.dumps(dict(text=text)))))

    def test_followup(self):
        jid=b.enqueue_operator(self.db,'看完回复')
        job=self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(jid,)).fetchone()
        self.assertIn('原审阅',rf.followup(self.db,job))
        self.assertEqual(self.db.execute('SELECT count(*) FROM work_items').fetchone()[0],1)

    def test_receipt(self):
        now=int(time.time())
        self.db.execute("INSERT INTO bg_sends VALUES(?,'unconfirmed',NULL,'结论',?)",(self.jid,now-100))
        self.assertTrue(watch.alerts(self.db))
        msg=dict(sender=dict(sender_type='app',id=bridge.PROFILE),chat_id=c.PILOT,message_id='om_out',
            msg_type='text',body={'content':json.dumps(dict(text='结论'))},create_time=str((now-100)*1000))
        for i,items in enumerate(([msg,dict(msg,message_id='om_two')],[dict(msg,chat_id='other')],[msg])):
            watch.reconcile(self.db,bridge,now+601*i,lambda *a:dict(items=items,has_more=False))
            self.assertEqual(self.db.execute('SELECT state FROM bg_sends').fetchone()[0],'sent' if i==2 else 'unconfirmed')


class Scope(unittest.TestCase):
    setUp=test_handoff_boundaries.WorkBoundaries.setUp
    tearDown=test_handoff_boundaries.WorkBoundaries.tearDown
    create=test_handoff_boundaries.WorkBoundaries.create
    result=test_handoff_boundaries.WorkBoundaries.result

    def test_same_title_independent_targets(self):
        first=self.create('查查本条')
        self.db.execute("UPDATE work_items SET title='事项2'")
        second=self.create('查查另一条')
        self.assertNotEqual(first['id'],second['id'])
        for row in (first,second):
            pkt=json.loads(row['packet'])
            self.assertEqual(pkt['reply_to_original'],'om_member_'+str(row['id']))
            self.assertFalse(pkt['publish_allowed'])

    def test_private_no_publish(self):
        row=self.create('只查证，不用回复')
        self.assertNotIn('reply_to_original',json.loads(row['packet']))

    def test_reference_and_manual(self):
        row=self.create('请读一下文档',reference=dict(text=URL))
        self.assertEqual(json.loads(row['packet'])['document']['url'],URL)
        row=self.create('查证本条',action='task_candidate')
        w.request(self.db,row['id'])
        packet=json.loads(self.db.execute('SELECT packet FROM work_items WHERE id=?',(row['id'],)).fetchone()[0])
        self.assertNotIn('reply_to_original',packet)


class History(unittest.TestCase):
    setUp=test_catchup.HistoryTests.setUp
    sync=test_catchup.HistoryTests.sync
    msg=test_catchup.HistoryTests.msg
    def test_repair(self):
        self.db.execute("INSERT INTO inbox VALUES('om_1','{}','failed',900)")
        self.assertEqual(self.sync([self.msg()]),1)
        event=json.dumps(dict(chat_id=c.PILOT,message_id='om_2',sender_id='ou_person'))
        self.db.execute("INSERT INTO inbox VALUES('om_2',?,'failed',950)",(event,))
        with patch.object(bridge,'get_message',return_value=self.msg(2)):
            catchup.late_failures(self.db,bridge,1000)
        self.assertEqual(self.db.execute("SELECT count(*) FROM context_messages WHERE json_extract(payload,'$.backfill')=1").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox WHERE state='archived'").fetchone()[0],2)
