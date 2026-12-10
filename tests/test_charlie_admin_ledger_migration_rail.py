from pathlib import Path
from copy import deepcopy
from unittest.mock import patch
import pytest,psycopg
from scripts import run_render_production_migrations as rail
from scripts import charlie_admin_ledger_contract as ledger
from tests import test_charlie_mission_access_migration_rail as security
for name,obj in vars(security).items():
 if hasattr(obj,'_fixture_function_marker') or hasattr(obj,'_pytestfixturefunction'):globals()[name]=obj
ALL=rail.ALLOWLIST[:next(i+1 for i,item in enumerate(rail.ALLOWLIST) if item.migration_id==ledger.MIGRATION_ID)]

@pytest.fixture(autouse=True)
def closed_ledger_profile(request):
 if request.module.__name__==__name__:
  with patch.object(rail,"ALLOWLIST",ALL):yield
 else:yield
@pytest.fixture(autouse=True)
def clear_new_disposable_relation():
 if not security.legacy.DATABASE_URL:pytest.skip('Explicit disposable migration database is not configured in this non-PG job')
 with security.db() as db:db.execute("drop table if exists public.charlie_admin_work_items")

@pytest.fixture
def applied20(prefix):
 with patch.object(rail,'ALLOWLIST',ALL[:-1]):rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
 with security.db() as db:
  db.execute((rail.REPO_ROOT/'supabase/migrations/202607170002_create_charlie_private_executive_interface.sql').read_text(encoding='utf-8').split('create table if not exists public.charlie_owner_intents')[0])
 return security.state()
def test_one_closed_append_preserves_exact_security_prefix():
 assert len(ALL)==21 and ALL[-2].migration_id==rail.charlie_access.MIGRATION_ID and ALL[-1].migration_id==ledger.MIGRATION_ID
 assert rail._allowlist_payload(ALL[:-1])==rail._allowlist_payload(security.ALL)
 assert ledger.MIGRATION_ID not in (*rail.BASELINE_ELIGIBLE_IDS,*rail.LEGACY_ADOPTION_RECEIPT_IDS)
 assert rail._rootline_catalog_scope(ALL)[0]==rail._rootline_catalog_scope(ALL[:-1])[0]+list(ledger.RELATIONS)
def test_complete_receipted20_to21_and_no_write_replay(applied20):
 first=rail.run(security.legacy.DATABASE_URL,security.legacy.ENV);assert first['migrations'][-1]['outcome']=='applied'
 after=security.state()
 for key in ('receipts','anchors','checkpoints','logs'):assert all(x in after[key] for x in applied20[key]) and len(after[key])==len(applied20[key])+1
 assert after['history']==applied20['history'] and after['baselines']==applied20['baselines']
 second=rail.run(security.legacy.DATABASE_URL,security.legacy.ENV);assert second['migrations'][-1]['outcome']=='already_applied'
 assert second['migrations'][-1]['receipt_id']==first['migrations'][-1]['receipt_id'] and security.state()==after
 with security.db() as db:assert ledger.verify(db,rail._catalog_snapshot)['public_client_access'] is False

def test_cannot_batch_missing_security20_into_ledger21(prefix):
 before=security.state()
 with pytest.raises(RuntimeError,match='charlie_ledger_requires_exact_receipted_security_prefix'):rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
 assert security.state()==before
 with security.db() as db:assert db.execute('select to_regclass(%s)',(ledger.TABLE,)).fetchone()[0] is None

@pytest.mark.parametrize('mutation',[
 'alter table public.charlie_admin_work_items disable row level security',
 'alter table public.charlie_admin_work_items add column synthetic_extra text',
 'grant select(title) on public.charlie_admin_work_items to anon',
 'grant select on public.charlie_admin_work_items to service_role',
 'alter table public.charlie_admin_work_items disable trigger all'])
def test_catalogue_acl_and_internal_fk_replay_drift_blocks_without_effect(applied20,mutation):
 rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
 with security.db() as db:db.execute(mutation)
 before=security.state()
 with pytest.raises(RuntimeError):rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
 assert security.state()==before

def test_ledger_ddl_and_log_rollback_after_postcondition_failure(applied20):
 before=security.state();original=rail._verify_migration_readback
 def fail(db,item,**kw):
  if item.migration_id==ledger.MIGRATION_ID:raise RuntimeError('synthetic_ledger_after_sql')
  return original(db,item,**kw)
 with patch.object(rail,'_verify_migration_readback',fail):
  with pytest.raises(RuntimeError,match='migration_transaction_failed_and_rolled_back'):rail.run(security.legacy.DATABASE_URL,security.legacy.ENV)
 assert security.state()==before
 with security.db() as db:assert db.execute('select to_regclass(%s)',(ledger.TABLE,)).fetchone()[0] is None

def test_real_concurrent_ledger_runs_apply_once(applied20):
 from concurrent.futures import ThreadPoolExecutor
 with ThreadPoolExecutor(2) as pool:results=list(pool.map(lambda _:rail.run(security.legacy.DATABASE_URL,security.legacy.ENV),range(2)))
 assert {r['migrations'][-1]['outcome'] for r in results}=={'applied','already_applied'}
 assert len({r['migrations'][-1]['receipt_id'] for r in results})==1
 after=security.state();assert len(after['receipts'])==len(applied20['receipts'])+1
 assert after['history']==applied20['history']


def test_complete_first_apply_trigger_contract_adversaries(applied20):
 with security.db() as db:
  before=ledger.prepare(db,rail._catalog_snapshot)
  db.execute(rail._load_sql(ALL[-1]))
  assert ledger.verify(db,rail._catalog_snapshot,before=before)['prerequisite_catalog_preserved_this_attempt']
  catalog=rail._catalog_snapshot(db,relations=list(ledger.RELATIONS[1:]),functions=[])[0]
  rows=[row for row in catalog['internal_triggers'] if row[12:14]==['public','charlie_admin_work_items']]
  assert len(rows)==8
  ledger._validate_created_fk_triggers(db,rows,before['fk_function_contract'])
  substitutes={0:'other',1:'other',2:'not_generated',3:'D',4:999,5:'changed trigger semantics',6:'other',7:'other',8:'p',9:True,10:True,11:False,12:'other',13:'other',14:'other',15:'other',16:'public',17:'synthetic_function',18:'unexpected arguments',19:'synthetic_unexpected_owner'}
  for index,value in substitutes.items():
   bad=deepcopy(rows);bad[0][index]=value
   with pytest.raises(RuntimeError):ledger._validate_created_fk_triggers(db,bad,before['fk_function_contract'])
  renamed=deepcopy(rows)
  for i,row in enumerate(renamed):
   old=row[2];row[2]=old.rsplit('_',1)[0]+'_'+str(7770000+i);row[5]=row[5].replace('"'+old+'"','"'+row[2]+'"',1)
  ledger._validate_created_fk_triggers(db,renamed,before['fk_function_contract'])
