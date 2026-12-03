"""Partial confirmed doses consume ordinals without becoming completed doses."""
from copy import deepcopy
from datetime import timedelta
import pytest
from modules.telemetry import rootline_command_acceptance as ca
from modules.telemetry import rootline_auxiliary_management as am
from modules.telemetry.rootline_timed_control import timed_control_scope
from tests.test_rootline_closed_fertilizer_summary import history, NOW
from tests.test_rootline_command_mode import receipt, confirm_fixture, ENV

@pytest.fixture(autouse=True)
def command_environment(monkeypatch):
    for key,value in ENV.items(): monkeypatch.setenv(key,str(value))


def partial_history():
    original = history()
    parent = deepcopy(next(r for r in original if r["action"] == "mark_active"))
    parent.update(job_id="ROOTLINE-IRRIGATION-JOB-SYNTHETIC", segment_identity="ROOTLINE-JOB-SEGMENT-SYNTHETIC")
    confirm_fixture(parent, at=NOW)
    claim = deepcopy(next(r for r in original if r["action"] == "claim_auxiliary_before_on"))
    claim.update(job_id=parent["job_id"], segment_identity=parent["segment_identity"])
    at = NOW+timedelta(minutes=10)
    on = receipt(claim, "ON", at=at)
    active = ca.build_injector_target_active(claim, on, parent, now=at)
    off = receipt(active, "OFF", at=at+timedelta(seconds=503))
    terminal = ca.terminal(active, off, now=at+timedelta(seconds=504), reason="injector_early_stop_worker_budget")
    terminal.update(action="record_auxiliary_completed", command_program_completed=False)
    rows = [{**claim,"action":"claim_auxiliary_before_on"}, {**claim,"action":"claim_auxiliary_dispatch"},
        {**claim,"action":"record_auxiliary_on_outcome","on_outcome":on}, {**active,"action":"mark_auxiliary_active"},
        {"execution_id":claim["execution_id"],"action":"claim_auxiliary_off_attempt","attempt":1},
        {"execution_id":claim["execution_id"],"action":"record_auxiliary_off_outcome","outcome":off},terminal]
    return parent, rows


def context(parent, rows, at):
    result = ca.irrigation_context(parent, rows, fertilizer_needed=True, batch_generation="SYNTHETIC-BATCH", now=at)
    result.update(injection_policy=rows[0]["injection_policy"], fertilizer_history_complete_through=at.isoformat())
    return result


def test_partial_503_seconds_spends_first_slot_and_second_fits_without_credit():
    with timed_control_scope(ENV):
        parent, rows = partial_history()
        at = NOW+timedelta(minutes=30)
        packet = context(parent, rows, at)
        assert ca.terminal_matches_rows(rows[-1],rows)
        assert not ca.program_completed(rows[-1])
        assert packet["completed_pulse_numbers"] == [] and packet["completed_pulses"] == 0
        assert packet["consumed_pulse_numbers"] == [1]
        assert ca.prior_pulse_closed(packet)
        assert am._next_pulse_index(packet, at) == 1
        assert am._injection_gate(packet,at,require_output=False) is None
        assert am._injection_gate(context(parent,rows,NOW+timedelta(minutes=20)),NOW+timedelta(minutes=20),require_output=False) == "pulse_spacing_incomplete"
        assert am._injection_gate(context(parent,rows,NOW+timedelta(minutes=41)),NOW+timedelta(minutes=41),require_output=False) == "clean_water_flush_window_incomplete"


@pytest.mark.parametrize("damage",["missing_on","bad_off","wrong_parent","wrong_segment","bad_target","later_hold","later_on","later_off","manual","duplicate_terminal"])
def test_unproven_or_later_obligations_do_not_spend_a_partial_slot(damage):
    with timed_control_scope(ENV):
        parent, rows = partial_history(); terminal=rows[-1]
        if damage=="missing_on": terminal.pop("command_on_receipt")
        elif damage=="bad_off": terminal["command_off_receipt"]["receipt_sha256"]="bad"
        elif damage=="wrong_parent": terminal["zone_execution_id"]="OTHER"
        elif damage=="wrong_segment": terminal["segment_identity"]="OTHER"
        elif damage=="bad_target": terminal["injector_target"]["target_seconds"]=1
        elif damage=="duplicate_terminal": rows.append(deepcopy(terminal))
        else:
            rows.append({"execution_id":terminal["execution_id"],"action":{"later_hold":"contain_auxiliary_device","later_on":"record_auxiliary_on_outcome","later_off":"claim_auxiliary_off_attempt","manual":"manual_hold"}[damage],"manual_isolation_active":damage=="manual"})
        packet=context(parent,rows,NOW+timedelta(minutes=30))
        assert packet["consumed_pulse_numbers"]==[]
        assert packet["prior_shutdown_unverified"] is True


def test_proven_unsent_never_consumes_dose_slot():
    with timed_control_scope(ENV):
        parent,rows=partial_history()
        assert ca.irrigation_context(parent,[],fertilizer_needed=True,batch_generation="B",now=NOW+timedelta(minutes=30))["consumed_pulse_numbers"]==[]


def test_unordered_history_is_unproven_not_a_replayable_zero_dose():
    with timed_control_scope(ENV):
        parent,rows=partial_history()
        packet=context(parent,list(reversed(rows)),NOW+timedelta(minutes=30))
        assert packet["consumed_pulse_numbers"]==[]
        assert packet["prior_shutdown_unverified"] is True


def test_real_v2_reported600_target_caps_wait_then_consumes_partial_slot(monkeypatch):
    from types import SimpleNamespace
    from modules.telemetry import rootline_managed_devices_runtime as managed
    from modules.telemetry import rootline_cycle_budget as cycle
    from tests.test_rootline_command_mode import Store, Transport
    from tests.test_rootline_ha_reported_confirmation import reported_receipt
    with timed_control_scope(ENV):
        parent,old=partial_history();claim=deepcopy(old[0]);claim.pop("action")
        on=reported_receipt(claim,"ON",at=NOW+timedelta(minutes=10))
        active=ca.build_injector_target_active(claim,on,parent,now=ca.moment(on["accepted_at"]))
        target=ca.command_stop_deadline(active)
        invocation=target-timedelta(seconds=146.893)
        clock=[invocation+timedelta(seconds=30)]
        mono=lambda:(clock[0]-invocation).total_seconds()
        monkeypatch.setattr(cycle,"time",SimpleNamespace(monotonic=mono))
        monkeypatch.setattr(managed,"monotonic",mono)
        store=Store();store.active=parent;store.auxiliary[active["auxiliary_device_id"]]=active
        store.rows=[{**claim,"action":"claim_auxiliary_before_on"},{**claim,"action":"claim_auxiliary_dispatch"},
            {**claim,"action":"record_auxiliary_on_outcome","on_outcome":on},{**active,"action":"mark_auxiliary_active"}]
        class ReportTransport(Transport):
            def set_state(self,**kwargs):
                self.calls.append(kwargs)
                return reported_receipt(active,"OFF",at=clock[0])
        transport=ReportTransport(store,lambda:clock[0]);waits=[]
        def wait(seconds): waits.append(seconds);clock[0]+=timedelta(seconds=seconds)
        with cycle.cycle_budget(140):
            managed._finish_injector_deadline(store=store,transport=transport,clock=lambda:clock[0],wait=wait,
                active=active,horizon_seconds=120,verify_parent=True,
                inventory={"aux":[active],"parent":parent,"borehole":None,"proven":True})
        terminal=next(r for r in store.rows if r["action"]=="record_auxiliary_completed")
        assert waits==[109.0] and len(transport.calls)==1
        assert ca.command_confirmed(terminal["command_off_receipt"],terminal,"OFF")
        assert terminal["reason"]=="injector_early_stop_worker_budget"
        assert ca.terminal_matches_rows(terminal,store.rows) and not ca.program_completed(terminal)
        projected=ca.irrigation_context(parent,store.rows,fertilizer_needed=True,batch_generation="B",now=clock[0])
        assert projected["consumed_pulse_numbers"]==[1] and projected["completed_pulses"]==0
