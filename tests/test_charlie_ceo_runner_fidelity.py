"""D1/D2/D4 actual source corrections with synthetic IO-denied boundaries."""
import ast,copy,contextlib,hashlib,json,re,sys,types,unittest
from datetime import datetime,timezone
from pathlib import Path
from unittest import mock
ROOT=Path(__file__).resolve().parents[1]
SOURCES={name:(ROOT/path).read_text(encoding="utf-8") for name,path in {
 "bridge":"modules/charlie/execution_bridge.py","store":"modules/charlie/mission_store.py","pickup":"scripts/charlie_mission_pickup.py"}.items()}
NOW=datetime(2026,12,20,tzinfo=timezone.utc)
IDENTITY={"generation":"GEN-TEST","supervisor_startup_nonce":"SUP-TEST","runner_startup_nonce":"RUN-TEST","revision":"a"*40,"runner_pid":"1"}
MARKER={"version":"charlie_ceo_core_delegation_v1","command_id":"CMD-TEST"}
LEASE={"lease_id":"charlie-lease-"+"a"*16,"mission_id":"M-TEST","holder":"synthetic:1","source":"scripts/charlie_mission_pickup.py"}
def load(name,names,extra=None):
 scope={"json":json,"hashlib":hashlib,"re":re,"datetime":datetime,"timezone":timezone,"DEFAULT_TIMEOUT_SECONDS":300,
  "_clean_text":lambda value,maximum:str(value or "").strip()[:maximum],"_iso":lambda value:value.isoformat() if hasattr(value,"isoformat") else str(value or "")}
 scope.update(extra or {})
 nodes=[node for node in ast.parse(SOURCES[name]).body if isinstance(node,ast.FunctionDef) and node.name in names]
 assert {node.name for node in nodes}==set(names)
 exec(compile(ast.Module(body=nodes,type_ignores=[]),"actual_"+name,"exec"),scope)
 return scope
class Fixture:
 def __init__(self):
  self.mission={"mission_id":"M-TEST","status":"new","metadata":{"ceo_delegation":copy.deepcopy(MARKER),"preserved":"value"},"owner_decision":"prior owner decision"}
  self.command={"status":"authorized","started_at":None};self.events=[];self.writes=[];self.identity=copy.deepcopy(IDENTITY)
 def identity_now(self):return {"allowed":True,"identity":copy.deepcopy(self.identity)}
 @contextlib.contextmanager
 def transaction(self,**kwargs):
  before=copy.deepcopy((self.mission,self.command,self.events,self.writes))
  try:yield Cursor(self)
  except Exception:
   self.mission,self.command,self.events,self.writes=before;raise
class Cursor:
 def __init__(self,f):self.f=f;self.rows=[]
 def execute(self,sql,params=()):
  f=self.f
  if sql.startswith("select status,coalesce(metadata_json"):
   self.rows=[(f.mission["status"],copy.deepcopy(f.mission["metadata"]),NOW,f.mission["owner_decision"])]
  elif sql.startswith("select status,metadata_json,owner_decision"):
   self.rows=[(f.mission["status"],copy.deepcopy(f.mission["metadata"]),f.mission["owner_decision"],NOW)]
  elif sql.startswith("select status,started_at"):
   self.rows=[(f.command["status"],f.command["started_at"])]
  elif "select metadata_json->'ceo_claim_rollback'" in sql:
   self.rows=[(copy.deepcopy(e["metadata_json"]["ceo_claim_rollback"]),) for e in f.events if "ceo_claim_rollback" in e["metadata_json"] and e["metadata_json"]["ceo_claim_rollback"]["lease_id"]==params[1]]
  elif "update public.charlie_missions set status='in_progress'" in sql:
   f.mission.update(status="in_progress",owner_decision=params[0]);f.mission["metadata"].update(json.loads(params[1]));self.rows=[("M-TEST",)];f.writes.append("claim")
  elif "update public.charlie_control_commands set status='running'" in sql:
   f.command.update(status="running",started_at=f.command["started_at"] or NOW);self.rows=[("CMD-TEST","running",f.command["started_at"])]
  elif "update public.charlie_missions set status='new'" in sql:
   self.rows=[]
   if f.mission["status"]=="in_progress" and f.mission["metadata"]==json.loads(params[3]) and f.mission["owner_decision"]==params[4]:
    f.mission.update(status="new",metadata=json.loads(params[0]),owner_decision=params[1]);self.rows=[("M-TEST",)];f.writes.append("rollback")
  elif "update public.charlie_control_commands set status=%s,started_at=" in sql:
   f.command.update(status=params[0],started_at=params[1]);self.rows=[("CMD-TEST",)]
  elif "insert into public.charlie_mission_events" in sql:
   event=copy.deepcopy(params);event["metadata_json"]=json.loads(event["metadata_json"]);f.events.append(event);self.rows=[]
  else:raise AssertionError("Unexpected synthetic SQL "+sql)
 def fetchone(self):return self.rows.pop(0) if self.rows else None
 def fetchall(self):out=self.rows;self.rows=[];return out
class FidelityTests(unittest.TestCase):
 def setUp(self):
  self.stack=contextlib.ExitStack();self.addCleanup(self.stack.close)
  for target in ("builtins.open","socket.socket","socket.create_connection","subprocess.Popen","subprocess.run","urllib.request.urlopen"):
   self.stack.enter_context(mock.patch(target,side_effect=AssertionError("real IO forbidden")))
 def modules(self,values):self.stack.enter_context(mock.patch.dict(sys.modules,values))
 def store_fixture(self):
  f=Fixture()
  extra={"_event_id":lambda *a:"EVENT-"+str(len(f.events)),"owner_execution_hold_status":lambda *a,**k:({"active":False},200),
   "_ceo_core_pickup_claim_event":lambda *a:{"producer":"charlie_pickup_claim_v1"}}
  ns=load("store",{"_claim_ceo_core_mission_vault","rollback_ceo_core_pickup_claim","_insert_event"},extra)
  self.modules({"modules.charlie.email_store":types.SimpleNamespace(transaction=f.transaction),
   "modules.charlie.executive_store":types.SimpleNamespace(verify_ceo_core_command_cursor=lambda *a,**k:{"allowed":True}),
   "modules.charlie.execution_bridge":types.SimpleNamespace(_ceo_core_runner_current=lambda *a,**k:{"allowed":True},_ceo_core_model_configuration=lambda *a:{"allowed":True}),
   "scripts.charlie_mission_pickup":types.SimpleNamespace(_ceo_core_pickup_identity=f.identity_now)})
  def claim():return ns["_claim_ceo_core_mission_vault"]("M-TEST",{"ceo_delegation":copy.deepcopy(MARKER),"execution_lease":copy.deepcopy(LEASE)},
   owner_decision="claimed",notes="claim",expected_status="new")
  return f,ns,claim
 def test_hold_observation_unknown_never_claims_or_becomes_known_active(self):
  cases=[
   ("hold503",{"active":False,"error_type":"UndefinedTable"},503,"UndefinedTable"),
   ("active503_still_unknown",{"active":True,"error_type":"UndefinedTable"},503,"UndefinedTable"),
   ("hold404",{"active":False},404,None),
   ("private_error_refused",{"active":False,"error_type":"UndefinedTable: private details"},503,None),
   ("overlong_error_refused",{"active":False,"error_type":"E"*81},503,None),
   ("known_active",{"active":True},200,None),
  ]
  for label,held,hold_code,error_type in cases:
   with self.subTest(case=label):
    f,ns,claim=self.store_fixture();queries=[];holds=[]
    before=copy.deepcopy((f.mission,f.command,f.events,f.writes))
    def observe(mission_id,*,cursor):
     holds.append((mission_id,cursor));return copy.deepcopy(held),hold_code
    ns["owner_execution_hold_status"]=observe
    original=Cursor.execute
    def record(cursor,sql,params=()):
     queries.append(sql);return original(cursor,sql,params)
    with mock.patch.object(Cursor,"execute",record):body,code=claim()
    self.assertEqual(len(holds),1);self.assertEqual(holds[0][0],"M-TEST")
    self.assertEqual(len(queries),1);self.assertTrue(queries[0].startswith("select status,coalesce(metadata_json"))
    self.assertFalse(any(query.lstrip().lower().startswith(("update ","insert ","delete ")) for query in queries))
    self.assertEqual((f.mission,f.command,f.events,f.writes),before)
    if hold_code>=400:
     self.assertEqual(code,503);self.assertEqual(body["status"],"owner_execution_hold_observation_unknown")
     self.assertIs(body["success"],False);self.assertIs(body["reconciliation_required"],True)
     self.assertIs(body["retry_permitted"],False)
     if error_type is None:self.assertNotIn("error_type",body)
     else:self.assertEqual(body["error_type"],error_type)
    else:
     self.assertEqual(code,423);self.assertEqual(body,{"success":False,"status":"owner_execution_hold_active"})
 def test_d1_model_commands_rejected_then_actual_receipts_pass_real_builder_gate(self):
  ns=load("bridge",{"_ceo_core_validate_model_artifact","_ceo_core_project_actual_receipts","_agent_quality_gate",
   "_artifact_vault_sources","_artifact_has_vault_brain_source","_artifact_code_review_reference","_artifact_local_commit_reference"})
  # Unrelated semantic gates are explicit fixtures; the unchanged mandatory
  # commands/files/Vault/local-reference checks below are real source.
  for name in ("_normalize_authoritative_diff_followups","_normalize_separate_protected_operation_decision"):
   ns[name]=lambda *a,**k:None
  ns.update(_blocking_artifact_items=lambda agent,artifact,items:items,_artifact_confidence_quality_gate=lambda *a:{"passed":True},
   _revision_evidence_quality_gate=lambda *a:{"passed":True},_read_only_reviewer_has_upstream_evidence=lambda *a:False,
   _implementation_source_quality_gate=lambda *a:{"passed":True},_ui_agent_quality_gate=lambda *a:{"passed":True},
   _judgement_evidence_quality_gate=lambda *a:{"passed":True},_vault_sensitive_changed_files=lambda *a:[],
   _artifact_pr_reference=lambda *a:"",_has_release_relevant_changes=lambda paths:bool(paths))
  artifact={"commands_run":[],"errors":[],"bugs":[],"changed_files":["modules/example.py"]}
  with self.assertRaises(ValueError):ns["_ceo_core_validate_model_artifact"]({**artifact,"commands_run":["model invented git"]},tests_known=False)
  self.assertFalse(ns["_agent_quality_gate"]("builder",artifact)["passed"])
  ns["_ceo_core_validate_model_artifact"](artifact,tests_known=False)
  ns["_ceo_core_project_actual_receipts"](artifact,[{"path":"modules/example.py","content":"actual supplied bytes"},
   {"path":"docs/09-vault-brain/role.md","content":"actual doctrine bytes"}],
   [{"operation":"git rev-parse HEAD","returncode":0,"revision":"b"*40}],branch="charlie/ceo-core-"+"a"*24,revision="b"*40)
  self.assertTrue(ns["_agent_quality_gate"]("builder",artifact)["passed"])
  self.assertEqual(artifact["ceo_core_actual_receipts"][0]["sha256"],hashlib.sha256(b"actual supplied bytes").hexdigest())
  self.assertEqual(artifact["commit_sha"],"b"*40);self.assertNotIn("model invented git",str(artifact))
 def picker(self,rows,gate):
  events=[]
  self.modules({"modules.charlie.execution_bridge":types.SimpleNamespace(_ceo_core_execution_gate=gate),
   "modules.charlie.mission_store":types.SimpleNamespace(list_ceo_core_pickup_candidates=lambda **k:({"missions":rows},200),
    record_ceo_core_pickup_observation=lambda row,**k:(events.append(row["mission_id"]) or {"success":True},200))})
  ns=load("pickup",{"_ceo_core_fair_candidates"},{"portfolio_priority":lambda row:row.get("priority",0),
   "_ceo_core_last_pickup_class":lambda:{"status":"qualified_actual_pickup","pickup_class":"ordinary"}})
  return ns,events
 def test_d2_blocked_first_reaches_later_eligible_and_preserves_ordinary_order(self):
  rows=[{"mission_id":"DENIED","metadata":{"ceo_delegation":MARKER}},{"mission_id":"ELIGIBLE","metadata":{"ceo_delegation":MARKER}}]
  ns,events=self.picker(rows,lambda row,**k:{"allowed":row["mission_id"]=="ELIGIBLE","status":"ceo_core_policy_denied"})
  ordinary=[{"mission_id":"O1"},{"mission_id":"O2"}]
  out,code=ns["_ceo_core_fair_candidates"](ordinary,limit=10)
  self.assertEqual(code,200);self.assertEqual([x["mission_id"] for x in out["missions"]],["ELIGIBLE","O1","O2"]);self.assertEqual(events,["DENIED"])
 def test_d2_unknown_first_emits_no_observation_and_never_looks_ahead(self):
  seen=[];rows=[{"mission_id":"UNKNOWN"},{"mission_id":"ELIGIBLE"}]
  ns,events=self.picker(rows,lambda row,**k:(seen.append(row["mission_id"]) or {"allowed":False,"status":"ceo_core_authority_unknown","reconciliation_required":True}))
  out,code=ns["_ceo_core_fair_candidates"]([],limit=10)
  self.assertEqual(code,503);self.assertEqual(events,[]);self.assertEqual(seen,["UNKNOWN"])
 def test_d2_family_filter_is_before_limit_and_oldest_observation_precedes_priority(self):
  calls=[]
  class CandidateCursor:
   def execute(inner,sql,params):calls.append((sql,params))
   def fetchall(inner):return [{"mission_id":"TYPED-BEYOND-100-ORDINARY","metadata":{"ceo_delegation":MARKER}}]
  @contextlib.contextmanager
  def tx(**kwargs):yield CandidateCursor()
  self.modules({"modules.charlie.email_store":types.SimpleNamespace(transaction=tx),
   "scripts.charlie_mission_pickup":types.SimpleNamespace(_ceo_core_pickup_identity=lambda:{"allowed":True,"identity":IDENTITY})})
  ns=load("store",{"list_ceo_core_pickup_candidates"},{"_mission_row":lambda row:row,"_not_execution_held_sql":lambda:"true"})
  out,code=ns["list_ceo_core_pickup_candidates"](limit=50)
  self.assertEqual(code,200);self.assertEqual(out["missions"][0]["mission_id"],"TYPED-BEYOND-100-ORDINARY")
  sql=calls[0][0];self.assertLess(sql.index("and metadata_json->'ceo_delegation'->>'version'="),sql.index("limit %(limit)s"))
  self.assertIn("order by scan.last_observed_at asc nulls first",sql);self.assertEqual(calls[0][1]["limit"],50)
 def test_d4_actual_claim_and_rollback_restore_true_new_and_command_preimage(self):
  f,ns,claim=self.store_fixture();original=copy.deepcopy(f.mission);command=copy.deepcopy(f.command)
  result,code=claim();self.assertEqual(code,200);self.assertEqual(f.mission["status"],"in_progress")
  restored,code=ns["rollback_ceo_core_pickup_claim"]("M-TEST",lease_id=LEASE["lease_id"],receipt_sha256=result["claim_rollback_receipt_sha256"],reason="refresh_blocked")
  self.assertEqual(code,200,restored);self.assertEqual(f.mission,original);self.assertEqual(f.command,command);self.assertEqual(f.writes,["claim","rollback"])
 def test_d4_raced_metadata_unrelated_lease_and_changed_generation_are_never_released(self):
  for mode in ("metadata","lease","generation","command"):
   with self.subTest(mode=mode):
    f,ns,claim=self.store_fixture();result,code=claim();self.assertEqual(code,200)
    if mode=="metadata":f.mission["metadata"]["changed"]=True
    elif mode=="lease":f.mission["metadata"]["execution_lease"]["lease_id"]="other-owned-lease"
    elif mode=="generation":f.identity["generation"]="OTHER"
    else:f.command["status"]="succeeded"
    before=copy.deepcopy((f.mission,f.command))
    out,code=ns["rollback_ceo_core_pickup_claim"]("M-TEST",lease_id=LEASE["lease_id"],receipt_sha256=result["claim_rollback_receipt_sha256"],reason="refresh_blocked")
    self.assertEqual(code,503);self.assertTrue(out["reconciliation_required"]);self.assertEqual((f.mission,f.command),before);self.assertEqual(f.writes,["claim"])
 def test_d4_actual_default_pickup_blocked_refresh_uses_typed_cas_not_approved(self):
  f,store,claim=self.store_fixture();typed=copy.deepcopy(f.mission);typed.update(title="Typed",approval_level="LEVEL 3")
  ns=load("pickup",{"pick_up_next_mission"},{"_runtime_pickup_authorized":lambda:(True,"current"),"_ensure_base_branch":lambda:{"success":True},
   "_owner_queue_missions":lambda **k:([],200),"_ceo_core_fair_candidates":lambda *a,**k:({"missions":[typed]},200),
   "executive_mode":lambda:"observe","_codex_chat_content":lambda *a:"not written","get_mission":lambda *a:({"mission":typed},200),
   "_execution_lease_packet":lambda *a:copy.deepcopy(LEASE),"update_mission_vault":lambda *a,**k:claim(),
   "_refresh_core_plan_for_pickup":lambda *a:{"blocked":True,"reason":"fixed_refresh_blocked"},
   "update_mission_status":lambda *a,**k:self.fail("typed must never use generic APPROVED rollback")})
  self.modules({"modules.charlie.execution_bridge":types.SimpleNamespace(_ceo_core_execution_gate=lambda *a,**k:{"allowed":True},_ceo_core_runner_current=lambda *a,**k:{"allowed":True},_ceo_core_model_configuration=lambda *a:{"allowed":True},_ceo_core_typed=lambda row:"ceo_delegation" in row.get("metadata",{})),
   "modules.charlie.mission_store":types.SimpleNamespace(rollback_ceo_core_pickup_claim=store["rollback_ceo_core_pickup_claim"])})
  out,code=ns["pick_up_next_mission"]()
  self.assertEqual(code,409,out);self.assertTrue(out["claim_rollback"]["success"]);self.assertEqual(f.mission["status"],"new");self.assertFalse(out["codex_chat_written"])
 def test_d2_full_conclusive_page_rotates_to_later_eligible_without_mixed_new_starvation(self):
  observed={};sqls=[];clock=[0]
  rows=[{"mission_id":"ORDINARY-"+str(i),"status":"new","metadata":{}} for i in range(100)]
  rows += [{"mission_id":"TYPED-"+str(i),"status":"new","metadata":{"ceo_delegation":copy.deepcopy(MARKER)}} for i in range(51)]
  eligible="TYPED-50"
  class ScanCursor:
   def execute(inner,sql,params=()):
    sqls.append(sql);inner.params=params;inner.sql=sql
    if "insert into public.charlie_mission_events" in sql:
     data=json.loads(params["metadata_json"]);clock[0]+=1;observed[params["mission_id"]]=clock[0]
   def fetchall(inner):
    typed=[copy.deepcopy(row) for row in rows if row["metadata"].get("ceo_delegation",{}).get("version")=="charlie_ceo_core_delegation_v1"]
    return sorted(typed,key=lambda row:(row["mission_id"] in observed,observed.get(row["mission_id"],0),int(row["mission_id"].split('-')[1])))[:inner.params["limit"]]
   def fetchone(inner):
    row=next(row for row in rows if row["mission_id"]==inner.params[0]);return (row["status"],copy.deepcopy(row["metadata"]),NOW)
  @contextlib.contextmanager
  def tx(**kwargs):yield ScanCursor()
  self.modules({"modules.charlie.email_store":types.SimpleNamespace(transaction=tx),
   "scripts.charlie_mission_pickup":types.SimpleNamespace(_ceo_core_pickup_identity=lambda:{"allowed":True,"identity":IDENTITY})})
  store=load("store",{"list_ceo_core_pickup_candidates","record_ceo_core_pickup_observation","_insert_event"},
   {"_mission_row":lambda row:row,"_not_execution_held_sql":lambda:"true","_event_id":lambda *a:"EVENT-TEST"})
  self.modules({"modules.charlie.mission_store":types.SimpleNamespace(**store),
   "modules.charlie.execution_bridge":types.SimpleNamespace(_ceo_core_execution_gate=lambda row,**k:{"allowed":row["mission_id"]==eligible,"status":"ceo_core_policy_denied"})})
  picker=load("pickup",{"_ceo_core_fair_candidates"},{"portfolio_priority":lambda row:0})
  first,code=picker["_ceo_core_fair_candidates"]([],limit=10)
  self.assertEqual(code,200);self.assertEqual(first["missions"],[]);self.assertEqual(len(observed),50)
  second,code=picker["_ceo_core_fair_candidates"]([],limit=10)
  self.assertEqual(code,200);self.assertEqual(second["missions"][0]["mission_id"],eligible)
  self.assertEqual(len(observed),50);self.assertFalse(any(query.lstrip().startswith("update") for query in sqls))
if __name__=="__main__":unittest.main(verbosity=2)
