import datetime
import json
import sqlite3
import threading
import time
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import artifacts as a
import background as b
import bridge
import context_store as c
import dispatcher
import memory_compaction as m
import resident as r
import shadow
import worker_runtime


class ReviewRegressionTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        c.setup(self.db);shadow.setup(self.db);b.setup(self.db)
        self.db.execute('UPDATE context_settings SET enabled_ms=0')
        self.now=datetime.datetime(2026,12,11,12,tzinfo=r.BEIJING).timestamp()
        self.db.commit()

    def tearDown(self):self.db.close()

    def msg(self,n,ts=None,**extra):
        return c.archive(self.db,c.PILOT,dict(id=f'om_{n}',sender='ou_test',sender_type='user',time=str(int((ts or self.now)*1000)),type='text',text='test',**extra))

    def job(self,key,kind='at',through=1,state='done',**fields):
        j=b.enqueue(self.db,key,kind,{},through,f'om_{through}')
        data=dict(action='reply',reason='test',draft='hello',sources=[1],questions=[],answered_roots=[],participation='direct',reply_to_seq=1,artifact=None,tasks=[])
        data.update(fields)
        self.db.execute('UPDATE bg_jobs SET state=?,result=?,revision=? WHERE id=?',(state,json.dumps(data),r.revision(self.db),j));self.db.commit()
        return j

    def test_private_and_group_artifacts_never_overwrite_each_other(self):
        self.msg(1)
        g=self.job('g');op=self.job('op','operator')
        art=dict(kind='task',title='same',body='public',assignee=next(iter(a.PEOPLE)),due='2026-12-18')
        a.propose(self.db,{'id':g,'kind':'at'},{'artifact':art})
        a.propose(self.db,{'id':op,'kind':'operator'},{'artifact':dict(art,body='PRIVATE',due='2027-01-19')})
        self.db.commit()
        self.assertEqual(len(a.snapshot(self.db)),2)
        prompt,_=b.build_input(self.db,dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(g,)).fetchone()))
        self.assertNotIn('2027-01-19',prompt)
        self.assertEqual(self.db.execute('SELECT body FROM artifacts WHERE job=?',(g,)).fetchone()[0],'public')

    def test_legacy_group_draft_does_not_collide_with_private(self):
        import hashlib
        self.msg(1);g=self.job('g');op=self.job('op','operator')
        art=dict(kind='document',title='same',body='public',assignee='',due='')
        a.propose(self.db,{'id':g,'kind':'at'},{'artifact':art})
        key=hashlib.sha256('document\0same\0'.encode()).hexdigest()
        self.db.execute('UPDATE artifacts SET dedupe=?',(key,))
        a.propose(self.db,{'id':op,'kind':'operator'},{'artifact':dict(art,body='PRIVATE')})
        self.assertEqual(len(a.snapshot(self.db)),2)

    def test_done_before_send_is_not_collected(self):
        self.msg(1);j=self.job('send')
        self.assertEqual(b.cleanup_records(self.db,'jobs',0)['deleted'],0)
        receipt={'message_id':'om_bot','chat_id':c.PILOT,'parent_id':'om_1','sender':{'id':bridge.PROFILE,'sender_type':'app'},'body':{'content':'{"text":"hello"}'}}
        with patch.object(b,'cli_json',return_value={'message_id':'om_bot'}),patch.object(bridge,'get_message',return_value=receipt):b.send(self.db,j)
        self.assertEqual(self.db.execute('SELECT state FROM bg_sends').fetchone()[0],'sent')

    def test_cleanup_retains_actual_reply_target_and_inflight_context(self):
        for n in range(1,6):self.msg(n)
        j=self.job('pending','shadow',5,state='running')
        self.db.execute('UPDATE memory_state SET anchor_seq=5,summary_through_seq=5');self.db.commit()
        self.assertTrue(b.cleanup_records(self.db,'messages',0)['retained_inflight'])
        self.db.execute("UPDATE bg_jobs SET state='done' WHERE id=?",(j,))
        self.db.execute("INSERT INTO bg_sends VALUES(?,'unconfirmed','om_remote','hello',?)",(j,self.now));self.db.commit()
        b.cleanup_records(self.db,'messages',0)
        self.assertEqual([x[0] for x in self.db.execute('SELECT seq FROM context_messages ORDER BY seq')],[1,5])

    def test_orphan_reservation_restores_pending_without_external_action(self):
        self.msg(1);shadow.observe(self.db,1,False,now=100,text='hello')
        old=shadow.reserve(self.db,now=200)
        shadow.recover(self.db)
        self.assertEqual(self.db.execute('SELECT count(*) FROM shadow_pending').fetchone()[0],1)
        new=shadow.reserve(self.db,now=246)
        self.assertEqual(new[1:],old[1:])

    def test_recovery_preserves_queued_batch_exclusivity(self):
        self.msg(1);shadow.observe(self.db,1,False,now=100,text='hello')
        batch=shadow.reserve(self.db,now=200)
        b.enqueue(self.db,'batch','shadow',{},1,'om_1',batch[0])
        shadow.recover(self.db)
        self.msg(2);shadow.observe(self.db,2,False,now=201,text='next')
        self.assertIsNone(shadow.reserve(self.db,now=300))
        self.assertEqual(self.db.execute('SELECT state FROM shadow_batches').fetchone()[0],'queued')

    def test_generation_recovery_does_not_steal_live_reservation(self):
        self.msg(1);shadow.observe(self.db,1,False,now=100,text='hello')
        shadow.reserve(self.db,now=200)
        shadow.recover(self.db,restore_orphans=False)
        self.assertEqual(self.db.execute('SELECT state FROM shadow_batches').fetchone()[0],'submitting')
        self.assertEqual(self.db.execute('SELECT count(*) FROM shadow_pending').fetchone()[0],0)

    def test_previous_decision_uses_actual_send_status(self):
        self.msg(1);self.msg(2)
        self.db.execute("INSERT INTO shadow_batches VALUES(1,0,1,?,'done',?)",(self.now,json.dumps({'action':'reply','draft':'hello'})))
        j=self.job('sent','shadow')
        self.db.execute('UPDATE bg_jobs SET batch=1 WHERE id=?',(j,))
        self.db.execute("INSERT INTO bg_sends VALUES(?,'sent','om_bot','hello',?)",(j,self.now));self.db.commit()
        value=json.loads(shadow.prompt(self.db,(2,1,2)).split('\n')[-1])
        self.assertTrue(value['previous_decisions'][0]['sent_to_group'])
        self.db.execute("UPDATE bg_sends SET state='unconfirmed'");self.db.commit()
        value=json.loads(shadow.prompt(self.db,(2,1,2)).split('\n')[-1])
        self.assertIsNone(value['previous_decisions'][0]['sent_to_group'])

    def test_markdown_post_and_visible_truncation(self):
        content={'title':'title','content':[[{'tag':'text','text':'old'}]],'content_v2':[[{'tag':'md','text':'important **body**'}]]}
        self.assertIn('important **body**',m.readable_text({'type':'post','content':content}))
        content['content_v2'][0][0]['text']='a'*600
        self.assertIn('已截断',m.readable_text({'type':'post','content':content}))

    def test_sequence_holes_do_not_cancel_direct_reply(self):
        first=self.msg(1)
        for _ in range(4):self.msg(1)
        self.msg(2)
        self.db.execute('UPDATE resident_settings SET proactive=1');self.db.commit()
        self.assertIsNone(r.gate(self.db,{'id':1,'through_seq':first,'created':self.now},{'participation':'direct'},self.now))

    def test_unrelated_chat_does_not_reset_ambient_backoff(self):
        self.db.execute('UPDATE resident_settings SET proactive=1')
        for j,ts in [(1,self.now-5000),(2,self.now-700)]:
            r.record_attempt(self.db,{'id':j},{'participation':'ambient'},ts)
            self.db.execute("INSERT INTO bg_sends VALUES(?,'sent',?,'hello',?)",(j,f'om_bot{j}',ts))
        self.msg(1,self.now-4900);self.msg(2,self.now-600)
        job={'id':3,'through_seq':2,'created':self.now}
        self.assertIn('冷却',r.gate(self.db,job,{'participation':'ambient'},self.now))
        self.msg(3,self.now-590,parent_id='om_bot2')
        self.assertIsNone(r.gate(self.db,dict(job,through_seq=3),{'participation':'ambient'},self.now))

    def test_supervisor_recovers_before_restarting_worker(self):
        stop=threading.Event();events=[]
        def task():
            events.append('task')
            if len(events)==1:raise sqlite3.OperationalError('database is locked')
            stop.set()
        def recover():events.append('recover')
        with patch.object(worker_runtime.LOG,'exception'),patch.object(stop,'wait',side_effect=lambda _:stop.is_set()):worker_runtime.run(stop,task,recover)
        self.assertEqual(events,['task','recover','task'])

    def test_unverified_dispatcher_is_rejected_before_network(self):
        with patch.object(dispatcher,'_dispatch_antigravity') as remote:
            with self.assertRaises(ValueError):dispatcher.dispatch('test','.',config='antigravity')
            remote.assert_not_called()

    def test_separate_connections_cleanup_cannot_erase_pending_send(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'test.sqlite'
            writer=sqlite3.connect(path);writer.row_factory=sqlite3.Row
            cleaner=sqlite3.connect(path);cleaner.row_factory=sqlite3.Row
            self.db.backup(writer)
            c.archive(writer,c.PILOT,dict(id='om_one',sender='u',sender_type='user',time=str(int(self.now*1000)),type='text',text='test'))
            jid=b.enqueue(writer,'pending','at',{},1,'om_one')
            result=dict(action='reply',draft='hello',sources=[1],answered_roots=[])
            writer.execute("UPDATE bg_jobs SET state='done',result=?,revision=? WHERE id=?",(json.dumps(result),r.revision(writer),jid));writer.commit()
            self.assertEqual(b.cleanup_records(cleaner,'jobs',0)['deleted'],0)
            self.assertIsNotNone(writer.execute('SELECT 1 FROM bg_jobs WHERE id=?',(jid,)).fetchone())
            cleaner.close();writer.close()

    def test_claim_lock_timeout_recovers_with_same_connection(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'test.sqlite'
            locker=sqlite3.connect(path)
            contender=sqlite3.connect(path,timeout=.02);contender.row_factory=sqlite3.Row
            self.db.backup(locker)
            jid=b.enqueue(contender,'probe','probe',{},0)
            locker.execute('BEGIN IMMEDIATE')
            with self.assertRaises(sqlite3.OperationalError):b.claim(contender)
            locker.rollback()
            self.assertEqual(b.claim(contender)['id'],jid)
            self.assertFalse(contender.in_transaction)
            contender.close();locker.close()

    def test_worker_recovery_does_not_repeat_ambiguous_external_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'test.sqlite'
            db=sqlite3.connect(path);db.row_factory=sqlite3.Row
            self.db.backup(db)
            db.execute("INSERT INTO work_items(source_job,title,status,created,updated) VALUES(1,'work','opening',0,0)")
            db.execute("INSERT INTO artifacts(job,kind,title,body,assignee,due,dedupe,status,created,updated) VALUES(1,'document','doc','body','','','key','creating',0,0)")
            db.commit()
            def connect():
                conn=sqlite3.connect(path);conn.row_factory=sqlite3.Row;return conn
            with patch.object(b,'connect',side_effect=connect):
                worker_runtime.recover_kind('work');worker_runtime.recover_kind('artifacts')
            self.assertEqual(db.execute('SELECT status FROM work_items').fetchone()[0],'error')
            self.assertEqual(db.execute('SELECT status FROM artifacts').fetchone()[0],'unconfirmed')
            db.close()


if __name__=='__main__':unittest.main()
