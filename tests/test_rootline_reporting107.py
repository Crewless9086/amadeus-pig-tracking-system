"""Historical delivery compatibility without history mutation or replay authorization."""
import copy,hashlib,json,unittest
from datetime import datetime,timezone,timedelta
import pytest
from modules.oom_sakkie import rootline_reassessment_store as store
classify=store._classify_delivery_history
CURRENT='2026-12-05'; OWNER='test-owner'; CHAT='test-chat'; GENERATION='ABCDEF0123456789'

def packet(seed='seed', *, explicit=None, result_day='2026-08-07', state='pending'):
 material=hashlib.sha256(seed.encode()).hexdigest()
 identity='OOM-ROOTLINE-REASSESS-'+hashlib.sha256(f'{OWNER}|{CHAT}|{material}'.encode()).hexdigest()[:24].upper()
 body={'identity':identity,'owner_user_id':OWNER,'chat_id':CHAT,'material_digest':material,'delivery_state':state}
 if state=='pending':body.update(answer='synthetic historical answer',result_id='ROOTLINE-RESULT-'+result_day.replace('-','')+'-'+GENERATION,evidence_generation=GENERATION)
 event=identity if state=='pending' else identity+'-MARK_'+state.upper()
 body['event_id']=event
 if explicit is not None:body['operating_date']=explicit
 return [event,'2026-08-07T12:00:00+00:00',identity,body]

def evaluate(rows):return classify(rows,owner=OWNER,chat=CHAT,operating_date=CURRENT,complete=True)

def unknown(test,rows):
 result=evaluate(rows);test.assertFalse(result['complete']);test.assertEqual(result['status'],'scope_proof_unproven');test.assertGreater(result['relevant_unresolved_rows'],0);return result

class CompatibilityTests(unittest.TestCase):
 def test_proven_legacy_pending_retained_as_historical_unknown_delivery(self):
  result=evaluate([packet()]);self.assertEqual(result['historical_unresolved_identities'],1);self.assertEqual(result['global_unresolved_rows'],1);self.assertFalse(result['diagnostics'][0]['delivery_verified'])
 def test_ambiguous_sibling_inherits_only_exact_group_date(self):
  result=evaluate([packet(),packet(state='ambiguous')]);self.assertTrue(result['complete']);self.assertEqual(result['global_unresolved_rows'],2);self.assertEqual(result['diagnostics'][0]['delivery_state'],'ambiguous')
 def test_sparse_ambiguous_without_anchor_unknown(self):unknown(self,[packet(state='ambiguous')])
 def test_legacy_result_without_answer_not_anchor(self):
  row=packet();row[3].pop('answer');unknown(self,[row])
 def test_generation_mismatch_unknown(self):
  row=packet();row[3]['evidence_generation']='0'*16;unknown(self,[row])
 def test_missing_generation_unknown(self):
  row=packet();row[3].pop('evidence_generation');unknown(self,[row])
 def test_result_prefix_lookalike_unknown(self):
  row=packet();row[3]['result_id']='NOT-'+row[3]['result_id'];unknown(self,[row])
 def test_result_invalid_calendar_unknown(self):
  row=packet();row[3]['result_id']='ROOTLINE-RESULT-20260230-'+GENERATION;unknown(self,[row])
 def test_result_lowercase_suffix_unknown(self):
  row=packet();row[3]['result_id']=row[3]['result_id'].lower();unknown(self,[row])
 def test_unavailable_suffix_unknown(self):
  row=packet();row[3]['result_id']='ROOTLINE-RESULT-20260807-UNAVAILABLE';unknown(self,[row])
 def test_legacy_identity_material_hash_mismatch_unknown(self):
  row=packet();row[3]['material_digest']='f'*64;unknown(self,[row])
 def test_newer_ingestion_does_not_change_operating_day(self):
  row=packet();row[1]='2026-12-05T12:00:00+00:00';self.assertEqual(evaluate([row])['historical_unresolved_identities'],1)
 def test_old_ingestion_does_not_hide_current_result(self):
  row=packet(result_day=CURRENT);self.assertEqual(evaluate([row])['relevant_unresolved_rows'],1)
 def test_current_explicit_date_retained(self):
  row=packet(explicit=CURRENT,result_day=CURRENT);result=evaluate([row]);self.assertEqual(result['relevant_unresolved_rows'],1);self.assertTrue(result['complete'])
 def test_current_ambiguous_retained_for_existing_delivery_hold(self):
  result=evaluate([packet(explicit=CURRENT,result_day=CURRENT),packet(explicit=CURRENT,state='ambiguous')]);self.assertEqual(result['diagnostics'][0]['delivery_state'],'ambiguous');self.assertEqual(result['relevant_unresolved_rows'],2)
 def test_future_result_not_ignored(self):unknown(self,[packet(result_day='2026-12-06')])
 def test_malformed_explicit_date_unknown(self):
  row=packet(explicit='2026-02-30');unknown(self,[row])
 def test_numeric_explicit_date_unknown(self):
  row=packet();row[3]['operating_date']=20260807;unknown(self,[row])
 def test_result_explicit_date_conflict_unknown(self):unknown(self,[packet(explicit=CURRENT)])
 def test_different_same_identity_sibling_date_unknown(self):unknown(self,[packet(),packet(explicit=CURRENT,state='ambiguous')])
 def test_ambiguous_sibling_missing_material_unknown(self):
  sibling=packet(state='ambiguous');sibling[3].pop('material_digest');unknown(self,[packet(),sibling])
 def test_ambiguous_sibling_different_material_unknown(self):
  sibling=packet(state='ambiguous');sibling[3]['material_digest']='f'*64;unknown(self,[packet(),sibling])
 def test_delivered_wildcard_cannot_hide_known_date_conflict(self):
  proof=packet(state='delivered',explicit=CURRENT);proof[3]['provider_message_id']='synthetic-provider';result=unknown(self,[packet(),proof]);self.assertEqual(result['global_unresolved_rows'],0)
 def test_nonstring_receipt_does_not_close_packet(self):
  proof=packet(state='delivered');proof[3]['provider_message_id']=123;self.assertEqual(evaluate([packet(),proof])['global_unresolved_rows'],1)
 def test_valid_same_day_receipt_preserves_original_closure(self):
  proof=packet(state='delivered',explicit='2026-08-07');proof[3]['provider_message_id']='synthetic-provider';result=evaluate([packet(),proof]);self.assertEqual(result['global_unresolved_rows'],0);self.assertEqual(result['relevant_unresolved_rows'],0)
 def test_unbound_recipient_raises(self):
  row=packet();row[3]['chat_id']='wrong'
  with self.assertRaisesRegex(ValueError,'unbound'):evaluate([row])
 def test_unbound_envelope_raises(self):
  row=packet();row[2]='wrong'
  with self.assertRaisesRegex(ValueError,'unbound'):evaluate([row])
 def test_duplicate_event_is_not_silently_deduplicated(self):
  row=packet()
  with self.assertRaisesRegex(ValueError,'unbound'):evaluate([row,copy.deepcopy(row)])
 def test_event_id_mismatch_raises(self):
  row=packet();row[3]['event_id']='wrong'
  with self.assertRaisesRegex(ValueError,'unbound'):evaluate([row])
 def test_incomplete_history_never_scoped_complete(self):
  with self.assertRaises(ValueError):classify([packet()],owner=OWNER,chat=CHAT,operating_date=CURRENT,complete=False)
 def test_limit_cannot_be_raised(self):
  with self.assertRaises(ValueError):classify([packet()],owner=OWNER,chat=CHAT,operating_date=CURRENT,complete=True,limit=101)
 def test_101_current_rows_preserve_overflow(self):
  result=evaluate([packet(str(i),explicit=CURRENT,result_day=CURRENT) for i in range(101)]);self.assertTrue(result['relevant_overflow']);self.assertFalse(result['complete']);self.assertEqual(result['relevant_rows'],[])
 def test_225_older_plus100_current_scoped_guard(self):
  result=evaluate([packet('old'+str(i)) for i in range(225)]+[packet('new'+str(i),explicit=CURRENT,result_day=CURRENT) for i in range(100)])
  self.assertEqual(result['global_unresolved_rows'],325);self.assertEqual(result['relevant_unresolved_rows'],100);self.assertTrue(result['complete']);self.assertFalse(result['relevant_overflow'])
 def test_unknown_same_identity_state_blocks(self):
  row=packet(state='observation_only');unknown(self,[packet(),row])
 def test_permutation_cannot_hide_old_ambiguity(self):
  rows=[packet(),packet(state='ambiguous')];self.assertEqual(evaluate(rows)['diagnostics'],evaluate(list(reversed(rows)))['diagnostics'])



@pytest.mark.parametrize('kind',['daily','dated_material','dated_result','notice105'])
def test_source_proven_explicit_identity_contract(kind):
 row=packet(explicit='2026-08-07');body=row[3];day=body['operating_date']
 if kind=='daily':
  identity=f"OOM-ROOTLINE-DAILY-{OWNER}-{day.replace('-','')}"
  body.update(contract_version='oom_sakkie_rootline_daily_presentation.v1',attempt_count=1)
  body.pop('result_id');body.pop('evidence_generation')
 else:
  if kind=='dated_material':parts=[OWNER,CHAT,day,body['material_digest']]
  elif kind=='dated_result':parts=[OWNER,CHAT,day,body['material_digest'],body['result_id'],body['evidence_generation']]
  else:
   body.update(owner_schedule_version='rootline_owner_schedule.v1',owner_plan_fingerprint_version='rootline_owner_plan_semantics.v4',language='en',notification_kind='plan',control_check_state='confirmed',owner_schedule_fingerprint='a'*64,confirmed_predecessor_identity='')
   parts=['notice105',OWNER,CHAT,day,'en','plan','a'*64,'confirmed','']
  identity='OOM-ROOTLINE-REASSESS-'+hashlib.sha256('|'.join(parts).encode()).hexdigest()[:24].upper()
 row[0]=row[2]=body['identity']=body['event_id']=identity
 assert evaluate([row])['historical_unresolved_identities']==1
 body['material_digest']='bad'
 assert not evaluate([row])['complete']

@pytest.mark.parametrize('missing',['answer','material_digest','result_id','evidence_generation'])
def test_explicit_old_date_does_not_replace_strong_anchor(missing):
 row=packet(explicit='2026-08-07');row[3].pop(missing)
 assert not evaluate([row])['complete']

@pytest.mark.parametrize('receipt_offset,late_ambiguity,closed',[(0,False,False),(1,False,True),(1,True,False)])
def test_confirmed_closure_requires_strict_order_and_no_later_ambiguity(receipt_offset,late_ambiguity,closed):
 pending=packet();receipt=packet(state='delivered');receipt[3]['provider_message_id']='receipt'
 stamp=datetime.fromisoformat(pending[1]);receipt[1]=(stamp+timedelta(seconds=receipt_offset)).isoformat();rows=[pending,receipt]
 if late_ambiguity:
  ambiguous=packet(state='ambiguous');ambiguous[1]=(stamp+timedelta(seconds=2)).isoformat();rows.append(ambiguous)
 result=evaluate(rows)
 assert (result['relevant_unresolved_rows']==0 and result['historical_unresolved_identities']==0)==closed

class HistoryCursor:
 def __init__(self,rows):self.rows=rows;self.calls=[]
 def execute(self,sql,params):self.calls.append((sql,params))
 def fetchall(self):return self.rows

def historical_rows(count=12,visible_bytes=100):
 stamp=datetime(2026,8,7,tzinfo=timezone.utc)
 return [({'answer':'synthetic'} if i<10 else None,f'event-{i:02d}',stamp-timedelta(seconds=i),hashlib.sha256(str(i).encode()).hexdigest(),visible_bytes) for i in range(count)]

def group_proof(rows):
 return {'expected_history':{'identity':'history','events':[[r[1],r[2].isoformat(),r[3]] for r in rows]}}

def test_historical_exemption_binds_full_group_and_transfers_latest_ten_only():
 rows=historical_rows();cursor=HistoryCursor(rows)
 assert len(store._load_expected_identity_history(cursor,'history',group_proof(rows)))==10
 assert cursor.calls[0][1]==(store.EVENT_SOURCE,'history',13,4*1024*1024)

@pytest.mark.parametrize('change',['fresh','backdated','equal_time','mutated_anchor','missing'])
def test_historical_exemption_rejects_any_changed_group(change):
 rows=historical_rows();proof=group_proof(rows);changed=copy.deepcopy(rows)
 if change=='missing':changed.pop()
 elif change=='mutated_anchor':changed[-1]=(*changed[-1][:3],'f'*64,100)
 else:
  event=list(rows[0]);event[1]='new';event[2]+=timedelta(seconds=1 if change=='fresh' else -100 if change=='backdated' else 0);changed.append(tuple(event));changed.sort(key=lambda row:(row[2],row[1]),reverse=True)
 with pytest.raises(RuntimeError,match='historical_identity_changed'):
  store._load_expected_identity_history(HistoryCursor(changed),'history',proof)

@pytest.mark.parametrize('visible_bytes,allowed',[(4*1024*1024,True),(4*1024*1024+1,False)])
def test_historical_body_transfer_byte_boundary(visible_bytes,allowed):
 rows=historical_rows(visible_bytes=visible_bytes)
 if allowed:assert len(store._load_expected_identity_history(HistoryCursor(rows),'history',group_proof(rows)))==10
 else:
  with pytest.raises(RuntimeError,match='historical_body_bytes_exceeded'):store._load_expected_identity_history(HistoryCursor(rows),'history',group_proof(rows))
