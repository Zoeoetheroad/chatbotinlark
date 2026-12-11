import json
import sqlite3
import unittest
import context_store as c

class ContextTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:'); c.setup(self.db)
        self.start=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
    def tearDown(self): self.db.close()
    def msg(self,n,text='hello',**kwargs):
        return dict(id='om_'+str(n),sender='ou_test',sender_type='user',time=str(self.start),type='text',text=text,**kwargs)
    def add(self,n,text='hello'): return c.archive(self.db,c.PILOT,self.msg(n,text))
    def test_scope_start_and_nonhuman(self):
        self.assertIsNone(c.archive(self.db,'other',self.msg(1)))
        old=self.msg(2);old['time']=str(self.start-1)
        self.assertIsNone(c.archive(self.db,c.PILOT,old))
        bot=self.msg(3);bot['sender_type']='app'
        self.assertIsNone(c.archive(self.db,c.PILOT,bot))
        self.assertIsNone(c.archive(self.db,c.PILOT,self.msg(4,deleted=True)))
    def test_dedup_restart_and_delivery_cursor(self):
        one=self.add(1);self.assertEqual(one,self.add(1))
        two=self.add(2)
        first=c.context(self.db,c.PILOT,two)
        self.assertEqual([m['id'] for m in first['messages']],['om_1'])
        # Building a prompt (or failed queue) must not advance the cursor.
        self.assertEqual(first,c.context(self.db,c.PILOT,two))
        c.delivered(self.db,c.PILOT,two);c.setup(self.db)
        three=self.add(3)
        self.assertEqual(c.context(self.db,c.PILOT,three)['messages'],[])
        self.assertEqual(self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0],self.start)
        c.delivered(self.db,c.PILOT,one)
        self.assertEqual(self.db.execute('SELECT delivered_seq FROM context_settings').fetchone()[0],two)
    def test_long_context_explicit_omission_and_no_future(self):
        for n in range(80): self.add(n,'x'*10000)
        trigger=self.add(80);self.add(81,'future')
        snap=c.context(self.db,c.PILOT,trigger)
        self.assertFalse(snap['complete']);self.assertGreater(snap['omitted_count'],0)
        self.assertTrue(all(m['archive_seq']<trigger for m in snap['messages']))
        self.assertLess(len(json.dumps(snap,ensure_ascii=False)),c.MAX_CHARS+1000)
        raw=self.db.execute('SELECT payload FROM context_messages WHERE mid=?',('om_0',)).fetchone()[0]
        self.assertEqual(len(json.loads(raw)['text']),10000)
