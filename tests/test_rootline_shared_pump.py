from copy import deepcopy
from datetime import timedelta
import importlib
import pytest
from tests.test_rootline_managed_devices_runtime import NOW, Store, Transport, evidence, canonical, injection_evidence
from modules.telemetry import rootline_managed_devices_runtime as runtime
from modules.telemetry import rootline_command_acceptance as ca
from tests.test_rootline_mixer_reservations import chain, event
store_module = importlib.import_module('modules.telemetry.rootline_irrigation_execution_store')


def test_bounded_no_send_off_reused_but_fresh_evidence_and_next_tick_recover(monkeypatch):
    store = Store()
    active = {'execution_id':'BOREHOLE', 'state':'Active', 'device_id':'1002851416',
        'channel':1,'primary_stop_deadline':(NOW-timedelta(seconds=1)).isoformat()}
    store.active_borehole = active
    off = [{'attempt':20,'shutdown_attempt_claimed_at':NOW.isoformat(),
        'outcome':{'status':'controller_not_sent','provider_command_attempted':False}}]
    owner = [None]
    calls=[]
    def read(action,payload):
        if action=='load_borehole_shutdown_history': return deepcopy(off)
        if action=='load_owner_control_stop': return owner[0]
        return store(action,payload)
    def advance(**kwargs):
        calls.append(kwargs)
        return {'status':'borehole_off_command_unknown','success':False,'effects_unknown':True,'hardware_commands':0}
    monkeypatch.setattr(runtime,'advance_borehole_execution',advance)
    marker={}
    def supervise(at=NOW):
        return runtime._supervise_owned_devices_unbounded(store=read,transport=Transport(),
            energy_reader=None,borehole_safety_reader=None,clock=lambda:at,
            previous_borehole=None,previous_due_auxiliaries=(),attempted_borehole_stops=marker)
    first=supervise()
    active.update(state='Intervention',event_id='NEW-CONTAINMENT')
    second=supervise()
    assert len(calls)==1
    assert first['outcomes'][0]['effects_unknown']
    assert second['active_borehole']==active and second['outcomes']==[]
    # Fresh receipt or owner stop cannot be hidden by the per-tick marker.
    off.append({'action':'claim_borehole_off_attempt','attempt':21,'shutdown_attempt_claimed_at':NOW.isoformat()})
    supervise(); assert len(calls)==2
    owner[0]={'request_id':'STOP','change':{'kind':'stop','changes':{'execution_id':'BOREHOLE'}}}
    supervise(); assert len(calls)==3
    supervise(NOW+timedelta(minutes=5)); assert len(calls)==4
    marker.clear()  # A new genuine scheduler invocation owns a fresh assessment.
    supervise(); assert len(calls)==5


@pytest.mark.parametrize('changed',['identity','manual','read_failure'])
def test_off_reuse_never_hides_changed_obligation(changed):
    active={'execution_id':'one','state':'Active'}
    prior={'one':{'execution':runtime._borehole_stop_identity(active),'off_rows':[],'owner_stop':None}}
    if changed=='identity': active['execution_id']='two'
    if changed=='manual': active['manual_off_active']=True
    def read(action,payload):
        if changed=='read_failure': raise RuntimeError('unavailable')
        return [] if action=='load_borehole_shutdown_history' else None
    assert not runtime._same_borehole_stop_checked(active,prior,store=read,now=NOW)


@pytest.mark.parametrize('first',['FERTILIZER-MIXER-CH2','FERTILIZER-INJECTION-CH1'])
def test_active_shared_pump_counterpart_blocks_new_start(first,monkeypatch):
    packet=evidence() if first.endswith('CH1') else injection_evidence()
    active={'auxiliary_device_id':first,'execution_id':'OWNED','state':'Active',
        'primary_stop_deadline':(NOW+timedelta(minutes=20)).isoformat()}
    monkeypatch.setattr(runtime,'_supervise_owned_devices',lambda **kw:{'outcomes':[],
        'active_aux':[active],'active_borehole':None,'observed_borehole':None,
        'auxiliary_inventory_proven':True,'borehole_inventory_proven':True,'due_auxiliaries':[]})
    monkeypatch.setattr(runtime,'advance_auxiliary_execution',lambda **kw:pytest.fail('counterpart start'))
    result=runtime._run_rootline_managed_device_cycle(evidence=packet,transport=Transport(),store=Store(),
        environ={'ROOTLINE_FERTILIZER_MIXING_ENABLED':'true','ROOTLINE_FERTILIZER_INJECTION_ENABLED':'true'},
        canonical_loader=canonical,clock=lambda:NOW)
    assert result['auxiliary_admission_rejections'][0]['reason']=='shared_fertilizer_pump_busy'


class Cursor:
    def __init__(self,rows): self.rows=rows
    def execute(self,*args): pass
    def fetchall(self): return [(r,) for r in self.rows]


@pytest.mark.parametrize('defect',['open','unknown_off','queue_only','manual','missing_outcome','good'])
def test_counterpart_only_released_by_proven_off(defect,monkeypatch):
    rows=chain(at=NOW-timedelta(minutes=15))
    if defect=='open': rows=rows[:4]
    elif defect=='unknown_off': rows[-1]['command_off_receipt']['accepted_unambiguous']=False
    elif defect=='queue_only':
        receipt=rows[-1]['command_off_receipt'];receipt.pop('controller_acceptance')
        receipt['receipt_sha256']=ca.digest({k:v for k,v in receipt.items() if k!='receipt_sha256'})
    elif defect=='manual': rows[-1]['manual_off_active']=True
    elif defect=='missing_outcome': rows.pop(-2)
    monkeypatch.setattr(store_module,'_auxiliary_containment_state',lambda *a:{'contained':False})
    assert store_module._shared_fertilizer_pump_busy(Cursor(rows),
        {'auxiliary_device_id':'FERTILIZER-INJECTION-CH1'}) is (defect!='good')


@pytest.mark.parametrize('action',['claim_auxiliary_before_on','claim_auxiliary_dispatch','mark_auxiliary_active','record_auxiliary_on_outcome'])
def test_old_terminal_cannot_release_later_counterpart_obligation(action,monkeypatch):
    rows=chain(at=NOW-timedelta(minutes=15))
    rows.append(deepcopy(next(row for row in rows if row['action']==action)))
    monkeypatch.setattr(store_module,'_auxiliary_containment_state',lambda *a:{'contained':False})
    assert store_module._shared_fertilizer_pump_busy(Cursor(rows),{'auxiliary_device_id':'FERTILIZER-INJECTION-CH1'})


def test_legacy_full_mixer_closure_keeps_its_existing_contract(monkeypatch):
    rows=chain(at=NOW-timedelta(minutes=15))
    for row in rows:
        row.pop('controller_acceptance_required',None)
        for key in ('on_outcome','outcome','command_on_receipt','command_off_receipt'):
            receipt=row.get(key)
            if isinstance(receipt,dict):
                receipt.pop('controller_acceptance',None)
                receipt['receipt_sha256']=ca.digest({k:v for k,v in receipt.items() if k!='receipt_sha256'})
    rows=[event(row['action'],{k:v for k,v in row.items() if k not in {'action','event_id'}}) for row in rows]
    monkeypatch.setattr(store_module,'_auxiliary_containment_state',lambda *a:{'contained':False})
    assert not store_module._shared_fertilizer_pump_busy(Cursor(rows),{'auxiliary_device_id':'FERTILIZER-INJECTION-CH1'})



def test_observed_starvation_costs_leave_start_window_and_shared_pump_fences(monkeypatch):
    from modules.telemetry import rootline_cycle_budget as budget
    # Frozen Dec1 10h31 stages: 14.606s remained; repeated facts/conditions/OFF
    # consumed 3.098+4.377+14.607s. Targeted read samples are 1.156s/0.484s;
    # charge an additional 0.25s connection allowance to each new read.
    elapsed=[140-14.606-2*(3.098+4.377+14.607)]
    monkeypatch.setattr(budget.time,'monotonic',lambda:elapsed[0])
    active={'execution_id':'PENDING-20','state':'Active','device_id':'1002851416','channel':1,
        'contract_version':'rootline_borehole_runtime_eligibility.v5','stop_mode':'conditions',
        'device_key':'ewelink:ewelink_owner_account:1002851416:1',
        'auxiliary_device_id':'BOREHOLE-1-MINI-R4-CH1','native_fail_stop_seconds':0}
    rows=[{'action':'record_borehole_off_outcome','attempt':20,
        'shutdown_attempt_claimed_at':NOW.isoformat(),
        'outcome':{'status':'controller_not_sent','provider_command_attempted':False}}]
    def read(action,payload):
        if action=='load_active_auxiliaries': return []
        if action=='load_active_borehole': return active
        if action=='load_borehole_shutdown_history': elapsed[0]+=1.156+0.25; return deepcopy(rows)
        if action=='load_owner_control_stop': elapsed[0]+=0.484+0.25; return None
        raise AssertionError(action)
    def facts(value):
        elapsed[0]+=3.098
        return {'failed':False,'values':{'energy':{'continuous_borehole_fresh':True,
            'continuous_borehole_eligible':False},'protection':{'safe':True},'owner_stop':None}}
    def conditions(**kwargs): elapsed[0]+=4.377; return {'success':True,'stop_required':False}
    calls=[]
    def advance(**kwargs):
        elapsed[0]+=14.607;calls.append('bounded-off')
        return {'status':'borehole_off_command_unknown','success':False,'effects_unknown':True,'hardware_commands':0}
    monkeypatch.setattr(runtime,'advance_borehole_execution',advance)
    marker={}
    with budget.cycle_budget(deadline=140):
        for _ in range(2):
            runtime._supervise_owned_devices_unbounded(store=read,transport=Transport(),energy_reader=lambda:{},
                borehole_safety_reader=None,clock=lambda:NOW+timedelta(seconds=elapsed[0]),
                previous_borehole=None,previous_due_auxiliaries=(),borehole_facts_reader=facts,
                borehole_conditions_reader=conditions,attempted_borehole_stops=marker)
        assert calls==['bounded-off']
        assert budget.on_start_window_available()
        assert budget.remaining_seconds()==pytest.approx(33.142)
        claimed_at=elapsed[0]
        # Charge worst measured counterpart guard at all three actual lock
        # fences, plus connection allowance: claim and both dispatch phases.
        for _ in range(3): elapsed[0]+=2.906+0.25
        assert elapsed[0]-claimed_at < budget.ON_START_WINDOW_SECONDS
        assert budget.remaining_seconds()>0


@pytest.mark.parametrize('row',[{}, {'action':None,'execution_id':'x'},
    {'action':['claim_auxiliary_before_on'],'execution_id':'x'},
    {'action':'claim_auxiliary_before_on','execution_id':None}])
def test_malformed_counterpart_inventory_cannot_be_idle(row,monkeypatch):
    monkeypatch.setattr(store_module,'_auxiliary_containment_state',lambda *a:{'contained':False})
    assert store_module._shared_fertilizer_pump_busy(Cursor([row]),{'auxiliary_device_id':'FERTILIZER-INJECTION-CH1'})


@pytest.mark.parametrize('defect',[None,'missing_off','false_shutdown','wrong_identity',
    'later_on','manual','command_mode','conflicting_evidence','missing_claim'])
def test_captured_physical_hold_uses_existing_closure_contract(defect,monkeypatch):
    from tests.test_rootline_auxiliary_shutdown_history import history
    rows=history()
    held=next(row for row in rows if row.get('action')=='contain_auxiliary_device')
    identity=held['execution_id']
    if defect=='missing_off': rows=[row for row in rows if not (row.get('execution_id')==identity and row.get('action')=='record_auxiliary_off_outcome')]
    elif defect=='false_shutdown': held['shutdown_verified']=False
    elif defect=='wrong_identity': held['device_id']='other'
    elif defect=='later_on': rows.append({'action':'record_auxiliary_on_outcome','execution_id':identity})
    elif defect=='manual': held['manual_off_active']=True
    elif defect=='command_mode': held['acceptance_mode']=ca.MODE
    elif defect=='conflicting_evidence': rows.append({**deepcopy(held),'execution_id':'OTHER'})
    elif defect=='missing_claim': rows=[row for row in rows if not (row.get('execution_id')==identity and row.get('action')=='claim_auxiliary_before_on')]
    monkeypatch.setattr(store_module,'_auxiliary_containment_state',lambda *a:{'contained':True,'evidence':held})
    assert store_module._shared_fertilizer_pump_busy(Cursor(rows),{'auxiliary_device_id':'FERTILIZER-INJECTION-CH1'}) is (defect is not None)


@pytest.mark.parametrize('defect',[None,'pending','forged','older_report','retained','physical_claim','old_queue'])
def test_shared_pump_reported_off_requires_typed_fresh_confirmation(defect,monkeypatch):
    rows=chain(at=NOW-timedelta(minutes=15))
    off=rows[-1]['command_off_receipt']
    off.pop('controller_acceptance')
    at=off['command_attempted_at']
    off['confirmation_scope']='ha_service_and_addon_report'
    proof={'version':'rootline_ha_reported_command.v1','accepted':True,'status':'ha_report_confirmed',
        'service_command_attempted':True,'confirmation_scope':'ha_service_and_addon_report',
        'physical_state_proof':False,'mqtt_retained':False,'device_id':off['device_id'],
        'channel':off['channel'],'state':'OFF','attempt_id':off['idempotency_key'],
        'entity_id':off['entity_id'],'topic':'cube2ha/switch/100204d497/toggle_2/state',
        'report_digest':'a'*64,'issued_at':at,'expires_at':(ca.moment(at)+timedelta(seconds=30)).isoformat(),
        'consumed_at':at,'service_started_at':at,'service_completed_at':at,'reported_at':at}
    off['reported_confirmation']=proof
    if defect=='pending': proof['accepted']=False
    elif defect=='forged': proof['attempt_id']='OTHER:OFF:1'
    elif defect=='older_report': proof['reported_at']=(ca.moment(at)-timedelta(seconds=1)).isoformat()
    elif defect=='retained': proof['mqtt_retained']=True
    elif defect=='physical_claim': proof['physical_state_proof']=True
    elif defect=='old_queue': off.pop('reported_confirmation')
    off['receipt_sha256']=ca.digest({k:v for k,v in off.items() if k!='receipt_sha256'})
    rows[-2]['outcome']=deepcopy(off)
    rows=[event(row['action'],{k:v for k,v in row.items() if k not in {'action','event_id'}}) for row in rows]
    monkeypatch.setattr(store_module,'_auxiliary_containment_state',lambda *a:{'contained':False})
    assert store_module._shared_fertilizer_pump_busy(Cursor(rows),{'auxiliary_device_id':'FERTILIZER-INJECTION-CH1'}) is (defect is not None)
    assert not ca.controller_accepted(off,rows[0],'OFF')


@pytest.mark.parametrize('proof_kind', ['native', 'reported'])
@pytest.mark.parametrize('defect', [None, 'unknown', 'retained', 'stale', 'mismatch',
    'missing_outcome', 'later_hold', 'later_obligation', 'replayed_terminal', 'old_off_claim', 'wrong_attempt', 'physical_terminal'])
def test_interrupted_mixer_hold_released_only_by_later_strict_off(proof_kind, defect, monkeypatch):
    # Dec1 ECFC startup: ON not dispatched, OFF1 unknown, containment,
    # then OFF2 confirmed and interrupted-start terminal. No mixing credit.
    from tests.test_rootline_command_mode import receipt
    identity = 'ROOTLINE-AUX-EXECUTION-ECFCB4282E62EF3374CD11F9'
    at = NOW-timedelta(minutes=15)
    claim = chain(at=at, identity=identity)[0]
    no_send = {'status':'home_assistant_command_not_sent',
        'provider_command_attempted':False, 'accepted_unambiguous':False}
    held = {**claim, 'action':'contain_auxiliary_device',
        'reason':'off_command_failed_or_unknown', 'on_not_dispatched':True}
    off = receipt(claim, 'OFF', at=at+timedelta(minutes=7), attempt=2)
    if proof_kind == 'reported':
        off.pop('controller_acceptance')
        stamp = off['command_attempted_at']
        off['confirmation_scope'] = 'ha_service_and_addon_report'
        off['reported_confirmation'] = {
            'version':'rootline_ha_reported_command.v1', 'accepted':True,
            'status':'ha_report_confirmed', 'service_command_attempted':True,
            'confirmation_scope':'ha_service_and_addon_report',
            'physical_state_proof':False, 'mqtt_retained':False,
            'device_id':off['device_id'], 'channel':off['channel'], 'state':'OFF',
            'attempt_id':off['idempotency_key'], 'entity_id':off['entity_id'],
            'topic':'cube2ha/switch/100204d497/toggle_2/state', 'report_digest':'a'*64,
            'issued_at':stamp, 'expires_at':(ca.moment(stamp)+timedelta(seconds=30)).isoformat(),
            'consumed_at':stamp, 'service_started_at':stamp,
            'service_completed_at':stamp, 'reported_at':stamp}
    off['receipt_sha256'] = ca.digest({k:v for k,v in off.items() if k!='receipt_sha256'})
    terminal = ca.terminal(claim, off, now=at+timedelta(minutes=7),
        reason='interrupted_start_or_invalid_deadline')
    terminal.update(on_not_dispatched=True)
    if defect == 'unknown': off['accepted_unambiguous'] = False
    if defect == 'retained':
        if proof_kind == 'reported': off['reported_confirmation']['mqtt_retained'] = True
        else: off['controller_acceptance']['accepted'] = False
    if defect == 'stale':
        key = 'reported_confirmation' if proof_kind == 'reported' else 'controller_acceptance'
        field = 'reported_at' if proof_kind == 'reported' else 'responded_at'
        off[key][field] = (at-timedelta(seconds=1)).isoformat()
    off['receipt_sha256'] = ca.digest({k:v for k,v in off.items() if k!='receipt_sha256'})
    terminal['command_off_receipt'] = deepcopy(off)
    rows = [claim, event('claim_auxiliary_dispatch', claim),
        event('record_auxiliary_on_outcome', {**claim, 'on_outcome':no_send}),
        event('claim_auxiliary_off_attempt', {'execution_id':identity, 'attempt':1}),
        event('contain_auxiliary_device', held),
        event('claim_auxiliary_off_attempt', {'execution_id':identity, 'attempt':2}),
        event('record_auxiliary_off_outcome', {'execution_id':identity, 'attempt':2, 'outcome':off}),
        event('record_auxiliary_completed', terminal)]
    if defect == 'mismatch': rows[-1]['channel'] = 1
    if defect == 'missing_outcome': rows.pop(-2)
    if defect == 'later_hold': rows.append(deepcopy(rows[4]))
    if defect == 'replayed_terminal': rows.insert(-1, deepcopy(rows[4]))
    if defect == 'old_off_claim': rows[4], rows[5] = rows[5], rows[4]
    if defect == 'wrong_attempt': rows[5]['attempt'] = rows[6]['attempt'] = 3
    if defect == 'later_obligation': rows.append(event('claim_auxiliary_off_attempt',
        {'execution_id':identity, 'attempt':3}))
    if defect == 'physical_terminal':
        rows[-1].pop('acceptance_mode', None)
        rows[-1].pop('controller_acceptance_required', None)
        rows[-1]['shutdown_verified'] = True
    monkeypatch.setattr(store_module, '_auxiliary_containment_state',
        lambda *a: {'contained':True, 'evidence':held})
    assert store_module._shared_fertilizer_pump_busy(Cursor(rows),
        {'auxiliary_device_id':'FERTILIZER-INJECTION-CH1'}) is (defect is not None)
