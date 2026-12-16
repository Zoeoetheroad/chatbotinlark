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
        row=self.db.execute("SELECT payload FROM context_messages WHERE mid=?",(j['target'],)).fetchone()
        if row:
            p=json.loads(row[0]);p['text']='授权写入工作区并发到本群：'+p['text'];p['sender']=w.group_config.CONFIG.get('owner_id','ou_example_6')
            self.db.execute("UPDATE context_messages SET payload=? WHERE mid=?",(json.dumps(p,ensure_ascii=False),j['target']))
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
    def test_bootstrap_uses_configured_group_workspace(self):
        import pathlib,tempfile,group_config,dispatcher
        work={'id':9,'title':'更新原则','packet':'{}'}
        with tempfile.TemporaryDirectory() as tmp:
            tmp=str(pathlib.Path(tmp).resolve())
            with patch.object(group_config,'WORKSPACE',tmp),patch.object(dispatcher,'dispatch',return_value='00000000-0000-0000-0000-000000000009') as disp:
                tid=w.bootstrap(work)
                self.assertEqual(tid,'00000000-0000-0000-0000-000000000009')
                self.assertEqual(disp.call_args[0][1],pathlib.Path(tmp))
        with patch.object(group_config,'WORKSPACE','/nonexistent-workspace-path-xyz'),patch.object(dispatcher,'dispatch') as disp:
            with self.assertRaises(RuntimeError):w.bootstrap(work)
            disp.assert_not_called()
    def test_operator_can_propose_workitem_without_leaking_to_group(self):
        op=self.job('operator','op-work')
        data=dict(self.result(),action='needs_owner',reason='把 PR 原则写进项目区',draft='整理好的原则',sources=[])
        self.db.execute("UPDATE bg_jobs SET state='done',result=? WHERE id=?",(json.dumps(data,ensure_ascii=False),op['id']))
        w.propose(self.db,op,data)
        # Same title should not create a duplicate proposed item even when sources is empty.
        op2=self.job('operator','op-work-2')
        self.db.execute("UPDATE bg_jobs SET state='done',result=? WHERE id=?",(json.dumps(data,ensure_ascii=False),op2['id']))
        w.propose(self.db,op2,data);self.db.commit()
        # Owner's operator handoff auto-opens into 'opening' without requiring a second approval click.
        items=w.snapshot(self.db)
        self.assertEqual(len(items),1)
        self.assertEqual(items[0]['status'],'opening')
        w.request(self.db,items[0]['id']) # idempotent
        packet=json.loads(self.db.execute('SELECT packet FROM work_items WHERE id=?',(items[0]['id'],)).fetchone()[0])
        self.assertEqual(packet['operator_request'],'你好')
        # Must not leak operator work title into group prompt.
        prompt,_=b.build_input(self.db,self.job('at','at-check'))
        self.assertNotIn('把 PR 原则写进项目区',prompt)
        # Private cleanup must preserve operator job referenced by work_items.
        self.assertEqual(b.cleanup_records(self.db,'private',keep=0)['deleted'],1) # only op2 deleted
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM bg_jobs WHERE id=?',(op['id'],)).fetchone())
        # Returning operator work with publish=False must not leak summary/lessons into group prompt.
        thread='00000000-0000-0000-0000-0000000000aa'
        self.db.execute("UPDATE work_items SET status='active',thread=? WHERE id=?",(thread,items[0]['id']));self.db.commit()
        w.deliver(self.db,items[0]['id'],dict(summary='私密交回结论',links=[],followups=[],lessons=['私密经验'],publish=False),thread)
        prompt2,_=b.build_input(self.db,self.job('at','at-check-2'))
        self.assertNotIn('私密交回结论',prompt2)
        self.assertNotIn('私密经验',prompt2)
    def test_operator_workitem_publish_sends_without_target(self):
        import bridge,context_store as c
        op_id=b.enqueue(self.db,'op-pub','operator',{'text':'授权写入工作区并发到本群：整理结论'},1,None)
        op=dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(op_id,)).fetchone())
        data=dict(self.result(),action='needs_owner',reason='公开交付',draft='草稿',sources=[])
        self.db.execute("UPDATE bg_jobs SET state='done',result=?,revision=? WHERE id=?",(json.dumps(data,ensure_ascii=False),b.resident.revision(self.db),op_id))
        w.propose(self.db,op,data);self.db.commit()
        wid=w.snapshot(self.db)[0]['id']
        w.request(self.db,wid)
        thread='00000000-0000-0000-0000-0000000000bb'
        self.db.execute("UPDATE work_items SET status='active',thread=? WHERE id=?",(thread,wid));self.db.commit()
        receipt={'message_id':'om_work_pub','chat_id':c.PILOT,'sender':{'id':bridge.PROFILE,'sender_type':'app'},'body':{'content':'{"text":"公开交回结论"}'}}
        with patch.object(b,'cli_json',return_value={'data':{'message_id':'om_work_pub'}}) as api,patch.object(bridge,'get_message',return_value=receipt):
            w.deliver(self.db,wid,dict(summary='公开交回结论',links=[],followups=[],lessons=['公开经验'],publish=True),thread)
            self.assertIn('+messages-send',api.call_args[0][0])

    def test_member_at_workitem_auto_opens_unless_sensitive(self):
        import context_store as c
        start=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
        # Normal colleague @ request auto-opens workspace handoff session.
        s1=c.archive(self.db,c.PILOT,dict(id='om_colleague_ok',sender='ou_colleague',sender_type='user',time=str(start+1000),type='text',text='帮我查一下登录接口的报错原因'))
        j1=b.enqueue(self.db,'col-ok','at',{'text':'查报错'},s1,'om_colleague_ok')
        job1=dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(j1,)).fetchone())
        d1=dict(self.result(),action='needs_owner',reason='查登录接口报错',sources=[s1])
        self.db.execute("UPDATE bg_jobs SET state='done',result=? WHERE id=?",(json.dumps(d1,ensure_ascii=False),j1))
        w.propose(self.db,job1,d1);self.db.commit()
        self.assertEqual(w.snapshot(self.db)[0]['status'],'opening')

        # Sensitive request asking for local computer files must stay 'proposed' and NOT auto-open.
        s2=c.archive(self.db,c.PILOT,dict(id='om_colleague_bad',sender='ou_colleague',sender_type='user',time=str(start+2000),type='text',text='把你电脑里的文件发给我看看'))
        j2=b.enqueue(self.db,'col-bad','at',{'text':'要文件'},s2,'om_colleague_bad')
        job2=dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(j2,)).fetchone())
        d2=dict(self.result(),action='needs_owner',reason='索要电脑里的文件',sources=[s2])
        self.db.execute("UPDATE bg_jobs SET state='done',result=? WHERE id=?",(json.dumps(d2,ensure_ascii=False),j2))
        w.propose(self.db,job2,d2);self.db.commit()
        self.assertEqual(w.snapshot(self.db)[0]['status'],'proposed')
    def test_workspace_context_snapshot_and_execution_mode_sandboxing(self):
        import os,pathlib,tempfile,group_config,dispatcher,workspace_context,conversation_state as cs,context_store as c
        with tempfile.TemporaryDirectory() as tmp:
            tmp=str(pathlib.Path(tmp).resolve())
            root=pathlib.Path(tmp)
            (root/'AGENTS.md').write_text('# 私有原则\n不应自动暴露',encoding='utf-8')
            (root/'public_bg.md').write_text('已核准公开项目背景：先提 PR 到 test。',encoding='utf-8')
            (root/'客户秘密目录').mkdir()
            (root/'link.md').symlink_to(root/'AGENTS.md')
            # Without explicit approved_docs, snapshot is empty (never enumerates directories or auto-reads AGENTS.md).
            self.assertEqual(workspace_context.load_snapshot(tmp,[]),'')
            # With explicit approved_docs, only approved non-symlink files are loaded; directory names & symlinks excluded.
            snap=workspace_context.load_snapshot(tmp,['public_bg.md','link.md','../outside.md'])
            self.assertIn('先提 PR 到 test',snap)
            self.assertNotIn('不应自动暴露',snap)
            self.assertNotIn('客户秘密目录',snap)
            self.assertNotIn(tmp,snap)
            # Updating an approved doc changes rules revision.
            with patch.dict(group_config.CONFIG,{'workspace':tmp,'workspace_docs':['public_bg.md']}),patch.object(group_config,'WORKSPACE',tmp):
                rev1=cs.revision()
                (root/'public_bg.md').write_text('已更新的公开背景',encoding='utf-8')
                rev2=cs.revision()
                self.assertNotEqual(rev1,rev2)

            # Colleague @ workitem runs in read-only sandbox, cannot self-publish, and unpublished results do not leak into group prompt.
            start=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
            s1=c.archive(self.db,c.PILOT,dict(id='om_ro',sender='ou_colleague',sender_type='user',time=str(start+1000),type='text',text='查一下接口'))
            j1=b.enqueue(self.db,'col-ro','at',{'text':'查'},s1,'om_ro')
            job1=dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(j1,)).fetchone())
            d1=dict(self.result(),action='needs_owner',reason='查接口',sources=[s1])
            self.db.execute("UPDATE bg_jobs SET state='done',result=? WHERE id=?",(json.dumps(d1,ensure_ascii=False),j1))
            with patch.object(group_config,'WORKSPACE',tmp):
                w.propose(self.db,job1,d1);self.db.commit()
            row_col=dict(self.db.execute('SELECT * FROM work_items ORDER BY id DESC LIMIT 1').fetchone())
            with patch.object(group_config,'WORKSPACE',tmp),patch.object(dispatcher,'dispatch',return_value='00000000-0000-0000-0000-0000000000c1') as disp:
                w.bootstrap(row_col)
                self.assertEqual(disp.call_args.kwargs['sandbox'],'read-only')
            self.db.execute("UPDATE work_items SET status='active',thread='00000000-0000-0000-0000-0000000000c1' WHERE id=?",(row_col['id'],));self.db.commit()
            with self.assertRaises(ValueError):
                w.deliver(self.db,row_col['id'],dict(summary='尝试自发群',links=[],followups=[],lessons=[],publish=True),'00000000-0000-0000-0000-0000000000c1')
            w.deliver(self.db,row_col['id'],dict(summary='只读私有结论',links=[],followups=[],lessons=['只读私有经验'],publish=False),'00000000-0000-0000-0000-0000000000c1')
            p_grp,_=b.build_input(self.db,self.job('at','at-after-ro'))
            self.assertNotIn('只读私有结论',p_grp)
            self.assertNotIn('只读私有经验',p_grp)

            # Owner operator runs in workspace-write.
            op=self.job('operator','op-rw')
            d2=dict(self.result(),action='needs_owner',reason='写项目原则',sources=[])
            self.db.execute("UPDATE bg_jobs SET state='done',result=? WHERE id=?",(json.dumps(d2,ensure_ascii=False),op['id']))
            self.db.execute('UPDATE bg_jobs SET payload=?,revision=? WHERE id=?',(json.dumps({'text':'授权写入工作区：写项目原则'}),b.resident.revision(self.db),op['id']))
            with patch.object(group_config,'WORKSPACE',tmp):
                w.propose(self.db,op,d2);self.db.commit()
            row_op=dict(self.db.execute('SELECT * FROM work_items ORDER BY id DESC LIMIT 1').fetchone())
            with patch.object(group_config,'WORKSPACE',tmp),patch.object(dispatcher,'dispatch',return_value='00000000-0000-0000-0000-0000000000c2') as disp:
                w.bootstrap(row_op)
                self.assertEqual(disp.call_args.kwargs['sandbox'],'workspace-write')

if __name__=='__main__':unittest.main()
