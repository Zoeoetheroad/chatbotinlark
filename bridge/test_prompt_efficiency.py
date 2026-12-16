import json,sqlite3,unittest
import background as b
import context_store as c
import shadow

class PromptEfficiency(unittest.TestCase):
    def test_support_chat_style_is_group_local(self):
        from unittest.mock import patch
        import conversation_state as state
        import group_config
        with sqlite3.connect(':memory:') as db:
            db.row_factory=sqlite3.Row
            c.setup(db);shadow.setup(db);b.setup(db)
            job=dict(kind='shadow',through_seq=0,payload='{}')
            for group,active in [('项目支持组/后台背景',True),('自动化群后台',False)]:
                with patch.object(group_config,'BACKGROUND',f'docs/{group}.md'):
                    prompt,_,_=b.build_conversation(db,job)
                    self.assertEqual('本群闲聊偏好' in prompt,active)
        db.close()

    def test_identical_messages_only(self):
        msg={'id':'om_a','archive_seq':1,'text':'原文','sender':'a'}
        changed=dict(msg,text='不同预览')
        result=b.compact_material({'messages':[msg,dict(msg),changed], 'reference':{'id':'om_b','content':{'file_key':'f'}}})
        first,second,third=result['messages']
        self.assertEqual(second,{'same_message_as':first['material_id']})
        self.assertEqual(third['text'],'不同预览')
        self.assertNotEqual(third['material_id'],first['material_id'])
        self.assertEqual(result['reference']['content'],{'file_key':'f'})
        self.assertNotIn('material_id',msg)
    def test_observation_toggle_does_not_consume_pending(self):
        # Verify observation_enabled works even on a raw sqlite3 connection without row_factory.
        db=sqlite3.connect(':memory:')
        c.setup(db);shadow.setup(db);b.setup(db)
        db.execute('insert into shadow_pending values (1,1)')
        self.assertFalse(b.observation_enabled(db))
        db.execute('update resident_settings set proactive=1')
        self.assertTrue(b.observation_enabled(db))
        db.execute('update bg_control set paused=1')
        self.assertFalse(b.observation_enabled(db))
        self.assertEqual(db.execute('select count(*) from shadow_pending').fetchone()[0],1)
        db.close()

    def test_effective_rules_and_full_soul(self):
        from unittest.mock import patch
        import conversation_state as state
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        c.setup(db);shadow.setup(db);b.setup(db)
        start=db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
        seq=c.archive(db,c.PILOT,dict(id='om_1',sender='ou_example_6',sender_type='user',time=str(start),type='text',text='刚开完会'))
        db.execute('INSERT INTO send_receipts VALUES (?,?,?,?)',('om_bot','om_1','{"text":"辛苦啦，先喘口气"}',start/1000+5))
        ident=b.enqueue(db,'rules-test','operator',{'text':'你好'},seq,None)
        job=dict(db.execute('select * from bg_jobs where id=?',(ident,)).fetchone())
        prompt,revision=b.build_input(db,job)
        soul=(state.ROOT/state.runtime_files()[0]).read_text()
        self.assertEqual(prompt.count(soul),1)
        self.assertIn('后台有效规则',prompt)
        self.assertIn('群附件不自动下载',prompt)
        self.assertIn('飞书文档链接',prompt)
        self.assertLess(prompt.index(soul),prompt.index('文件 docs/后台有效规则.md'))
        self.assertIn('owner: "刚开完会"',prompt)
        self.assertIn('[我 ',prompt)
        self.assertIn('辛苦啦，先喘口气',prompt)
        self.assertNotIn('文件 AGENTS.md',prompt)
        self.assertNotIn('文件 docs/项目支持组/会话状态协议.md',prompt)
        with patch.object(state,'runtime_files',return_value=[state.runtime_files()[0],state.runtime_files()[2]]):
            self.assertNotEqual(state.revision(),revision.split(':')[0])
        db.close()
