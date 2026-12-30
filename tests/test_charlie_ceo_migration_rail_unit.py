"""Fixed entry26 source/call-boundary unit tests; no PG or product import."""
from pathlib import Path
from types import SimpleNamespace
import ast,copy,hashlib,io,json,re,sys,unittest,uuid
from contextlib import nullcontext

PREFIX25_DATA = [{'filename': '202608190002_create_beacon_protected_publication_consumer.sql', 'migration_id': '202608190002_create_beacon_protected_publication_consumer', 'sha256': '2d033bdcdf011f9dd417c5d9ae2659c334e139f7815b20a910b12b50e4df7edd'}, {'filename': '202608200001_add_sales_financial_disposition.sql', 'migration_id': '202608200001_add_sales_financial_disposition', 'sha256': '626808c3f6d4e4ee2862cfd78bc6a3bae5f05992006559618d5fb7740db8c920'}, {'filename': '202608200002_create_pig_welfare_case_lifecycle.sql', 'migration_id': '202608200002_create_pig_welfare_case_lifecycle', 'sha256': 'f82972f872a3aa6080d9e1d9a4fc45c117a22a0c4f5e328407caefeb044ab14c'}, {'filename': '202608220001_extend_litter_supersession_for_fact_corrections.sql', 'migration_id': '202608220001_extend_litter_supersession_for_fact_corrections', 'sha256': 'fccbc84ca2c2b0cf736d079d2341fbb80b218f202df0b1b14b1582e27ef15963'}, {'filename': '202608220002_allow_herdmaster_farrowing_protected_claims.sql', 'migration_id': '202608220002_allow_herdmaster_farrowing_protected_claims', 'sha256': '762825c57d9b6fd95a0e7197fb0cfb965f31988eabb059abc47fafbd6152ca62'}, {'filename': '202608250001_fence_green_print_lease_device_binding.sql', 'migration_id': '202608250001_fence_green_print_lease_device_binding', 'sha256': '7607ddc4f7fb3c6cd77d638525854929545026af0e9160eb751633b29f51459b'}, {'filename': '202608250002_adopt_green_lost_pre_attempt_claim.sql', 'migration_id': '202608250002_adopt_green_lost_pre_attempt_claim', 'sha256': '977f45d6f935d3bf7b39b6bfbe9c696c52fd88db743f8c86c5b73719ff28475e'}, {'filename': '202608260001_allow_herdmaster_litter_actions_protected_claims.sql', 'migration_id': '202608260001_allow_herdmaster_litter_actions_protected_claims', 'sha256': '1470c98984b982597433e9ac5d9fe9b3db81f14bc335441a40d9ac69965ea6c2'}, {'filename': '20261101150806_extend_rootline_a_irrigation_history.sql', 'migration_id': '20261101150806_extend_rootline_a_irrigation_history', 'sha256': '8feb9409fb36ad64b88ff84a1ace4b88f1d3ccc9b89f26cca2cd99cc367f2a79'}, {'filename': '20261115090517_extend_rootline_e_irrigation_history.sql', 'migration_id': '20261115090517_extend_rootline_e_irrigation_history', 'sha256': '69b73b82009a3a769d02920f75c9d43d04de8cb7d372551442f86abf0a4ff7dd'}, {'filename': '20261116211107_rootline_accounting_nonzero_window_index.sql', 'migration_id': '20261116211107_rootline_accounting_nonzero_window_index', 'sha256': '81384d093295b0e1d2a2f8901af9caa6c94ec38df6e7545b09c6bb8e4bcccda9'}, {'filename': '20261120182628_rootline_ewelink_restoration_scope_index.sql', 'migration_id': '20261120182628_rootline_ewelink_restoration_scope_index', 'sha256': '213567a8ce0bf43bc32d45c3510f0255d278d7abb8ab2eb6b246769cb112d29c'}, {'filename': '20261127181319_rootline_camp_inventory_index.sql', 'migration_id': '20261127181319_rootline_camp_inventory_index', 'sha256': 'abd47b4f98abc50d9c1dbea7ba1ababb959c9612eaf9733717111b3eb150ca19'}, {'filename': '20261128085309_rootline_auxiliary_inventory_index.sql', 'migration_id': '20261128085309_rootline_auxiliary_inventory_index', 'sha256': '145175822bc981aa01a92fff59f521aff99b40d887d156e0e8e1aca13f7951e4'}, {'filename': '20261201194000_rootline_notification_transition_index.sql', 'migration_id': '20261201194000_rootline_notification_transition_index', 'sha256': 'c2c0495038579c0d2685b90c327c9deb48a70d127292e5f55b4c307b064315f8'}, {'filename': '20261203090000_rootline_borehole_inventory_index.sql', 'migration_id': '20261203090000_rootline_borehole_inventory_index', 'sha256': '7cfb252ebb31c1648187021b5972d0353b9f540a627513f7699e756c4edd2eb4'}, {'filename': '20261203155813_rootline_parent_history_index.sql', 'migration_id': '20261203155813_rootline_parent_history_index', 'sha256': '4f85688ee40d99a14cc09620c1101cc73a6f612ff54a7507bd2267d0fb10b97f'}, {'filename': '20261205073141_rootline_zone_containment_index.sql', 'migration_id': '20261205073141_rootline_zone_containment_index', 'sha256': '01b34df5afc059be8c90ac9641f3e1b8f4acd5371b8d4c0ed5f16c81fe9ef230'}, {'filename': '20261205104721_rootline_reassessment_pending_index.sql', 'migration_id': '20261205104721_rootline_reassessment_pending_index', 'sha256': 'af3351c2c21beadb30c19f13cefe439345c17b23cb1a97614a36b7116a05da4e'}, {'filename': '202612040002_revoke_public_charlie_mission_access.sql', 'migration_id': '202612040002_revoke_public_charlie_mission_access', 'sha256': '94f4d4b4559005462a636e8d724d0e965fa84bb6cba2dd3ce1bad7e121a51b21'}, {'filename': '202612040001_create_charlie_admin_work_items.sql', 'migration_id': '202612040001_create_charlie_admin_work_items', 'sha256': 'a75355039a36b60bce5f20b0b76571f0c33f66d227e8f0c2580ba98ed71762cd'}, {'filename': '20261210084036_rootline_eskom_device_history_index.sql', 'migration_id': '20261210084036_rootline_eskom_device_history_index', 'sha256': '492174883aa5bf24cea8faee2db9f406c177104402591353a522c88ecf45be7b'}, {'filename': '20261212085206_rootline_reassessment_delivered_index.sql', 'migration_id': '20261212085206_rootline_reassessment_delivered_index', 'sha256': 'b5ea96a50b88638919e4ab5451b77d774e902f5d5477852a2b6092dad1e7cff6'}, {'filename': '20261212211759_rootline_notification_candidate_index.sql', 'migration_id': '20261212211759_rootline_notification_candidate_index', 'sha256': 'e01eca5f80c333a747ccca61a500e43ce3b9fcbdf694de649d5e158de74484a4'}, {'filename': '20261206112436_charlie_gmail_readonly_admin.sql', 'migration_id': '20261206112436_charlie_gmail_readonly_admin', 'sha256': '0f5f24ac9d790911c724ed7f988cfee364ac768836e4d9e2ed562d0f44a2c3ac'}]
MIGRATION_ID='20261220151442_charlie_executive_worker_state'
PREFIX25_SHA='25b7c513a23671604fe4e196acc0406cf138492b36b43b609b3764dcc5b61e8a'
SQL_SHA='2ea7473cc81484ea8bbc06d0ed8b3896e0af6158ce2999ea4a5232aedf23697f'
SOURCE=Path(__file__).resolve().parents[1]/'scripts/run_render_production_migrations.py'
SOURCE_RAW=SOURCE.read_bytes()
SOURCE_TREE=ast.parse(SOURCE_RAW)


BASELINE_FUNCTION_NAMES = {'_prepare_manager_event_index', '_acquire_manager_migration_lock', '_prior_catalog_without_prepared_restoration', '_green_device_function_bodies', 'PurposeCatalogTransition', '_verify_green_device_predecessor', '_rootline_catalog_scope', '_lock_purpose_claims', '_verify_private_schema', '_allowlist_payload', '_verify_migration_log', '_verify_migration_readback', 'main', '_rootline_function_readback', '_verify_receipt_guard', '_verify_litter_validator_trigger', '_rootline_trusted_transport', '_requested_baseline', '_rootline_history_boundary', '_validate_legacy_adoption_transport', '_ensure_catalog_checkpoint', '_catalog_manifest', '_migration_log_description', 'run', '_metadata', 'AllowedMigration', '_verify_purpose_prefix_custody', '_verify_migration_precondition', '_verify_purpose_downstream', '_migration_function_body', '_rootline_history_index', '_verify_protected_claim_acl', '_anchor_verified_receipt_identity', '_parse_text_membership_check', '_insert_baseline', '_rootline_receipted_e_successor', '_prepare_accounting_index', '_verify_rootline_a_history', '_load_baseline', '_catalog_snapshot', '_verify_purpose_catalog_transition', '_verify_receipt_row', '_mating_id_nullable', '_json_sha256', '_function_readback', '_requested_legacy_adoption', '_rootline_supersession_guard', '_acquire_migration_lock', '_verify_catalog_checkpoint', '_load_sql', '_verify_rootline_e_history', '_verify_green_device_functions', '_constraint_readback'}
BASELINE_AST_SHA256 = {'AllowedMigration': '62240719c7a116cf3a72d73e4f6f27bedcb75305da1af1bdaf7951021636eed4', 'PurposeCatalogTransition': 'fd147740ce60331b33cf68ab867de26c9e28ec8cc0e56595bc7f8e36e1090d94', '_metadata': '9c25d3178c616e4ab06139bb64b7b021807504b5c4e4b8175a3d35bae3acc8e3', '_load_sql': 'd3c20528475393a3e3c8e69e6b15cb6592e6673ca537b8168284250cb2aad9bd', '_allowlist_payload': '57a73d86028e3de20e61bde348559ef06e2e6e84e4f5baf65c1f7b3c1a279782', '_json_sha256': '86cb356e28c12b99e4fd7080ba178e63f25d8fe93f60f0e21c4077f28bed85aa', '_verify_private_schema': '39d398cb83318a17f371053d2abe410dd190f68a4d35bd150b30e9bdb89d1fd1', '_catalog_manifest': '72cfd161f38936db848ee9edb971cda9a280a774cc1e510b887bad935f1c2954', '_catalog_snapshot': '7fdc546b2fa4abf2fb60d391f0c3c80196b16fb4971a7e75090e388a9bb42d63', '_parse_text_membership_check': '0184e422a6d6866244c5f7666a4fc44b3176e61fa510d9682ca1ab81d0ffc89e', '_constraint_readback': '4aa4a189b595a65e0382a8906366c27fa0d71bb002077a0ecc1cac0c610ab7a3', '_migration_log_description': '305b0b683bccfa0b58aa5ff99f32460f7e1eae555a39774c6dadb2ac0d8a2828', '_verify_migration_log': '30c9f208d4de69b15fa5f70ca12b09be68e4fe581a89dc7e0e5c52beb714c433', '_migration_function_body': '03360a534d6009aaaf25b33a5be5ff61bc3d017d41fb3d181012c80e84fee780', '_function_readback': 'e527dac0898abdd56efe350bba6e44c180d6490039bf96e5f1667110e8e6f550', '_green_device_function_bodies': 'a82e5dc406c9d1baa50416d41ae32ff28f02b34e2a737b0b7ef0740f6361d146', '_verify_green_device_functions': '3485e997f8d25e177e327e2b5d8d4be670058676ce2d18dbacd7d65f1570ec7e', '_verify_green_device_predecessor': 'e3ba89a3dd349683489c3c027c9ea0fbbd121dbd3df3ca39d1c60199ba35c9c1', '_rootline_trusted_transport': 'be4cb8c49ae921ca6aa1175749d10c07ebe02224165650e60cb8d00a83d4ce59', '_rootline_function_readback': '179b4b0f1481d45b067c93a7833532464bda66a49a08472a3414ffad02911b6f', '_rootline_supersession_guard': 'a5592e1c5e19385ad962da88bf39e24e6116fc301de907b264b6f7a659e4a2a5', '_rootline_history_index': 'd1286d16bc0e90e70254d8670544a016c12e9a83da53f87bf54638a500248f52', '_rootline_history_boundary': '2928ab7c6a80c8bb1ae859a60533823b9cf34fe930ca60a452cc32dc58ac5212', '_verify_rootline_a_history': 'c9170f8c4d7b75fe4feb0b89ef26e22f967929a98d199783993bbf47ae68cd85', '_rootline_receipted_e_successor': 'b940966c47e3f8e49f9036b0106c63997a641e9d027f8ad462b872694431f3f3', '_verify_rootline_e_history': '3f526e827280318193132ac5e8a55b48d34f5862cc096f1b57048a0f4273af74', '_mating_id_nullable': '42a3c739dd121b20d4e17150a10427bf4db2457bc3b2e7ad604495c4e91f2f72', '_verify_litter_validator_trigger': '50c3480f5365623481dba9e0c92c66677a6c8ce9f68e2cd535e904881761a2bb', '_verify_protected_claim_acl': '329410407675ef9af339d8df3e0fea73a59e1b97fed4d11d9a542de0580df31c', '_verify_receipt_guard': '17f017b9d0d1e5a3861083bd9ac890f94d1283202114bb2515876a11d2acf68b', '_verify_receipt_row': '504f3de444c769de2d874c257647f341805e0888659695580b9b8f7baa920acb', '_validate_legacy_adoption_transport': '40aceba846a3751f4dd77d13d584330e587ecd79247acae3f225c2c842b54449', '_requested_legacy_adoption': '4078d904c8b9cdff9c9a1b54a9e5c7ff26afbcec431c42a35514985651934cf9', '_requested_baseline': '408648a151f9e0a405faf90cac4a2ae8fe20d45dc4bdc776e1a1ca4f9322d776', '_insert_baseline': '5446406e824e8c4fa1b27b86a48e0d39449b2b7011e92d6251904a2d70cb809c', '_load_baseline': '5940f3019de432ae067160b545a331f54b25f17a2fe89dbd6f5d0476573431e6', '_lock_purpose_claims': 'ee7f1081ebed439a0235ea061880626bd605bf30f892da536845c184ad3c9d6f', '_verify_purpose_downstream': '12555f51e7d57a83e0c5ed23236f730eab8a7af85f5260d8d932ddf29d363b50', '_verify_purpose_prefix_custody': 'f8a41f96cd3cf6424726c9c25498d82ef301a33291e9de5c868c1b03a775f060', '_verify_purpose_catalog_transition': '12d4d8b34c0f61323df014978505e9bfa5b410cfb05294eb15de0aa48d422527', '_prior_catalog_without_prepared_restoration': '12ad50f6c6835aaca12c0bcbf7ea080f6ebef5b2287559f13899da138c414fd5', '_ensure_catalog_checkpoint': '1e6cb72b1738e3dd0cfd4f3f283ec75cc3d6ea97822382ce07280ee92d26a263', '_anchor_verified_receipt_identity': '470c52fda406ef09989e6783a46102b0ea75b7e9779dc1481829c563d943d067', '_acquire_migration_lock': 'b205e72d609e0a3cde4574ee43e8aa88c7d82de0935469ae01f52f37c911a483', 'main': 'd7e65f0e06cc6148613339fa61ac5769cddb5177781b41c6f3d132cd495fb5a6'}
BASELINE_RAW_SHA256 = {'_verify_receipt_guard': '716a68f264a34fa515413d90a923f1728da43188bbf5c826da83c91ae904412c', '_verify_receipt_row': 'aef9b866e9390e8c9749a25cad4b3fa9145445cc13b631ef381c99519133d91f', '_ensure_catalog_checkpoint': '582cc3c946b19f15ec4251e1083e7344d994dfadcf46b4207e057097ecdf0198', '_verify_private_schema': '76313332a6ab5f7865d00b82d25964c56cc103f37958334a6bfd5aa536a0c464', '_metadata': 'cf2e97962e62cf4386af549bd72f23678d0d9030592d656b8283442b0575db6c', '_load_sql': '17feb856cc2400577ceceae4b0ddeeac834ccce57d6ca5e3a07a30b7444bb4e5', 'main': 'f487f13cad8cca4da3f647d9aa42690c75a6fd51353ba4a3c0aac76e11b8756d'}

def namespace():
    prefix=[SimpleNamespace(**copy.deepcopy(x)) for x in PREFIX25_DATA]
    ceo=SimpleNamespace(MIGRATION_ID=MIGRATION_ID,FILENAME=MIGRATION_ID+'.sql',SQL_SHA256=SQL_SHA,
        PRIOR_PREFIX_SHA256=PREFIX25_SHA,RELATIONS=('app_private.charlie_executive_worker_state',),
        DESCRIPTION='Add disabled owner-fenced CEO supervision and isolate its existing-outbox delivery statuses.')
    entry=SimpleNamespace(migration_id=MIGRATION_ID,filename=ceo.FILENAME,sha256=SQL_SHA)
    calls=[]
    accounting=SimpleNamespace(
        MIGRATION_IDS=tuple(x.migration_id for x in prefix if 'rootline_' in x.migration_id and 'history' not in x.migration_id[:16]),
        MIGRATION_ID=prefix[10].migration_id,TABLE_NAME='public.rootline_accounting_index_source_only',
        NOTIFICATION_CANDIDATE_MIGRATION_ID=prefix[23].migration_id,
        DELIVERED_MIGRATION_ID=prefix[22].migration_id,ESKOM_MIGRATION_ID=prefix[21].migration_id)
    accounting.MIGRATION_IDS=tuple(x.migration_id for x in prefix[10:19])+tuple(x.migration_id for x in prefix[21:24])
    for key,index in {'RESTORATION_MIGRATION_ID':11,'CAMP_MIGRATION_ID':12,'AUXILIARY_MIGRATION_ID':13,'NOTIFICATION_MIGRATION_ID':14,'BOREHOLE_MIGRATION_ID':15,'PARENT_HISTORY_MIGRATION_ID':16,'CONTAINMENT_MIGRATION_ID':17,'REASSESSMENT_MIGRATION_ID':18}.items():
        setattr(accounting,key,prefix[index].migration_id)
    accounting.prepare_index=lambda db,selected:calls.append(('prepare_index',selected)) or {'fixed_index_only':selected}
    email=SimpleNamespace(MIGRATION_ID=prefix[24].migration_id,
        PRIOR_PREFIX_SHA256=hashlib.sha256(json.dumps(PREFIX25_DATA[:24],sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()).hexdigest(),
        RELATIONS=('public.charlie_notification_outbox',))
    access=SimpleNamespace(MIGRATION_ID=prefix[19].migration_id,RELATIONS=('public.charlie_owner_bindings',))
    ledger=SimpleNamespace(MIGRATION_ID=prefix[20].migration_id,RELATIONS=('public.charlie_admin_work_items',))
    ns={'AllowedMigration':SimpleNamespace,'ALLOWLIST':tuple(prefix+[entry]),'accounting_index':accounting,
        'charlie_email':email,'charlie_access':access,'charlie_ledger':ledger,'charlie_ceo':ceo,
        'manager_index':SimpleNamespace(MIGRATION_ID='202612300001_oom_manager_event_generation_index',
            TABLE_NAME='app_private.oom_manager_case_events',FUNCTION_NAME='app_private.reject_oom_manager_case_event_mutation'),
        'hashlib':hashlib,'json':json,'uuid':uuid,'HEX_COMMIT':re.compile(r'^[0-9a-f]{40}$'),
        'CATALOG_RELATIONS':('app_private.migration_log','public.irrigation_events',accounting.TABLE_NAME),
        'CATALOG_FUNCTIONS':('public.rootline_append_typed_irrigation_event',),
        'ROOTLINE_A_MIGRATION_ID':prefix[8].migration_id,
        'ROOTLINE_CATALOG_RELATIONS':('public.irrigation_events',),
        'ROOTLINE_CATALOG_FUNCTIONS':('public.rootline_append_typed_irrigation_event',)}
    wanted={'_allowlist_payload','_json_sha256','_rootline_catalog_scope','_prepare_accounting_index',
        '_verify_migration_precondition','_verify_migration_readback','_verify_catalog_checkpoint','_ensure_catalog_checkpoint'}
    nodes=[n for n in SOURCE_TREE.body if isinstance(n,ast.FunctionDef) and n.name in wanted]
    assert len(nodes)==len(wanted)
    exec(compile(ast.Module(body=nodes,type_ignores=[]),'<actual-entry26-functions-only>','exec'),ns)
    return ns,calls,prefix,entry

class FakeConnection:
    def __init__(self,applied):
        self.applied=set(applied);self.sql=[]
    def transaction(self):return nullcontext()
    def execute(self,sql,params=()):
        self.sql.append((sql,params))
        if 'to_regclass' in sql:value=True
        elif 'production_migration_receipts' in sql:value=params[0] in self.applied
        else:raise AssertionError('unexpected fixed fake SQL')
        return SimpleNamespace(fetchone=lambda:(value,))

def preparation(ns,calls,prefix,entry,missing=()):
    applied={x.migration_id for x in prefix}-set(missing)
    db=FakeConnection(applied)
    ns.update(_verify_private_schema=lambda *a,**k:None,
        _verify_receipt_guard=lambda *a,**k:None,
        _verify_catalog_checkpoint=lambda *a,**k:{},
        _load_baseline=lambda *a:{'migration_ids':[]},
        _verify_migration_log=lambda db,key,required:calls.append(('log',key,required)),
        _verify_receipt_row=lambda db,item,*a,**k:calls.append(('receipt',item.migration_id)) or {},
        _verify_migration_precondition=lambda *a,**k:None,
        _verify_migration_readback=lambda *a,**k:None)
    result=ns['_prepare_accounting_index'](db,{},service_id='srv-synthetic-only')
    return result,db

class FakeCheckpointConnection:
    def __init__(self,row=None):self.row=row;self.insertions=0
    def execute(self,sql,params=()):
        if 'order by jsonb_array_length' in sql:
            return SimpleNamespace(fetchall=lambda:[] if self.row is None else [self.row])
        if 'where allowlist_sha256=' in sql:
            rows=[] if self.row is None or self.row[2]!=params[0] else [(self.row[0],self.row[3],self.row[4])]
            return SimpleNamespace(fetchall=lambda:rows)
        if 'insert into app_private.production_migration_catalog_checkpoints' in sql:
            self.insertions+=1
            self.row=(params[0],json.loads(params[1]),params[2],params[3],json.loads(params[4]),params[5],params[6],params[7],None)
            return SimpleNamespace()
        if 'where checkpoint_id=' in sql:
            return SimpleNamespace(fetchone=lambda:(self.row[1],self.row[2],self.row[3],self.row[4]))
        raise AssertionError('unexpected checkpoint fake SQL')

def checkpoint_setup(ns,prefix):
    seen=[]
    def snapshot(db,relations=None,functions=None):
        if relations is None:relations,functions=ns['_rootline_catalog_scope']()
        manifest={'scope':{'relations':list(relations),'functions':list(functions),'schemas':['app_private']}}
        seen.append(copy.deepcopy(manifest))
        return manifest,ns['_json_sha256'](manifest)
    ns['_catalog_snapshot']=snapshot;ns['_lock_purpose_claims']=lambda db:None
    ns['_verify_purpose_catalog_transition']=lambda *args,**kwargs:(_ for _ in ()).throw(RuntimeError('synthetic_catalog_drift'))
    scope=ns['_rootline_catalog_scope'](prefix)
    manifest={'scope':{'relations':scope[0],'functions':scope[1],'schemas':['app_private']}}
    payload=ns['_allowlist_payload'](prefix)
    row=('00000000-0000-4000-8000-000000000001',payload,ns['_json_sha256'](payload),ns['_json_sha256'](manifest),manifest,'a'*40,'srv-synthetic','instance-synthetic',None)
    return row,seen

class FixedCEO26BoundaryTests(unittest.TestCase):
    def test_exact_25_prefix_digest_and_fixed_SQL_identity(self):
        ns,_,prefix,entry=namespace()
        self.assertEqual(len(prefix),25)
        self.assertEqual(ns['_json_sha256'](ns['_allowlist_payload'](prefix)),PREFIX25_SHA)
        self.assertEqual((entry.migration_id,entry.filename,entry.sha256),(MIGRATION_ID,MIGRATION_ID+'.sql',SQL_SHA))
    def test_entry26_requires_all25_and_keeps_same24_index_prefix(self):
        ns,calls,prefix,entry=namespace();result,_=preparation(ns,calls,prefix,entry)
        self.assertEqual(result,{'fixed_index_only':prefix[23].migration_id})
        self.assertEqual([x[1] for x in calls if x[0]=='receipt'],[x.migration_id for x in prefix])
        self.assertIn(('log',MIGRATION_ID,False),calls)
        self.assertEqual([x for x in calls if x[0]=='prepare_index'],[('prepare_index',prefix[23].migration_id)])
    def test_immutable_old25_branch_retains_behavior(self):
        ns,calls,prefix,entry=namespace();ns['ALLOWLIST']=tuple(prefix)
        result,_=preparation(ns,calls,prefix,entry)
        self.assertEqual(result,{'fixed_index_only':prefix[23].migration_id})
        self.assertNotIn(('log',MIGRATION_ID,False),calls)
        self.assertEqual([x for x in calls if x[0]=='prepare_index'],[('prepare_index',prefix[23].migration_id)])
    def test_wrong_tail_refuses_before_index_preparation(self):
        ns,calls,prefix,entry=namespace()
        ns['ALLOWLIST']=tuple(prefix[:-1]+[entry,prefix[-1]])
        with self.assertRaisesRegex(RuntimeError,'charlie_ceo_requires_exact_receipted25_prefix'):
            preparation(ns,calls,prefix,entry)
        self.assertFalse(any(x[0]=='prepare_index' for x in calls))
    def test_wrong_prefix_content_and_digest_refuse(self):
        for kind in ('entry','digest'):
            with self.subTest(kind=kind):
                ns,calls,prefix,entry=namespace()
                if kind=='entry':
                    altered=copy.deepcopy(prefix);altered[3].sha256='0'*64;ns['ALLOWLIST']=tuple(altered+[entry])
                else:ns['charlie_ceo'].PRIOR_PREFIX_SHA256='0'*64
                with self.assertRaisesRegex(RuntimeError,'charlie_ceo_requires_exact_receipted25_prefix'):
                    preparation(ns,calls,prefix,entry)
                self.assertFalse(any(x[0]=='prepare_index' for x in calls))
    def test_extra_tail_or_wrong_length_refuses(self):
        ns,calls,prefix,entry=namespace();ns['ALLOWLIST']=tuple(prefix+[entry,SimpleNamespace(migration_id='UNSELECTED',filename='x.sql',sha256='0'*64)])
        with self.assertRaisesRegex(RuntimeError,'charlie_ceo_requires_exact_receipted25_prefix'):
            preparation(ns,calls,prefix,entry)
        self.assertFalse(any(x[0]=='prepare_index' for x in calls))
    def test_missing_Gmail25_or_other_predecessor_cannot_be_batched(self):
        for missing in (24,17):
            with self.subTest(missing=missing):
                ns,calls,prefix,entry=namespace()
                with self.assertRaisesRegex(RuntimeError,'charlie_ceo_requires_(exact_receipted25_prefix|receipted_predecessor)'):
                    preparation(ns,calls,prefix,entry,missing=[prefix[missing].migration_id])
                self.assertFalse(any(x[0]=='prepare_index' for x in calls))
    def test_new_relation_scope_enters_only_with_exact26_identity(self):
        ns,_,prefix,entry=namespace()
        before=ns['_rootline_catalog_scope'](prefix);after=ns['_rootline_catalog_scope'](prefix+[entry])
        self.assertNotIn('app_private.charlie_executive_worker_state',before[0])
        self.assertEqual(after[0],before[0]+['app_private.charlie_executive_worker_state'])
        self.assertEqual(after[1],before[1]);self.assertEqual(after[0].count('public.charlie_notification_outbox'),1)
    def test_prepare_and_readback_route_only_to_fixed_CEO_contract(self):
        ns,calls,_,entry=namespace();marker=object()
        ns['_catalog_snapshot']=object()
        ns['charlie_ceo'].prepare=lambda db,reader:calls.append(('prepare',db,reader)) or marker
        ns['charlie_ceo'].verify=lambda db,reader,**kwargs:calls.append(('verify',db,reader,kwargs)) or marker
        db=object()
        self.assertIs(ns['_verify_migration_precondition'](db,entry,already_applied=False),marker)
        self.assertIs(ns['_verify_migration_precondition'](db,entry,already_applied=True),marker)
        self.assertIs(ns['_verify_migration_readback'](db,entry,preimage=marker),marker)
        self.assertEqual(calls[0],('prepare',db,ns['_catalog_snapshot']))
        self.assertEqual(calls[1],('verify',db,ns['_catalog_snapshot'],{}))
        self.assertEqual(calls[2],('verify',db,ns['_catalog_snapshot'],{'before':marker}))
    def test_create_reopen_and_verify_exact26_checkpoint_scope(self):
        ns,_,prefix,entry=namespace();_,seen=checkpoint_setup(ns,prefix+[entry])
        db=FakeCheckpointConnection()
        first=ns['_ensure_catalog_checkpoint'](db,commit='a'*40,service_id='srv-synthetic',instance_id='instance-synthetic')
        self.assertTrue(first['created_now']);self.assertEqual(db.insertions,1)
        result=ns['_verify_catalog_checkpoint'](db,service_id='srv-synthetic')
        self.assertEqual(len(result['allowlist']),26)
        self.assertIn('app_private.charlie_executive_worker_state',seen[-1]['scope']['relations'])
        reopened=ns['_ensure_catalog_checkpoint'](db,commit='a'*40,service_id='srv-synthetic',instance_id='instance-synthetic')
        self.assertFalse(reopened['created_now']);self.assertEqual(db.insertions,1)
    def test_historical24_and25_checkpoint_scopes_exclude_future_CEO_table(self):
        for count in (24,25):
            with self.subTest(count=count):
                ns,_,prefix,_=namespace();row,seen=checkpoint_setup(ns,prefix[:count])
                result=ns['_verify_catalog_checkpoint'](FakeCheckpointConnection(row),service_id='srv-synthetic')
                self.assertEqual(len(result['allowlist']),count)
                self.assertNotIn('app_private.charlie_executive_worker_state',seen[-1]['scope']['relations'])
    def test_26_checkpoint_cannot_omit_CEO_scope(self):
        ns,_,prefix,entry=namespace();row,_=checkpoint_setup(ns,prefix+[entry])
        manifest=copy.deepcopy(row[4]);manifest['scope']['relations'].remove('app_private.charlie_executive_worker_state')
        altered=(*row[:3],ns['_json_sha256'](manifest),manifest,*row[5:])
        with self.assertRaisesRegex(RuntimeError,'migration_catalog_checkpoint_scope_mismatch'):
            ns['_verify_catalog_checkpoint'](FakeCheckpointConnection(altered),service_id='srv-synthetic')
    def test_receipt_checkpoint_role_and_CLI_functions_are_source_exact(self):
        # Fixed source contracts from immutable main c9e93cc; no Git/runtime IO.
        nodes={n.name:n for n in SOURCE_TREE.body if isinstance(n,(ast.FunctionDef,ast.ClassDef))}
        self.assertEqual(set(nodes), BASELINE_FUNCTION_NAMES)
        # The fixed fingerprints include empty lists, omitted by default since Python 3.13.
        dump_options = {"show_empty": True} if sys.version_info >= (3, 13) else {}
        for name,expected in BASELINE_AST_SHA256.items():
            dumped = ast.dump(nodes[name], include_attributes=False, **dump_options)
            self.assertEqual(hashlib.sha256(dumped.encode()).hexdigest(),expected,name)
        for name,expected in BASELINE_RAW_SHA256.items():
            self.assertEqual(hashlib.sha256(ast.get_source_segment(SOURCE_RAW.decode(),nodes[name]).encode()).hexdigest(),expected,name)

if __name__ == '__main__':
    unittest.main()
