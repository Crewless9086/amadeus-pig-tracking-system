"""Owned OFF timing on the real coordinator; no provider or database access."""
from copy import deepcopy
from datetime import timedelta
import pytest
from tests.test_rootline_command_mode import Store, receipt, NOW, ENV
from modules.telemetry import rootline_managed_devices_runtime as managed
from modules.telemetry import rootline_irrigation_coordinator as coordinator
from modules.telemetry.rootline_cycle_budget import cycle_budget

class Rig:
    def __init__(self, mixer=True, seconds=79):
        self.now=NOW;self.waits=[];self.calls=[];self.reads=[];self.store0=Store()
        self.identity='FERTILIZER-MIXER-CH2' if mixer else 'FERTILIZER-INJECTION-CH1'
        self.active=dict(execution_id='TIMING98',auxiliary_device_id=self.identity,
            device_id='100204d497',channel=2 if mixer else 1,
            device_type='fertilizer_mixer' if mixer else 'fertilizer_injection_valve',
            acceptance_mode='command_accepted',stop_mode='scheduled',state='Active',
            claimed_at=NOW.isoformat(),primary_stop_deadline=(NOW+timedelta(seconds=seconds)).isoformat(),
            maximum_duration_seconds=seconds,on_attempts=1,off_attempts=0)
        self.active['command_on_receipt']=receipt(self.active,'ON',at=NOW)
        self.store0.auxiliary[self.identity]=deepcopy(self.active)
        self.parent=None;self.borehole=None;self.other=[];self.bad_parent=False
    def clock(self):return self.now
    def wait(self,seconds):self.waits.append(seconds);self.now+=timedelta(seconds=seconds)
    def store(self,action,body):
        self.reads.append(action)
        if action=='load_active':
            if self.bad_parent:raise RuntimeError('parent unavailable')
            return self.parent
        if action=='load_active_auxiliaries':return list(self.store0.auxiliary.values())+self.other
        if action=='load_active_borehole':return self.borehole
        return self.store0(action,body)
    def set_state(self,**kwargs):
        assert kwargs['state']=='OFF';self.calls.append(self.now)
        return receipt(self.active,'OFF',at=self.now,attempt=int(kwargs['idempotency_key'].split(':')[-1]))
    def finish(self,**kwargs):
        return managed._finish_injector_deadline(store=self.store,transport=self,clock=self.clock,
            wait=self.wait,active=deepcopy(self.active),auxiliary_device_id=self.identity,
            horizon_seconds=120,verify_parent=True,**kwargs)

@pytest.mark.parametrize('mixer',[False,True])
def test_due_off_preserves_injector_parent_loss_accounting(mixer):
    rig=Rig(mixer);rig.now+=timedelta(seconds=79);rig.bad_parent=True
    result=managed.supervise_owned_injector(store=rig.store,transport=rig,clock=rig.clock,deadline_wait=rig.wait)
    assert result['short_auxiliary_handled'] and len(rig.calls)==1
    assert 'load_active_borehole' not in rig.reads
    if mixer:
        assert 'load_active' not in rig.reads
    else:
        assert 'load_active' in rig.reads
        terminal=next(r for r in rig.store0.rows if r['action']=='record_auxiliary_completed')
        assert terminal['reason']=='irrigation_parent_lost'
        assert terminal['command_program_completed'] is False
    managed.supervise_owned_injector(store=rig.store,transport=rig,clock=rig.clock,deadline_wait=rig.wait)
    assert len(rig.calls)==1

def test_not_due_injector_parent_loss_still_stops():
    rig=Rig(False);rig.bad_parent=True
    result=coordinator.advance_auxiliary_execution(eligibility={},store=rig.store,transport=rig,
        now=rig.now,clock=rig.clock,auxiliary_device_id=rig.identity)
    assert len(rig.calls)==1 and result['execution']['reason']=='irrigation_parent_lost'

def test_short_mixer_same_call_stops_at_target(monkeypatch):
    rig=Rig()
    monkeypatch.setattr(managed,'_run_rootline_managed_device_cycle',lambda **kw:{'status':'auxiliary_on_command_accepted','execution':deepcopy(rig.active),'hardware_commands':1})
    result=managed.run_rootline_managed_device_cycle(store=rig.store,transport=rig,clock=rig.clock,
        deadline_wait=rig.wait,environ=ENV)
    assert rig.waits==[79] and rig.calls==[NOW+timedelta(seconds=79)]
    terminal=next(r for r in rig.store0.rows if r['action']=='record_auxiliary_completed')
    assert terminal['command_accounted_mixing_seconds']==79
    assert terminal['maximum_duration_seconds']==79
    assert terminal['physical_outcome']=='Unknown'

@pytest.mark.parametrize('kind',['parent','borehole','auxiliary'])
def test_earlier_owned_duty_prevents_mixer_wait(kind):
    rig=Rig();other={'execution_id':'EARLIER','primary_stop_deadline':(NOW+timedelta(seconds=20)).isoformat()}
    if kind=='parent':rig.parent=other
    elif kind=='borehole':rig.borehole=other
    else:rig.other=[other]
    result=rig.finish()
    assert not rig.waits and rig.calls==[NOW]
    assert not result['execution']['command_program_completed']

def test_exhausted_budget_stops_mixer_without_wait(monkeypatch):
    rig=Rig()
    from modules.telemetry.rootline_cycle_budget import RootlineCycleDeadlineExceeded
    monkeypatch.setattr(managed,'_admit_injector_wait',lambda delay:(_ for _ in ()).throw(RootlineCycleDeadlineExceeded()))
    result=rig.finish()
    assert not rig.waits and rig.calls==[NOW]
    assert not result['execution']['command_program_completed']

def test_manual_stop_and_restart_do_not_sleep_or_duplicate():
    rig=Rig();rig.store0.auxiliary[rig.identity]['manual_off_active']=True
    result=rig.finish()
    assert not rig.waits and rig.calls==[NOW]
    assert result['execution']['reason']=='manual_isolation'
    coordinator.advance_auxiliary_execution(eligibility={},store=rig.store,transport=rig,clock=rig.clock,
        now=rig.now,auxiliary_device_id=rig.identity,expected_execution_id=rig.active['execution_id'])
    assert len(rig.calls)==1

def test_long_mixer_does_not_add_wait_or_inventory():
    rig=Rig(seconds=600)
    assert rig.finish() is None
    assert not rig.waits and not rig.calls and not rig.reads


@pytest.mark.parametrize('energy,manual,wait_expected',[(True,False,True),(False,False,False),('error',False,False),(True,True,False)])
def test_existing_mixer_supervision_preserves_energy_and_manual_order(energy,manual,wait_expected):
    rig=Rig();trace=[]
    rig.store0.auxiliary[rig.identity]['manual_off_active']=manual
    def energy_reader():
        trace.append('energy')
        if energy=='error':raise RuntimeError('unavailable')
        return {'mixing_continue_eligible':energy}
    def wait(seconds):
        assert trace==['energy']
        assert any(action=='load_owner_request' or action.startswith('load_owner') for action in rig.reads)
        rig.wait(seconds)
    result=managed._supervise_owned_devices(store=rig.store,transport=rig,
        energy_reader=energy_reader,borehole_safety_reader=None,clock=rig.clock,deadline_wait=wait)
    assert trace==['energy'] and len(rig.calls)==1
    assert bool(rig.waits) is wait_expected
    if wait_expected:assert rig.calls==[NOW+timedelta(seconds=79)]
    else:assert rig.calls==[NOW]
    assert result['outcomes'][0]['status']=='auxiliary_off_command_accepted'


def test_existing_mixer_supervision_does_not_wait_over_earlier_camp():
    rig=Rig();rig.parent={'execution_id':'EARLIER','primary_stop_deadline':(NOW+timedelta(seconds=10)).isoformat()}
    result=managed._supervise_owned_devices(store=rig.store,transport=rig,
        energy_reader=lambda:{'mixing_continue_eligible':True},borehole_safety_reader=None,
        clock=rig.clock,deadline_wait=rig.wait)
    assert rig.calls==[NOW] and not rig.waits
    assert result['outcomes'][0]['execution']['command_program_completed'] is False


@pytest.mark.parametrize('new_start',[True,False])
def test_native_mixer_does_not_enter_command_deadline_wait(monkeypatch,new_start):
    rig=Rig();rig.active.pop('acceptance_mode');rig.active.pop('command_on_receipt')
    rig.store0.auxiliary[rig.identity]=deepcopy(rig.active)
    helper_calls=[]
    def forbidden(**kwargs):
        helper_calls.append(kwargs)
        raise AssertionError('native mixer entered command wait')
    monkeypatch.setattr(managed,'_finish_injector_deadline',forbidden)
    if new_start:
        monkeypatch.setattr(managed,'_run_rootline_managed_device_cycle',lambda **kw:{'status':'auxiliary_started','execution':deepcopy(rig.active),'hardware_commands':1})
        managed.run_rootline_managed_device_cycle(store=rig.store,transport=rig,clock=rig.clock,deadline_wait=rig.wait,environ=ENV)
    else:
        monkeypatch.setattr(managed,'advance_auxiliary_execution',lambda **kw:{'status':'auxiliary_active','execution':deepcopy(rig.active)})
        managed._supervise_owned_devices(store=rig.store,transport=rig,energy_reader=lambda:{'mixing_continue_eligible':True},borehole_safety_reader=None,clock=rig.clock,deadline_wait=rig.wait)
    assert not rig.waits and not rig.calls
    assert helper_calls == []
