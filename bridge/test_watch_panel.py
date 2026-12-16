import time,unittest
import background as b,watch
import test_background as fixtures

class Issues(unittest.TestCase):
    setUp=fixtures.BackgroundTests.setUp
    tearDown=fixtures.BackgroundTests.tearDown

    def test_history_requires_same_kind_success(self):
        now=time.time()
        def record(key,kind,state,stamp):
            jid=b.enqueue(self.db,key,kind,{},1)
            self.db.execute("UPDATE bg_jobs SET state=?,created=?,updated=?,error=? WHERE id=?",(state,stamp,stamp,"lively_chat SECRET",jid))
        record('old','shadow','error',now-87000)
        record('failure','shadow','error',now-40)
        record('other','at','done',now-20)
        report=watch.report(self.db)
        self.assertEqual(len(report['active']),1)
        self.assertNotIn('SECRET',str(report))
        record('later','shadow','done',now-10)
        report=watch.report(self.db)
        self.assertFalse(report['active'])
        self.assertEqual(len(report['history']),1)
        self.assertFalse(watch.alerts(self.db))

    def test_unconfirmed_is_not_failure(self):
        self.db.execute("INSERT INTO bg_sends VALUES(1,'unconfirmed',NULL,'private',?)",(time.time()-99999,))
        self.db.execute("INSERT INTO send_checks(job,tries) VALUES(1,5)")
        report=watch.report(self.db)
        self.assertFalse(report['active'])
        self.assertIn('核验已结束',report['review'][0]['note'])
        self.assertNotIn('private',str(report))
        self.db.execute("UPDATE bg_sends SET state='sent'")
        self.assertFalse(watch.report(self.db)['review'])
