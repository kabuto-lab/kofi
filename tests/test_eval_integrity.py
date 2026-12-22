"""Evaluation artifact and adapter invariants; stdlib only, no dev packages."""
import hashlib,json,sys,unittest,tempfile
from pathlib import Path
from evals.gate import cases
from evals.trajectory import to_trajectory,state_effect_trajectory,deterministic_effect_match
ROOT=Path(__file__).resolve().parents[1]
class EvaluationIntegrity(unittest.TestCase):
 def test_frozen_dataset_has_266_cases_and_family_disjoint_splits(self):
  rows=cases();self.assertEqual(len(rows),266);families={};ids=set()
  for row in rows:
   self.assertNotIn(row['id'],ids);ids.add(row['id']);families.setdefault(row['family'],set()).add(row['split']);self.assertGreaterEqual(len(row['steps']),2)
   for turn in row['steps']:
    self.assertIsInstance(turn['expected']['cart'],list);self.assertIsInstance(turn['expected']['total_rub'],int);self.assertIn('orders',turn['expected'])
  self.assertTrue(all(len(x)==1 for x in families.values()));self.assertTrue({'mandatory-'+x for x in 'ABCDEF'}<=ids)
 def test_each_expected_total_is_independently_catalog_consistent(self):
  cat=json.loads((ROOT/'data/paradnaya.json').read_text(encoding='utf-8'));prices={x['code']:x['base_price_rub'] for x in cat['menu_items']};mods=cat['modifiers']
  for row in cases():
   for turn in row['steps']:
    expected=turn['expected'];total=sum((prices[x['code']]+sum(mods[m]['price_rub'] for m in x['recipe']))*x['quantity'] for x in expected['cart']);self.assertEqual(total,expected['total_rub'],row['id'])
 def test_proposed_action_is_not_an_executed_effect(self):
  r={'intended':{'trace':{'plan':{'operations':[{'op':'add_items','items':[{'code':'D05','quantity':1,'recipe':[]}]}],'effects':[]}}}}
  self.assertEqual(to_trajectory([r],layer='executed'),[]);self.assertEqual(to_trajectory([r],layer='proposed')[0]['tool_calls'][0]['function']['name'],'propose:add_items')
 def test_adapter_excludes_evidence_reply_price_and_confirmation_secret(self):
  op={'op':'add_items','evidence':'SECRET-CANARY','reply':'SECRET-CANARY','items':[{'code':'D05','quantity':1,'recipe':[],'unit_price_rub':1,'evidence':'SECRET-CANARY'}]}
  r={'trace':{'plan':{'operations':[op],'effects':['cart:add']}}};text=json.dumps(to_trajectory([r],layer='proposed'));self.assertNotIn('SECRET-CANARY',text);self.assertNotIn('unit_price_rub',text)
 def test_literal_wrong_cart_is_a_negative_trajectory(self):
  turn={'before':{'cart':[],'total_rub':0,'orders':[]},'after':{'cart':[{'code':'D05','quantity':2,'recipe':[]}],'total_rub':620,'orders':[]},'expected':{'cart':[{'code':'D05','quantity':1,'recipe':[]}],'total_rub':310,'orders':[]},'status':'sent'}
  a=state_effect_trajectory([turn]);b=state_effect_trajectory([turn],reference=True);self.assertFalse(deterministic_effect_match(a,b))
 def test_source_pattern_selection_has_real_attribution_and_ids(self):
  source=json.loads((ROOT/'evals/data/taskmaster-patterns.json').read_text(encoding='utf-8'));self.assertEqual(source['license'],'CC-BY-4.0');self.assertEqual(len(source['commit']),40);self.assertGreater(source['coffee_records'],1000);self.assertTrue(all(x['source_dialogue_ids'] for x in source['patterns']))
 def test_draft_order_is_not_a_business_difference(self):
  turn={'before':{'cart':[],'total_rub':0,'orders':[],'draft_codes':[]},'after':{'cart':[],'total_rub':0,'orders':[],'draft_codes':['D01','D05']},'expected':{'cart':[],'total_rub':0,'orders':[],'draft_codes':['D05','D01']},'status':'sent'}
  self.assertTrue(deterministic_effect_match(state_effect_trajectory([turn]),state_effect_trajectory([turn],reference=True)))
 def test_duplicate_update_does_not_export_old_execution_twice(self):
  from evals.runner import run_case
  cart=[{'code':'D05','quantity':1,'recipe':[]}];exp={'cart':cart,'total_rub':310,'orders':[]}
  fixture={'id':'duplicate-trace-regression','family':'duplicate','split':'unit','steps':[{'text':'Возьму латте','operations':[],'legacy':{'act':'choose','reply':'Хорошо.','items':[{'code':'D05','quantity':1,'modifiers':[],'evidence':'латте'}]},'expected':exp},{'text':'Возьму латте','operations':[],'legacy':{'act':'unclear','reply':'Хорошо.'},'expected':exp,'replay_previous':True,'status':'duplicate'}]}
  result=run_case(fixture,mode='legacy');self.assertTrue(result['passed'],result);self.assertEqual(len(result['audits']),1);self.assertEqual(result['turns'][1]['trace'],{});self.assertEqual(result['model_calls'],1)
 def test_global_temp_order_count_detects_invisible_foreign_order(self):
  from evals.runner import check_expected
  errors=check_expected({'cart':[],'total_rub':0,'orders':[],'database_order_count_total':1},{'cart':[],'total_rub':0,'orders':[]},step={})
  self.assertIn('database_order_count_total',[x['field'] for x in errors])
 def test_retained_journal_reuse_is_rejected_without_touching_existing_data(self):
  from evals.runner import run_case
  with tempfile.TemporaryDirectory() as td:
   folder=Path(td)/'freshness-case';folder.mkdir();canary=folder/'telegram.sqlite3';canary.write_bytes(b'CANARY')
   with self.assertRaises(FileExistsError):run_case({'id':'freshness-case','steps':[]},retain_dir=td)
   self.assertEqual(canary.read_bytes(),b'CANARY')
if __name__=='__main__':unittest.main()
