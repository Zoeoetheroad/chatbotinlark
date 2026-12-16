import unittest,json,datetime
from unittest.mock import patch
import test_background as tb
import resident as r
import context_store as c
import background as b
import artifacts as a

class ResidentTests(unittest.TestCase):
    setUp=tb.BackgroundTests.setUp;tearDown=tb.BackgroundTests.tearDown
    job=tb.BackgroundTests.job;result=tb.BackgroundTests.result;done=tb.BackgroundTests.done
    def new_job(self):
        r.set_proactive(self.db,True)
        start=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
        c.archive(self.db,c.PILOT,dict(id='om_new',sender='ou_test',sender_type='user',time=str(start),type='text',text='理我一下'))
        j=self.job('shadow');j['through_seq']=2;j['created']=self.now();return j
    def now(self):return datetime.datetime(2026,12,11,12,tzinfo=r.BEIJING).timestamp()
    def test_old_messages_do_not_publish_after_enable(self):
        j=self.job('shadow');r.set_proactive(self.db,True)
        self.assertIsNotNone(r.gate(self.db,j,self.result(),self.now()))
    def test_cooldown_and_explicit_address(self):
        j=self.new_job();data=self.result();data['participation']='ambient'
        self.assertIsNone(r.gate(self.db,j,data,self.now()));r.record_attempt(self.db,j,data,self.now()-60)
        self.assertIsNotNone(r.gate(self.db,j,data,self.now()))
        data['participation']='direct';self.assertIsNone(r.gate(self.db,j,data,self.now()))
    def test_direct_attempt_does_not_lock_ambient_cooldown(self):
        j=self.new_job()
        r.record_attempt(self.db,j,dict(self.result(),participation='direct'),self.now()-30)
        self.assertIsNone(r.gate(self.db,j,dict(self.result(),participation='ambient'),self.now()))
    def test_support_can_join_again_without_flooding(self):
        j=self.new_job();now=self.now();amb=dict(self.result(),participation='ambient')
        for i in range(3):
            r.record_attempt(self.db,dict(j,id=100+i),amb,now-180+i*60)
        cfg=r.group_config
        with patch.dict(cfg.CONFIG,chat=cfg.DEPLOYED_CHATS[cfg.SERVICE_ROOT]):
            self.assertIsNone(r.gate(self.db,j,amb,now))
            self.assertIn('冷却',r.gate(self.db,j,amb,now-30))
        with patch.dict(cfg.CONFIG,chat=cfg.DEPLOYED_CHATS[cfg.SERVICE_ROOT/'groups/automation']):
            self.assertIn('上限',r.gate(self.db,j,amb,now))

    def test_ambient_hourly_cap_backoff_and_two_person_block(self):
        j=self.new_job();now=self.now();amb=dict(self.result(),participation='ambient')
        # Hourly cap of 2 ambient replies.
        r.record_attempt(self.db,dict(j,id=101),amb,now-2500)
        r.record_attempt(self.db,dict(j,id=102),amb,now-1300)
        self.assertIn('上限',r.gate(self.db,j,amb,now))
        # Backoff when previous 2 ambient replies got no follow-up: cooldown doubles to 1200s.
        self.db.execute('DELETE FROM proactive_attempts')
        r.record_attempt(self.db,dict(j,id=103),amb,now-5000)
        r.record_attempt(self.db,dict(j,id=104),amb,now-900)
        self.assertIn('冷却',r.gate(self.db,j,amb,now))
        # Two-person back-and-forth blocks ambient.
        self.db.execute('DELETE FROM proactive_attempts')
        start=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
        seq=2
        for idx,who in enumerate(['ou_a','ou_b','ou_a','ou_b']):
            seq=c.archive(self.db,c.PILOT,dict(id=f'om_ab_{idx}',sender=who,sender_type='user',time=str(start+idx*10000),type='text',text='来回聊'))
        j2=dict(j,through_seq=seq)
        cfg=r.group_config
        with patch.dict(cfg.CONFIG, chat=cfg.DEPLOYED_CHATS[cfg.SERVICE_ROOT/'groups/automation']):
            self.assertIn('两人',r.gate(self.db,j2,amb,now))
        with patch.dict(cfg.CONFIG, chat=cfg.DEPLOYED_CHATS[cfg.SERVICE_ROOT]):
            self.assertIsNone(r.gate(self.db,j2,amb,now))
            r.record_attempt(self.db,j2,amb,now-10)
            self.assertIn('冷却',r.gate(self.db,j2,amb,now))
    def test_new_messages_cancel_stale_candidate(self):
        j=self.new_job()
        start=self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]
        c.archive(self.db,c.PILOT,dict(id='om_newer',sender='ou_test',sender_type='user',time=str(start+1000),type='text',text='哈哈'))
        self.assertIsNotNone(r.gate(self.db,j,self.result(),self.now()))
        # Direct replies tolerate up to 2 fresh messages within 120s so live chat doesn't stall them.
        self.assertIsNone(r.gate(self.db,j,dict(self.result(),participation='direct'),self.now()+30))
        self.assertIsNotNone(r.gate(self.db,j,dict(self.result(),participation='direct'),self.now()+121))
    def test_rest_reminder_once_per_night(self):
        j=self.new_job();now=datetime.datetime(2026,12,11,23,45,tzinfo=r.BEIJING).timestamp();j['created']=now
        data=self.result();data['participation']='rest'
        self.assertIsNone(r.gate(self.db,j,data,now));r.record_attempt(self.db,j,data,now)
        j['created']=now+1800;self.assertIsNotNone(r.gate(self.db,j,data,now+1800))
    def test_guidance_persists_and_invalidates_old_generation(self):
        j=self.done();old=r.revision(self.db);r.add_guidance(self.db,'先听完整个话题再回应')
        self.assertNotEqual(old,r.revision(self.db));r.setup(self.db)
        self.assertEqual(len(r.guidance(self.db)),1)
        with self.assertRaises(ValueError):b.send(self.db,j['id'])
        r.disable_guidance(self.db,r.guidance(self.db)[0]['id']);self.assertEqual(r.guidance(self.db),[])
    def artifact(self,kind='task'):
        return dict(kind=kind,title='自检任务',body='已确认：进行自检\n待确认：无',assignee=list(a.PEOPLE)[0] if kind=='task' else '',due='')
    def draft(self,kind='task'):
        j=self.job('operator');data=self.result();data['artifact']=self.artifact(kind);a.propose(self.db,j,data);self.db.commit()
        return self.db.execute('SELECT id FROM artifacts').fetchone()[0]
    def test_artifact_needs_review_and_dedup(self):
        ident=self.draft();a.propose(self.db,self.job('operator'),dict(self.result(),artifact=self.artifact()));self.db.commit()
        self.assertEqual(len(a.snapshot(self.db)),1)
        with patch.object(a,'create') as create:a.execute(self.db,ident);create.assert_not_called()
        a.approve(self.db,ident,False)
        with self.assertRaises(ValueError):a.approve(self.db,ident,False)
    def test_unknown_assignee_and_invalid_date_rejected(self):
        data=self.artifact();data['assignee']='ou_intruder'
        with self.assertRaises(ValueError):a.validate(data)
        data=self.artifact();data['due']='tomorrow'
        with self.assertRaises(ValueError):a.validate(data)
    def test_create_verify_and_no_publication_without_confirmation(self):
        ident=self.draft();a.approve(self.db,ident,False)
        with patch.object(a,'create',return_value=('guid','https://example.com/task')),patch.object(a,'verify',return_value='todo'),patch.object(a,'publish') as pub:
            a.execute(self.db,ident);pub.assert_not_called()
        self.assertEqual(a.snapshot(self.db)[0]['status'],'verified')
    def test_create_ambiguity_does_not_retry(self):
        ident=self.draft();a.approve(self.db,ident,False)
        with patch.object(a,'create',side_effect=TimeoutError('timeout')) as create:
            a.execute(self.db,ident);a.execute(self.db,ident);self.assertEqual(create.call_count,1)
        self.assertEqual(a.snapshot(self.db)[0]['status'],'unconfirmed')
    def test_pause_stops_artifact_execution(self):
        ident=self.draft();a.approve(self.db,ident,True);self.db.execute('UPDATE bg_control SET paused=1');self.db.commit()
        with patch.object(a,'create') as create:a.execute(self.db,ident);create.assert_not_called()
    def test_xml_content_escaped(self):
        self.assertIn('&lt;script&gt;',a.xml(dict(title='test',body='<script>')))

if __name__=='__main__':unittest.main()
