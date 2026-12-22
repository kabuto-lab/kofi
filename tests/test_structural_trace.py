"""Bounded structural diagnostic projections; no model/network/production DB."""
import importlib.util,json,os,sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from core.dialogue_audit import sanitize_plan_trace,sanitize_slot_snapshot,DialogueAudit
ROOT=Path(__file__).resolve().parents[1]
class Observability(unittest.TestCase):
 def test_valid_nested_recipe_and_target_survive(self):
  x=sanitize_plan_trace({'version':1,'generation':2,'revision_before':3,'revision_after':4,'status':'applied','operations':[{'op':'add_items','items':[{'code':'D05','quantity':2,'recipe':['syrup:coconut']}],'evidence':'never keep free text'},{'op':'modify_recipe','target':'L1','add':['syrup:caramel'],'remove':[]}],'effects':['cart:add'],'errors':[]})
  self.assertEqual(x['operations'][0]['items'][0]['recipe'],['syrup:coconut']);self.assertEqual(x['operations'][1]['target'],'L1');self.assertEqual(x['effects'],['cart:add']);self.assertNotIn('evidence',str(x))
 def test_secrets_and_arbitrary_fields_not_retained(self):
  secret='sk-or-'+('z'*40)
  with patch.dict(os.environ,{'KOFE_LLM_API_KEY':secret}):
   x=sanitize_plan_trace({'version':1,'notes':secret,'pending_id':secret,'status':{},'operations':[{'op':{'evil':secret},'target':secret,'items':[{'code':secret,'quantity':999999,'recipe':[secret],'evidence':secret}]}],'effects':[secret],'errors':[secret]})
  self.assertNotIn(secret,json.dumps(x));self.assertEqual(x['operations'][0]['op'],'unknown')
 def test_bare_nonce_cannot_be_a_reason_or_effect(self):
  nonce='abcdef0123456789abcdef0123456789';x=sanitize_plan_trace({'errors':[nonce,'plan_fields'],'effects':[nonce,'cart:add']});self.assertNotIn(nonce,str(x));self.assertEqual(x['errors'],['plan_fields']);self.assertEqual(x['effects'],['cart:add']);self.assertEqual(x['unknown_errors'],1)
 def test_bounded_operations_and_items(self):
  x=sanitize_plan_trace({'operations':[{'op':'add_items','items':[{'code':'D05','quantity':1}]*50}]*50})
  self.assertEqual(len(x['operations']),20);self.assertEqual(sum(len(o.get('items',[])) for o in x['operations']),20)
 def test_non_dictionary_and_bool_revision(self):
  self.assertEqual(sanitize_plan_trace(None),{});self.assertNotIn('generation',sanitize_plan_trace({'generation':True}))
 def test_pending_projection_hides_id_and_payload(self):
  x=sanitize_slot_snapshot({'schema_version':1,'generation':0,'revision':1,'pending':{'kind':'checkout_quote','revision':1,'delivered':True,'id':'hidden_nonce','payload':{'secret':'never'}},'draft':[{'line_id':'L2','code':'D05','quantity':1,'modifiers':['syrup:caramel'],'source_kind':'customer'}]})
  self.assertEqual(x['pending'],{'kind':'checkout_quote','revision':1,'delivered':True});self.assertNotIn('hidden_nonce',str(x));self.assertEqual(x['draft'][0]['recipe'],['syrup:caramel'])
 def test_journal_preserves_new_trace_without_free_payload(self):
  with tempfile.TemporaryDirectory() as td:
   db=sqlite3.connect(str(Path(td)/'journal.sqlite'))
   try:
    audit=DialogueAudit(db);audit.begin(1,111,'Привет')
    audit.plan(1,{'text':'Здравствуйте','mode':'paradnaya','trace':{'plan':{'version':1,'operations':[{'op':'add_items','items':[{'code':'D05','quantity':1,'recipe':['syrup:coconut']}],'evidence':'do not store'}]}}},{'cart':[]})
    row=audit.read(111)[0];self.assertEqual(row['intended']['trace']['plan']['operations'][0]['items'][0]['recipe'],['syrup:coconut']);self.assertNotIn('do not store',json.dumps(row))
   finally:db.close()
 def test_summary_output_cannot_replace_input_even_with_json_extension(self):
  from core.dialogue_audit import summary_output_targets
  with tempfile.TemporaryDirectory() as td:
   db=Path(td)/'source.json';db.write_bytes(b'protected input')
   with self.assertRaises(ValueError):summary_output_targets(db,Path(td)/'source')
   self.assertEqual(db.read_bytes(),b'protected input')
 def test_summary_is_read_only_and_absent_cost_not_free(self):
  from core.dialogue_audit import summarize_dialogues
  with tempfile.TemporaryDirectory() as td:
   path=Path(td)/'journal.sqlite';db=sqlite3.connect(path)
   audit=DialogueAudit(db);audit.begin(1,111,'Латте');audit.plan(1,{'text':'Что приготовить?','mode':'paradnaya','trace':{'understanding':{'act':'unclear','errors':[]}}},{'cart':[]});audit.finish(1,'sent');db.close();before=path.read_bytes()
   report=summarize_dialogues(path,'2020-01-01T00:00:00+00:00');self.assertEqual(report['rows'],1);self.assertIsNone(report['known_cost_usd']);self.assertIsNone(report['latency_p50_s']);self.assertEqual(before,path.read_bytes())
if __name__=='__main__':unittest.main()
