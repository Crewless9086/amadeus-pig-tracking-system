"""Actual product delivery function with isolated synthetic policy/store/sender only."""
import copy
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
import re
import sys
import types
import unittest

from modules.charlie.executive_runtime import _deliver_hosted_ceo_notifications
from unittest.mock import patch
N={'_deliver_hosted_ceo_notifications': _deliver_hosted_ceo_notifications}

def stable_id(prefix,*parts):
    return prefix+'-'+hashlib.sha256(':'.join(str(p or '') for p in parts).encode()).hexdigest()[:20].upper()
POLICY={'enabled':True,'single_owner':True,'groups_allowed':False,'owner_user_id':'11','owner_chat_id':'22'}
LEASE={'binding_id':stable_id('OWNER','11','22'),'service_id':'srv-test','source_revision':'a'*40,
 'instance_id':'srv-test-instance','process_nonce':'11111111-1111-4111-8111-111111111111',
 'lease_id':'22222222-2222-4222-8222-222222222222','generation':1,'policy_scope_sha256':'b'*64}

class Guard:
    def __init__(self): self.seconds=90;self.allowed=True;self.calls=0
    def remaining_seconds(self): return self.seconds
    def __call__(self): self.calls+=1;return self.allowed

class Fixture:
    def __init__(self):
        self.calls=[];self.policy_calls=0;self.in_tx=0;self.guard=Guard();self.policy=copy.deepcopy(POLICY)
        self.response=({'success':True,'status':'private_telegram_sent','telegram_message_id':42,'telegram_chat_id':22,'telegram_date':123},200)
        self.complete_response=None;self.claim_response=None;self.reject_gate=False;self.after_gate=None;self.changed_verify=False
        self.sender_calls=0;self.completions=[];self.db_seen=[]
        payload={'version':'charlie_private_ceo_outbox_v1','binding_id':LEASE['binding_id'],'thread_id':'THREAD-A',
          'chat_id':'22','private_text':'Synthetic private text never returned','cadence':'daily','brief_slot':'2030-01-01T07:00:00+02:00','command_id':'CMD-A'}
        self.item={'outbox_id':'OUT-A','event_type':'private_ceo_brief','payload':payload,'attempt_count':1,
          'claim_id':'33333333-3333-4333-8333-333333333333','expected_attempt':1,'claimed_at':'2030-01-01T05:00:00+00:00',
          'canonical_binding_id':LEASE['binding_id'],'canonical_chat_id':'22','private_owner_verified':True,
          'ownership_only_no_notification_authority':True,'subject_sha256':self.subject('private_ceo_brief',payload)}
        self.store=types.ModuleType('modules.charlie.executive_store')
        for key in ('reconcile_stranded_private_ceo_outbox','claim_private_ceo_outbox','verify_private_ceo_outbox_claim',
                    'complete_private_ceo_outbox','_private_ceo_transaction','_private_ceo_checked_notify'):
            setattr(self.store,key,getattr(self,key))
        self.store._ceo_identifier=lambda value:isinstance(value,str) and bool(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,159}',value))
        self.store._private_ceo_payload=self.validate_payload
        self.store.private_ceo_subject_sha256=self.subject
    def subject(self,event,payload):
        return hashlib.sha256(json.dumps({'event':event,'payload':{k:v for k,v in payload.items() if k!='command_id'}},sort_keys=True).encode()).hexdigest()
    def install(self):
        modules=types.ModuleType('modules');package=types.ModuleType('modules.charlie');package.executive_store=self.store
        policy=types.ModuleType('modules.charlie.private_policy');policy.private_policy=self.private_policy
        store=types.ModuleType('modules.charlie.private_store');store.stable_id=stable_id
        runtime=types.ModuleType('modules.charlie.private_runtime');runtime.send_private_telegram_message=self.sender
        sys.modules.update({'modules':modules,'modules.charlie':package,'modules.charlie.executive_store':self.store,
            'modules.charlie.private_policy':policy,'modules.charlie.private_store':store,'modules.charlie.private_runtime':runtime})
    def private_policy(self): self.policy_calls+=1;return copy.deepcopy(self.policy)
    def validate_payload(self,payload,event,binding,thread,chat):
        assert payload['binding_id']==binding and payload['thread_id']==thread and payload['chat_id']==chat
        assert event=='private_ceo_brief' and payload['command_id']=='CMD-A'
    def reconcile_stranded_private_ceo_outbox(self,lease,limit,**db):
        self.calls.append('reconcile');self.db_seen.append(db);assert limit==10
        return {'success':True,'status':'private_ceo_stranded_reviewed','items':[]},200
    def claim_private_ceo_outbox(self,lease,limit,**db):
        self.calls.append('claim');self.db_seen.append(db);assert limit==1
        return self.claim_response or ({'success':True,'status':'private_ceo_claimed','items':[copy.deepcopy(self.item)]},200)
    def verify_private_ceo_outbox_claim(self,lease,outbox_id,*,claim_id,expected_attempt,**db):
        self.calls.append('verify');self.db_seen.append(db)
        assert (lease,outbox_id,claim_id,expected_attempt)==(LEASE,'OUT-A',self.item['claim_id'],1)
        item=copy.deepcopy(self.item)
        if self.changed_verify:item['payload']['private_text']='changed'
        return {'allowed':True,'status':'private_ceo_current_claim','item':item},200
    @contextmanager
    def _private_ceo_transaction(self,**db):
        self.db_seen.append(db);self.in_tx+=1
        try: yield 'SYNTHETIC_QUALIFIED_CURSOR'
        finally:self.in_tx-=1
    def _private_ceo_checked_notify(self,cursor,lease,event,payload,chat):
        self.calls.append('typed_notify');assert self.in_tx==1 and cursor=='SYNTHETIC_QUALIFIED_CURSOR'
        assert (lease,event,payload,chat)==(LEASE,self.item['event_type'],self.item['payload'],'22')
        if self.reject_gate:raise ValueError('synthetic current typed policy denied')
        if self.after_gate:self.after_gate()
        return {'allowed':True,'status':'ceo_private_read_current','command_id':payload['command_id'],
          'capability':'private_ceo_notify','resource_id':'telegram_private:'+chat,
          'subject_sha256':self.item['subject_sha256'],'model_cost':'0','model_calls_forbidden':True,'policy_id':'POLICY-A'}
    def sender(self,*args,**kwargs):
        self.calls.append('send');self.sender_calls+=1
        assert self.in_tx==0 and args==('22',self.item['payload']['private_text']) and kwargs=={}
        if isinstance(self.response,Exception):raise self.response
        return copy.deepcopy(self.response)
    def complete_private_ceo_outbox(self,lease,outbox_id,**kw):
        self.calls.append('complete');self.completions.append(copy.deepcopy(kw))
        assert lease==LEASE and outbox_id=='OUT-A' and kw['claim_id']==self.item['claim_id'] and kw['expected_attempt']==1
        if isinstance(self.complete_response,Exception):raise self.complete_response
        if self.complete_response is not None:return copy.deepcopy(self.complete_response)
        if kw['sent']:status='sent'
        elif kw['uncertain']:status='dead_letter'
        else:status='ceo_failed'
        return {'success':True,'status':status,'uncertain':kw['uncertain'],'automatic_resend_allowed':status=='ceo_failed'},200
    def run(self,**kwargs):
        self.install();return N['_deliver_hosted_ceo_notifications'](copy.deepcopy(LEASE),guard=self.guard,**kwargs)

class DeliveryTests(unittest.TestCase):
    def setUp(self):
        module_patch=patch.dict(sys.modules,{})
        module_patch.start()
        self.addCleanup(module_patch.stop)
        self.f=Fixture();self.f.install()
    def test_defaults_and_malformed_lease_guard_before_config_or_store(self):
        fn=N['_deliver_hosted_ceo_notifications']
        for args in ({},{'lease':{'binding_id':'bad'},'guard':self.f.guard},
          {'lease':dict(LEASE,generation=True),'guard':self.f.guard},{'lease':LEASE,'guard':object()},
          {'lease':LEASE,'guard':self.f.guard,'db':{'environ':{}}}):
            self.assertFalse(fn(**args)['success'])
        self.assertEqual(self.f.policy_calls,0);self.assertEqual(self.f.calls,[])
    def test_malformed_remaining_and_lost_guard_before_config(self):
        for value in (float('nan'),True,'90'):
            self.f.guard.seconds=value;self.assertFalse(self.f.run()['success'])
        self.f.guard.seconds=90;self.f.guard.allowed=False;self.assertFalse(self.f.run()['success'])
        self.assertEqual(self.f.policy_calls,0);self.assertEqual(self.f.calls,[])
    def test_configured_owner_binding_mismatch_refuses_before_claim(self):
        self.f.policy['owner_user_id']='99';r=self.f.run()
        self.assertFalse(r['success']);self.assertEqual(self.f.calls,[])
    def test_stranded_first_and_budget_held_before_one_claim(self):
        self.f.guard.seconds=34;r=self.f.run()
        self.assertEqual(self.f.calls,['reconcile']);self.assertEqual(r['status'],'ceo_delivery_claim_budget_held')
    def test_no_due_is_honest_no_send(self):
        self.f.claim_response=({'success':True,'status':'private_ceo_claimed','items':[]},200)
        r=self.f.run();self.assertTrue(r['success']);self.assertEqual(self.f.sender_calls,0)
    def test_success_one_provider_outside_transaction_exact_receipt_completion(self):
        r=self.f.run(db={'database_url':'synthetic-only'})
        self.assertTrue(r['success']);self.assertEqual(r['counts']['sent_count'],1)
        self.assertEqual(self.f.calls,['reconcile','claim','verify','typed_notify','send','complete'])
        self.assertEqual(self.f.completions[0]['delivery_receipt'],{'telegram_message_id':42,'telegram_chat_id':'22','telegram_date':123})
        self.assertTrue(all(d=={'database_url':'synthetic-only'} for d in self.f.db_seen))
        self.assertNotIn(self.f.item['payload']['private_text'],repr(r))
    def test_known_rejection_and_notready_are_not_sent_no_inline_retry(self):
        for code,status,error in ((502,'private_telegram_rejected','private_telegram_rejected'),(503,'private_charlie_not_ready','private_telegram_not_ready')):
            f=Fixture();f.response=({'success':False,'status':status},code);r=f.run()
            self.assertEqual(f.sender_calls,1);self.assertEqual(r['counts']['known_not_sent_count'],1)
            self.assertFalse(f.completions[0]['uncertain']);self.assertEqual(f.completions[0]['error_code'],error)
    def test_send_failed_502_and_timeout_are_unknown_never_auto_retry(self):
        for response in (({'success':False,'status':'private_telegram_send_failed'},502),TimeoutError('synthetic')):
            f=Fixture();f.response=response;r=f.run()
            self.assertEqual(f.sender_calls,1);self.assertTrue(f.completions[0]['uncertain'])
            self.assertEqual(r['status'],'ceo_private_notification_unknown_held');self.assertFalse(r['retry_permitted'])
    def test_malformed_receipt_and_wrong_chat_are_unknown(self):
        for key,value in (('telegram_message_id',True),('telegram_date',0),('telegram_chat_id',99)):
            f=Fixture();f.response[0][key]=value;r=f.run()
            self.assertEqual(r['counts']['uncertain_count'],1);self.assertIsNone(f.completions[0]['delivery_receipt'])
    def test_contradictory_negative_with_positive_receipt_is_unknown(self):
        self.f.response=({'success':False,'status':'private_telegram_rejected','telegram_message_id':42},502)
        r=self.f.run();self.assertEqual(r['counts']['uncertain_count'],1)
    def test_actual_claim_mismatch_holds_before_provider(self):
        self.f.changed_verify=True;r=self.f.run()
        self.assertEqual(self.f.sender_calls,0);self.assertTrue(r['reconciliation_required'])
    def test_typed_notify_denial_cannot_be_substituted_by_claim_ownership(self):
        self.f.reject_gate=True;r=self.f.run()
        self.assertEqual(self.f.sender_calls,0);self.assertEqual(self.f.completions,[])
        self.assertTrue(r['reconciliation_required'])
    def test_fresh_remaining_and_guard_after_source_authorization_before_send(self):
        for action in (lambda f:setattr(f.guard,'seconds',19),lambda f:setattr(f.guard,'allowed',False)):
            f=Fixture();f.after_gate=lambda:action(f);r=f.run()
            self.assertEqual(f.sender_calls,0);self.assertEqual(f.completions,[])
            self.assertEqual(r['status'],'ceo_delivery_pre_send_held')
    def test_configured_chat_changed_after_claim_holds_before_send(self):
        self.f.after_gate=lambda:self.f.policy.update(owner_chat_id='33')
        self.assertEqual(self.f.run()['status'],'ceo_delivery_pre_send_held');self.assertEqual(self.f.sender_calls,0)
    def test_unknown_completion_never_counts_canonical_sent_or_reposts(self):
        self.f.complete_response=ConnectionError('synthetic ACK loss');r=self.f.run()
        self.assertEqual(self.f.sender_calls,1);self.assertEqual(r['counts']['sent_count'],0)
        self.assertTrue(r['provider_receipt_observed']);self.assertTrue(r['reconciliation_required'])
    def test_completion_http_success_with_wrong_terminal_is_not_success(self):
        self.f.complete_response=({'success':True,'status':'ceo_failed','uncertain':False,'automatic_resend_allowed':True},200)
        r=self.f.run();self.assertEqual(r['status'],'ceo_delivery_completion_unknown');self.assertEqual(self.f.sender_calls,1)
    def test_claim_error_or_multiple_items_never_retries_or_sends(self):
        for response in (({'success':False,'status':'private_ceo_claim_failed','items':[]},503),
            ({'success':True,'status':'private_ceo_claimed','items':[self.f.item,self.f.item]},200)):
            f=Fixture();f.claim_response=response;r=f.run()
            self.assertEqual(f.calls.count('claim'),1);self.assertEqual(f.sender_calls,0);self.assertTrue(r['reconciliation_required'])

if __name__=='__main__':unittest.main(verbosity=2)
