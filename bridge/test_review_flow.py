import sqlite3,json,time,unittest,tempfile,pathlib,threading
from unittest.mock import patch
import background as b,review_flow as rf,workitems as w,context_store as c,shadow,runner,resident


class ReviewFlow(unittest.TestCase):
    def setUp(self):
        db=self.db=sqlite3.connect(':memory:')
        db.row_factory=sqlite3.Row
        self.addCleanup(db.close)
        c.setup(db);shadow.setup(db);b.setup(db)
        ts=str(int(time.time()*1000))
        for seq in (1,2):
            c.archive(db,c.PILOT,dict(id='om_'+str(seq),sender='ou_user',sender_type='user',time=ts,
                type='file' if seq==1 else 'text',content={'file_name':'brief.md'} if seq==1 else {},
                text='' if seq==1 else '帮忙看看这个文档'))
        b.enqueue(db,'original','at',{},2,'om_2')
        b.enqueue_operator(db,'文件在'+str(pathlib.Path.home()/'Downloads/brief.md'))
        db.execute("update bg_jobs set state='done'")
        self.jid=b.enqueue_operator(db,'所以你能读文档吗，我贴给你了，你去看，看完回复')
        data=dict(sources=[],questions=[],action='needs_owner',reason='review',draft='draft')
        db.execute("update bg_jobs set state='done',revision=?,result=? where id=?",(resident.revision(db),json.dumps(data),self.jid))
        self.job=dict(db.execute('select * from bg_jobs where id=?',(self.jid,)).fetchone())
        w.propose(db,self.job,data);db.commit()
        self.work=dict(db.execute('select * from work_items').fetchone())
        self.pkt=json.loads(self.work['packet'])
        self.findings=dict(summary='核实结果',links=[],lessons=[],followups=[],publish=False)

    def test_document_binding_and_ambiguity(self):
        self.assertEqual(self.pkt['document']['target'],[2,'om_2'])
        self.assertEqual(self.pkt['execution_mode'],'read_only_research')
        self.assertTrue(rf.can_publish(self.job,self.pkt))
        self.assertIsNone(rf.selection(self.db,dict(self.job,kind='at')))
        self.assertIsNone(rf.selection(self.db,dict(self.job,created=time.time()+1900)))
        self.db.execute("update context_messages set payload=json_set(payload,'$.sender','different') where seq=2")
        self.assertIsNone(rf.selection(self.db,self.job)['target'])
        self.assertFalse(rf.can_publish(self.job,dict(self.pkt,document={'target':None})))
        self.assertFalse(rf.can_publish(dict(self.job,payload=json.dumps(dict(text='不要发群，看完回复'))),self.pkt))

    def test_attachment_alone_never_selects_a_local_file(self):
        self.db.execute("DELETE FROM bg_jobs WHERE kind='operator' AND id<?",(self.jid,))
        self.assertIsNone(rf.selection(self.db,self.job))
        self.assertIsNone(rf.selection(self.db,dict(self.job,kind='at',payload=json.dumps(
            dict(text='请读一下'+str(pathlib.Path.home()/'Downloads/brief.md'))))))

    def test_file_boundary(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(pathlib.Path,'home',return_value=pathlib.Path(tmp).resolve()):
            d=pathlib.Path.home()/'Downloads';d.mkdir()
            (d/'a.md').write_text('文档正文')
            self.assertEqual(rf.document('a.md'),'文档正文')
            (d/'link.md').symlink_to(d/'a.md')
            for name in ('link.md','../a.md','a.py','.env.md'):
                with self.assertRaises((ValueError,OSError)):rf.document(name)

    def test_approved_work_goes_through_group_first(self):
        with patch.object(rf,'document',return_value='测试内容'),patch.object(w.dispatcher,'dispatch') as launch:
            w.bootstrap(self.work)
            prompt=launch.call_args.args[0]
            self.assertIn('测试内容',prompt)
            self.assertNotIn('Example persona',prompt)
            self.assertEqual(launch.call_args.kwargs['sandbox'],'read-only')
        self.db.execute("update work_items set status='active',thread='t'");self.db.commit()
        with self.assertRaises(ValueError):
            rf.receive(self.db,1,dict(self.findings,publish=True),'t')
        rf.receive(self.db,1,self.findings,'t')
        self.assertFalse(w.publish_pending(self.db))
        job=b.claim(self.db)
        self.assertEqual(job['target'],'om_2')
        with patch.object(runner,'run_json',return_value=({'ready':True,'text':'整理后的结论'},{})) as run:
            rf.compose(self.db,job,threading.Event())
            self.assertIn('Example persona',run.call_args.args[0])
        with patch.object(b,'send') as send:
            w.publish_pending(self.db)
            self.assertFalse(w.publish_pending(self.db))
            send.assert_called_once()
        self.assertEqual(w.snapshot(self.db)[0]['reply'],'整理后的结论')
        self.assertEqual(b.query_records(self.db,'private')['items'][0]['handoff']['text'],'整理后的结论')

    def test_incomplete_stays_private(self):
        self.db.execute("update work_items set status='active',thread='t'");self.db.commit()
        rf.receive(self.db,1,self.findings,'t')
        with patch.object(runner,'run_json',return_value=({'ready':False,'text':'缺材料'},{})):
            rf.compose(self.db,b.claim(self.db),threading.Event())
        self.assertFalse(w.publish_pending(self.db))
