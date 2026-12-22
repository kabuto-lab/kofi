"""Neutral contract regression matrix, independent of hidden evaluation text."""
import tempfile,unittest,copy
from pathlib import Path
from unittest.mock import patch
from core.paradnaya import Operator
from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_plan import validate_plan
ROOT=Path(__file__).resolve().parents[1]
def plan(*ops,**kw):return dict(plan_version=1,reply='Помогу.',operations=list(ops),unresolved=[],**kw)
def addition(code='D05',evidence='латте'):return {'op':'add_items','items':[{'code':code,'quantity':1,'recipe':[],'evidence':evidence}]}
class Model:
 def __init__(self):self.value={}
 def complete(self,messages):return copy.deepcopy(self.value)
class NeutralRegression(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.model=Model();self.op=Operator(ROOT/'data/paradnaya.json',Path(self.tmp.name)/'state.sqlite',llm=self.model,staff_ids=[]);self.op.understanding='llm';self.customer='neutral-plan'
 def tearDown(self):self.op.close();self.tmp.cleanup()
 def send(self,text,payload):self.model.value=payload;return self.op.handle(self.customer,text)
 def state(self):return self.op.store.get_session(self.customer)
 def prepare(self):
  self.send('Добавьте латте',plan(addition()));self.send('Оформите заказ',plan({'op':'checkout_request','evidence':'оформите заказ'}))
 def test_price_recipe_alias_and_old_modifiers_are_equivalent(self):
  for key in ['recipe','modifiers']:
   with self.subTest(key=key):
    p=plan({'op':'catalog_question','topic':'price','text':'Сколько стоят три латте с кокосом?', 'items':[{'code':'D05','quantity':3,key:['syrup:coconut'],'evidence':'три латте с кокосом'}]})
    r=self.send('Сколько стоят три латте с кокосом?',p);self.assertEqual(self.state()['cart'],[]);self.assertIn('1020',r['text']);self.assertEqual(r['trace']['plan']['errors'],[])
 def test_price_alias_cannot_hide_unknown_or_dual_fields(self):
  base={'cart':[],'version':0,'history':[],'notes':'','requested_pickup_at':None}
  for fields in [{'recipe':[],'modifiers':[]},{'recipe':[],'unit_price_rub':1},{'recipe':['extra_unknown']},{'recipe':{'flavour':'coconut'}}]:
   with self.subTest(fields=fields):
    value={'code':'D05','quantity':1,'evidence':'латте',**fields};r=validate_plan(plan({'op':'catalog_question','topic':'price','text':'Сколько латте?','items':[value]}),'Сколько латте?',base,self.op.catalog);self.assertFalse(r.ok)
 def test_decline_with_readonly_question_clears_draft_preserves_cart_order(self):
  self.prepare();self.send('Да',plan());self.assertEqual(len(self.op.store.list_orders(self.customer)),1)
  self.op._add(self.customer,[{'code':'D10','quantity':1,'modifiers':[]}])
  payload=plan(addition());payload['unresolved']=[{'slot':'second.code','question':'Какая вторая позиция?'}]
  self.send('Латте и неизвестный напиток',payload);before=copy.deepcopy(self.state());self.assertTrue(before['dialogue_state']['draft'])
  r=self.send('Ничего не хочу добавлять, есть десерты?',plan({'op':'catalog_question','topic':'desserts','text':'есть десерты?'},speech_act='decline'))
  after=self.state();self.assertEqual(after['cart'],before['cart']);self.assertEqual(after['dialogue_state']['draft'],[]);self.assertIsNone(after['dialogue_state']['pending_action']);self.assertGreater(after['conversation_generation'],before.get('conversation_generation',0));self.assertEqual(self.op.store.list_orders(self.customer)[0]['status'],'pending');self.assertIn('Десертов',r['text'])
 def test_greeting_then_yes_uses_pending_without_model_and_keeps_raw_history(self):
  for greeting in ['Здравствуйте, да, оформляйте','Добрый день! Да, всё верно','Привет — да']:
   with self.subTest(greeting=greeting):
    self.prepare();before=len(self.op.store.list_orders(self.customer))
    with patch.object(self.model,'complete',side_effect=AssertionError('Pending consent must not call model')):self.op.handle(self.customer,greeting)
    self.assertEqual(len(self.op.store.list_orders(self.customer)),before+1)
    self.assertIn(greeting,[x['content'] for x in self.state()['history'] if x['role']=='user'])
 def test_greeting_does_not_remove_negative_consent(self):
  self.prepare()
  with patch.object(self.model,'complete',side_effect=AssertionError('Pending refusal must not call model')):self.op.handle(self.customer,'Здравствуйте, нет, не оформляйте пока')
  self.assertEqual(self.op.store.list_orders(self.customer),[]);self.assertEqual(self.op.total(self.state()['cart']),310)
 def test_greeting_prefix_does_not_strip_extra_action_clause(self):
  self.prepare();self.send('Здравствуйте, да, оформляйте, но сначала покажите меню',plan())
  self.assertEqual(self.op.store.list_orders(self.customer),[])
 def test_greeting_without_pending_cannot_create_consent(self):
  self.send('Здравствуйте, да, оформляйте',plan())
  self.assertEqual(self.op.store.list_orders(self.customer),[]);self.assertEqual(self.state()['cart'],[])
if __name__=='__main__':unittest.main()
