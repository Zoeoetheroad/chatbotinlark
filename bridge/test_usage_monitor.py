import sqlite3,json,unittest,datetime
import background as b
import usage_monitor as u

class UsageMonitor(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row;b.setup(self.db)
        self.now=datetime.datetime(2026,12,11,12,tzinfo=u.TZ).timestamp()
    def tearDown(self):self.db.close()
    def job(self,key,usage=None,created=None):
        n=b.enqueue(self.db,key,'shadow',{},0)
        self.db.execute("update bg_jobs set state='done',created=?,usage=? where id=?",(self.now if created is None else created,json.dumps(usage) if usage is not None else None,n));self.db.commit();return n
    def test_weighted_cache_and_beijing_date(self):
        self.job('a',dict(input_tokens=100,output_tokens=20,cached_input_tokens=80))
        self.job('b',dict(input_tokens=300,output_tokens=30,cached_input_tokens=0))
        self.job('yesterday',dict(input_tokens=900,output_tokens=10),self.now-13*3600)
        s=u.summary(self.db,self.now)
        self.assertEqual(s['today']['calls'],2);self.assertEqual(s['today']['input_tokens'],400)
        self.assertEqual(s['today']['cache_rate'],20);self.assertEqual(s['today']['output_tokens'],50)
        self.assertEqual(s['week']['input_tokens'],1300)
    def test_missing_data_and_failed_attempt(self):
        self.job('unknown');n=self.job('failed')
        def fail():raise RuntimeError('timeout')
        with self.assertRaises(RuntimeError):u.measured(self.db,n,'hi',fail)
        s=u.summary(self.db,self.now+60)['week']
        # Invocation time uses real wall clock; query a broader fixture timestamp below.
        row=self.db.execute('select * from model_usage where job=?',(n,)).fetchone()
        self.assertEqual(row['status'],'failed');self.assertIsNone(row['usage']);self.assertGreaterEqual(row['seconds'],0)
        self.db.execute('update model_usage set started=?',(self.now,));self.db.commit()
        s=u.summary(self.db,self.now)['today'];self.assertEqual(s['calls'],1);self.assertEqual(s['missing_usage'],1);self.assertEqual(s['legacy_unknown'],1);self.assertEqual(s['failed'],1)
    def test_usage_survives_later_validation_rollback(self):
        n=self.job('valid');usage=dict(input_tokens=42,output_tokens=3,cached_input_tokens=0)
        u.measured(self.db,n,'hello',lambda:({},usage));self.db.execute("update bg_jobs set state='error' where id=?",(n,));self.db.rollback()
        row=self.db.execute('select usage,prompt_chars from model_usage').fetchone();self.assertEqual(json.loads(row[0]),usage);self.assertEqual(row[1],5)
    def test_empty_and_invalid_usage(self):
        self.assertEqual(u.summary(self.db,self.now)['today']['calls'],0)
        n=self.job('bad');self.db.execute('update bg_jobs set usage=? where id=?',('invalid',n));self.db.commit()
        self.assertEqual(u.summary(self.db,self.now)['today']['legacy_unknown'],1)
