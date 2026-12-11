import sqlite3,unittest,json
import context_store as c
import shadow as s

class ShadowTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');c.setup(self.db);s.setup(self.db)
        self.start=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
    def record(self,bid,data):
        return s.record(self.db,bid,dict(data,rules_revision=s.state.revision()))
    def tearDown(self):self.db.close()
    def add(self,n,t,mention=False):
        seq=c.archive(self.db,c.PILOT,dict(id='om_'+str(n),sender='ou_test',sender_type='user',time=str(self.start),type='text',text='hello'))
        s.observe(self.db,seq,mention,t);return seq
    def test_idle_batch_and_one_inflight(self):
        self.assertIsNone(s.reserve(self.db,100))
        self.add(1,100);self.add(2,110)
        self.assertIsNone(s.reserve(self.db,154))
        batch=s.reserve(self.db,155);self.assertEqual(batch[1:],(0,2))
        self.add(3,160);self.assertIsNone(s.reserve(self.db,300))
        self.record(batch[0],{'action':'silence','reason':'已解决','sources':[]})
        self.assertEqual(s.reserve(self.db,301)[1:],(2,3))
    def test_max_wait_and_budget_persists(self):
        for i in range(1,8):self.add(i,i*40)
        self.assertIsNotNone(s.reserve(self.db,340))
        self.db.execute("UPDATE shadow_batches SET state='done'");self.db.commit()
        for n in range(8,8+s.HOURLY_BUDGET-1):
            self.add(n,350);batch=s.reserve(self.db,400)
            self.assertIsNotNone(batch);self.record(batch[0],{'action':'silence'})
        self.add(8+s.HOURLY_BUDGET,410);s.setup(self.db)
        self.assertIsNone(s.reserve(self.db,500))
        self.assertIsNotNone(s.reserve(self.db,4101))
    def test_hot_conversation_window_shortens_wait(self):
        self.db.execute('INSERT INTO send_receipts VALUES (?,?,?,?)',('om_bot','om_prev','{"text":"在呢"}',200))
        self.add(1,210)
        self.assertIsNone(s.reserve(self.db,217))
        batch=s.reserve(self.db,218)
        self.assertIsNotNone(batch)
        self.assertEqual(batch[1:],(0,1))
    def test_mention_suppresses_proactive_and_results_validate(self):
        self.add(1,100);self.add(2,110,True)
        self.assertIsNone(s.reserve(self.db,200))
        self.add(3,210);batch=s.reserve(self.db,255)
        with self.assertRaises(ValueError):self.record(batch[0],{'action':'reply','sources':[1]})
        data={'action':'reply','sources':[3],'draft':'建议先确认目标。'}
        self.record(batch[0],data);self.record(batch[0],data)
        with self.assertRaises(ValueError):self.record(batch[0],{'action':'silence'})
    def test_existing_archive_not_replayed(self):
        self.add(1,100)
        self.db.execute('DELETE FROM shadow_state');self.db.execute('DELETE FROM shadow_pending');self.db.commit()
        s.setup(self.db);self.assertEqual(self.db.execute('SELECT cursor FROM shadow_state').fetchone()[0],1)
        self.assertIsNone(s.reserve(self.db,999))

    def test_followup_has_previous_topic_and_unsent_decision(self):
        first=self.add(1,100);batch=s.reserve(self.db,145)
        self.record(batch[0],{'action':'reply','sources':[first],'draft':'名字先留着。'})
        self.add(2,200);batch2=s.reserve(self.db,245)
        data=json.loads(s.prompt(self.db,batch2).split('\n')[-1])
        self.assertEqual(data['recent_context'][0]['archive_seq'],first)
        self.assertEqual(data['previous_decisions_not_sent'][0]['sent_to_group'],False)
        self.assertEqual(len(data['messages']),1)

class LowSignalTests(unittest.TestCase):
    def test_acknowledgements_and_feishu_emoji_skip_cold_wake(self):
        for text in ['收到','好嘞～','okk','hhhh','谢啦！','[赞]','[OK]','哈哈哈']:
            self.assertTrue(s.is_low_signal(text),text)
    def test_substantive_short_text_still_wakes(self):
        for text in ['你怎么看','明天交吗','[赞]不对','好的但是','笑死我了吧这个需求']:
            self.assertFalse(s.is_low_signal(text),text)
