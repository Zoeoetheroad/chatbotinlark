import json
import sqlite3
import threading
import unittest
from unittest.mock import patch

import bridge
import catchup
import context_store as ctx
import group_config
import memory_compaction
import shadow


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        ctx.setup(self.db)
        shadow.setup(self.db)
        self.db.execute('UPDATE context_settings SET enabled_ms=100000')
        self.db.execute('CREATE TABLE inbox(id TEXT PRIMARY KEY,event TEXT,state TEXT,updated REAL)')
        self.stop = threading.Event()
        binding = patch.dict(group_config.DEPLOYED_CHATS, {bridge.BASE:ctx.PILOT})
        binding.start()
        self.addCleanup(binding.stop)

    def msg(self, n=1, **kw):
        return dict(dict(chat_id=ctx.PILOT,message_id='om_'+str(n),create_time='700000',
                         sender=dict(sender_type='user',id='ou_person'),mentions=[dict(id=bridge.BOT)],
                         msg_type='text',body=dict(content='{"text":"hello"}')),**kw)

    def sync(self, items, now=1000):
        return catchup.repair(self.db,bridge,self.stop,now,lambda *args:dict(items=items,has_more=False))

    def cursor(self):
        return self.db.execute('SELECT through_sec FROM history_cursor').fetchone()[0]

    def test_isolation_and_realtime_priority(self):
        self.db.execute("INSERT INTO inbox VALUES ('om_1','{}','pending',1)")
        self.assertEqual(self.sync([self.msg(),self.msg(2,chat_id='other'),self.msg(3,deleted=True),
                                    self.msg(4,sender=dict(sender_type='app',id='cli_1')),
                                    self.msg(5,create_time='999000'),self.msg(6,create_time='80000')]),0)
        self.assertEqual(self.db.execute('SELECT state FROM inbox').fetchall(),[('pending',)])
        with patch.dict(group_config.DEPLOYED_CHATS,{bridge.BASE:'other'}):
            with self.assertRaises(ValueError):
                self.sync([])

    def test_paging_retry_no_active_delivery(self):
        def read(b,start,end,token):
            if token:
                raise TimeoutError()
            return dict(items=[self.msg()],has_more=True,page_token='p2')
        with self.assertRaises(TimeoutError):
            catchup.repair(self.db,bridge,self.stop,1000,read)
        self.assertEqual(self.cursor(),400)
        self.assertEqual(self.sync([self.msg(),self.msg(2)]),1)
        self.assertEqual(self.cursor(),940)
        self.assertEqual(self.db.execute('SELECT state FROM inbox').fetchall(),[('archived',)]*2)
        self.assertIsNone(shadow.reserve(self.db))
        items=ctx.context(self.db,ctx.PILOT,3)['messages']
        self.assertTrue(all(m['backfill'] for m in items))
        self.assertIn('历史补收',memory_compaction.build_turns(self.db,items)[0]['content'])
        self.assertEqual(self.sync([self.msg(3,create_time='930000')],1200),1)

    def test_long_sleep_empty_pages_and_repeated_token(self):
        self.sync([])
        calls=[]
        def read(b,start,end,token):
            calls.append((start,end))
            return dict(items=[],has_more=False)
        catchup.repair(self.db,bridge,self.stop,50000,read)
        self.assertEqual(len(calls),3)
        self.assertEqual(self.cursor(),49940)
        with self.assertRaises(ValueError):
            catchup.repair(self.db,bridge,self.stop,51000,lambda *a:dict(items=[],has_more=True,page_token='same'))
        self.assertEqual(self.cursor(),49940)

    def test_recovered_batch_cannot_promote_history(self):
        self.sync([self.msg()])
        seq=ctx.archive(self.db,ctx.PILOT,dict(id='om_live',sender='ou_test',sender_type='user',time='980000',text='now'))
        shadow.observe(self.db,seq,False,1)
        batch=shadow.reserve(self.db,500)
        payload=json.loads(shadow.prompt(self.db,batch).splitlines()[-1])
        self.assertEqual([m['id'] for m in payload['messages']],['om_live'])
        self.db.execute('CREATE TABLE bg_jobs(batch,state,id)')
        shadow.recover(self.db)
        self.assertEqual(self.db.execute('SELECT seq FROM shadow_pending').fetchall(),[(seq,)])
