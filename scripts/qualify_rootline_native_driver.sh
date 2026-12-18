#!/usr/bin/env bash
# CI-only qualification; no production connection or effect.
set -euo pipefail
probe_env="$RUNNER_TEMP/rootline-$ROOTLINE_PROBE-venv"
probe_evidence="$RUNNER_TEMP/rootline-driver-evidence/$ROOTLINE_PROBE"
mkdir -p "$probe_evidence"
python -m venv "$probe_env"
export ROOTLINE_PROBE_EVIDENCE="$probe_evidence"
"$probe_env/bin/python" -B - <<'PY'
import os
from pathlib import Path
source_path = Path('requirements.txt')
source_bytes = source_path.read_bytes()
source = source_bytes.decode().splitlines()
needle = 'psycopg[binary]>=3.2,<4'
assert source.count(needle) == 1, 'review changed dependency input before continuing'
v = os.environ['ROOTLINE_DRIVER']
probe = os.environ['ROOTLINE_PROBE']
assert (probe, v) in {('production_tuple', '3.3.7'), ('minimum_driver', '3.2.0')}
out = Path(os.environ['ROOTLINE_PROBE_EVIDENCE'])
(out/'constraints.txt').write_text('psycopg=='+v+'\npsycopg-binary=='+v+'\n')
if probe == 'production_tuple':
    (out/'requirements.txt').write_bytes(source_bytes)
else:
    lines = []
    for line in source:
        lines.extend(['psycopg==3.2.0', 'psycopg-binary==3.2.0'] if line == needle else [line])
    (out/'requirements.txt').write_text('\n'.join(lines)+'\n')
assert source_path.read_bytes() == source_bytes
PY
"$probe_env/bin/python" -m pip install --only-binary=psycopg,psycopg-binary \
  --report "$probe_evidence/install.json" -r "$probe_evidence/requirements.txt" \
  -c "$probe_evidence/constraints.txt" -r deploy/home-assistant/test-requirements.txt \
  pytest openai==2.24.0 httpx==0.28.1
"$probe_env/bin/python" -m pip check
"$probe_env/bin/python" -B - <<'PY'
import hashlib, importlib.metadata as metadata, json, os, platform, subprocess, sys
from pathlib import Path
import psycopg, psycopg_binary.pq, pytest
out = Path(os.environ['ROOTLINE_PROBE_EVIDENCE'])
files = ['tests/test_rootline_no_send_preparation_postgres.py',
         'tests/test_rootline_no_send_pair_postgres.py',
         'tests/test_rootline_eligibility_read_scope_postgres.py',
         'tests/test_rootline_prepared_status.py',
         'tests/test_rootline_no_send_scheduling.py',
         'tests/test_rootline_conditions_native.py',
         'tests/test_rootline_conditions_native_postgres.py',
         'tests/test_rootline_reporting_session.py',
         'tests/test_rootline_reporting_cutoff.py',
         'tests/test_rootline_reporting_overlap.py',
         'tests/test_rootline_reporting107.py',
         'tests/test_rootline_eskom_runtime.py',
         'tests/test_rootline_reporting116.py',
         'tests/test_rootline_lifecycle_day_binding.py',
         'tests/test_rootline_auxiliary_closed_interruption.py',
         'tests/test_rootline_owner_injection_programme.py',
         'tests/test_rootline_borehole_ac_backup.py',
         'tests/test_rootline_home_assistant.py',
         'tests/test_rootline_water_energy_plan.py',
         'tests/test_rootline_plan_failure_diagnostics.py',
         'tests/test_rootline_read_diagnostics.py',
         'tests/test_rootline_delivery_reserve.py',
         'tests/test_rootline_reporting_continuity.py',
         'tests/test_rootline_sonoff_transport.py']
sources = files + ['scripts/qualify_rootline_native_driver.sh',
  'tests/test_rootline_specialist_result.py',
  'modules/telemetry/rootline_specialist_result.py',
  'modules/telemetry/rootline_water_energy_plan.py',
  'tests/test_rootline_final_bc_snapshot.py',
  'tests/test_rootline_eligibility_read_scope.py',
  'tests/test_rootline_managed_optional_noop.py',
  'modules/telemetry/rootline_managed_devices_runtime.py',
  'modules/telemetry/rootline_borehole_commissioning.py',
  'modules/telemetry/rootline_execution_runtime.py',
  'modules/oom_sakkie/bounded_postgres_read.py',
  'modules/oom_sakkie/rootline_reassessment_store.py',
  'modules/sales/sam_live_stock_launch_control.py',
  *['modules/telemetry/'+name+'.py' for name in (
    'rootline_ewelink_oauth_store','rootline_ewelink_readback',
    'rootline_ewelink_request_budget','rootline_ifttt_transport',
    'rootline_irrigation_coordinator','rootline_irrigation_execution_store')]]
# Hybrid follow-up: execute the actual raw borehole front door on both tuples;
# other changed pure suites remain selected by the existing audit workflow.
sources += ['modules/telemetry/rootline_energy_policy.py',
  'tests/test_rootline_continuous_borehole.py', 'tests/test_rootline_continuous_demand.py',
  'tests/test_rootline_owner_controls.py', 'tests/test_rootline_owner_energy_controls.py']
# Exact focused control/reporting implementation is pinned for both driver tuples.
sources += ['modules/telemetry/'+name+'.py' for name in (
  'rootline_command_acceptance','rootline_eskom_runtime','rootline_mixer_reservations',
  'rootline_irrigation_lifecycle','rootline_owner_status','rootline_failure_diagnostics','power_service')]
sources += ['tests/test_rootline_mixer_reservations.py']
sources += ['modules/oom_sakkie/telegram_gateway.py',
  'tests/test_rootline_report_recovery.py',
  'modules/oom_sakkie/automatic_reassessment_scheduler.py',
  'modules/oom_sakkie/rootline_reassessment_lifecycle.py',
  'scripts/rootline_accounting_index.py', 'scripts/run_render_production_migrations.py',
  'supabase/migrations/20261210084036_rootline_eskom_device_history_index.sql']
sources += ['supabase/migrations/'+name for name in (
  '202605210001_foundation_migration_log.sql',
  '202605210005_create_telemetry_power_tables.sql',
  '202605220001_create_telemetry_weather_tables.sql',
  '202605230001_create_irrigation_tables.sql',
  '202605230003_create_telemetry_rollup_tables.sql',
  '202607280001_create_rootline_water_energy_plans.sql',
  '202608030001_extend_rootline_fraction_observations.sql')]
# The new portable bridge tests execute the current HA entrypoint and all three
# adapters against synthetic HA/provider interfaces; no vendor login or socket.
sources += ['deploy/home-assistant/test-requirements.txt',
  'tests/test_rootline_ha_observer.py', 'tests/test_rootline_ha_command_adapter.py',
  'tests/test_rootline_ha_reported_command.py',
  *['deploy/home-assistant/custom_components/rootline_observer/'+name+'.py' for name in (
    '__init__','command','protocol','sonoff','reported_command','observer','storage')],
  'modules/telemetry/rootline_home_assistant.py',
  'modules/telemetry/rootline_controller_shutdown.py',
  'modules/telemetry/rootline_camp_confirmation.py']
before = {p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in sources}
revision = subprocess.check_output(['git','rev-parse','HEAD'], text=True).strip()
record = dict(revision=revision, python=platform.python_version(),
  implementation=platform.python_implementation(), executable=sys.executable,
  system=platform.system(), machine=platform.machine(), libc=platform.libc_ver(),
  psycopg=psycopg.__version__, distribution=metadata.version('psycopg'),
  binary_distribution=metadata.version('psycopg-binary'), pq_impl=psycopg.pq.__impl__,
  libpq=psycopg.pq.version(), binary_path=psycopg_binary.pq.__file__,
  binary_sha256=hashlib.sha256(Path(psycopg_binary.pq.__file__).read_bytes()).hexdigest(),
  pytest=metadata.version('pytest'),
  source_sha256=before)
(out/'versions.json').write_text(json.dumps(record,indent=2)+'\n')
print(json.dumps(record,sort_keys=True))
assert revision == os.environ['ROOTLINE_EXPECTED_REVISION']
assert record['system']=='Linux' and record['implementation']=='CPython'
expected_python=os.environ['ROOTLINE_PYTHON']
assert (record['python']==expected_python if expected_python=='3.14.3'
        else tuple(sys.version_info[:2])==(3,12))
assert record['psycopg']==record['distribution']==record['binary_distribution']==os.environ['ROOTLINE_DRIVER']
assert record['pq_impl']=='binary'
if os.environ['ROOTLINE_LIBPQ']:
    assert record['libpq']==int(os.environ['ROOTLINE_LIBPQ']), 'production libpq tuple not reproduced'
assert os.environ['ROOTLINE_DISPOSABLE_POSTGRES_URL']==os.environ['DATABASE_URL']
assert os.environ['DATABASE_URL']=='postgresql://postgres:postgres@127.0.0.1:5432/rootline_no_send_test'
# Both driver tuples use the same disposable CI service and a separate reporting
# database. Creation is idempotent for the second tuple; each test owns its rows.
assert not any(os.getenv(k) for k in ('PGHOSTADDR','PGSERVICE','PGSERVICEFILE','PGOPTIONS'))
reporting_fixtures=[]
for variable, database in (
    ('ROOTLINE_REPORTING_SESSION_TEST_URL','rootline_reporting_session115'),
    ('ROOTLINE_REPORTING_CUTOFF_TEST_URL','rootline_reporting_cutoff_20261120')):
    reporting_url='postgresql://postgres:postgres@127.0.0.1:5432/'+database
    assert os.environ.get(variable,reporting_url)==reporting_url
    os.environ[variable]=reporting_url
    with psycopg.connect(os.environ['DATABASE_URL'],autocommit=True) as db:
        assert db.execute('select current_database(), current_user').fetchone()==('rootline_no_send_test','postgres')
        if not db.execute('select 1 from pg_database where datname=%s',(database,)).fetchone():
            db.execute(psycopg.sql.SQL('CREATE DATABASE {} OWNER postgres').format(psycopg.sql.Identifier(database)))
    with psycopg.connect(reporting_url) as db:
        assert db.execute('select current_database(), current_user').fetchone()==(database,'postgres')
        reporting_fixtures.append(dict(database=database,role='postgres',
            server_version=db.info.server_version,host='127.0.0.1',port=5432))
(out/'reporting-fixtures.json').write_text(json.dumps(reporting_fixtures,indent=2)+'\n')
class Coverage:
    def __init__(self): self.nodes=[]; self.deselected=[]; self.skipped=[]; self.xfail=[]
    def pytest_collection_finish(self, session): self.nodes=[item.nodeid for item in session.items]
    def pytest_deselected(self, items): self.deselected.extend(item.nodeid for item in items)
    def pytest_runtest_logreport(self, report):
        if report.skipped: self.skipped.append(report.nodeid)
        if hasattr(report,'wasxfail'): self.xfail.append(report.nodeid)
coverage=Coverage()
result=pytest.main(['-q','-ra','-p','no:cacheprovider','-o','addopts=',
  '--junitxml='+str(out/'results.xml'),*files], plugins=[coverage])
seen={node.split('::')[0] for node in coverage.nodes}
after = {p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in sources}
report=dict(source_unchanged=before==after, after_sha256=after, exit_code=int(result),nodeids=coverage.nodes,deselected=coverage.deselected,
            skipped=coverage.skipped,xfail_or_xpass=coverage.xfail)
(out/'coverage.json').write_text(json.dumps(report,indent=2)+'\n')
assert before==after
assert result==0 and seen==set(files) and coverage.nodes
assert not coverage.deselected and not coverage.skipped and not coverage.xfail
PY
