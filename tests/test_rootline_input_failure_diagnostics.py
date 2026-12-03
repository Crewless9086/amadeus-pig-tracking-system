"""Input refusal attribution without new reads, authority or private payloads."""
from copy import deepcopy
import json
import pytest
from modules.telemetry import rootline_execution_runtime as runtime
from modules.telemetry import rootline_water_energy_plan as plan
from modules.telemetry.rootline_failure_diagnostics import sanitize_failure, exception_failure
from modules.telemetry.rootline_irrigation_execution_store import RootlineExecutionStoreUnavailable
from modules.telemetry.rootline_bounded_read_group import RootlineReadGroupDeadlineExceeded
from tests.test_rootline_active_supervision import NOW, ExecutionStore, Transport, ScheduleStore, gateway, reports

SECRET='postgresql://private:secret@host/db SELECT private_payload'

def refuse(monkeypatch,packet=None,error=None):
    monkeypatch.setattr(runtime,'_refresh_a_irrigation_binding',lambda *a:None)
    def loader(**kwargs):
        assert kwargs['forecast_mode']=='live_only'
        if error:raise error
        return packet,'2026-11-15',NOW
    with pytest.raises(RootlineExecutionStoreUnavailable) as caught:
        runtime._current(loader,None,None,{},None,NOW)
    return caught.value

@pytest.mark.parametrize('reason,expected',[('QueryCanceled','QueryCanceled'),('RootlineConnectionDeadlineExceeded','RootlineConnectionDeadlineExceeded'),(SECRET,'UnknownError'),([], 'UnknownError'),(None,'UnknownError')])
def test_unavailable_history_retains_finite_cause_and_same_hold(monkeypatch,reason,expected):
    packet={'irrigation_history':{'status':'Unavailable','reason':reason},'database_read_failures':[]}
    exc=refuse(monkeypatch,packet);result=exception_failure(exc)
    assert exc.action=='load_canonical_irrigation_history'
    assert result['input_failures']==[{'source':'irrigation_history','cause_type':expected}]
    assert SECRET not in json.dumps(result)
    assert sanitize_failure(result)==result

def test_timeout_has_known_cause_but_no_invented_source(monkeypatch):
    error=RootlineReadGroupDeadlineExceeded(SECRET)
    exc=refuse(monkeypatch,error=error)
    assert exc.__cause__ is error
    assert exception_failure(exc)=={'error_type':'RootlineExecutionStoreUnavailable','store_action':'load_current_water_energy_evidence','cause_type':'RootlineReadGroupDeadlineExceeded'}

@pytest.mark.parametrize('legacy',[['QueryCanceled'],SECRET,{'private':SECRET},[{}]*100])
def test_legacy_or_malformed_packet_still_holds_without_leak(monkeypatch,legacy):
    exc=refuse(monkeypatch,{'irrigation_history':{'status':'Available'},'database_read_failures':legacy})
    assert exc.action=='load_canonical_irrigation_history'
    assert SECRET not in json.dumps(exception_failure(exc))

def test_finite_input_sanitizer_bounds_and_rejects_malformed_values():
    rows=[{'source':[],'cause_type':SECRET},{'source':SECRET,'cause_type':'QueryCanceled'},
        {'source':'power','cause_type':SECRET,'payload':SECRET}]*1000
    result=sanitize_failure({'input_failures':rows})
    assert result=={'input_failures':[{'source':'power','cause_type':'UnknownError'}]}
    assert sanitize_failure({'input_failures':SECRET})=={}

def loaded_packets():
    return {'power':({},200),'advisor':({'zones':[]},200),'balances':{},'irrigation_history':{},
        'tanks':{},'owner_zone_need':{},'managed_devices':{},'owner_controls':{},'saved_daily_plan':({},200)}

@pytest.mark.parametrize('failed',[False,True])
def test_actual_loader_adds_sources_only_for_existing_failure(monkeypatch,failed):
    loaded=loaded_packets()
    if failed:
        loaded['power']=({'error_type':'QueryCanceled'},503)
        loaded['saved_daily_plan']=({'historical_context':{'error_type':'OperationalError'}},200)
    calls=[]
    def group(readers,**kwargs):
        calls.append(set(readers));assert kwargs=={'max_workers':4,'deadline_seconds':25}
        return deepcopy(loaded)
    monkeypatch.setattr('modules.telemetry.rootline_bounded_read_group.run_bounded_read_group',group)
    result,_,_=plan.read_current_water_energy_evidence(database_url='unused',now=NOW,forecast_mode='live_only')
    assert len(calls)==1 and len(calls[0])==9
    if failed:
        assert result['database_read_failures']==['QueryCanceled','OperationalError']
        assert result['database_read_failure_sources']==[{'source':'power','cause_type':'QueryCanceled'},{'source':'history','cause_type':'OperationalError'}]
    else:
        assert result['database_read_failures']==[] and 'database_read_failure_sources' not in result

@pytest.mark.parametrize('report_due',[True,False])
def test_input_failure_survives_actual_durable_scheduler(monkeypatch,reports,report_due):
    packet={'irrigation_history':{'status':'Unavailable','reason':'QueryCanceled'},
        'database_read_failures':['OperationalError'],'database_read_failure_sources':[{'source':'power','cause_type':'OperationalError','payload':SECRET}]}
    exc=refuse(monkeypatch,packet)
    def control(**kwargs):return runtime._execution_store_hold(exc)
    schedules=ScheduleStore()
    if not report_due:
        from datetime import timedelta
        schedules.rows['prior:outcome']={'specialist':'ROOTLINE','status':'completed','next_due_at':(NOW+timedelta(minutes=30)).isoformat()}
    result,status,starts,messages=gateway(ExecutionStore(),Transport(),schedules=schedules,execution_cycle=control)
    outcome=schedules.rows[result['schedule_identity']+':outcome']
    assert outcome['irrigation_failure']==result['irrigation_failure']==exception_failure(exc)
    assert outcome['hardware_commands']==0 and starts==[]
    assert outcome['execution_status']=='execution_store_degraded_hold'
    assert SECRET not in json.dumps(outcome)
