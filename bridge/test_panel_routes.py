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
    def test_records_pagination_search_and_safe_cleanup(self):
        import sqlite3,json,context_store as c,shadow,resident
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        c.setup(db);shadow.setup(db);b.setup(db)
        start=db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
        for i in range(1,6):
            sender='ou_a' if i%2 else 'ou_b'
            c.archive(db,c.PILOT,dict(id=f'om_{i}',sender=sender,sender_type='user',time=str(start+i*1000),type='text',text=f'消息{i} 关键{i%2}'))
        # Pagination & sender filter & search
        r1=b.query_records(db,'messages',sender='ou_a',page=1,page_size=2)
        self.assertEqual(r1['total'],3);self.assertEqual(len(r1['items']),2);self.assertEqual(r1['total_pages'],2)
        r2=b.query_records(db,'messages',q='消息4')
        self.assertEqual(r2['total'],1);self.assertEqual(r2['items'][0]['seq'],4)

        # Safe messages cleanup: only deletes seq <= summary_through_seq and not protected by open_questions/queued jobs.
        db.execute('UPDATE memory_state SET anchor_seq=3,summary_through_seq=3 WHERE id=1')
        db.execute("INSERT INTO open_questions(root_seq,summary,status,updated) VALUES (2,'未答','open',1)")
        b.enqueue(db,'queued-target','at',{'text':'hi'},5,'om_3')
        db.commit()
        res=b.cleanup_records(db,'messages',keep=2)
        self.assertEqual(res['deleted'],0)
        self.assertTrue(res['retained_inflight'])
        db.execute("UPDATE bg_jobs SET state='done',result=? WHERE key='queued-target'",(json.dumps({'action':'reply','sources':[3]}),))
        db.commit()
        res=b.cleanup_records(db,'messages',keep=2)
        self.assertEqual(res['deleted'],1) # only seq 1 deleted; 2 open_question, 3 queued job target, 4 & 5 kept
        remaining=[r[0] for r in db.execute('SELECT seq FROM context_messages ORDER BY seq')]
        self.assertEqual(remaining,[2,3,4,5])

        # Private operator artifact draft must never leak into group prompt, and private cleanup preserves its source job.
        import artifacts as art
        op_job=b.enqueue(db,'op-draft','operator',{'text':'私聊草稿'},5)
        art.propose(db,{'id':op_job,'kind':'operator'},{'artifact':{'kind':'document','title':'绝密私聊标题','body':'内容','assignee':'','due':''}})
        db.execute("UPDATE bg_jobs SET state='done' WHERE id=?",(op_job,))
        db.commit()
        at_job=b.enqueue(db,'at-check-leak','at',{'text':'hi'},5,'om_5')
        prompt,_=b.build_input(db,dict(db.execute('SELECT * FROM bg_jobs WHERE id=?',(at_job,)).fetchone()))
        self.assertNotIn('绝密私聊标题',prompt)

        # Safe jobs & private cleanup: unconfirmed send is protected, owner_guidance is untouched.
        resident.add_guidance(db,'保持克制')
        for k in range(4):
            jid=b.enqueue(db,f'op-{k}','operator',{'text':f'私聊{k}'},5)
            db.execute("UPDATE bg_jobs SET state='done',result=? WHERE id=?",(json.dumps({'draft':'收到'}),jid))
        j_old=b.enqueue(db,'at-old','at',{'text':'hi'},5,'om_5')
        j_unconf=b.enqueue(db,'at-unc','at',{'text':'hi'},5,'om_5')
        j_new=b.enqueue(db,'at-new','at',{'text':'hi'},5,'om_5')
        db.execute("UPDATE bg_jobs SET state='done' WHERE id IN (?,?,?)",(j_old,j_unconf,j_new))
        db.execute("INSERT INTO bg_sends VALUES (?,'unconfirmed','om_x','hi',1)",(j_unconf,))
        db.commit()
        self.assertEqual(b.cleanup_records(db,'private',keep=1)['deleted'],3) # op_job preserved because artifact references it
        self.assertIsNotNone(db.execute('SELECT 1 FROM bg_jobs WHERE id=?',(op_job,)).fetchone())
        self.assertEqual(len(resident.guidance(db)),1)
        self.assertEqual(b.cleanup_records(db,'jobs',keep=1)['deleted'],1) # only j_old deleted; j_unconf protected, j_new kept
        left_jobs={r[0] for r in db.execute("SELECT id FROM bg_jobs WHERE kind!='operator' AND state IN ('done','error')")}
        self.assertEqual(left_jobs,{j_unconf,j_new,1}) # pending reply remains protected
        db.close()
