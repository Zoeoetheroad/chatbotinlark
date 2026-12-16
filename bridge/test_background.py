import json,sqlite3,unittest
from unittest.mock import patch
import background as b
import context_store as c
import shadow
import conversation_state as s

class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        c.setup(self.db);shadow.setup(self.db);b.setup(self.db)
        start=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
        c.archive(self.db,c.PILOT,dict(id='om_test',sender='ou_test',sender_type='user',time=str(start),type='text',text='想换头像吗'))
    def tearDown(self):self.db.close()
    def job(self,kind='at',key='test'):
        i=b.enqueue(self.db,key,kind,{'text':'你好'},1,'om_test')
        return dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?',(i,)).fetchone())
    def result(self):return dict(action='reply',reason='回答问候',draft='在呢',sources=[1],questions=[],answered_roots=[])
    def done(self,kind='at'):
        j=self.job(kind);self.db.execute("UPDATE bg_jobs SET state='done',result=?,revision=? WHERE id=?",(json.dumps(self.result()),s.revision(),j['id']));self.db.commit();return j
    def test_queue_dedup_pause_and_priority(self):
        self.job('shadow','shadow');at=self.job('at','at');self.job('at','at')
        self.assertEqual(self.db.execute('SELECT count(*) FROM bg_jobs').fetchone()[0],2)
        self.assertEqual(b.claim(self.db)['id'],at['id'])
        self.db.execute('UPDATE bg_control SET paused=1');self.db.commit()
        self.assertIsNone(b.claim(self.db))
        operator=self.job('operator','private');self.assertEqual(b.claim(self.db)['id'],operator['id'])
    def test_private_history_not_exposed_to_group(self):
        j=self.job('operator','private');r=self.result();r['draft']='private-canary'
        self.db.execute("UPDATE bg_jobs SET state='done',result=? WHERE id=?",(json.dumps(r),j['id']));self.db.commit()
        prompt,_=b.build_input(self.db,self.job('at','at'))
        self.assertNotIn('private-canary',prompt)
        prompt,_=b.build_input(self.db,self.job('operator','private2'))
        self.assertIn('private-canary',prompt)
    def test_invalid_sources_questions_and_probe(self):
        j=self.job();r=self.result();r['sources']=[9]
        with self.assertRaises(ValueError):b.validate(self.db,j,r)
        r=self.result();r['answered_roots']=[1]
        with self.assertRaises(ValueError):b.validate(self.db,j,r)
        with self.assertRaises(ValueError):b.validate(self.db,dict(j,kind='probe'),self.result())
    def test_unsolicited_contribution_in_both_group_prompts(self):
        job=self.job('shadow','discussion')
        for lively,path in [(True,'docs/项目支持组/后台背景.md'),(False,'docs/自动化群后台.md')]:
            with patch.object(b.group_config,'BACKGROUND',path), patch.object(b.group_config,'lively_chat',return_value=lively):
                prompt,_,_=b.build_conversation(self.db,job)
                self.assertIn('公开业务讨论和闲聊都可以加入',prompt)
                self.assertIn('不猜实际情况',prompt)
                self.assertNotIn('没被问到就不插话',prompt)
                self.assertNotIn('没人问就',prompt)
                if not lively:self.assertIn('主动参与，哪怕没有人向你提问',prompt)
                self.assertIn('公开闲聊优先自然参与' if lively else '无需等人问你',prompt)

    def test_shadow_and_pause_do_not_send(self):
        j=self.done('shadow')
        with patch.object(b,'cli_json') as api:b.send(self.db,j['id']);api.assert_not_called()
        self.db.execute("UPDATE bg_jobs SET kind='at'");self.db.execute('UPDATE bg_control SET paused=1');self.db.commit()
        with patch.object(b,'cli_json') as api:b.send(self.db,j['id']);api.assert_not_called()
    def test_receipt_and_no_duplicate(self):
        import bridge
        j=self.done()
        receipt={'message_id':'om_sent','chat_id':c.PILOT,'parent_id':'om_test','sender':{'id':bridge.PROFILE,'sender_type':'app'},'body':{'content':'{"text":"在呢"}'}}
        with patch.object(b,'cli_json',return_value={'data':{'message_id':'om_sent'}}) as api,patch.object(bridge,'get_message',return_value=receipt):
            b.send(self.db,j['id']);b.send(self.db,j['id']);self.assertEqual(api.call_count,1)
        self.assertEqual(self.db.execute('SELECT state FROM bg_sends').fetchone()[0],'sent')
    def test_ambiguous_send_never_retries(self):
        j=self.done()
        with patch.object(b,'cli_json',side_effect=RuntimeError('timeout')) as api:
            with self.assertRaises(RuntimeError):b.send(self.db,j['id'])
            with self.assertRaises(ValueError):b.send(self.db,j['id'])
            self.assertEqual(api.call_count,1)
    def test_changed_rules_prevent_send(self):
        j=self.done()
        with patch.object(s,'revision',return_value='new'):
            with self.assertRaises(ValueError):b.send(self.db,j['id'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM bg_sends').fetchone()[0],0)
    def test_shadow_direct_send_without_quote_and_specific_reply_to_seq(self):
        import bridge,resident
        resident.set_proactive(self.db,True)
        start=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
        seq2=c.archive(self.db,c.PILOT,dict(id='om_2',sender='ou_test',sender_type='user',time=str(start),type='text',text='哈哈哈'))
        j=b.enqueue(self.db,'shadow-direct','shadow',{'text':'batch'},seq2,'om_2')
        res=dict(self.result(),participation='ambient',reply_to_seq=None,sources=[seq2],draft='确实好笑')
        self.db.execute("UPDATE bg_jobs SET state='done',result=?,revision=? WHERE id=?",(json.dumps(res),resident.revision(self.db),j));self.db.commit()
        receipt={'message_id':'om_sent_direct','chat_id':c.PILOT,'sender':{'id':bridge.PROFILE,'sender_type':'app'},'body':{'content':'{"text":"确实好笑"}'}}
        with patch.object(b,'cli_json',return_value={'data':{'message_id':'om_sent_direct'}}) as api,patch.object(bridge,'get_message',return_value=receipt):
            b.send(self.db,j)
            self.assertIn('+messages-send',api.call_args[0][0])
        j2=b.enqueue(self.db,'shadow-reply','shadow',{'text':'batch2'},seq2,'om_2')
        res2=dict(self.result(),participation='direct',reply_to_seq=1,sources=[1],draft='换个酷点的')
        self.db.execute("UPDATE bg_jobs SET state='done',result=?,revision=? WHERE id=?",(json.dumps(res2),resident.revision(self.db),j2));self.db.commit()
        receipt2={'message_id':'om_sent_reply','chat_id':c.PILOT,'parent_id':'om_test','sender':{'id':bridge.PROFILE,'sender_type':'app'},'body':{'content':'{"text":"换个酷点的"}'}}
        with patch.object(b,'cli_json',return_value={'data':{'message_id':'om_sent_reply'}}) as api,patch.object(bridge,'get_message',return_value=receipt2):
            b.send(self.db,j2)
            args=api.call_args[0][0]
            self.assertIn('+messages-reply',args)
            self.assertIn('om_test',args)
        with self.assertRaises(ValueError):
            b.validate(self.db,dict(self.job(),through_seq=1),dict(self.result(),reply_to_seq=99))
    def test_normalize_answered_roots_drops_untracked_without_hiding_invalid(self):
        j=self.job()
        r=dict(self.result(),answered_roots=[1])
        b.normalize_answered_roots(self.db,j,r)
        self.assertEqual(r['answered_roots'],[])
        b.validate(self.db,j,r)
        # Future seq must still fail validate.
        r2=dict(self.result(),answered_roots=[99])
        b.normalize_answered_roots(self.db,j,r2)
        with self.assertRaises(ValueError):b.validate(self.db,j,r2)

if __name__=='__main__':unittest.main()
