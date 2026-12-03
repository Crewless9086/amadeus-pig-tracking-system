"""Independent mixing waits for the existing selected injection programme."""
from copy import deepcopy
from datetime import timedelta
import pytest
from modules.telemetry.rootline_auxiliary_management import scheduled_injections_outstanding
from modules.telemetry.rootline_water_energy_plan import _active_irrigation_context
from modules.telemetry.rootline_owner_auxiliary_policy import owner_injection_policy
from modules.telemetry.rootline_timed_control import timed_control_scope
from tests.test_rootline_command_mode import start, ENV, NOW


def context():
    _,_,memory,_,_=start(at=NOW-timedelta(minutes=12))
    value=_active_irrigation_context(memory.active,[],True,"SYNTHETIC-BATCH",now=NOW)
    value.update(premix_command_accepted=False,fertilizer_history_complete_through=NOW.isoformat(),
        injection_policy=owner_injection_policy({"devices":{"injection":{"fields":{
            "pulse_minutes":10,"pulses_per_60_minutes":2,"inject_camp_a":True,
            "inject_camp_b":True,"inject_camp_c":True,"inject_camp_e":True}}}},now=NOW))
    return value


@pytest.mark.parametrize("done,expected",[([],True),([1],True),([1,2],True),([1,2,3],True),([1,2,3,4],False)])
def test_outstanding_pinned_two_hour_programme_preserves_spacing_windows(done,expected):
    value=context();value["completed_pulse_numbers"]=done
    with timed_control_scope(ENV):
        assert scheduled_injections_outstanding(value,now=NOW) is expected


@pytest.mark.parametrize("change",["expired","stale","excluded","not_needed","parent_closed"])
def test_no_stale_or_disabled_programme_can_indefinitely_hold_mixing(change):
    value=context()
    if change=="expired":value["irrigation_stop_deadline"]=NOW.isoformat()
    if change=="stale":value["fertilizer_history_complete_through"]=(NOW-timedelta(minutes=6)).isoformat()
    if change=="excluded":
        value["injection_policy"]=owner_injection_policy({"devices":{"injection":{"fields":{
            "pulse_minutes":10,"pulses_per_60_minutes":2,"inject_camp_a":True,
            "inject_camp_b":False,"inject_camp_c":True,"inject_camp_e":True}}}},now=NOW)
    if change=="not_needed":value["fertilizer_needed"]=False
    if change=="parent_closed":value["command_parent_execution"]["state"]="Completed"
    with timed_control_scope(ENV):
        assert not scheduled_injections_outstanding(value,now=NOW)


@pytest.mark.parametrize("mode",["pending","paused","disabled","completed","malformed"])
def test_real_managed_admission_defers_only_new_mixing_for_outstanding_injection(mode):
    from tests.test_rootline_managed_devices_runtime import Store,Transport,evidence,run_rootline_managed_device_cycle
    value=context();packet=evidence();calls=[]
    if mode=="completed":value["completed_pulse_numbers"]=[1,2,3,4]
    packet["auxiliary_contexts"]["FERTILIZER-INJECTION-CH1"]=value
    packet["irrigation_auxiliary_tasks"].append({"auxiliary_device_id":"FERTILIZER-INJECTION-CH1",
        "device_type":"fertilizer_injection_valve","decision":"Await eligible irrigation"})
    if mode=="paused":
        from modules.telemetry.rootline_owner_controls import apply_controls_to_plan
        apply_controls_to_plan(packet,{"devices":{"mixer":{"mode":"automatic"},
            "injection":{"mode":"paused"}},"requests":[],"consumed":[]},now=NOW)
        assert packet["irrigation_auxiliary_tasks"][-1]["decision"]=="Hold"
    if mode=="malformed":packet["auxiliary_contexts"]=["bad"]
    env={**ENV,"ROOTLINE_FERTILIZER_MIXING_ENABLED":"true",
        "ROOTLINE_FERTILIZER_INJECTION_ENABLED":"false" if mode=="disabled" else "true"}
    def canonical(key):calls.append(key);return None
    result=run_rootline_managed_device_cycle(evidence=packet,transport=Transport(),store=Store(),
        environ=env,canonical_loader=canonical,now=NOW)
    reached_mixer=any(key.endswith(":2") for key in calls)
    assert reached_mixer is (mode!="pending"),result
    assert result["hardware_commands"]==0
