import json
import unittest
from unittest.mock import patch

import background as b
import bridge
import context_store as c
import operator_commands as op
import resident
import test_background as tb


class OperatorCommandsTests(unittest.TestCase):
    setUp=tb.BackgroundTests.setUp
    tearDown=tb.BackgroundTests.tearDown

    def result(self,group_message=None):
        return dict(action='reply',reason='按后台交代处理',draft='后台回复，不可公开',sources=[],questions=[],answered_roots=[],participation='direct',reply_to_seq=None,artifact=None,tasks=[],group_message=group_message)

    def done(self,text='可以，这个你发群里吧',message='拟稿正文',key='request-001'):
        jid=b.enqueue_operator(self.db,text,False,key)
        job=dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(jid,)).fetchone())
        result=self.result(message)
        b.validate(self.db,job,result)
        self.db.execute("UPDATE bg_jobs SET state='done',result=?,revision=? WHERE id=?",(json.dumps(result),resident.revision(self.db),jid));self.db.commit()
        return jid

    def receipt(self,mid='om_sent',parent=None):
        value={'message_id':mid,'chat_id':c.PILOT,'sender':{'id':bridge.PROFILE,'sender_type':'app'},'body':{'content':'{"text":"拟稿正文"}'}}
        if parent:value['parent_id']=parent
        return value

    def test_explicit_authorization_and_non_commands(self):
        for text in ['可以，这个你发群里吧','直接发到本群','帮我在群里回一句','把上面的回复发到群里','发群里：测试文字']:
            self.assertTrue(op.authorizes_group_send(text),text)
        for text in ['你好','回一下开发成员，大概这个意思','先拟稿，别发群里','可以发群里吗？','如果我说发群里再发','他说“发群里”','“发群里”是什么意思','先帮我写一段发群里用的话','以后都发群里','发群里：测试，但不要真的发送']:
            self.assertFalse(op.authorizes_group_send(text),text)

    def test_confirmation_keeps_private_draft_in_operator_only(self):
        first=b.enqueue_operator(self.db,'你可以回一下开发成员，大概这个意思',False,'draft-001')
        self.db.execute("UPDATE bg_jobs SET state='done',result=? WHERE id=?",(json.dumps(self.result()),first));self.db.commit()
        second=b.enqueue_operator(self.db,'可以，这个你发群里吧',False,'send-001')
        prompt,_=b.build_input(self.db,dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(second,)).fetchone()))
        self.assertIn('后台回复，不可公开',prompt)
        self.assertIn('"operator_can_send":true',prompt)
        group=b.enqueue(self.db,'at-private-check','at',{},1,'om_test')
        group_prompt,_=b.build_input(self.db,dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(group,)).fetchone()))
        self.assertNotIn('后台回复，不可公开',group_prompt)

    def test_send_uses_only_group_text_and_fixed_group_even_when_auto_paused(self):
        jid=self.done()
        self.db.execute('UPDATE bg_control SET paused=1');self.db.commit()
        with patch.object(b,'cli_json',return_value={'message_id':'om_sent'}) as api,patch.object(bridge,'get_message',return_value=self.receipt()):
            b.send(self.db,jid);b.send(self.db,jid)
        self.assertEqual(api.call_count,1)
        args=api.call_args.args[0]
        self.assertEqual(args[args.index('--chat-id')+1],c.PILOT)
        self.assertEqual(args[args.index('--text')+1],'拟稿正文')
        records=b.query_records(self.db,'private')
        self.assertEqual(records['items'][0]['send']['state'],'sent')
        self.assertEqual(b.cleanup_records(self.db,'private',0)['deleted'],0)

    def test_failure_is_not_blindly_resent(self):
        jid=self.done()
        with patch.object(b,'cli_json',side_effect=RuntimeError('timeout')) as api:
            with self.assertRaises(RuntimeError):b.send(self.db,jid)
            with self.assertRaises(ValueError):b.send(self.db,jid)
        self.assertEqual(api.call_count,1)
        self.assertEqual(self.db.execute('SELECT state FROM bg_sends').fetchone()[0],'unconfirmed')

    def test_old_or_group_messages_cannot_authorize_operator_send(self):
        for kind,payload in [('operator',{'text':'发群里'}),('at',{'text':'发群里','can_send':True,'send_policy':1})]:
            jid=b.enqueue(self.db,'blocked-'+kind,kind,payload,1,'om_test')
            job=dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(jid,)).fetchone())
            with self.assertRaises(ValueError):b.validate(self.db,job,self.result('公开正文'))

    def test_regular_private_reply_cannot_be_sent_manually(self):
        jid=self.done('先帮我拟稿',None)
        with patch.object(b,'cli_json') as api:
            with self.assertRaises(ValueError):b.send(self.db,jid,manual=True)
            api.assert_not_called()

    def test_http_retry_is_idempotent_and_send_does_not_become_guidance(self):
        one=b.enqueue_operator(self.db,'发群里：测试',True,'same-request')
        two=b.enqueue_operator(self.db,'发群里：测试',True,'same-request')
        self.assertEqual(one,two)
        self.assertFalse(resident.guidance(self.db))
        with self.assertRaises(ValueError):b.enqueue_operator(self.db,'发群里：其他内容',False,'same-request')

    def test_multi_sentence_explicit_send_allowed_while_vetoes_hold(self):
        self.assertTrue(op.authorizes_group_send('现在也许可以了？把这段总结发群里吧'))
        self.assertTrue(op.authorizes_group_send('刚才说的以后提PR的原则记下来。顺便把结论发到群里'))
        self.assertFalse(op.authorizes_group_send('现在可以了吗？先别发群里'))
        self.assertFalse(op.authorizes_group_send('先帮我写个草稿。发群里'))
        self.assertFalse(op.authorizes_group_send('把这段发群里\n算了先不要发'))
        self.assertFalse(op.authorizes_group_send('他说把这段发群里。帮我看看'))

    def test_natural_direct_send_and_allow_send_checkbox(self):
        for text in ('直接发呀、、、、','做完了想好了直接发就行','把刚才那两条补发一下吧','发吧','照这个发出去'):
            self.assertTrue(op.authorizes_group_send(text),text)
        self.assertFalse(op.authorizes_group_send('别直接发'))
        jid=b.enqueue_operator(self.db,'把刚才那两条补一下',persistent=True,allow_send=True)
        job=dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(jid,)).fetchone())
        payload=json.loads(job['payload'])
        self.assertTrue(op.authorized(job,payload))
        self.assertFalse(payload['persistent'])
        # Explicit veto still blocks even when allow_send=True.
        jid2=b.enqueue_operator(self.db,'先不要发',allow_send=True)
        job2=dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(jid2,)).fetchone())
        self.assertFalse(op.authorized(job2,json.loads(job2['payload'])))

    def test_operator_console_workitem_grants_write_naturally_unless_readonly(self):
        import workitems as w,resident
        rev=resident.revision(self.db)
        jid=b.enqueue_operator(self.db,'把 PR 原则写进项目工作区去吧',allow_send=False)
        data=dict(self.result(),action='needs_owner',reason='写入 PR 原则',draft='整理完成',sources=[])
        self.db.execute("UPDATE bg_jobs SET state='done',result=?,revision=? WHERE id=?",(json.dumps(data,ensure_ascii=False),rev,jid))
        job=dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(jid,)).fetchone())
        w.propose(self.db,job,data);self.db.commit()
        pkt=json.loads(self.db.execute('SELECT packet FROM work_items ORDER BY id DESC LIMIT 1').fetchone()[0])
        self.assertEqual(pkt['execution_mode'],'direct_write')
        self.assertFalse(pkt['publish_allowed'])
        # Readonly veto in operator console stays read_only_research.
        jid_ro=b.enqueue_operator(self.db,'只读检查一下仓库，别改文件',allow_send=False)
        data_ro=dict(self.result(),action='needs_owner',reason='只读检查仓库',draft='只读',sources=[])
        self.db.execute("UPDATE bg_jobs SET state='done',result=?,revision=? WHERE id=?",(json.dumps(data_ro,ensure_ascii=False),rev,jid_ro))
        job_ro=dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(jid_ro,)).fetchone())
        w.propose(self.db,job_ro,data_ro);self.db.commit()
        pkt_ro=json.loads(self.db.execute('SELECT packet FROM work_items ORDER BY id DESC LIMIT 1').fetchone()[0])
        self.assertEqual(pkt_ro['execution_mode'],'read_only_research')


if __name__=='__main__':unittest.main()
