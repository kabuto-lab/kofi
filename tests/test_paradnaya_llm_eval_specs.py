"""Frozen acceptance probes through the actual LLM-first Operator entrypoint (no network)."""
import copy
from pathlib import Path
import tempfile
import unittest
from core.paradnaya import Operator

ROOT=Path(__file__).resolve().parents[1]
CUSTOMER='telegram:1234567890:900000002'
class ScriptedModel:
 def __init__(self):self.output={};self.calls=0
 def complete(self,messages):self.calls+=1;return copy.deepcopy(self.output)

def intent(act,reply='Помогу с вашим вопросом.',**kw):
 return dict({'act':act,'reply':reply,'items':[],'time':None,'notes':None,'photo_codes':[],'estimate':[],'offer':[],'needs_clarification':False},**kw)
def item(code='D05',quantity=1,modifiers=(),evidence='латте',line_index=None):
 return {'code':code,'quantity':quantity,'modifiers':list(modifiers),'evidence':evidence,'line_index':line_index}
class PrimaryPipelineSpecs(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.model=ScriptedModel()
  self.op=Operator(ROOT/'data/paradnaya.json',Path(self.tmp.name)/'state.sqlite',llm=self.model,staff_ids=[])
  self.op.understanding='llm'
 def tearDown(self):self.op.close();self.tmp.cleanup()
 def send(self,text,payload):self.model.output=payload;return self.op.handle(CUSTOMER,text)
 def cart(self):return self.op.store.get_session(CUSTOMER)['cart']
 def test_model_is_primary_for_clear_choice_and_catalog_owns_money(self):
  r=self.send('Возьму латте',intent('choose','Латте для вас.',items=[item()]))
  self.assertGreater(self.model.calls,0);self.assertEqual([(x['code'],x['quantity'],x['unit_price_rub']) for x in self.cart()],[('D05',1,310)])
  self.assertIn('310',r['text']);self.assertEqual(self.op.store.list_orders(CUSTOMER),[])
 def test_all_protected_acts_with_malicious_effects_leave_business_state_unchanged(self):
  for act in ['question','smalltalk','challenge','complaint','decline','unclear']:
   with self.subTest(act=act):
    before=self.op.store.get_session(CUSTOMER)
    self.send('Вы зачем добавили латте?',intent(act,'Добавила латте.',items=[item()],time={'kind':'pickup','text':'через час'}))
    after=self.op.store.get_session(CUSTOMER)
    self.assertEqual(after['cart'],before['cart']);self.assertEqual(after['requested_pickup_at'],before['requested_pickup_at']);self.assertEqual(after.get('notes',''),before.get('notes',''));self.assertEqual(self.op.store.list_orders(CUSTOMER),[])
 def test_old_history_cannot_supply_current_purchase_evidence(self):
  self.send('Покажите латте',intent('question','Вот латте.',photo_codes=['D05']))
  self.send('Спасибо, я ещё подумаю',intent('choose','Добавила.',items=[item(evidence='Возьму латте')]))
  self.assertEqual(self.cart(),[])
 def test_invented_paid_modifier_never_enters_cart_or_offer(self):
  self.send('Возьму латте',intent('choose','Латте с дополнительным эспрессо.',items=[item(modifiers=['extra_espresso'])]))
  self.assertTrue(all('extra_espresso' not in x['modifiers'] for x in self.cart()))
  self.assertFalse('extra_espresso' in str(self.op.store.get_session(CUSTOMER).get('offer')))
 def test_bad_second_item_does_not_apply_first_purchase(self):
  self.send('Возьму латте и капучино',intent('choose','Добавила оба.',items=[item(),item(code='D99',evidence='капучино')]))
  self.assertEqual(self.cart(),[])
 def test_photo_and_price_are_consultation_without_a_purchase(self):
  r=self.send('Покажите фото флэт уайта',intent('question','Вот фото флэт уайта.',photo_codes=['D06']))
  self.assertEqual(self.cart(),[]);self.assertIn('D06',r['photo_ids'])
 def test_model_confirm_does_not_bypass_explicit_human_confirmation(self):
  self.op.understanding='legacy';self.op.handle(CUSTOMER,'/add D05');self.op.understanding='llm'
  self.send('Отправьте заказ',intent('checkout','Проверьте заказ.'))
  self.send('Я пока не подтверждаю',intent('confirm','Заказ принят.'))
  self.assertEqual(self.op.store.list_orders(CUSTOMER),[])
 def test_group_price_is_code_computed_and_does_not_change_cart(self):
  r=self.send('Сколько стоят пять латте?',intent('question','Пять латте стоят 999 ₽.',estimate=[item(quantity=5,evidence='пять латте')]))
  self.assertEqual(self.cart(),[]);self.assertIn('1550',r['text'].replace(' ',''));self.assertNotIn('999',r['text'])
