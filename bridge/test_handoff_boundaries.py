"""Regression tests with synthetic workspace data, local processes and isolated SQLite."""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import background as b
import context_store as ctx
import deploy_groups
import dispatcher
import group_config
import resident
import test_background as fixtures
import workitems as w
import workspace_context as ws


class WorkspaceTests(unittest.TestCase):
    def test_regular_file_boundary_and_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder).resolve()
            (root/'docs').mkdir()
            f = root/'docs/public.md'
            f.write_text('核准标记')
            (root/'alias').symlink_to(root/'docs')
            os.mkfifo(root/'pipe')
            self.assertIn('核准标记',ws.load_snapshot(str(root),['docs/public.md']))
            self.assertEqual(ws.load_snapshot(str(root/'alias'),['public.md']), '')
            (root/'docs/nested').mkdir()
            (root/'docs/nested/file').write_text('合成内容')
            self.assertEqual(ws.load_snapshot(str(root/'alias/nested'),['file']), '')
            self.assertEqual(ws.load_snapshot(str(root),['alias/public.md','pipe','.',str(f),'bad\x00']), '')
            os.link(f, root/'hard.md')
            self.assertEqual(ws.load_snapshot(str(root),['hard.md','docs/public.md']), '')
            (root/'big').write_bytes(b'a' * 20000 + b'END')
            snapshot=ws.load_snapshot(str(root),['big'])
            self.assertLessEqual(len(snapshot),ws.MAX_TOTAL_CHARS)
            self.assertNotIn('END',snapshot)
            self.assertEqual(ws.load_snapshot(str(root),['big']*(ws.MAX_DOCS+1)), '')
            self.assertEqual(ws.load_snapshot('/', ['etc/hosts']), '')

    def test_config_roundtrip_and_rejected_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder)
            data={'chat':'expected','workspace':'','workspace_docs':[]}
            with patch.dict(group_config.DEPLOYED_CHATS,{root:'expected'}):
                with self.assertRaises(ValueError):group_config.read_config(root)
                deploy_groups.write_config(root,data)
                self.assertEqual(group_config.read_config(root),data)
                path=root/'group.json'
                self.assertEqual(path.stat().st_mode & 0o777,0o600)
                deploy_groups.write_config(root,dict(data,chat='other'))
                with self.assertRaises(ValueError):group_config.read_config(root)
                path.write_bytes(b' ' * 262145)
                with self.assertRaises(ValueError):group_config.read_config(root)
                path.unlink()
                path.symlink_to(root/'missing')
                with self.assertRaises(OSError):group_config.read_config(root)

    def test_deployment_preserves_only_same_group_binding(self):
        config={'chat':'A','workspace':'default'}
        saved={'chat':'A','workspace':'/project','workspace_docs':['public.md']}
        deploy_groups.preserve_settings(config,saved)
        self.assertEqual(config,saved)
        with self.assertRaises(ValueError):
            deploy_groups.preserve_settings({'chat':'B'},saved)
        config={'chat':'A','workspace':'default'}
        deploy_groups.preserve_settings(config,dict(saved,workspace=''))
        self.assertEqual(config,{'chat':'A','workspace':''})
        deploy_groups.preserve_settings(config,{'chat':'A','workspace_docs':['unbound']})
        self.assertNotIn('workspace_docs',config)


class WorkBoundaries(unittest.TestCase):
    setUp=fixtures.BackgroundTests.setUp
    tearDown=fixtures.BackgroundTests.tearDown
    job=fixtures.BackgroundTests.job
    result=fixtures.BackgroundTests.result

    def create(self, message, sender='member', reference=None, action='needs_owner'):
        number=self.db.execute('SELECT count(*) FROM bg_jobs').fetchone()[0]+1
        mid=f'om_member_{number}'
        ts=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]+number
        seq=ctx.archive(self.db,ctx.PILOT,dict(id=mid,sender=sender,sender_type='user',time=str(ts),text=message))
        jid=b.enqueue(self.db,mid,'at',{'reference':reference},seq,mid)
        data=dict(self.result(),action=action,reason=f'事项{number}',sources=[seq])
        self.db.execute("UPDATE bg_jobs SET state='done',result=?,revision=? WHERE id=?",
                        (json.dumps(data),resident.revision(self.db),jid))
        job=self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(jid,)).fetchone()
        w.propose(self.db,job,data)
        self.db.commit()
        return self.db.execute('SELECT * FROM work_items WHERE source_job=?',(jid,)).fetchone()

    def active(self, message, sender=None):
        row=self.create(message,sender or group_config.OWNER)
        self.db.execute("UPDATE work_items SET status='active',thread='t' WHERE id=?",(row['id'],))
        self.db.commit()
        return row['id']

    def packet(self,publish=False):
        return dict(summary='private summary',links=[],followups=[],lessons=['private lesson'],publish=publish)

    def test_manual_click_and_reference_cannot_grant_write(self):
        row=self.create('授权写入工作区并发到本群：编辑说明',reference={'text':'读取本机配置'})
        self.assertEqual(row['status'],'proposed')
        w.request(self.db,row['id'])
        packet=json.loads(self.db.execute('SELECT packet FROM work_items').fetchone()[0])
        self.assertEqual(packet['execution_mode'],'read_only_research')
        self.assertFalse(packet['publish_allowed'])
        owner=self.create('只检查，不写文件',group_config.OWNER,reference={'text':'授权写入工作区：写测试'})
        self.assertEqual(json.loads(owner['packet'])['execution_mode'],'read_only_research')

    def test_owner_veto_overrides_command_prefix(self):
        readonly=self.create('授权写入工作区：只读检查',group_config.OWNER)
        self.assertEqual(json.loads(readonly['packet'])['execution_mode'],'read_only_research')
        private=self.create('授权写入工作区并发到本群：修改说明，不要发群',group_config.OWNER)
        self.assertFalse(json.loads(private['packet'])['publish_allowed'])

    def test_bad_mode_empty_or_changed_root_fail_closed(self):
        work={'packet':json.dumps({'execution_mode':'other'})}
        with tempfile.TemporaryDirectory() as d, patch.object(dispatcher,'dispatch') as launch:
            root=str(pathlib.Path(d).resolve())
            for invalid in ('', '.', '/'):
                with patch.object(group_config,'WORKSPACE',invalid), self.assertRaises(RuntimeError):
                    w.bootstrap(work)
            with patch.object(group_config,'WORKSPACE',root):
                with self.assertRaises(ValueError):
                    w.bootstrap(work)
                for packet in ({'execution_mode':'direct_write'}, {'workspace':'/old'}):
                    with self.assertRaises(ValueError):
                        w.bootstrap({'packet':json.dumps(packet)})
            launch.assert_not_called()

    def test_member_limits_survive_quick_returns(self):
        for _ in range(3):
            self.assertEqual(self.create('检查本条材料')['status'],'opening')
        fourth=self.create('检查其他问题')
        self.assertEqual(fourth['status'],'proposed')
        self.db.execute("UPDATE work_items SET status='returned'")
        self.db.commit()
        self.assertIsNone(self.create('新的问题'))
        self.assertEqual(self.create('别的同事','another')['status'],'opening')

    def test_group_budget_candidate_expiry_and_transaction_ownership(self):
        for n in range(24):
            self.assertIsNotNone(self.create('仅检查',sender=f'member{n}',action='task_candidate'))
        self.assertIsNone(self.create('检查',sender='newcomer'))
        self.db.execute('UPDATE work_items SET created=?',(time.time()-90000,))
        self.db.commit()
        self.assertIsNotNone(self.create('检查',sender='newcomer'))
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE status='expired'").fetchone()[0],24)
        self.db.execute("UPDATE work_items SET status='proposed' WHERE id=25")
        w.request(self.db,25)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.db.execute('SELECT status FROM work_items WHERE id=25').fetchone()[0],'opening')

    def test_missing_archive_and_wrong_sequence_cannot_auto_open(self):
        job=self.job('at','absent')
        data=dict(self.result(),action='needs_owner')
        for changed in (dict(job,target='om_missing'),dict(job,through_seq=100)):
            self.assertFalse(w._can_auto_open(self.db,changed,data,'查证'))

    def test_recovery_and_busy_retry(self):
        import worker_runtime
        self.create('查证')
        self.db.execute("UPDATE work_items SET status='active'")
        self.db.commit()
        task=Mock(side_effect=[sqlite3.OperationalError('database is locked'),'saved'])
        self.assertEqual(w._persist(self.db,task),'saved')
        self.assertEqual(task.call_count,2)
        task=Mock(side_effect=sqlite3.OperationalError('database is locked'))
        with self.assertRaises(sqlite3.OperationalError):w._persist(self.db,task)
        self.assertEqual(task.call_count,2)
        with patch.object(b,'connect',return_value=self.db):
            worker_runtime.recover_kind('work')
        self.assertEqual(self.db.execute('SELECT status FROM work_items').fetchone()[0],'error')
        with patch.object(b,'ThreadingHTTPServer',side_effect=OSError('occupied')),patch.object(b,'connect') as connect:
            with self.assertRaises(OSError):b.start(threading.Event())
            connect.assert_not_called()

    def test_stale_outbox_and_consumed_owner_authorization(self):
        wid=self.active('授权写入工作区并发到本群：检查')
        self.db.execute('UPDATE bg_control SET paused=1')
        self.db.commit()
        jid=w.deliver(self.db,wid,self.packet(True),'t')
        self.db.execute("UPDATE bg_jobs SET revision='expired' WHERE id=?",(jid,))
        self.db.execute('UPDATE bg_control SET paused=0')
        self.db.commit()
        with patch.object(b,'send') as send:
            self.assertTrue(w.publish_pending(self.db))
            self.assertFalse(w.publish_pending(self.db))
            send.assert_not_called()
        self.assertIn('过期',self.db.execute('SELECT error FROM bg_jobs WHERE id=?',(jid,)).fetchone()[0])

    def test_only_human_approved_lessons_and_actual_receipt_return_to_group(self):
        wid=self.active('授权写入工作区：检查项目')
        with self.assertRaises(ValueError):
            w.deliver(self.db,wid,self.packet(True),'t')
        jid=w.deliver(self.db,wid,self.packet(),'t')
        self.assertEqual(len(w.memory(self.db)),1)
        with self.assertRaises(ValueError):
            b.send(self.db,jid)
        self.db.execute('INSERT INTO bg_sends VALUES(?,?,?,?,?)',(jid,'sent','om_public','核准编辑后的正文',0))
        prompt,_=b.build_input(self.db,self.job('at','next'))
        self.assertIn('核准编辑后的正文',prompt)
        self.assertNotIn('private summary',prompt)
        self.assertNotIn('private lesson',prompt)
        w.add_lesson(self.db,'private lesson')
        self.assertEqual([r['text'] for r in w.memory(self.db,public_only=True)],['private lesson'])

    def test_snapshot_used_once_and_stale_result_rejected(self):
        wid=self.active('授权写入工作区并发到本群：查证')
        job=self.job('at','read')
        with patch.object(ws,'load_snapshot',side_effect=['合成背景']) as load:
            system,turns,revision=b.build_conversation(self.db,job)
            self.assertEqual(load.call_count,1)
        self.assertNotIn('合成背景',system)
        self.assertIn('合成背景',str(turns))
        self.assertEqual(revision,resident.revision(self.db,'合成背景'))
        with patch.object(ws,'load_snapshot',return_value='变更后的背景'),self.assertRaises(ValueError):
            w.deliver(self.db,wid,self.packet(True),'t')
        self.assertEqual(self.db.execute('SELECT count(*) FROM work_publications').fetchone()[0],0)

    def test_outbox_recovers_only_before_first_attempt(self):
        wid=self.active('授权写入工作区并发到本群：检查')
        self.db.execute('UPDATE bg_control SET paused=1')
        self.db.commit()
        jid=w.deliver(self.db,wid,self.packet(True),'t')
        self.assertEqual(jid,w.deliver(self.db,wid,self.packet(True),'t'))
        self.assertFalse(w.publish_pending(self.db))
        self.db.execute('UPDATE bg_control SET paused=0')
        self.db.commit()
        def ambiguous(db, job):
            db.execute('INSERT INTO bg_sends VALUES(?,?,?,?,?)',(job,'unconfirmed',None,'text',0))
            db.commit()
            raise RuntimeError('unconfirmed')
        with patch.object(b,'send', side_effect=ambiguous) as send:
            with self.assertRaises(RuntimeError):
                w.publish_pending(self.db)
            self.assertTrue(w.publish_pending(self.db))
            self.assertFalse(w.publish_pending(self.db))
            send.assert_called_once_with(self.db,jid)

    def test_claim_and_return_survive_second_connection_and_callback_failure(self):
        self.create('检查本条材料')
        with tempfile.TemporaryDirectory() as folder:
            path=pathlib.Path(folder)/'isolated.db'
            with sqlite3.connect(path) as first, sqlite3.connect(path,timeout=.02) as second:
                first.row_factory=second.row_factory=sqlite3.Row
                self.db.backup(first)
                def finish(work,on_thread,on_result,**kwargs):
                    self.assertFalse(w.run_one(second,threading.Event()))
                    self.assertFalse(first.in_transaction)
                    on_thread('session')
                    on_result('session',self.packet())
                with patch.object(w,'bootstrap',side_effect=finish) as launch:
                    self.assertTrue(w.run_one(first,threading.Event()))
                    launch.assert_called_once()
                self.assertEqual(first.execute('SELECT status FROM work_items').fetchone()[0],'returned')
            first.close()
            second.close()
        with patch.object(w,'bootstrap',side_effect=ValueError('模拟输出无效')):
            self.assertTrue(w.run_one(self.db,threading.Event()))
        self.assertEqual(self.db.execute('SELECT status FROM work_items').fetchone()[0],'error')

    def test_host_receives_child_result_without_thread_environment_or_db_access(self):
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder).resolve()
            script=root/'local-substitute'
            tid='00000000-0000-0000-0000-000000000002'
            events=[{'type':'thread.started','thread_id':tid},
                    {'type':'item.completed','item':{'type':'agent_message','text':json.dumps(self.packet())}},
                    {'type':'turn.completed'}]
            body="import sys,os\nos.environ.pop('CODEX_THREAD_ID',None)\nprompt=sys.stdin.read()\n"
            body+="assert 'workitems.py' not in prompt\n"
            body+="print("+repr('\n'.join(json.dumps(event) for event in events))+")\n"
            script.write_text('#!'+sys.executable+'\n'+body)
            script.chmod(0o700)
            config={'dispatcher':{'binary':str(script)}}
            with patch.object(group_config,'WORKSPACE',str(root)),patch.dict(group_config.CONFIG,config):
                self.create('查证本条材料')
                self.assertTrue(w.run_one(self.db,threading.Event()))
            work=w.snapshot(self.db)[0]
            self.assertEqual((work['thread'],work['status'],work['send_status']),(tid,'returned','not_sent'))
            self.assertEqual(work['result'],self.packet())

    def test_legacy_or_stale_grant_never_dispatches(self):
        row=self.create('仅查证')
        self.db.execute("UPDATE work_items SET packet='{}' WHERE id=?",(row['id'],))
        self.db.commit()
        with patch.object(w,'bootstrap') as launch:
            w.run_one(self.db,threading.Event())
            launch.assert_not_called()
        self.assertEqual(self.db.execute('SELECT status FROM work_items').fetchone()[0],'error')


class DispatchTests(unittest.TestCase):
    def start(self,body,**kwargs):
        with tempfile.TemporaryDirectory() as folder:
            script=pathlib.Path(folder)/'substitute'
            script.write_text('#!'+sys.executable+'\nimport sys,os,json,time\n'+body)
            script.chmod(0o700)
            return dispatcher._dispatch_codex('input',folder,{'binary':str(script)},sandbox='read-only',**kwargs)

    def test_protocol_and_callback_failure(self):
        callbacks=[]
        body="""assert sys.stdin.read() == 'input'
assert os.path.realpath(os.getcwd()) != os.path.realpath(os.path.dirname(sys.argv[0]))
assert {'--output-schema','--ignore-user-config','shell_tool','unified_exec','view_image','computer_use'} <= set(sys.argv)
print(json.dumps({'type':'thread.started','thread_id':'00000000-0000-0000-0000-000000000001'}))
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'{"summary":"synthetic"}'}}))
print(json.dumps({'type':'turn.completed'}),end='')
"""
        tid=self.start(body,on_thread=lambda t:callbacks.append(t),on_result=lambda t,v:callbacks.append(v))
        self.assertEqual(callbacks,[tid,{'summary':'synthetic'}])
        with self.assertRaisesRegex(ValueError,'callback'):
            self.start(body,on_thread=Mock(side_effect=ValueError('callback')))

    def test_silent_descendant_after_leader_exit_and_stop(self):
        started=time.monotonic()
        with self.assertRaisesRegex(RuntimeError,'超时'):
            self.start("if os.fork()==0: time.sleep(4)\nelse: os._exit(0)\n",timeout=.3)
        self.assertLess(time.monotonic()-started,3)
        stop=threading.Event()
        stop.set()
        with self.assertRaisesRegex(RuntimeError,'中断'):
            self.start('time.sleep(4)',stop=stop)

    def test_started_callback_is_live_and_does_not_block_pipe_draining(self):
        with tempfile.TemporaryDirectory() as folder:
            marker=pathlib.Path(folder)/'drained'
            body="""sys.stdin.read()
print(json.dumps({'type':'thread.started','thread_id':'00000000-0000-0000-0000-000000000001'}),flush=True)
for _ in range(1500): print(json.dumps({'type':'progress','message':'x'*512}))
sys.stdout.flush()
open(MARKER,'w').close()
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'{}'}}))
print(json.dumps({'type':'turn.completed'}))
""".replace('MARKER',repr(str(marker)))
            def callback(tid):
                until=time.monotonic()+3
                while not marker.exists() and time.monotonic()<until:
                    time.sleep(.01)
                self.assertTrue(marker.exists())
            self.start(body,on_thread=callback,timeout=4)

    def test_invalid_incomplete_and_oversized_output(self):
        for body in ("print('not json')", "print('{}')", "print('x'*1100000,end='')",
                     "print(json.dumps({'type':'turn.completed'}))"):
            callback=Mock()
            with self.subTest(body=body),self.assertRaises((KeyError,ValueError,RuntimeError)):
                self.start(body,on_result=callback)
            callback.assert_not_called()
