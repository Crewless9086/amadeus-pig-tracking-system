"""Fixed CEO26 contract tests using actual extracted functions and synthetic catalogs."""
from pathlib import Path
from types import ModuleType,SimpleNamespace
from copy import deepcopy
from hashlib import sha256
from unittest.mock import patch
import ast,io,json,re,sys,unittest
D=Path(__file__).resolve().parents[1]
HELPER=D/'scripts/charlie_ceo_worker_contract.py'
HELPER_RAW=HELPER.read_bytes()
TREE=ast.parse(HELPER_RAW)
EMAIL_RAW=(D/'scripts/charlie_email_contract.py').read_bytes()

def namespace():
    ns={'__file__':str(HELPER),'deepcopy':deepcopy,'sha256':sha256,'json':json,'Path':Path,'re':re}
    selected=[n for n in TREE.body if isinstance(n,(ast.Assign,ast.FunctionDef))]
    constants=next(n for n in ast.parse(EMAIL_RAW).body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='STRUCTURE_KEYS' for t in n.targets))
    normalize=next(n for n in ast.parse(EMAIL_RAW).body if isinstance(n,ast.FunctionDef) and n.name=='normalized_structure')
    em={'deepcopy':deepcopy,'re':re,'canonical':lambda v:json.dumps(v,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()}
    exec(compile(ast.Module(body=[constants,normalize],type_ignores=[]),'<existing-Gmail-normalizer-exact>','exec'),em)
    ns['email']=SimpleNamespace(STRUCTURE_KEYS=em['STRUCTURE_KEYS'],normalized_structure=em['normalized_structure'])
    exec(compile(ast.Module(body=selected,type_ignores=[]),'<actual-fixed-CEO26-functions-only>','exec'),ns)
    return ns

def catalogs(ns):
    keys=ns['email'].STRUCTURE_KEYS
    worker={k:[] for k in keys};outbox={k:[] for k in keys}
    w=list(ns['WORKER_IDENTITY']);o=list(ns['OUTBOX_IDENTITY'])
    worker['relations']=[w+['r','synthetic_owner','p',True,False,'d',False,'']]
    worker['columns']=[]
    for i,name in enumerate(ns['SOURCE_COLUMN_NAMES'],1):
        typ='boolean' if name=='enabled' else 'timestamp with time zone' if name=='activated_at' else 'synthetic_type'
        nullable=False if name=='activated_at' else True
        default='false' if name=='enabled' else ''
        worker['columns'].append(w+[i,name,typ,nullable,'','',default])
    named=['charlie_ceo_activation_required','charlie_ceo_lease_shape','charlie_ceo_result_shape',
        'charlie_ceo_processed_count','charlie_ceo_deferred_count','charlie_ceo_failed_count',
        'charlie_ceo_blocked_count','charlie_ceo_notification_count','charlie_ceo_result_digest']
    for i in range(9):named.append('synthetic_source_check_'+str(i))
    worker['constraints']=[w+[name,'c',False,False,True,'SYNTHETIC_LAB_CHECK_ONLY'] for name in named]
    for name,parent in [('charlie_executive_worker_state_binding_id_fkey','charlie_owner_bindings'),
                        ('charlie_executive_worker_state_policy_id_fkey','charlie_delegation_policies')]:
        worker['constraints'].append(w+[name,'f',False,False,True,'SYNTHETIC_LAB_FK_ONLY'])
        worker['foreign_keys'].append(['app_private',name,*w,'public',parent,False,False,True,'s','a','r',[]])
    worker['constraints'].append(w+['charlie_executive_worker_state_pkey','p',False,False,True,'SYNTHETIC_LAB_PK_ONLY'])
    worker['indexes']=[w+['charlie_executive_worker_state_pkey',True,True,True,True,'SYNTHETIC_LAB_INDEX_ONLY']]
    for i in range(8):
        child=i<4
        row=[None]*20;row[0:2]=w if child else ['public','charlie_owner_bindings' if i<6 else 'charlie_delegation_policies']
        row[2]='RI_ConstraintTrigger_'+('c' if child else 'a')+'_'+str(i+100)
        row[5]='CREATE CONSTRAINT TRIGGER "'+row[2]+'" SYNTHETIC_LAB_ONLY'
        row[12:14]=w;row[17]='pg_catalog.synthetic_fk';row[18]='';row[19]='synthetic_owner'
        worker['internal_triggers'].append(row)
    statuses=",".join("'"+x+"'::text" for x in ns['NEW_STATUSES'])
    outbox['constraints']=[o+[ns['STATUS_CHECK'],'c',False,False,True,'CHECK ((status = ANY (ARRAY['+statuses+'])))'],
        o+[ns['LANE_CHECK'],'c',False,False,True,'SYNTHETIC_LAB_LANE_ONLY']]
    return worker,outbox

class ReadTrap:
    def __init__(self,raw=None):self.raw=raw;self.reads=0
    def read_bytes(self):
        self.reads+=1
        if self.raw is None:raise AssertionError('unbound capture/verification must not read expected DATA')
        return self.raw

class NoDB:
    def execute(self,*a,**k):raise AssertionError('synthetic test must not query DB')

class FixedCEO26ContractTests(unittest.TestCase):
    def test_module_data_and_actual_functions_load_without_expected_asset(self):
        ns=namespace();self.assertEqual(ns['SQL_SHA256'],'2ea7473cc81484ea8bbc06d0ed8b3896e0af6158ce2999ea4a5232aedf23697f')
        self.assertEqual(ns['RELATIONS'],('app_private.charlie_executive_worker_state',))
        self.assertEqual(ns['CAPTURE_RELATIONS'],('app_private.charlie_executive_worker_state','public.charlie_notification_outbox'))
    def test_capture_is_fixed_two_catalogs_and_does_not_need_expected_binding(self):
        ns=namespace();ns['EXPECTED_SHA256']=None;trap=ReadTrap();ns['EXPECTED_PATH']=trap
        worker,outbox=catalogs(ns);calls=[];db=NoDB()
        def reader(connection,*,relations,functions):
            self.assertIs(connection,db);self.assertEqual(functions,[]);calls.append(tuple(relations))
            return (deepcopy(worker if relations==[ns['TABLE']] else outbox),'synthetic-catalog-digest')
        actual=ns['capture_expected_catalog'](db,reader)
        self.assertEqual(calls,[(ns['TABLE'],),(ns['OUTBOX'],)])
        self.assertEqual(set(actual),{'version','worker','outbox'});self.assertEqual(actual['version'],'charlie_ceo_worker_catalog_v1')
        self.assertIsInstance(ns['canonical'](actual),bytes);self.assertEqual(trap.reads,0)
        self.assertEqual(actual['worker'],ns['email'].normalized_structure(worker))
    def test_prepare_and_verify_refuse_unbound_before_queries(self):
        ns=namespace();ns['EXPECTED_SHA256']=None;ns['EXPECTED_PATH']=ReadTrap()
        scripts=ModuleType('scripts');scripts.__path__=[]
        builtin=ModuleType('scripts.charlie_admin_ledger_contract')
        builtin._fk_function_contract=lambda *a:(_ for _ in ()).throw(AssertionError('no builtin or DB query before bound DATA'))
        with patch.dict(sys.modules,{'scripts':scripts,'scripts.charlie_admin_ledger_contract':builtin}):
            for name in ('prepare','verify'):
                with self.subTest(name=name),self.assertRaisesRegex(RuntimeError,'ceo26_expected_catalogue_unbound'):
                    ns[name](NoDB(),lambda *a,**k:(_ for _ in ()).throw(AssertionError('no catalog query')))
    def test_expected_asset_digest_mismatch_refuses(self):
        ns=namespace();ns['EXPECTED_SHA256']='0'*64;ns['EXPECTED_PATH']=ReadTrap(b'{}')
        with self.assertRaisesRegex(RuntimeError,'ceo26_expected_catalogue_source_changed'):ns['_expected_catalog']({})
    def test_expected_asset_exact_shape_and_builtin_custody_adaptation(self):
        ns=namespace();w,o=catalogs(ns)
        data={'version':'charlie_ceo_worker_catalog_v1','worker':ns['email'].normalized_structure(w),'outbox':ns['email'].normalized_structure(o)}
        raw=ns['canonical'](data);ns['EXPECTED_SHA256']=sha256(raw).hexdigest();ns['EXPECTED_PATH']=ReadTrap(raw)
        got=ns['_expected_catalog']({'pg_catalog.synthetic_fk':{'arguments':'current-db-arguments','owner':'current-db-owner'}})
        for row in got['worker']['internal_triggers']:self.assertEqual(row[18:20],['current-db-arguments','current-db-owner'])
        self.assertEqual(got['worker']['constraints'],data['worker']['constraints'])
        self.assertEqual(got['outbox'],data['outbox'])
    def test_capture_rejects_missing_lane_or_wrong_status_set(self):
        for kind in ('lane','statuses'):
            with self.subTest(kind=kind):
                ns=namespace();w,o=catalogs(ns)
                if kind=='lane':o['constraints'].pop()
                else:o['constraints'][0][7]="CHECK ((status = ANY (ARRAY['pending'::text])))"
                def reader(connection,*,relations,functions):return (deepcopy(w if relations==[ns['TABLE']] else o),'synthetic')
                with self.assertRaises(RuntimeError):ns['capture_expected_catalog'](NoDB(),reader)
    def test_worker_shape_rejects_activation_default_RLS_and_FK_drift(self):
        for kind in ('enabled','activated','RLS','FK','extra_policy'):
            with self.subTest(kind=kind):
                ns=namespace();w,_=catalogs(ns)
                if kind=='enabled':next(x for x in w['columns'] if x[3]=='enabled')[8]='true'
                elif kind=='activated':next(x for x in w['columns'] if x[3]=='activated_at')[5]=True
                elif kind=='RLS':w['relations'][0][5]=False
                elif kind=='FK':w['foreign_keys'][0][11]='c'
                else:w['policies']=[['synthetic_unexpected_policy']]
                with self.assertRaises(RuntimeError):ns['_worker_capture_shape'](w)
    def test_status_parser_rejects_unknown_status_and_constraint_posture(self):
        ns=namespace();_,o=catalogs(ns)
        o['constraints'][0][7]="CHECK ((status = ANY (ARRAY['pending'::text,'sending'::text,'sent'::text,'failed'::text,'dead_letter'::text,'ceo_pending'::text,'ceo_failed'::text,'unexpected'::text])))"
        with self.assertRaises(RuntimeError):ns['_outbox_status_contract'](o,ns['NEW_STATUSES'])
        _,o=catalogs(ns);o['constraints'][0][6]=False
        with self.assertRaises(RuntimeError):ns['_outbox_status_contract'](o,ns['NEW_STATUSES'])

if __name__ == '__main__':
    unittest.main()
