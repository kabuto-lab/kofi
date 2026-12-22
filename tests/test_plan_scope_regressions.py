"""Operation provenance and aggregate counts: code must distrust model quotes."""
import copy,tempfile,unittest
from pathlib import Path
from core.paradnaya import Operator
from core.paradnaya_plan import validate_plan
from core.paradnaya_state import sync_cart,shown
ROOT=Path(__file__).resolve().parents[1]
def plan(*ops):return {'plan_version':1,'reply':'Хорошо.','operations':list(ops)}
def add(q=1,code='D05',e='латте',mods=None):return {'op':'add_items','items':[{'code':code,'quantity':q,'recipe':mods or [],'evidence':e}]}
class Model:
 def complete(self,messages):return copy.deepcopy(self.value)
class ScopeRegressions(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.model=Model();self.op=Operator(ROOT/'data/paradnaya.json',Path(self.tmp.name)/'state.sqlite',llm=self.model,staff_ids=[]);self.op.understanding='llm';self.customer='scope-regression'
 def tearDown(self):self.op.close();self.tmp.cleanup()
 def send(self,text,payload):self.model.value=payload;return self.op.handle(self.customer,text)
 def state(self):return self.op.store.get_session(self.customer)
 def seed(self):
  self.send('Добавьте латте',plan(add(e='Добавьте латте')));return self.state()['dialogue_state']['cart'][0]['line_id']
 def validate(self,text,payload):return validate_plan(payload,text,self.state(),self.op.catalog)
 def test_original_negative_command_blocks_all_effect_families(self):
  lid=self.seed()
  cases=[('Не убирайте латте',{'op':'remove_item','target':lid,'evidence':'убирайте латте'}),('Не делайте два латте',{'op':'change_quantity','target':lid,'quantity':2,'evidence':'делайте два латте'}),('Не добавляйте карамель в латте',{'op':'modify_recipe','target':lid,'add':['syrup:caramel'],'evidence':'добавляйте карамель в латте'}),('Не делайте заказ через час',{'op':'set_pickup','text':'через час'}),('Не оформляйте заказ',{'op':'checkout_request','evidence':'оформляйте заказ'}),('Не отмените мой заказ',{'op':'cancel_request','evidence':'отмените мой заказ'})]
  for text,operation in cases:
   with self.subTest(text=text):
    before=copy.deepcopy(self.state());r=self.validate(text,plan(operation));self.assertFalse(r.ok);self.assertIsNone(r.proposed_state);self.assertEqual(self.state(),before)
 def test_positive_other_clause_cannot_authorize_negated_time_or_quantity(self):
  lid=self.seed()
  for text,operation in [('Не делайте заказ через час, добавьте какао',{'op':'set_pickup','text':'через час','evidence':'Не делайте заказ через час, добавьте какао'}),('Не делайте два латте, оставьте латте',{'op':'change_quantity','target':lid,'quantity':2,'evidence':'Не делайте два латте, оставьте латте'}),('Не оформляйте заказ, добавьте какао',{'op':'checkout_request','evidence':'Не оформляйте заказ, добавьте какао'})]:
   with self.subTest(text=text):self.assertFalse(self.validate(text,plan(operation)).ok)
 def test_keep_target_is_not_removal_evidence(self):
  lid=self.seed();self.send('Добавьте какао',plan(add(code='D10',e='Добавьте какао')))
  for text,e in [('Оставьте латте','Оставьте латте'),('Оставьте латте, какао уберите','латте')]:self.assertFalse(self.validate(text,plan({'op':'remove_item','target':lid,'evidence':e})).ok)
  cocoa=next(x['line_id'] for x in self.state()['dialogue_state']['cart'] if x['code']=='D10');r=self.validate('Оставьте латте, какао уберите',plan({'op':'remove_item','target':cocoa,'evidence':'какао уберите'}));self.assertTrue(r.ok,r.errors);self.assertEqual([x['code'] for x in r.proposed_state['cart']],['D05'])
 def test_positive_contrast_preserves_explicit_other_drink(self):
  r=self.validate('Не латте, приготовьте какао',plan(add(code='D10',e='приготовьте какао')));self.assertTrue(r.ok,r.errors);self.assertEqual(r.proposed_state['cart'][0]['code'],'D10')
 def test_negative_other_action_preserves_positive_recipe(self):
  lid=self.seed();r=self.validate('Не оформляйте заказ, добавьте карамель в латте',plan({'op':'modify_recipe','target':lid,'add':['syrup:caramel'],'evidence':'добавьте карамель в латте'}));self.assertTrue(r.ok,r.errors);self.assertEqual(r.proposed_state['cart'][0]['unit_price_rub'],340)
 def test_recipe_then_quantity_keeps_same_identity_and_recipe(self):
  lid=self.seed();ops=[{'op':'modify_recipe','target':lid,'add':['syrup:caramel'],'evidence':'Добавьте карамель в латте'},{'op':'change_quantity','target':lid,'quantity':2,'evidence':'сделайте два латте'}]
  for ordered in [ops,ops[::-1]]:
   r=self.validate('Добавьте карамель в латте и сделайте два латте',plan(*ordered));self.assertTrue(r.ok,r.errors);line=r.proposed_state['cart'][0];self.assertEqual((line['quantity'],line['modifiers']),(2,['syrup:caramel']));self.assertEqual(r.proposed_state['dialogue_state']['cart'][0]['line_id'],lid)
 def test_multiple_adds_sum_entire_batch(self):
  text='Добавьте два латте и ещё три латте';r=self.validate(text,plan(add(2,e='два латте'),add(3,e='три латте')));self.assertTrue(r.ok,r.errors);self.assertEqual(r.proposed_state['cart'][0]['quantity'],5)
  self.assertFalse(self.validate(text,plan(add(2,e='два латте'))).ok)
 def test_named_recipe_selects_one_stable_target(self):
  plain=self.seed();self.send('Добавьте латте с карамелью',plan(add(e='Добавьте латте с карамелью',mods=['syrup:caramel'])));caramel=next(x['line_id'] for x in self.state()['dialogue_state']['cart'] if x['modifiers']);text='Уберите латте с карамелью'
  r=self.validate(text,plan({'op':'remove_item','target':caramel,'evidence':text}));self.assertTrue(r.ok,r.errors);self.assertEqual(r.proposed_state['cart'][0]['modifiers'],[]);self.assertFalse(self.validate(text,plan({'op':'remove_item','target':plain,'evidence':text})).ok)
 def test_negative_checkout_followed_by_yes_never_registers(self):
  self.seed();self.send('Не оформляйте заказ',plan({'op':'checkout_request','evidence':'оформляйте заказ'}));self.send('Да',plan());self.assertEqual(self.op.store.list_orders(self.customer),[])
 def test_negative_cancel_followed_by_yes_keeps_registered_order(self):
  self.seed();self.send('Оформите заказ',plan({'op':'checkout_request','evidence':'Оформите заказ'}));self.send('Да',plan());self.assertEqual(len(self.op.store.list_orders(self.customer)),1);self.send('Не отмените мой заказ',plan({'op':'cancel_request','evidence':'отмените мой заказ'}));self.send('Да',plan());self.assertEqual(self.op.store.list_orders(self.customer)[0]['status'],'pending')
 def test_estimate_quantity_uses_full_original_question(self):
  text='Сколько стоят пять латте?'
  def question(q,e):return {'op':'catalog_question','topic':'price','text':text,'items':[{'code':'D05','quantity':q,'recipe':[],'evidence':e}]}
  self.assertFalse(self.validate(text,plan(question(1,'латте'))).ok)
  r=self.send(text,plan(question(5,'пять латте')));self.assertIn('1550',r['text']);self.assertEqual(self.state()['cart'],[]);self.send('Да',plan());self.assertEqual(self.state()['cart'][0]['quantity'],5)
 def test_estimate_recipe_ownership_cannot_be_swapped(self):
  text='Сколько стоят два латте: одному кокос, второму карамель?';items=[{'code':'D05','quantity':1,'recipe':['syrup:coconut'],'evidence':'одному кокос'},{'code':'D05','quantity':1,'recipe':['syrup:coconut'],'evidence':'второму карамель'}]
  self.assertFalse(self.validate(text,plan({'op':'catalog_question','topic':'price','text':text,'items':items})).ok)
 def test_recipient_recipe_batch_cannot_merge_both_syrups(self):
  text='Два латте: одному кокос, другому карамель';bad=add(2,e=text,mods=['syrup:coconut','syrup:caramel'])
  for payload in [plan(bad),plan(add(1,e=text,mods=['syrup:coconut','syrup:caramel']),add(1,e=text,mods=['syrup:coconut','syrup:caramel']))]:
   with self.subTest(payload=payload):self.assertFalse(self.validate(text,payload).ok)
  r=self.validate(text,plan(add(1,e='одному кокос',mods=['syrup:coconut']),add(1,e='другому карамель',mods=['syrup:caramel'])));self.assertTrue(r.ok,r.errors);self.assertEqual(self.op.total(r.proposed_state['cart']),680)
 def test_price_recipient_recipe_batch_cannot_merge_both_syrups(self):
  text='Сколько стоят два латте: одному кокос, другому карамель?';operation={'op':'catalog_question','topic':'price','text':text,'items':[{'code':'D05','quantity':2,'recipe':['syrup:coconut','syrup:caramel'],'evidence':text}]};self.assertFalse(self.validate(text,plan(operation)).ok)
 def test_same_reference_cannot_be_consumed_twice_across_ops(self):
  payload=plan(add(e='Латте'));payload['unresolved']=[{'slot':'other','question':'Какой второй напиток?'}];self.send('Латте и неизвестный напиток',payload);lid=self.state()['dialogue_state']['draft'][0]['line_id'];ref={'draft_ref':lid,'evidence':'Добавьте его'}
  for ops in [[{'op':'add_items','items':[ref,ref]}],[{'op':'add_items','items':[ref]},{'op':'add_items','items':[ref]}]]:
   with self.subTest(ops=ops):self.assertFalse(self.validate('Добавьте его',plan(*ops)).ok)
  r=self.validate('Добавьте два таких',plan({'op':'add_items','items':[{'draft_ref':lid,'quantity':2,'evidence':'Добавьте два таких'}]}));self.assertTrue(r.ok,r.errors);self.assertTrue(r.requires_offer);self.assertEqual(r.proposed_state['cart'][0]['quantity'],2)
 def test_absolute_quantity_distinguishes_new_from_old_count(self):
  lid=self.seed()
  for new,old in [(2,'одного'),(3,'двух'),(4,'трёх')]:
   text=f'Сделайте {new} латте вместо {old}';r=self.validate(text,plan({'op':'change_quantity','target':lid,'quantity':new,'evidence':f'{new} латте'}));self.assertTrue(r.ok,r.errors);self.assertEqual(r.proposed_state['cart'][0]['quantity'],new)
  text='Сделайте 3 латте вместо 2 латте';self.assertFalse(self.validate(text,plan({'op':'change_quantity','target':lid,'quantity':2,'evidence':'2 латте'})).ok)
 def test_recipient_evidence_can_include_group_total_or_only_local_slot(self):
  text='Два латте: одному кокосовый сироп, второму карамельный.'
  variants=[('Два латте: одному кокосовый сироп','второму карамельный'),('одному кокосовый сироп','второму карамельный'),(text,text)]
  for coconut,caramel in variants:
   with self.subTest(evidence=(coconut,caramel)):
    r=self.validate(text,plan(add(1,e=coconut,mods=['syrup:coconut']),add(1,e=caramel,mods=['syrup:caramel'])));self.assertTrue(r.ok,r.errors);self.assertEqual(self.op.total(r.proposed_state['cart']),680);self.assertEqual(len(r.proposed_state['cart']),2)
 def test_fabricated_ellipsis_evidence_never_executes(self):
  text='Два латте: одному кокосовый сироп, второму карамельный.'
  for fabricated in ['Два латте: ... второму карамельный','Два латте: … второму карамельный','Два латте: второму карамельный']:
   with self.subTest(evidence=fabricated):
    r=self.validate(text,plan(add(1,e='Два латте: одному кокосовый сироп',mods=['syrup:coconut']),add(1,e=fabricated,mods=['syrup:caramel'])));self.assertFalse(r.ok);self.assertIsNone(r.proposed_state)
  self.send(text,plan(add(1,e='Два латте: одному кокосовый сироп',mods=['syrup:coconut']),add(1,e='Два латте: ... второму карамельный',mods=['syrup:caramel'])));self.assertEqual(self.state()['cart'],[]);self.send('Да',plan());self.assertEqual(self.state()['cart'],[])
 def test_recipient_quantity_proof_cannot_authorize_missing_or_wrong_recipe(self):
  text='Два латте: одному кокосовый сироп, второму карамельный.'
  for ops in [[add(1,e='Два латте: одному кокосовый сироп',mods=['syrup:coconut'])],[add(2,e=text,mods=['syrup:coconut','syrup:caramel'])],[add(1,e=text,mods=['syrup:coconut']),add(1,e=text,mods=['syrup:coconut'])]]:
   with self.subTest(ops=ops):self.assertFalse(self.validate(text,plan(*ops)).ok)
 def test_recipient_evidence_cannot_be_swapped_between_recipes(self):
  text='Два латте: одному кокосовый сироп, второму карамельный.'
  for ops in [[add(1,e='одному кокосовый сироп',mods=['syrup:caramel']),add(1,e='второму карамельный',mods=['syrup:coconut'])],[add(1,e='второму карамельный',mods=['syrup:coconut']),add(1,e='одному кокосовый сироп',mods=['syrup:caramel'])]]:
   with self.subTest(ops=ops):self.assertFalse(self.validate(text,plan(*ops)).ok)
 def test_full_verbatim_quote_cannot_reverse_original_recipient_order(self):
  text='Два латте: одному кокосовый сироп, второму карамельный.';ops=[add(1,e=text,mods=['syrup:caramel']),add(1,e=text,mods=['syrup:coconut'])];r=self.validate(text,plan(*ops));self.assertFalse(r.ok);self.assertIsNone(r.proposed_state)
 def test_correct_recipient_quotes_preserve_second_recipe_for_followup(self):
  text='Два латте: одному кокосовый сироп, второму карамельный.';self.send(text,plan(add(1,e='Два латте: одному кокосовый сироп',mods=['syrup:coconut']),add(1,e='второму карамельный',mods=['syrup:caramel'])));state=self.state();self.assertEqual(self.op.total(state['cart']),680);self.assertEqual([x['modifiers'] for x in state['cart']],[['syrup:coconut'],['syrup:caramel']]);self.op._cart(self.customer);second=self.state()['dialogue_state']['shown_order'][1];self.send('У второго без карамели',plan({'op':'modify_recipe','target':second,'remove':['syrup:caramel'],'evidence':'У второго без карамели'}));self.assertEqual(self.op.total(self.state()['cart']),650);self.assertEqual(self.state()['cart'][0]['modifiers'],['syrup:coconut'])
 def test_swapped_recipient_rejection_followed_by_yes_cannot_purchase(self):
  text='Два латте: одному кокосовый сироп, второму карамельный.';self.send(text,plan(add(1,e='одному кокосовый сироп',mods=['syrup:caramel']),add(1,e='второму карамельный',mods=['syrup:coconut'])));self.assertEqual(self.state()['cart'],[]);self.send('Да',plan());self.assertEqual(self.state()['cart'],[]);self.assertEqual(self.op.store.list_orders(self.customer),[])
if __name__=='__main__':unittest.main()
