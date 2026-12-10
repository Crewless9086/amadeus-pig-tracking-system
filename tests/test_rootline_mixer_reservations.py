from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib
import json
from pathlib import Path

import pytest

from modules.telemetry import rootline_command_acceptance as ca
from modules.telemetry import rootline_mixer_reservations as mixer
from modules.telemetry.rootline_auxiliary_management import (
    build_auxiliary_eligibility, build_auxiliary_tasks, mixing_daily_accounting,
    validate_auxiliary_eligibility, revalidate_auxiliary_execution_edge)
from modules.telemetry.rootline_timed_control import timed_control_scope
from tests.test_rootline_command_mode import receipt, route

store = importlib.import_module('modules.telemetry.rootline_irrigation_execution_store')
CAPTURE = json.loads((Path(__file__).parent/'fixtures/rootline_mixer_accepted_energy_stop.json').read_text())
NOW = datetime.fromisoformat(CAPTURE['observed_at'])
ENV = {'ROOTLINE_SONOFF_TRANSPORT':'home_assistant', 'ROOTLINE_HOME_ASSISTANT_ACCEPTANCE_MODE':ca.MODE,
    'ROOTLINE_TIMED_CONTROL_ENABLED':'true', 'ROOTLINE_FERTILIZER_MIXING_ENABLED':'true'}


def event(action, body):
    return store._stored_event_body(action, body, store._event_id(action, body))


def chain(*, at=NOW, duration=600, elapsed_us=None, session=None, identity='ROOTLINE-AUX-SYNTHETIC-1'):
    claim = {'execution_id':identity, 'eligibility_id':identity+'-ELIGIBILITY', 'eligibility_sha256':'a'*64,
        'consumption_key':mixer.session_key(session) if session else 'LEGACY-'+identity,
        'auxiliary_device_id':mixer.DEVICE, 'device_type':'fertilizer_mixer', 'device_id':'100204d497',
        'channel':2, 'claimed_at':at.isoformat(), 'maximum_duration_seconds':duration,
        'primary_stop_deadline':(at+timedelta(seconds=duration)).isoformat(), 'stop_mode':'scheduled',
        'acceptance_mode':ca.MODE, 'state':'claimed', 'on_attempts':0, 'off_attempts':0,
        'batch_generation':'SYNTHETIC-BATCH', **({'mixer_session':deepcopy(session)} if session else {})}
    on = receipt(claim, 'ON', at=at)
    active = {**claim, 'state':'Active', 'on_attempts':1, 'command_on_receipt':on}
    off_at = at+timedelta(microseconds=duration*1_000_000 if elapsed_us is None else elapsed_us)
    off = receipt(claim, 'OFF', at=off_at)
    terminal = ca.terminal(active, off, now=off_at, reason='energy_stop')
    terminal.update(command_program_completed=False, command_accounted_mixing_seconds=ca.command_seconds(terminal),
        accounted_mixing_seconds=0, control_completed=False)
    return [event('claim_auxiliary_before_on', claim), event('claim_auxiliary_dispatch', claim),
        event('record_auxiliary_on_outcome', {**claim, 'on_attempts':1, 'on_outcome':on}),
        event('mark_auxiliary_active', active),
        event('claim_auxiliary_off_attempt', {'execution_id':identity, 'attempt':1}),
        event('record_auxiliary_off_outcome', {'execution_id':identity, 'attempt':1, 'outcome':off}),
        event('record_auxiliary_completed', terminal)]


def context(history, *, now=NOW, generation='91', batch='SYNTHETIC-BATCH'):
    account = mixing_daily_accounting(history, now=now)
    return {'plan_generation':generation, 'batch_generation':batch, 'mixing_history_valid':account['history_valid'],
        'reserved_mixing_seconds_today':account['reserved_seconds'], 'verified_mixing_sessions_today':account['sessions'],
        'mixing_history_complete_through':now.isoformat(), 'power_suitable':True, 'mixer_session':account['mixer_session']}


def artifact(history, *, now=NOW, duration=None, generation='91', batch='SYNTHETIC-BATCH'):
    from tests.test_rootline_command_mode import Transport
    ctx = context(history, now=now, generation=generation, batch=batch)
    safety = Transport(None, lambda: now).read_safety_configuration(device_id='100204d497', channel=2)
    seconds = duration if duration is not None else (ctx['mixer_session'] or {}).get('maximum_duration_seconds', 0)
    with ca.scope(ENV), timed_control_scope(ENV):
        result = build_auxiliary_eligibility(task={'auxiliary_device_id':mixer.DEVICE, 'planned_seconds':seconds},
            safety=safety, context=ctx, flags={'ROOTLINE_FERTILIZER_MIXING_ENABLED':True}, now=now)
    return result, ctx, safety


def test_production_shaped_energy_stop_uses_exact_receipts_and_preserves_original():
    history = deepcopy(CAPTURE['history']); original = deepcopy(history)
    result = mixer.project_mixer_sessions(history, now=NOW)
    assert result['session_history_valid']
    assert result['command_accounted_microseconds'] == 98_377_119
    assert result['session_reserved_microseconds'] == 600_000_000
    assert result['known_residual_microseconds'] == 501_622_881
    assert result['mixer_session']['maximum_duration_seconds'] == 501
    assert result['command_shortfall_microseconds'] == 1_701_622_881
    assert result['physical_outcome'] == 'Unknown'
    assert history == original
    # Expiry of the original deadline is neither required nor an identity reset.
    later = mixer.project_mixer_sessions(history, now=NOW+timedelta(minutes=20))
    assert later['mixer_session'] == result['mixer_session']


@pytest.mark.parametrize('elapsed', [0, 1, 98_377_119, 599_999_999, 600_000_000, 600_000_001, 610_000_000])
def test_precision_floor_and_known_overrun_never_mint_allowance(elapsed):
    history = chain(elapsed_us=elapsed)
    result = mixer.project_mixer_sessions(history, now=NOW+timedelta(seconds=700))
    assert result['session_history_valid']
    assert result['known_residual_microseconds'] == max(0, 600_000_000-elapsed)
    assert result['session_reserved_microseconds'] == max(600_000_000, elapsed)
    proposed = result['mixer_session']
    assert proposed['maximum_duration_seconds'] <= proposed['remaining_microseconds']//1_000_000
    assert proposed['kind'] == ('continuation' if elapsed <= 599_000_000 else 'reservation')


def test_residual_child_and_two_new_envelopes_keep_fractional_shortfall():
    history = deepcopy(CAPTURE['history'])
    at = NOW
    for index, expected in enumerate((501, 600, 600), 1):
        before = mixer.project_mixer_sessions(history, now=at)
        session = before['mixer_session']
        assert session['maximum_duration_seconds'] == expected
        history.extend(chain(at=at, duration=expected, session=session, identity='CHILD-'+str(index)))
        at += timedelta(seconds=expected+1)
    result = mixer.project_mixer_sessions(history, now=at)
    assert result['session_history_valid']
    assert result['session_reserved_microseconds'] == 1_800_000_000
    assert result['session_count'] == 4
    assert result['known_residual_microseconds'] == result['command_shortfall_microseconds'] == 622_881
    assert result['mixer_session'] is None
    accounting = mixing_daily_accounting(history, now=at)
    assert accounting['reserved_seconds'] == 1800 and accounting['sessions'] == 4
    assert accounting['controller_completed_seconds'] == 0
    assert not accounting['premix_verified']


def test_six_sessions_including_children_are_a_separate_limit():
    history = []; at = NOW
    for index in range(6):
        proposal = mixer.project_mixer_sessions(history, now=at)['mixer_session']
        history.extend(chain(at=at, duration=proposal['maximum_duration_seconds'], elapsed_us=1_000_000,
            session=proposal, identity='SHORT-'+str(index)))
        at += timedelta(seconds=2)
    result = mixer.project_mixer_sessions(history, now=at)
    assert result['session_history_valid'] and result['session_count'] == 6
    assert result['session_reserved_microseconds'] == 600_000_000
    assert result['known_residual_microseconds'] == 594_000_000
    assert result['mixer_session'] is None


@pytest.mark.parametrize('action', mixer._REQUIRED)
@pytest.mark.parametrize('mutation', ['missing', 'duplicate', 'wrong_event_id'])
def test_each_canonical_edge_must_be_unique_and_bound(action, mutation):
    history = deepcopy(CAPTURE['history'])
    selected = next(row for row in history if row['action'] == action)
    if mutation == 'missing': history.remove(selected)
    elif mutation == 'duplicate': history.append(deepcopy(selected))
    else: selected['event_id'] = 'ROOTLINE-EXEC-'+'0'*32
    result = mixer.project_mixer_sessions(history, now=NOW)
    assert not result['session_history_valid'] and result['mixer_session'] is None
    assert not result['child_execution_ids']


@pytest.mark.parametrize('defect', ['off_before_on', 'future_off', 'on_hash', 'off_hash', 'other_entity',
    'other_channel', 'other_execution', 'wrong_attempt', 'wrong_duration', 'deadline_extended',
    'manual_isolation', 'manual_off', 'unknown_on', 'second_off', 'reordered', 'unknown_terminal'])
def test_ambiguous_or_conflicting_evidence_grants_no_remainder(defect):
    history = chain(at=NOW-timedelta(seconds=700), elapsed_us=98_377_119)
    claim, dispatch, on, active, barrier, off, terminal = history
    if defect == 'off_before_on': off['outcome']['accepted_at'] = (NOW-timedelta(seconds=701)).isoformat()
    elif defect == 'future_off': off['outcome']['accepted_at'] = (NOW+timedelta(seconds=1)).isoformat()
    elif defect == 'on_hash': on['on_outcome']['receipt_sha256'] = '0'*64
    elif defect == 'off_hash': off['outcome']['receipt_sha256'] = '0'*64
    elif defect == 'other_entity': off['outcome']['entity_id'] = 'switch.other'
    elif defect == 'other_channel': claim['channel'] = 1
    elif defect == 'other_execution': on['execution_id'] = 'OTHER'
    elif defect == 'wrong_attempt': barrier['attempt'] = 2
    elif defect == 'wrong_duration': terminal['maximum_duration_seconds'] = 601
    elif defect == 'deadline_extended': terminal['primary_stop_deadline'] = NOW.isoformat()
    elif defect == 'manual_isolation': terminal['manual_isolation_active'] = True
    elif defect == 'manual_off': terminal['manual_off_active'] = True
    elif defect == 'unknown_on': on['on_outcome']['accepted_unambiguous'] = False
    elif defect == 'second_off': history.append(event('record_auxiliary_off_outcome',
        {'execution_id':claim['execution_id'], 'attempt':2, 'outcome':off['outcome']}))
    elif defect == 'reordered': history[2], history[4] = history[4], history[2]
    elif defect == 'unknown_terminal': terminal['command_duty_closed'] = False
    # Even correctly rehashed conflicting stored rows must fail semantic checks.
    history = [event(row['action'], {k:v for k,v in row.items() if k not in {'action','event_id'}}) for row in history]
    result = mixer.project_mixer_sessions(history, now=NOW)
    assert not result['session_history_valid'] and result['mixer_session'] is None


def test_old_active_or_unknown_claim_blocks_new_day_without_refund():
    history = chain(at=NOW-timedelta(days=1))[:2]
    result = mixer.project_mixer_sessions(history, now=NOW)
    assert not result['session_history_valid'] and result['mixer_session'] is None


def test_midnight_cannot_move_residual_to_another_day():
    at = datetime.fromisoformat('2026-11-22T21:59:30+00:00')
    proposal = mixer.project_mixer_sessions([], now=at)['mixer_session']
    assert proposal['maximum_duration_seconds'] == 600
    history = chain(at=at, duration=30, elapsed_us=1_000_000, session=proposal)
    same = mixer.project_mixer_sessions(history, now=at+timedelta(seconds=2))
    assert same['known_residual_microseconds'] == 29_000_000
    assert same['mixer_session']['kind'] == 'reservation'
    assert same['mixer_session']['maximum_duration_seconds'] == 600
    later_same_slot = mixer.project_mixer_sessions(history, now=at+timedelta(seconds=20))
    assert same['mixer_session'] == later_same_slot['mixer_session']
    after = mixer.project_mixer_sessions(history, now=at+timedelta(seconds=31))
    assert after['mixer_session']['kind'] == 'reservation'
    assert after['known_residual_microseconds'] == 0
    assert after['mixer_session']['root_execution_id'] is None
    assert after['mixer_session']['operating_date'] == '2026-11-23'


def test_accepted_off_after_midnight_charges_known_current_day_overrun():
    at = datetime.fromisoformat('2026-11-22T21:59:30+00:00')
    proposal = mixer.project_mixer_sessions([], now=at)['mixer_session']
    history = chain(at=at, duration=30, elapsed_us=40_377_119, session=proposal)
    result = mixer.project_mixer_sessions(history, now=at+timedelta(seconds=41))
    assert result['session_history_valid']
    assert result['session_reserved_microseconds'] == 10_377_119
    assert result['command_accounted_microseconds'] == 10_377_119
    assert result['session_count'] == 1 and result['known_residual_microseconds'] == 0
    assert result['mixer_session']['remaining_microseconds'] == 1_789_622_881
    assert result['mixer_session']['kind'] == 'reservation'


def test_existing_reconciled_and_aborted_startups_preserve_unknown_reservations():
    base = Path(importlib.import_module('tests.test_rootline_startup_command_recovery_postgres').__file__).parent
    captured = json.loads((base/'fixtures/rootline_mixer_startup_history.json').read_text())
    rows = [row['execution'] for row in captured['execution_histories']
        if row['execution'].get('execution_id') != captured['target_execution_id']]
    first_claim = next(row for row in rows if row['action'] == 'claim_auxiliary_before_on')
    rows = [row for row in rows if row.get('execution_id') == first_claim['execution_id']]
    at = ca.moment(first_claim['claimed_at'])+timedelta(hours=1)
    result = mixer.project_mixer_sessions(rows, now=at)
    assert result['session_history_valid']
    assert result['session_reserved_microseconds'] == 600_000_000
    assert result['known_residual_microseconds'] == 0
    assert result['command_accounted_microseconds'] == 0
    assert result['mixer_session']['kind'] == 'reservation'
    assert result['mixer_session']['remaining_microseconds'] == 1_200_000_000


def test_plan_batch_and_new_decision_time_share_one_consumption_identity():
    history = CAPTURE['history']
    first, ctx, safety = artifact(history)
    second, _, _ = artifact(history, now=NOW+timedelta(seconds=1), generation='92', batch='NEW-BATCH')
    assert first['eligible'] and second['eligible']
    assert first['execution_id'] != second['execution_id']
    assert first['consumption_key'] == second['consumption_key']
    assert first['consumption_key'] != history[1]['consumption_key']
    with ca.scope(ENV), timed_control_scope(ENV):
        assert validate_auxiliary_eligibility(first, now=NOW)
        assert revalidate_auxiliary_execution_edge(first, current_context=ctx, current_safety=safety, now=NOW)
    assert not artifact(history, duration=502)[0]['eligible']


def test_task_planning_uses_child_within_full_daily_reservation():
    at = NOW-timedelta(seconds=1500)
    history = chain(at=at, duration=1800, elapsed_us=98_377_119)
    with ca.scope(ENV), timed_control_scope(ENV):
        plan = build_auxiliary_tasks(batch={'state':'monday_batch_due'}, verified_mixing=history,
            mixing_history_complete_through=NOW.isoformat(), now=NOW,
            power={'observed_at':NOW.isoformat(), 'battery_soc_pct':90, 'solar_power_w':5000,
                   'load_power_w':1000, 'grid_power_w':0, 'battery_power_w':-3000})
    task = plan['irrigation_auxiliary_tasks'][0]
    assert task['decision'] == 'Run now' and task['planned_seconds'] == 600
    assert task['reserved_minutes_today'] == 30
    assert task['command_shortfall_seconds_today'] == 1701.622881
    assert task['physical_mixing_outcome'] == 'Unknown'


def test_short_explicit_task_is_not_expanded():
    value, _, _ = artifact(CAPTURE['history'], duration=31)
    assert value['eligible'] and value['maximum_duration_seconds'] == 31


def test_child_metadata_is_bound_to_eligibility_and_claim():
    value, _, _ = artifact(CAPTURE['history'])
    claim = {**value, 'claimed_at':NOW.isoformat(),
        'primary_stop_deadline':(NOW+timedelta(seconds=501)).isoformat()}
    assert store._scheduled_auxiliary_claim_valid(claim, value, NOW)
    changed = deepcopy(claim); changed['mixer_session']['remaining_microseconds'] += 1
    assert not store._scheduled_auxiliary_claim_valid(changed, value, NOW)
    assert not store._scheduled_auxiliary_claim_valid({**claim, 'acceptance_mode':None}, value, NOW)


def test_consumed_child_disallows_replayed_predecessor_or_modified_root():
    history = deepcopy(CAPTURE['history'])
    session = mixer.project_mixer_sessions(history, now=NOW)['mixer_session']
    first = chain(at=NOW, duration=200, session=session, identity='CHILD-1')
    history.extend(first)
    next_at = NOW+timedelta(seconds=201)
    current = mixer.project_mixer_sessions(history, now=next_at)
    assert current['session_history_valid'] and current['mixer_session'] != session
    assert current['known_residual_microseconds'] == 301_622_881
    history.extend(chain(at=next_at, duration=200, session=session, identity='CHILD-STALE'))
    denied = mixer.project_mixer_sessions(history, now=next_at+timedelta(seconds=201))
    assert not denied['session_history_valid'] and denied['mixer_session'] is None


def test_edge_refuses_a_changed_session_and_conflict_diagnostics_are_bounded():
    from tests.test_rootline_command_mode import Store, Transport
    from modules.telemetry.rootline_irrigation_coordinator import advance_auxiliary_execution
    value, ctx, safety = artifact(CAPTURE['history'])
    changed = deepcopy(ctx); changed['mixer_session']['predecessor_terminal_sha256'] = '0'*64
    class Refuse(Store):
        def __call__(self, action, body):
            if action == 'claim_auxiliary_before_on':
                return {'success':True, 'created':False, 'status':'mixer_session_history_changed'}
            return super().__call__(action, body)
    memory = Refuse(); transport = Transport(memory, lambda:NOW)
    with ca.scope(ENV), timed_control_scope(ENV):
        assert not revalidate_auxiliary_execution_edge(value, current_context=changed, current_safety=safety, now=NOW)
        result = advance_auxiliary_execution(eligibility=value, store=memory, transport=transport,
            revalidate=lambda _:ctx, now=NOW, clock=lambda:NOW)
    assert result['status'] == 'auxiliary_claim_conflict'
    assert result['claim_status'] == 'mixer_session_history_changed'
    assert result['hardware_commands'] == 0 and not transport.calls


def test_planning_reader_retains_existing_startup_closure_actions(monkeypatch):
    from modules.telemetry import rootline_water_energy_plan as plan
    bounded = importlib.import_module('modules.oom_sakkie.bounded_postgres_read')
    base = Path(importlib.import_module('tests.test_rootline_startup_command_recovery_postgres').__file__).parent
    captured = json.loads((base/'fixtures/rootline_mixer_startup_history.json').read_text())
    rows = [row['execution'] for row in captured['execution_histories']
        if row['execution'].get('execution_id') != captured['target_execution_id']]
    statements = []
    class Read:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def cursor(self): return self
        def execute(self, sql, params=None): statements.append(sql)
        def fetchall(self): return [(row,) for row in rows] if len(statements) == 1 else []
    monkeypatch.setattr(bounded, 'connect_bounded_read', lambda **_:Read())
    packet = plan._read_managed_device_evidence('synthetic-no-connection', NOW+timedelta(days=1))
    assert packet['status'] == 'Available'
    assert "'record_auxiliary_startup_aborted'" in statements[0]
    assert "'reconcile_unstarted_auxiliary'" in statements[0]
    assert mixer.project_mixer_sessions(packet['fertilizer_executions'], now=NOW+timedelta(days=1))['session_history_valid']


@pytest.mark.parametrize("prior_claim", [False, True])
def test_persisted_candidate_is_not_unknown_work_or_another_reservation(prior_claim):
    history = chain(at=NOW-timedelta(seconds=700), elapsed_us=98_377_119) if prior_claim else []
    original = mixing_daily_accounting(history, now=NOW)
    value, _, _ = artifact(history)
    assert value["eligible"]
    persisted = event("record_auxiliary_eligibility", value)
    account = mixing_daily_accounting(history+[persisted], now=NOW)
    assert account == original
    assert account["history_valid"] and account["session_history_valid"]
    assert account["mixer_session"]["maximum_duration_seconds"] == (501 if prior_claim else 600)
    assert account["sessions"] == (1 if prior_claim else 0)
    assert account["reserved_seconds"] == (600 if prior_claim else 0)


@pytest.mark.parametrize("action", ["claim_auxiliary_before_on", "claim_auxiliary_dispatch", "unknown_work"])
def test_nonproposal_incomplete_history_is_still_unknown(action):
    value, _, _ = artifact([])
    row = event(action, value)
    account = mixing_daily_accounting([row], now=NOW)
    assert account["history_valid"] is False
    assert account["session_history_valid"] is False
    assert account["mixer_session"] is None



def legacy_provider_chain(*, at=NOW-timedelta(days=1), duration=600, identity='SYNTHETIC-LEGACY-MIXER'):
    """Old seven-edge controller history shape, with only synthetic identities."""
    claim = {'execution_id':identity, 'auxiliary_device_id':mixer.DEVICE,
        'device_type':'fertilizer_mixer', 'device_id':'100204d497', 'channel':2,
        'purpose':'owner_operator_commissioning', 'state':'claimed',
        'claimed_at':at.isoformat(), 'primary_stop_deadline':(at+timedelta(seconds=duration)).isoformat(),
        'maximum_duration_seconds':duration, 'on_attempts':0, 'off_attempts':0,
        'consumption_key':'SYNTHETIC-LEGACY-CONSUME', 'batch_generation':'SYNTHETIC-BATCH'}
    start = {'state':'ON','device_id':'100204d497','channel':2,'authoritative':True,
        'evidence_id':'a'*64,'retrieved_at':(at+timedelta(seconds=14)).isoformat()}
    stop = {'state':'OFF','device_id':'100204d497','channel':2,'authoritative':True,
        'evidence_id':'b'*64,'retrieved_at':(at+timedelta(seconds=duration+8)).isoformat()}
    active = event('mark_auxiliary_active', {**claim,'state':'Active','on_attempts':1,'start_evidence':start})
    terminal = event('record_auxiliary_completed', {**active,'state':'Completed',
        'completed_at':(at+timedelta(seconds=duration+11)).isoformat(),
        'shutdown_verified':True,'control_completed':True,'shutdown_evidence':stop,
        'control_completion_proof':'authoritative_provider_on_then_off',
        'accounted_mixing_seconds':duration,'physical_outcome':'Unknown'})
    return [event('claim_auxiliary_before_on',claim),event('claim_auxiliary_dispatch',claim),
        event('record_auxiliary_on_outcome',{**{k:v for k,v in claim.items() if k not in {'action','event_id'}},'on_attempts':1,'on_outcome':{
            'event':'controller_1_ch2_on','status':'accepted','provider_status':200,'accepted_unambiguous':True}}),
        active,event('claim_auxiliary_off_attempt',{'execution_id':identity,'attempt':1}),
        event('record_auxiliary_off_outcome',{'execution_id':identity,'attempt':1,'outcome':{
            'event':'controller_1_ch2_off','status':'accepted','provider_status':200,'accepted_unambiguous':True}}),terminal]


@pytest.mark.parametrize('prior_day', [False, True])
def test_valid_legacy_provider_closure_resolves_duty_without_command_credit_or_refund(prior_day):
    at = NOW-timedelta(days=1) if prior_day else NOW-timedelta(seconds=700)
    history = legacy_provider_chain(at=at); original = deepcopy(history)
    assert mixer.closed_legacy_provider_session(history, now=NOW) is not None
    result = mixer.project_mixer_sessions(history, now=NOW)
    assert result['session_history_valid']
    assert result['command_accounted_microseconds'] == result['known_residual_microseconds'] == 0
    assert result['session_reserved_microseconds'] == (0 if prior_day else 600_000_000)
    assert result['session_count'] == (0 if prior_day else 1)
    assert result['mixer_session']['kind'] == 'reservation'
    assert result['physical_outcome'] == 'Unknown' and history == original


@pytest.mark.parametrize('defect', ['missing_terminal','missing_dispatch','missing_off','bad_hash',
    'unverified_shutdown','unverified_control','wrong_start_device','wrong_stop_channel',
    'early_off','future_off','ambiguous_on','manual_isolation','changed_deadline'])
def test_legacy_unclosed_or_conflicting_history_remains_blocked(defect):
    history = legacy_provider_chain()
    if defect.startswith('missing_'):
        action = {'missing_terminal':'record_auxiliary_completed','missing_dispatch':'claim_auxiliary_dispatch',
            'missing_off':'record_auxiliary_off_outcome'}[defect]
        history = [row for row in history if row['action'] != action]
    elif defect == 'bad_hash': history[-1]['event_id'] = 'bad'
    else:
        terminal = mixer._body(history[-1])
        if defect == 'unverified_shutdown': terminal['shutdown_verified'] = False
        elif defect == 'unverified_control': terminal['control_completed'] = False
        elif defect == 'wrong_start_device': terminal['start_evidence']['device_id'] = 'wrong'
        elif defect == 'wrong_stop_channel': terminal['shutdown_evidence']['channel'] = 1
        elif defect == 'early_off': terminal['shutdown_evidence']['retrieved_at'] = (NOW-timedelta(days=1,seconds=-20)).isoformat()
        elif defect == 'future_off': terminal['shutdown_evidence']['retrieved_at'] = (NOW+timedelta(seconds=1)).isoformat()
        elif defect == 'manual_isolation': terminal['manual_isolation_active'] = True
        elif defect == 'changed_deadline': terminal['primary_stop_deadline'] = NOW.isoformat()
        elif defect == 'ambiguous_on':
            body = mixer._body(history[2]); body['on_outcome']['accepted_unambiguous'] = False
            history[2] = event('record_auxiliary_on_outcome',body)
        history[-1] = event('record_auxiliary_completed',terminal)
    result = mixer.project_mixer_sessions(history, now=NOW)
    assert result['session_history_valid'] is False
    assert result['mixer_session'] is None
    assert result['command_accounted_microseconds'] == 0


def test_legacy_provider_interval_crossing_midnight_reserves_current_day_without_credit():
    day_start = NOW.astimezone(mixer.ZoneInfo('Africa/Johannesburg')).replace(hour=0,minute=0,second=0,microsecond=0)
    history = legacy_provider_chain(at=day_start-timedelta(seconds=610))
    terminal = mixer._body(history[-1]); terminal['shutdown_evidence']['retrieved_at'] = (day_start+timedelta(seconds=20)).isoformat()
    terminal['completed_at'] = (day_start+timedelta(seconds=21)).isoformat()
    history[-1] = event('record_auxiliary_completed',terminal)
    result = mixer.project_mixer_sessions(history, now=NOW)
    assert result['session_history_valid']
    assert result['session_reserved_microseconds'] == 20_000_000 and result['session_count'] == 1
    assert result['command_accounted_microseconds'] == result['known_residual_microseconds'] == 0


def test_two_early_stops_and_legacy_closure_keep_fractional_remainder_without_retry_or_premix_hold():
    history = legacy_provider_chain()
    history += chain(at=NOW-timedelta(seconds=1400),elapsed_us=98_377_119,identity='SYNTHETIC-FIRST')
    history += chain(at=NOW-timedelta(seconds=700),elapsed_us=82_823_079,identity='SYNTHETIC-SECOND')
    account = mixer.project_mixer_sessions(history,now=NOW)
    assert account['command_accounted_microseconds'] == 181_200_198
    assert account['session_reserved_microseconds'] == 1_200_000_000
    at = NOW
    for index, seconds in enumerate((501,517,600)):
        session = mixer.project_mixer_sessions(history,now=at)['mixer_session']
        assert session['maximum_duration_seconds'] == seconds
        child = chain(at=at,duration=seconds,session=session,identity='SYNTHETIC-CHILD-'+str(index))
        terminal = mixer._body(child[-1]); terminal.update(reason='primary_deadline_reached',
            command_program_completed=True,command_accounted_mixing_seconds=seconds)
        child[-1] = event('record_auxiliary_completed',terminal)
        history += child; at += timedelta(seconds=seconds+1)
    result = mixer.project_mixer_sessions(history,now=at)
    assert result['session_count'] == 5 and result['session_reserved_microseconds'] == 1_800_000_000
    assert result['command_accounted_microseconds'] == 1_799_200_198
    assert result['command_shortfall_microseconds'] == result['known_residual_microseconds'] == 799_802
    assert result['mixer_session'] is None
    assert mixer.project_mixer_sessions(history,now=at+timedelta(minutes=10))['mixer_session'] is None
    batch = {'batch_generation':'SYNTHETIC-BATCH','mixed_after':(NOW-timedelta(hours=1)).isoformat()}
    account = mixing_daily_accounting(history,now=at,batch=batch)
    assert account['premix_command_accepted'] is True
    assert account['command_accounted_microseconds'] < 1_800_000_000
    from tests.test_rootline_command_mode import start
    from modules.telemetry.rootline_water_energy_plan import _active_irrigation_context
    _, _, parent_store, transport, clock = start(at=at-timedelta(seconds=600))
    clock[0] = at
    injection = _active_irrigation_context(parent_store.active, [], True, 'SYNTHETIC-BATCH', now=at)
    injection.update(premix_command_accepted=account['premix_command_accepted'],
        fertilizer_history_complete_through=at.isoformat())
    injection['zone_output_evidence'] = transport.read_output_state(device_id='100204e9bc',channel=1)
    with ca.scope(ENV), timed_control_scope(ENV):
        eligibility = build_auxiliary_eligibility(task={'auxiliary_device_id':'FERTILIZER-INJECTION-CH1'},
            safety=transport.read_safety_configuration(device_id='100204d497',channel=1),context=injection,
            flags={'ROOTLINE_FERTILIZER_INJECTION_ENABLED':True},now=at)
    assert eligibility['eligible'], eligibility



def recovered_command_chain(*, at=NOW-timedelta(seconds=700), attempts=2):
    rows = chain(at=at,elapsed_us=98_377_119,identity='SYNTHETIC-RETRY-MIXER')
    claim = rows[0]; terminal = mixer._body(rows[-1]); receipt = deepcopy(terminal['command_off_receipt'])
    receipt['idempotency_key'] = claim['execution_id']+':OFF:'+str(attempts)
    receipt['controller_acceptance']['attempt_id'] = receipt['idempotency_key']
    receipt['receipt_sha256'] = ca.digest({k:v for k,v in receipt.items() if k != 'receipt_sha256'})
    terminal['command_off_receipt'] = receipt
    retried = rows[:4]
    for number in range(1,attempts+1):
        retried.append(event('claim_auxiliary_off_attempt',{'execution_id':claim['execution_id'],'attempt':number}))
        outcome = receipt if number == attempts else {'accepted_unambiguous':False,
            'provider_command_attempted':True,'status':'synthetic_timeout_unknown'}
        retried.append(event('record_auxiliary_off_outcome',{'execution_id':claim['execution_id'],
            'attempt':number,'outcome':outcome}))
    return retried+[event('record_auxiliary_completed',terminal)]


@pytest.mark.parametrize('attempts', [2,3])
@pytest.mark.parametrize('prior_day', [False,True])
def test_valid_off_retry_closes_duty_without_refund_or_elapsed_credit(attempts,prior_day):
    at = NOW-timedelta(days=1) if prior_day else NOW-timedelta(seconds=700)
    history = recovered_command_chain(at=at,attempts=attempts)
    assert mixer.closed_command_session(history,now=NOW) is None
    assert mixer.closed_recovered_command_session(history,now=NOW) is not None
    result = mixer.project_mixer_sessions(history,now=NOW)
    assert result['session_history_valid']
    assert result['command_accounted_microseconds'] == result['known_residual_microseconds'] == 0
    assert result['session_reserved_microseconds'] == (0 if prior_day else 600_000_000)
    assert result['mixer_session']['kind'] == 'reservation'


@pytest.mark.parametrize('defect', ['missing_barrier','missing_result','duplicate_result','duplicate_barrier',
    'out_of_order','wrong_identity','bad_hash','wrong_attempt','final_unknown','earlier_accepted','bad_final_receipt','earlier_device','earlier_channel',
    'earlier_state','earlier_key','earlier_future'])
def test_off_retry_gaps_conflicts_and_unknown_final_never_release_duty(defect):
    rows = recovered_command_chain()
    if defect == 'missing_barrier': del rows[4]
    elif defect == 'missing_result': del rows[5]
    elif defect == 'duplicate_result': rows.insert(6,deepcopy(rows[5]))
    elif defect == 'duplicate_barrier': rows.insert(5,deepcopy(rows[4]))
    elif defect == 'out_of_order': rows[4],rows[5] = rows[5],rows[4]
    elif defect == 'bad_hash': rows[5]['event_id'] = 'bad'
    else:
        index = 5 if defect in {'wrong_identity','wrong_attempt','earlier_accepted'} or defect.startswith('earlier_') else 7
        action = rows[index]['action']; body = mixer._body(rows[index])
        if defect == 'wrong_identity': body['execution_id'] = 'OTHER-EXECUTION'
        elif defect == 'wrong_attempt': body['attempt'] = 3
        elif defect == 'earlier_accepted': body['outcome']['accepted_unambiguous'] = True
        elif defect == 'earlier_device': body['outcome']['device_id'] = 'other'
        elif defect == 'earlier_channel': body['outcome']['channel'] = 1
        elif defect == 'earlier_state': body['outcome']['requested_state'] = 'ON'
        elif defect == 'earlier_key': body['outcome']['idempotency_key'] = 'other:OFF:1'
        elif defect == 'earlier_future': body['outcome']['command_attempted_at'] = (NOW+timedelta(seconds=1)).isoformat()
        elif defect == 'final_unknown': body['outcome']['accepted_unambiguous'] = False
        elif defect == 'bad_final_receipt': body['outcome']['receipt_sha256'] = 'bad'
        rows[index] = event(action,body)
    assert mixer.closed_recovered_command_session(rows,now=NOW) is None
    assert mixer.project_mixer_sessions(rows,now=NOW)['mixer_session'] is None


def interrupted_chain(*, at=NOW, elapsed_us=60_000_000):
    rows = chain(at=at, elapsed_us=elapsed_us)
    claim = rows[0]
    terminal = ca.terminal(claim, rows[-2]['outcome'], now=at+timedelta(seconds=30),
        reason='interrupted_start_or_invalid_deadline')
    terminal.update(command_program_completed=False, command_accounted_mixing_seconds=0,
        accounted_mixing_seconds=0, control_completed=False)
    # The historical writer hashes the inherited claim action/event_id.
    return rows[:3]+rows[4:-1]+[event('record_auxiliary_completed', terminal)]


def test_interrupted_start_closes_without_credit_refund_or_historical_poison():
    rows = interrupted_chain()
    original = deepcopy(rows)
    result = mixer.project_mixer_sessions(rows, now=NOW+timedelta(minutes=11))
    assert result['session_history_valid']
    assert result['session_reserved_microseconds'] == 600_000_000
    assert result['command_accounted_microseconds'] == result['known_residual_microseconds'] == 0
    assert result['mixer_session']['kind'] == 'reservation'
    assert result['mixer_session']['remaining_microseconds'] == 1_200_000_000
    tomorrow = mixer.project_mixer_sessions(rows, now=NOW+timedelta(days=1))
    assert tomorrow['session_history_valid']
    assert tomorrow['session_reserved_microseconds'] == 0
    assert tomorrow['mixer_session'] == mixer.initial_session(NOW+timedelta(days=1))
    assert rows == original
    assert mixer.closed_command_session(rows, now=NOW+timedelta(days=1)) is None


def test_interrupted_start_crossing_midnight_charges_without_credit():
    at = NOW.replace(hour=21, minute=59, second=0, microsecond=0)
    rows = interrupted_chain(at=at, elapsed_us=900_000_000)
    result = mixer.project_mixer_sessions(rows, now=at+timedelta(minutes=16))
    assert result['session_history_valid']
    assert result['session_reserved_microseconds'] == 840_000_000
    assert result['command_accounted_microseconds'] == result['known_residual_microseconds'] == 0


@pytest.mark.parametrize('defect', ['missing_off', 'duplicate_dispatch', 'active', 'reordered',
    'hash', 'unknown_off', 'receipt_hash', 'other_entity', 'wrong_attempt', 'future_off',
    'manual', 'unknown_action', 'credit', 'completed_program', 'identity', 'conflicting_off'])
def test_interrupted_start_rejects_uncertain_or_conflicting_closure(defect):
    rows = interrupted_chain()
    if defect == 'missing_off': rows.pop(4)
    elif defect == 'duplicate_dispatch': rows.insert(2, deepcopy(rows[1]))
    elif defect == 'active': rows.insert(3, chain()[3])
    elif defect == 'reordered': rows[2], rows[3] = rows[3], rows[2]
    elif defect == 'hash': rows[0]['event_id'] = 'invalid'
    elif defect == 'unknown_off': rows[4]['outcome']['accepted_unambiguous'] = False
    elif defect == 'receipt_hash': rows[4]['outcome']['receipt_sha256'] = 'invalid'
    elif defect == 'other_entity': rows[4]['outcome']['entity_id'] = 'switch.other'
    elif defect == 'wrong_attempt': rows[3]['attempt'] = 2
    elif defect == 'future_off': rows = interrupted_chain(elapsed_us=800_000_000)
    elif defect == 'manual': rows[-1]['manual_off_active'] = True
    elif defect == 'unknown_action': rows.append(event('unknown', {'execution_id':rows[0]['execution_id']}))
    elif defect == 'credit': rows[-1]['command_accounted_mixing_seconds'] = 60
    elif defect == 'completed_program': rows[-1]['command_program_completed'] = True
    elif defect == 'identity': rows[1]['device_id'] = 'other'
    elif defect == 'conflicting_off': rows[1]['command_off_receipt'] = {'different':True}
    if defect != 'hash':
        rows = [event(row['action'], mixer._body(row)) for row in rows]
    result = mixer.project_mixer_sessions(rows, now=NOW+timedelta(seconds=700))
    assert not result['session_history_valid']
    assert result['mixer_session'] is None


@pytest.mark.parametrize('state', ['ON', 'OFF'])
@pytest.mark.parametrize('defect', ['missing', 'other_attempt', 'other_channel', 'offline', 'unaccepted'])
def test_interrupted_start_requires_correlated_controller_proof(state, defect):
    rows = interrupted_chain()
    receipt = rows[2]['on_outcome'] if state == 'ON' else rows[4]['outcome']
    proof = receipt['controller_acceptance']
    if defect == 'missing': receipt.pop('controller_acceptance')
    elif defect == 'other_attempt': proof['attempt_id'] = 'OTHER:OFF:1'
    elif defect == 'other_channel': proof['channel'] = 4
    elif defect == 'offline': proof['availability'] = 'offline'
    elif defect == 'unaccepted': proof['accepted'] = False
    receipt['receipt_sha256'] = ca.digest({k:v for k,v in receipt.items() if k != 'receipt_sha256'})
    if state == 'OFF': rows[-1]['command_off_receipt'] = deepcopy(receipt)
    rows = [event(row['action'], mixer._body(row)) for row in rows]
    assert mixer.closed_interrupted_command_session(rows, now=NOW+timedelta(seconds=700)) is None


@pytest.mark.parametrize('field,value', [('controller_acceptance_required', False),
    ('control_completed', True), ('objective_satisfied', True), ('physical_outcome_verified', True),
    ('physical_state', 'OFF'), ('commanded_runtime_seconds', 60),
    ('accounted_mixing_seconds', 60), ('verified_runtime_seconds', 60)])
def test_interrupted_start_cannot_claim_completed_work(field, value):
    rows = interrupted_chain()
    rows[-1][field] = value
    rows[-1] = event(rows[-1]['action'], mixer._body(rows[-1]))
    assert mixer.closed_interrupted_command_session(rows, now=NOW+timedelta(seconds=700)) is None


def no_send_recovered_chain(*, at, session, identity='ROOTLINE-AUX-NO-SEND', reported=False):
    # Synthetic identities/permit; production ECFC chronology and writer shape.
    claim = chain(at=at, session=session, identity=identity)[0]
    claim = event('claim_auxiliary_before_on',
        {**claim, 'provider_capacity_permit':'home_assistant:synthetic-test'})
    off = receipt(claim, 'OFF', at=at+timedelta(minutes=7), attempt=2)
    if reported:
        off.pop('controller_acceptance')
        stamp=off['command_attempted_at']
        off['confirmation_scope']='ha_service_and_addon_report'
        off['reported_confirmation']={'version':'rootline_ha_reported_command.v1',
            'accepted':True,'status':'ha_report_confirmed','service_command_attempted':True,
            'confirmation_scope':'ha_service_and_addon_report','physical_state_proof':False,
            'mqtt_retained':False,'device_id':off['device_id'],'channel':2,'state':'OFF',
            'attempt_id':off['idempotency_key'],'entity_id':off['entity_id'],
            'topic':'cube2ha/switch/100204d497/toggle_2/state','report_digest':'a'*64,
            'issued_at':stamp,'expires_at':(ca.moment(stamp)+timedelta(seconds=30)).isoformat(),
            'consumed_at':stamp,'service_started_at':stamp,'service_completed_at':stamp,'reported_at':stamp}
        off['receipt_sha256']=ca.digest({k:v for k,v in off.items() if k!='receipt_sha256'})
    terminal=ca.terminal(claim,off,now=at+timedelta(minutes=7),reason='interrupted_start_or_invalid_deadline')
    terminal.update(on_not_dispatched=True,command_program_completed=False,command_accounted_mixing_seconds=0,accounted_mixing_seconds=0,control_completed=False)
    return [claim,event('claim_auxiliary_dispatch',claim),
        event('record_auxiliary_on_outcome',{**{k:v for k,v in claim.items() if k not in {'action','event_id'}},'on_attempts':1,'on_outcome':{
            'status':'home_assistant_command_not_sent','accepted_unambiguous':False,'provider_command_attempted':False}}),
        event('claim_auxiliary_off_attempt',{'execution_id':identity,'attempt':1}),
        event('contain_auxiliary_device',{**claim,'reason':'off_command_failed_or_unknown','on_not_dispatched':True}),
        event('claim_auxiliary_off_attempt',{'execution_id':identity,'attempt':2}),
        event('record_auxiliary_off_outcome',{'execution_id':identity,'attempt':2,'outcome':off}),
        event('record_auxiliary_completed',terminal)]


@pytest.mark.parametrize('reported',[False,True])
def test_proven_no_send_continues_same_reservation_without_credit_or_replay(reported):
    first=chain(at=NOW-timedelta(minutes=40),elapsed_us=712_411_341,session=mixer.initial_session(NOW),identity='FIRST')
    second_at=NOW-timedelta(minutes=20)
    session=mixer.project_mixer_sessions(first,now=second_at)['mixer_session']
    second=no_send_recovered_chain(at=second_at,session=session,reported=reported)
    rows=first+second
    projected=mixer.project_mixer_sessions(rows,now=NOW)
    assert projected['session_history_valid']
    assert projected['session_reserved_microseconds']==1_312_411_341
    assert projected['command_accounted_microseconds']==712_411_341
    assert projected['known_residual_microseconds']==600_000_000
    child=projected['mixer_session']
    assert child['kind']=='continuation' and child['session_number']==3
    assert child['root_execution_id']==second[0]['execution_id']
    assert child['reservation_id']==session['reservation_id']
    assert mixer.session_key(child)!=mixer.session_key(session)
    continued=chain(at=NOW,session=child,identity='NEW-CHILD')
    done=mixer.project_mixer_sessions(rows+continued,now=NOW+timedelta(minutes=11))
    assert done['session_history_valid']
    assert done['session_reserved_microseconds']==1_312_411_341
    assert done['command_accounted_microseconds']==1_312_411_341
    assert done['mixer_session']['kind']=='reservation'
    assert done['mixer_session']['maximum_duration_seconds']==487
    last=chain(at=NOW+timedelta(minutes=12),session=done['mixer_session'],duration=487,identity='FINAL')
    final=mixer.project_mixer_sessions(rows+continued+last,now=NOW+timedelta(minutes=21))
    assert final['session_history_valid'] and final['mixer_session'] is None
    assert final['command_accounted_microseconds']==1_799_411_341
    assert final['command_shortfall_microseconds']==588_659  # unchanged whole-second limit


@pytest.mark.parametrize('defect',['attempted','unknown','accepted_on','missing_off','retained','wrong_attempt',
    'stale_off','later_hold','later_off','manual','active','hash','credit','hold_channel','hold_device','hold_binding','hold_receipt'])
def test_no_send_residual_never_refunds_uncertain_or_unclosed_start(defect):
    rows=no_send_recovered_chain(at=NOW-timedelta(minutes=20),session=mixer.initial_session(NOW),reported=True)
    if defect=='attempted': rows[2]['on_outcome']['provider_command_attempted']=True
    if defect=='unknown': rows[2]['on_outcome']['provider_command_attempted']=None
    if defect=='accepted_on': rows[2]['on_outcome']['accepted_unambiguous']=True
    if defect=='missing_off': rows.pop(-2)
    if defect=='retained': rows[-1]['command_off_receipt']['reported_confirmation']['mqtt_retained']=True
    if defect=='wrong_attempt': rows[5]['attempt']=rows[6]['attempt']=3
    if defect=='stale_off': rows[-1]['command_off_receipt']['reported_confirmation']['reported_at']=(NOW-timedelta(hours=1)).isoformat()
    if defect=='later_hold': rows.insert(-1,deepcopy(rows[4]))
    if defect=='later_off': rows.insert(-1,event('claim_auxiliary_off_attempt',{'execution_id':rows[0]['execution_id'],'attempt':3}))
    if defect=='manual': rows[-1]['manual_isolation_active']=True
    if defect=='active': rows.insert(3,event('mark_auxiliary_active',rows[0]))
    if defect=='credit': rows[-1]['command_accounted_mixing_seconds']=1
    if defect=='hold_channel': rows[4]['channel']=1
    if defect=='hold_device': rows[4]['device_id']='OTHER'
    if defect=='hold_binding': rows[4]['eligibility_id']='OTHER'
    if defect=='hold_receipt': rows[4]['command_off_receipt']=deepcopy(rows[-1]['command_off_receipt'])
    # Rehash semantic defects so failures cannot rely on stale event hashes.
    if defect!='hash':
        rows=[event(row['action'],{k:v for k,v in row.items() if k not in {'action','event_id'}}) for row in rows]
    else: rows[-1]['event_id']='FORGED'
    result=mixer.project_mixer_sessions(rows,now=NOW)
    assert not result['session_history_valid']
    assert result['mixer_session'] is None and result['known_residual_microseconds']==0
    assert result['session_reserved_microseconds']==600_000_000
    assert result['command_accounted_microseconds']==0


def test_no_send_hold_may_carry_its_actual_earlier_confirmed_off():
    rows=no_send_recovered_chain(at=NOW-timedelta(minutes=20),session=mixer.initial_session(NOW))
    earlier=receipt(rows[0],'OFF',at=NOW-timedelta(minutes=19),attempt=1)
    rows[4]['command_off_receipt']=earlier
    rows.insert(4,event('record_auxiliary_off_outcome',{
        'execution_id':rows[0]['execution_id'],'attempt':1,'outcome':earlier}))
    rows=[event(row['action'],{k:v for k,v in row.items() if k not in {'action','event_id'}}) for row in rows]
    result=mixer.project_mixer_sessions(rows,now=NOW)
    assert result['session_history_valid'] and result['known_residual_microseconds']==600_000_000
    assert result['command_accounted_microseconds']==0


@pytest.mark.parametrize('seconds',[1,29,30,31])
def test_future_mixer_runtime_must_outlast_existing_dispatch_window(seconds):
    value,_,_=artifact([],now=NOW,duration=seconds)
    assert value['eligible'] is (seconds>30)
    if seconds<=30:
        assert value['status']=='mixing_runtime_below_dispatch_window'


@pytest.mark.parametrize("last_elapsed,completed", [(635_350_732, True), (599_000_000, False)])
def test_task_label_uses_real_command_accounting_without_physical_credit(last_elapsed, completed):
    rows = []; at = NOW
    for number in range(3):
        session = mixer.project_mixer_sessions(rows, now=at)["mixer_session"]
        elapsed = last_elapsed if number == 2 else 600_000_000
        rows.extend(chain(at=at, session=session, elapsed_us=elapsed, identity="LABEL-"+str(number)))
        at += timedelta(microseconds=elapsed+1_000_000)
    original = deepcopy(rows)
    with ca.scope(ENV), timed_control_scope(ENV):
        result = build_auxiliary_tasks(batch={}, verified_mixing=rows,
            mixing_history_complete_through=at.isoformat(), now=at)
    task = result["irrigation_auxiliary_tasks"][0]
    assert (task["decision"] == "Completed") is completed
    assert task["controller_completed_minutes_today"] == 0
    assert task["physical_mixing_outcome"] == "Unknown"
    if completed:
        assert task["command_accounted_seconds_today"] == 1835.350732
        assert task["command_shortfall_seconds_today"] == 0
        assert task["planned_seconds"] == 0
        assert task["reason"] == "daily_command_mixing_target_met"
    else:
        assert task["command_shortfall_seconds_today"] == 1
    assert rows == original

# Final OFF after an attempted ambiguous ON is closure, never accepted mixing.
UNKNOWN_CAPTURE = json.loads((Path(__file__).parent/'fixtures/rootline_mixer_closed_unknown.json').read_text())
UNKNOWN_NOW = datetime.fromisoformat(UNKNOWN_CAPTURE['observed_at'])


def unknown_chain(*, at=NOW-timedelta(seconds=700), duration=41, exposure=362,
                  attempts=2, earlier_outcomes=False, session=None, identity='SYNTHETIC-UNKNOWN'):
    claim = chain(at=at,duration=duration,session=session,identity=identity)[0]
    on = {'status':'provider_outcome_ambiguous','provider':'home_assistant',
        'accepted_unambiguous':False,'provider_command_attempted':True,
        'command_attempted_at':(at+timedelta(seconds=1)).isoformat()}
    rows = [claim,event('claim_auxiliary_dispatch',mixer._body(claim)),
        event('record_auxiliary_on_outcome',{**mixer._body(claim),'on_attempts':1,'on_outcome':on})]
    for attempt in range(1,attempts+1):
        stamp = at+timedelta(seconds=2+attempt)
        barrier = {'execution_id':identity,'attempt':attempt,'shutdown_retry_contract':'rootline_controller_shutdown.v1',
            'shutdown_attempt_claimed_at':stamp.isoformat()}
        rows.append(event('claim_auxiliary_off_attempt',barrier))
        if attempt==attempts:
            off = receipt(claim,'OFF',at=at+timedelta(seconds=exposure),attempt=attempt)
            rows.append(event('record_auxiliary_off_outcome',{**barrier,'outcome':off}))
        elif earlier_outcomes:
            rows.append(event('record_auxiliary_off_outcome',{**barrier,'outcome':{'status':'provider_outcome_ambiguous',
                'accepted_unambiguous':False,'provider_command_attempted':True,'command_attempted_at':stamp.isoformat()}}))
        if attempt==1 and attempts>1:
            rows.append(event('contain_auxiliary_device',{**claim,'state':'claimed_recovery_required',
                'reason':'off_command_failed_or_unknown','shutdown_verified':False,'command_duty_closed':False}))
    terminal = ca.terminal(claim,off,now=at+timedelta(seconds=exposure-1),reason='interrupted_start_or_invalid_deadline')
    terminal.update(command_program_completed=False,control_completed=False,physical_outcome='Unknown',
        fertilizer_delivery_verified=False,accounted_mixing_seconds=0,command_accounted_mixing_seconds=0)
    rows.append(event('record_auxiliary_completed',terminal))
    return rows


def rehash_unknown(rows):
    claim = next((r for r in rows if r['action']=='claim_auxiliary_before_on'),None)
    result = []
    for row in rows:
        action = row['action']; body = mixer._body(row)
        if action in {'contain_auxiliary_device','record_auxiliary_completed'} and claim:
            body.update(action=claim['action'],event_id=store._event_id(claim['action'],mixer._body(claim)))
        result.append(event(action,body))
    return result


def test_saved_closed_unknown_child_charges_shared_root_excess_without_credit_or_refund():
    history = deepcopy(UNKNOWN_CAPTURE['history']); original = deepcopy(history)
    target = [r for r in history if r.get('execution_id')==UNKNOWN_CAPTURE['unknown_execution_id']]
    closure = mixer.closed_unknown_interrupted_session(target,now=UNKNOWN_NOW)
    assert closure['uncertain_microseconds']==362_422_205
    assert ca.duty_closed(closure['terminal']) and ca.terminal_matches_rows(closure['terminal'],target)
    assert ca.command_seconds(closure['terminal'])==0
    assert mixer.closed_command_session(target,now=UNKNOWN_NOW) is None
    assert mixer.closed_no_send_command_session(target,now=UNKNOWN_NOW) is None
    result = mixing_daily_accounting(history,now=UNKNOWN_NOW)
    assert result['history_valid'] and result['session_history_valid']
    assert result['command_accounted_microseconds']==1_239_682_406
    assert result['command_shortfall_microseconds']==560_317_594
    assert result['session_reserved_microseconds']==1_602_104_611
    assert result['session_count']==3 and result['known_residual_microseconds']==0
    assert result['mixer_session']['kind']=='reservation'
    assert result['mixer_session']['maximum_duration_seconds']==197
    assert result['mixer_session']['root_execution_id'] is None
    assert result['physical_outcome']=='Unknown' and not result['premix_command_accepted']
    assert mixing_daily_accounting(history,now=UNKNOWN_NOW)==result and history==original
    later = mixing_daily_accounting(history,now=UNKNOWN_NOW+timedelta(days=1))
    assert later['session_history_valid'] and later['session_count']==0
    assert later['session_reserved_microseconds']==0 and later['mixer_session']['session_number']==1


@pytest.mark.parametrize('attempts',[1,2,3,15])
@pytest.mark.parametrize('earlier_outcomes',[False,True])
def test_closed_unknown_missing_earlier_off_outcomes_or_canonical_unknown_outcomes(attempts,earlier_outcomes):
    rows = unknown_chain(attempts=attempts,earlier_outcomes=earlier_outcomes)
    before = deepcopy(rows)
    result = mixer.project_mixer_sessions(rows,now=NOW)
    assert result['session_history_valid'] and result['session_count']==1
    assert result['session_reserved_microseconds']==362_000_000
    assert result['command_accounted_microseconds']==result['known_residual_microseconds']==0
    assert result['mixer_session']['kind']=='reservation' and rows==before


@pytest.mark.parametrize('action',['claim_auxiliary_before_on','claim_auxiliary_dispatch','record_auxiliary_on_outcome',
    'claim_auxiliary_off_attempt','record_auxiliary_off_outcome','record_auxiliary_completed'])
@pytest.mark.parametrize('defect',['missing','duplicate','forged','reordered'])
def test_closed_unknown_requires_every_unique_ordered_canonical_edge(action,defect):
    rows=unknown_chain(); selected=next(r for r in rows if r['action']==action)
    if defect=='missing':rows.remove(selected)
    elif defect=='duplicate':rows.append(deepcopy(selected))
    elif defect=='forged':selected['event_id']='FORGED'
    else:rows.remove(selected);rows.insert(0,selected) if action!='claim_auxiliary_before_on' else rows.append(selected)
    if action=='record_auxiliary_on_outcome' and defect=='missing':
        # Consumed dispatch may outlive an interrupted ON-outcome writer. Only
        # full final-OFF closure makes its conservative exposure chargeable.
        assert mixer.closed_unknown_interrupted_session(rows,now=NOW) is not None
        result=mixer.project_mixer_sessions(rows,now=NOW)
        assert result['session_history_valid'] and result['command_accounted_microseconds']==0
        assert result['session_reserved_microseconds']==362_000_000
        return
    assert mixer.closed_unknown_interrupted_session(rows,now=NOW) is None
    result=mixer.project_mixer_sessions(rows,now=NOW)
    assert not result['session_history_valid'] and result['mixer_session'] is None


@pytest.mark.parametrize('defect',['active','accepted_on','not_attempted','on_too_late','on_foreign_target',
    'manual_hold','manual_flag','wrong_hold_hash','late_hold','duplicate_hold','wrong_terminal_reason',
    'terminal_credit','terminal_numeric_false','on_bool_attempts','barrier_bool_attempt','changed_dispatch',
    'missing_retry','outcome_wrong_attempt','outcome_before_barrier','future_off','off_foreign_target',
    'unconfirmed_off','accepted_earlier_off','outcome_foreign_identity','extra_on','trailing_obligation'])
def test_closed_unknown_semantic_adversaries_with_recomputed_event_hashes(defect):
    rows=unknown_chain(earlier_outcomes=True);claim=rows[0];on=rows[2]
    hold=next(r for r in rows if r['action']=='contain_auxiliary_device')
    barriers=[r for r in rows if r['action']=='claim_auxiliary_off_attempt']
    outcomes=[r for r in rows if r['action']=='record_auxiliary_off_outcome'];terminal=rows[-1]
    if defect=='active':rows.insert(3,event('mark_auxiliary_active',{**mixer._body(claim),'state':'Active'}))
    elif defect=='accepted_on':on['on_outcome']['accepted_unambiguous']=True
    elif defect=='not_attempted':on['on_outcome']['provider_command_attempted']=False
    elif defect=='on_too_late':on['on_outcome']['command_attempted_at']=claim['primary_stop_deadline']
    elif defect=='on_foreign_target':on['on_outcome']['device_id']='OTHER'
    elif defect=='manual_hold':hold['reason']='manual_off'
    elif defect=='manual_flag':hold['manual_isolation_active']=True
    elif defect=='wrong_hold_hash':hold['event_id']='FORGED'
    elif defect=='late_hold':rows.remove(hold);rows.append(hold)
    elif defect=='duplicate_hold':rows.insert(5,deepcopy(hold))
    elif defect=='wrong_terminal_reason':terminal['reason']='primary_deadline_reached'
    elif defect=='terminal_credit':terminal['command_accounted_mixing_seconds']=41
    elif defect=='terminal_numeric_false':terminal['control_completed']=0
    elif defect=='on_bool_attempts':on['on_attempts']=True
    elif defect=='barrier_bool_attempt':barriers[0]['attempt']=True
    elif defect=='changed_dispatch':rows[1]['maximum_duration_seconds']=42
    elif defect=='missing_retry':rows.remove(barriers[0]);rows.remove(outcomes[0])
    elif defect=='outcome_wrong_attempt':outcomes[-1]['attempt']=3
    elif defect=='outcome_before_barrier':rows.remove(outcomes[-1]);rows.insert(3,outcomes[-1])
    elif defect=='future_off':outcomes[-1]['outcome']['accepted_at']=(NOW+timedelta(seconds=1)).isoformat()
    elif defect=='off_foreign_target':outcomes[-1]['outcome']['device_id']='OTHER'
    elif defect=='unconfirmed_off':outcomes[-1]['outcome'].pop('controller_acceptance')
    elif defect=='accepted_earlier_off':outcomes[0]['outcome']['accepted_unambiguous']=True
    elif defect=='outcome_foreign_identity':outcomes[-1]['execution_id']='OTHER'
    elif defect=='extra_on':rows.append(deepcopy(on))
    else:rows.append(event('claim_auxiliary_off_attempt',{**mixer._body(barriers[-1]),'attempt':3}))
    if defect!='wrong_hold_hash':rows=rehash_unknown(rows)
    original=deepcopy(rows)
    assert mixer.closed_unknown_interrupted_session(rows,now=NOW) is None
    result=mixer.project_mixer_sessions(rows,now=NOW)
    assert not result['session_history_valid'] and result['mixer_session'] is None and rows==original


@pytest.mark.parametrize('exposure',[1_799,1_800,1_801,3_600])
def test_closed_unknown_same_day_ceiling_cannot_be_waived_by_off(exposure):
    at=NOW-timedelta(seconds=4_000)
    rows=unknown_chain(at=at,duration=41,exposure=exposure)
    result=mixer.project_mixer_sessions(rows,now=NOW)
    assert result['session_history_valid'] and result['session_reserved_microseconds']==exposure*1_000_000
    assert result['mixer_session'] is None  # <=1 second spare is below managed start window.
    assert result['command_accounted_microseconds']==0


def test_closed_unknown_cross_midnight_charges_only_current_overlap_and_later_clears():
    at=datetime.fromisoformat('2026-12-05T21:59:30+00:00')
    rows=unknown_chain(at=at,duration=30,exposure=50)
    result=mixer.project_mixer_sessions(rows,now=at+timedelta(seconds=60))
    assert result['session_history_valid'] and result['session_reserved_microseconds']==20_000_000
    assert result['session_count']==1 and result['command_accounted_microseconds']==0
    assert result['known_residual_microseconds']==0
    assert result['mixer_session']['remaining_microseconds']==1_780_000_000
    later=mixer.project_mixer_sessions(rows,now=at+timedelta(days=2))
    assert later['session_history_valid'] and later['session_reserved_microseconds']==0
    assert later['session_count']==0
    assert not mixer.project_mixer_sessions(rows,now=at+timedelta(seconds=25))['session_history_valid']


def test_closed_unknown_consumes_six_session_limit_and_cannot_reuse_burned_child():
    at=NOW-timedelta(seconds=2_000);rows=[]
    for index in range(6):
        proposal=mixer.project_mixer_sessions(rows,now=at)['mixer_session']
        rows.extend(unknown_chain(at=at,duration=41,exposure=42,attempts=1,session=proposal,identity='UNKNOWN-'+str(index)))
        at+=timedelta(seconds=50)
    result=mixer.project_mixer_sessions(rows,now=NOW)
    assert result['session_history_valid'] and result['session_count']==6
    assert result['mixer_session'] is None and result['session_reserved_microseconds']==252_000_000
    history=deepcopy(UNKNOWN_CAPTURE['history'])
    burned=next(r['mixer_session'] for r in history if r.get('execution_id')==UNKNOWN_CAPTURE['unknown_execution_id'] and r['action']=='claim_auxiliary_before_on')
    history.extend(chain(at=UNKNOWN_NOW,duration=41,session=burned,identity='REPLAY-BURNED-ROOT'))
    blocked=mixer.project_mixer_sessions(history,now=UNKNOWN_NOW+timedelta(seconds=50))
    assert not blocked['session_history_valid'] and blocked['mixer_session'] is None


@pytest.mark.parametrize('defect',['transition','notification_identity','inherited_hash','terminal_field','foreign_execution'])
def test_closed_unknown_saved_notification_must_link_exact_terminal(defect):
    rows=[deepcopy(r) for r in UNKNOWN_CAPTURE['history'] if r.get('execution_id')==UNKNOWN_CAPTURE['unknown_execution_id']]
    notification=rows[-1]
    if defect=='transition':notification['transition_event_id']='OTHER'
    elif defect=='notification_identity':notification['notification_identity']='OTHER:Completed'
    elif defect=='inherited_hash':notification['event_id']='FORGED'
    elif defect=='terminal_field':notification['physical_outcome']='Verified'
    else:notification['execution_id']='OTHER'
    assert mixer.closed_unknown_interrupted_session(rows,now=UNKNOWN_NOW) is None


@pytest.mark.parametrize('defect',['manual_numeric_zero','manual_string','manual_null','carried_old_off',
    'hidden_claim_on','hold_numeric_false','hold_float_attempts'])
def test_closed_unknown_rejects_malformed_or_hidden_command_fields(defect):
    rows=unknown_chain();claim=rows[0];hold=next(r for r in rows if r['action']=='contain_auxiliary_device')
    if defect=='manual_numeric_zero':claim['manual_off_active']=0
    elif defect=='manual_string':claim['manual_off_active']='false'
    elif defect=='manual_null':claim['manual_off_active']=None
    elif defect=='carried_old_off':claim['command_off_receipt']=rows[-1]['command_off_receipt']
    elif defect=='hidden_claim_on':claim['on_outcome']={'accepted_unambiguous':True}
    elif defect=='hold_numeric_false':hold['shutdown_verified']=0
    else:hold['on_attempts']=0.0
    rows=rehash_unknown(rows)
    assert mixer.closed_unknown_interrupted_session(rows,now=NOW) is None


def test_closed_unknown_remaining_ceiling_is_not_accepted_shortfall_or_full_programme():
    history=deepcopy(UNKNOWN_CAPTURE['history'])
    before=mixer.project_mixer_sessions(history,now=UNKNOWN_NOW)
    proposal=before['mixer_session']
    assert before['command_shortfall_microseconds']==560_317_594
    assert proposal['remaining_microseconds']==197_895_389
    assert proposal['maximum_duration_seconds']==197  # floor, never round upward
    history.extend(chain(at=UNKNOWN_NOW,duration=197,session=proposal,identity='SYNTHETIC-FRESH-REMAINDER'))
    after=mixer.project_mixer_sessions(history,now=UNKNOWN_NOW+timedelta(seconds=198))
    assert after['session_history_valid'] and after['session_count']==4
    assert after['session_reserved_microseconds']==1_799_104_611
    assert after['command_accounted_microseconds']==1_436_682_406
    assert after['command_shortfall_microseconds']==363_317_594
    assert mixer.DAY_CAP-after['session_reserved_microseconds']==895_389
    assert after['mixer_session'] is None  # fraction cannot become a new ON
    assert after['physical_outcome']=='Unknown'


def missing_on_chain(**kwargs):
    return [r for r in unknown_chain(**kwargs) if r['action']!='record_auxiliary_on_outcome']


def test_consumed_dispatch_without_on_outcome_closes_exposure_not_mixing_or_refund():
    at=datetime.fromisoformat('2026-12-09T00:00:42.829015+02:00')
    rows=missing_on_chain(at=at,duration=600,exposure=10_167.183587,
        attempts=34,earlier_outcomes=True,session=mixer.initial_session(at))
    rows.insert(0,event('record_auxiliary_eligibility',{'execution_id':rows[0]['execution_id'],'eligible':True}))
    original=deepcopy(rows)
    assert len(rows)==73
    now=at+timedelta(hours=10)
    closed=mixer.closed_unknown_interrupted_session(rows,now=now)
    assert closed['uncertain_microseconds']==10_167_183_587
    assert ca.duty_closed(closed['terminal'])
    assert mixer.closed_no_send_command_session(rows,now=now) is None
    result=mixer.project_mixer_sessions(rows,now=now)
    assert result['session_history_valid'] and result['session_count']==1
    assert result['session_reserved_microseconds']==10_167_183_587
    assert result['command_accounted_microseconds']==result['known_residual_microseconds']==0
    assert result['mixer_session'] is None
    next_day=mixer.project_mixer_sessions(rows,now=now+timedelta(days=1))
    assert next_day['session_history_valid'] and next_day['session_count']==0
    assert next_day['session_reserved_microseconds']==next_day['command_accounted_microseconds']==0
    assert next_day['mixer_session']['maximum_duration_seconds']==600
    assert next_day['mixer_session']['kind']=='reservation'
    assert rows==original


@pytest.mark.parametrize('defect',['missing_dispatch','duplicate_dispatch','dispatch_after_off',
    'changed_dispatch','missing_final_off','unconfirmed_off','foreign_off','retained_off',
    'missing_terminal','duplicate_terminal','terminal_credit','numeric_closure','active',
    'hidden_on_receipt','hidden_on_outcome','manual','missing_barrier','extra_barrier',
    'outcome_before_barrier','future_off','terminal_hash','duplicate_on'])
def test_missing_on_closure_requires_complete_unambiguous_off_and_exact_consumed_history(defect):
    rows=missing_on_chain(duration=600,exposure=700,attempts=3,earlier_outcomes=True)
    claim=rows[0];terminal=rows[-1]
    barriers=[r for r in rows if r['action']=='claim_auxiliary_off_attempt']
    final=next(r for r in rows if r['action']=='record_auxiliary_off_outcome' and r['attempt']==3)
    if defect=='missing_dispatch':rows.pop(1)
    elif defect=='duplicate_dispatch':rows.insert(2,deepcopy(rows[1]))
    elif defect=='dispatch_after_off':rows.append(rows.pop(1))
    elif defect=='changed_dispatch':rows[1]['maximum_duration_seconds']=599
    elif defect=='missing_final_off':rows.remove(final)
    elif defect=='unconfirmed_off':final['outcome'].pop('controller_acceptance')
    elif defect=='foreign_off':final['outcome']['device_id']='OTHER'
    elif defect=='retained_off':final['outcome']['controller_acceptance']['retained']=True
    elif defect=='missing_terminal':rows.remove(terminal)
    elif defect=='duplicate_terminal':rows.append(deepcopy(terminal))
    elif defect=='terminal_credit':terminal['command_accounted_mixing_seconds']=600
    elif defect=='numeric_closure':terminal['command_duty_closed']=1
    elif defect=='active':rows.insert(2,event('mark_auxiliary_active',{**mixer._body(claim),'state':'Active'}))
    elif defect=='hidden_on_receipt':claim['command_on_receipt']={'accepted_unambiguous':True}
    elif defect=='hidden_on_outcome':claim['on_outcome']={'accepted_unambiguous':True}
    elif defect=='manual':claim['manual_off_active']=True
    elif defect=='missing_barrier':rows.remove(barriers[1])
    elif defect=='extra_barrier':rows.append(event('claim_auxiliary_off_attempt',{**mixer._body(barriers[-1]),'attempt':4}))
    elif defect=='outcome_before_barrier':rows.remove(final);rows.insert(2,final)
    elif defect=='future_off':final['outcome']['accepted_at']=(NOW+timedelta(days=1)).isoformat()
    elif defect=='terminal_hash':terminal['event_id']='FORGED'
    elif defect=='duplicate_on':
        on=unknown_chain()[2]
        rows[2:2]=[on,deepcopy(on)]
    if defect!='terminal_hash':rows=rehash_unknown(rows)
    original=deepcopy(rows)
    assert mixer.closed_unknown_interrupted_session(rows,now=NOW) is None
    result=mixer.project_mixer_sessions(rows,now=NOW)
    assert not result['session_history_valid'] and result['mixer_session'] is None
    assert result['command_accounted_microseconds']==result['known_residual_microseconds']==0
    assert rows==original


def closed_unknown_containment(rows,monkeypatch,*,holds=None,device=mixer.DEVICE):
    holds=holds if holds is not None else [r for r in rows if r['action']=='contain_auxiliary_device']
    statements=[]
    class Read:
        def execute(self,sql,params=None):
            assert sql.strip().lower().startswith('select')
            statements.append(sql)
        def fetchall(self):return [(r,) for r in holds]
        def fetchone(self):return (UNKNOWN_NOW,)
    monkeypatch.setattr(store,'_managed_edge_rows',lambda cur,identity:[r for r in rows if r.get('execution_id')==identity])
    result=store._auxiliary_containment_state(Read(),device)
    assert statements
    return result


def test_saved_closed_unknown_resolves_exact_automatic_hold_through_canonical_store(monkeypatch):
    rows=[deepcopy(r) for r in UNKNOWN_CAPTURE['history'] if r.get('execution_id')==UNKNOWN_CAPTURE['unknown_execution_id']]
    before=deepcopy(rows); accounting=mixer.project_mixer_sessions(rows,now=UNKNOWN_NOW)
    assert closed_unknown_containment(rows,monkeypatch)=={'contained':False,
        'resolution_evidence':next(r for r in rows if r['action']=='record_auxiliary_completed')}
    assert mixer.project_mixer_sessions(rows,now=UNKNOWN_NOW)==accounting and rows==before


@pytest.mark.parametrize('defect',['missing_terminal','bad_terminal_hash','missing_final_off','ambiguous_final_off',
    'manual_hold','foreign_hold','separate_hold','injection_device','unknown_hold_identity'])
def test_closed_unknown_store_does_not_clear_unproven_or_unrelated_holds(defect,monkeypatch):
    rows=[deepcopy(r) for r in UNKNOWN_CAPTURE['history'] if r.get('execution_id')==UNKNOWN_CAPTURE['unknown_execution_id']]
    held=next(r for r in rows if r['action']=='contain_auxiliary_device');holds=[held];device=mixer.DEVICE
    terminal=next(r for r in rows if r['action']=='record_auxiliary_completed')
    off=next(r for r in rows if r['action']=='record_auxiliary_off_outcome')
    if defect=='missing_terminal':rows.remove(terminal)
    elif defect=='bad_terminal_hash':terminal['event_id']='FORGED'
    elif defect=='missing_final_off':rows.remove(off)
    elif defect=='ambiguous_final_off':off['outcome']['accepted_unambiguous']=False
    elif defect=='manual_hold':held['manual_off_active']=True
    elif defect=='foreign_hold':holds=[{**held,'reason':'manual_isolation'}]
    elif defect=='separate_hold':holds.append({**held,'execution_id':'OTHER','event_id':'OTHER','reason':'manual_isolation'})
    elif defect=='injection_device':device='FERTILIZER-INJECTION-CH1'
    else:held['execution_id']=None
    original=deepcopy(rows)
    assert closed_unknown_containment(rows,monkeypatch,holds=holds,device=device)['contained'] is True
    assert rows==original


def test_closed_unknown_canonical_planner_and_eligibility_keep_current_safety_and_shortfall():
    rows=deepcopy(UNKNOWN_CAPTURE['history']);original=deepcopy(rows)
    power={'observed_at':UNKNOWN_NOW.isoformat(),'battery_soc_pct':90,'solar_power_w':5000,
        'load_power_w':1000,'grid_power_w':0,'battery_power_w':-3000}
    def planned(history,now,power):
        with ca.scope(ENV),timed_control_scope(ENV):
            return build_auxiliary_tasks(batch={},verified_mixing=history,mixing_history_complete_through=now.isoformat(),
                now=now,power=power)['irrigation_auxiliary_tasks'][0]
    task=planned(rows,UNKNOWN_NOW,power)
    assert task['decision']=='Run now' and task['planned_seconds']==197
    assert task['command_shortfall_seconds_today']==560.317594
    assert planned(rows,UNKNOWN_NOW,{})['decision']=='Needs Data'
    value,ctx,safety=artifact(rows,now=UNKNOWN_NOW)
    assert value['eligible'] and value['maximum_duration_seconds']==197
    with ca.scope(ENV),timed_control_scope(ENV):
        assert validate_auxiliary_eligibility(value,now=UNKNOWN_NOW)
        assert revalidate_auxiliary_execution_edge(value,current_context=ctx,current_safety=safety,now=UNKNOWN_NOW)
    assert not artifact(rows,now=UNKNOWN_NOW,duration=198)[0]['eligible']
    session=mixer.project_mixer_sessions(rows,now=UNKNOWN_NOW)['mixer_session']
    rows.extend(chain(at=UNKNOWN_NOW,duration=197,session=session,identity='SYNTHETIC-PLAN-REMAINDER'))
    task=planned(rows,UNKNOWN_NOW+timedelta(seconds=198),power)
    assert task['decision']=='Budget reserved' and task['planned_seconds']==0
    assert task['command_shortfall_seconds_today']==363.317594
    assert task['physical_mixing_outcome']=='Unknown' and original==UNKNOWN_CAPTURE['history']
