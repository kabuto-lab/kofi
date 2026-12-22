"""Real dialogue regressions; typed fake model, temporary real stores, no network."""
import copy,tempfile,unittest
from pathlib import Path
from core.paradnaya import Operator
from core.paradnaya_understanding import parse_and_validate
ROOT=Path(__file__).resolve().parents[1]
class Model:
 def __init__(self):self.value={}
 def complete(self,messages):return copy.deepcopy(self.value)
def item(code,q=1,e=None):return {'code':code,'quantity':q,'modifiers':[],'evidence':e or {'D05':'латте','D01':'эспрессо','D10':'какао','D07':'раф','D11':'матча-латте'}[code]}
class LiveRepair(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.m=Model();self.op=Operator(ROOT/'data/paradnaya.json',Path(self.tmp.name)/'state.sqlite',llm=self.m,staff_ids=[]);self.op.understanding='llm';self.c='test-live-repair'
 def tearDown(self):self.op.close();self.tmp.cleanup()
 def send(self,text,act='unclear',**kw):self.m.value={'act':act,'reply':kw.pop('reply','Хорошо.'),**kw};return self.op.handle(self.c,text)
 def s(self):return self.op.store.get_session(self.c)
 def stage(self):
  return self.send('Латте, эспрессо, фрапучино, матя, что ещё есть?',draft_items=[item('D05'),item('D01')],needs_clarification=True,reply='Фрапучино нет. Под матя вы имели в виду матча-латте?')
 def test_exact_live_compound(self):
  r=self.send('Нас трое будет через час, приготовьте какао и два латте, есть что нибудь по десертам?','choose',items=[item('D10'),item('D05',2,'два латте')],time={'text':'через час','kind':'pickup'},reply='Десертов в меню нет.')
  self.assertEqual(self.op.total(self.s()['cart']),910);self.assertTrue(self.s()['requested_pickup_at']);self.assertIn('Десертов',r['text']);self.assertEqual(self.op.store.list_orders(self.c),[])
 def test_unrelated_question_does_not_remove_purchase(self):
  self.send('Приготовьте какао и два латте, есть десерты?','choose',items=[item('D10'),item('D05',2,'два латте')]);self.assertEqual(self.op.total(self.s()['cart']),910)
 def test_question_and_hypothetical_never_purchase(self):
  for t in ['А если какао и два латте через час?','Сколько стоят какао и два латте?']:
   self.send(t,'choose',items=[item('D10'),item('D05',2,'два латте')],time={'text':'через час','kind':'pickup'} if 'через' in t else None);self.assertEqual(self.s()['cart'],[])
 def test_draft_five_drinks_resolution_and_yes(self):
  self.stage();self.assertEqual(self.s()['cart'],[]);self.assertEqual(len(self.s()['selection_draft']['items']),2)
  r=self.send('Вместо фрапучино тогда какако, давайте раф пятому и под матя да матча-латте','choose',items=[item('D10',e='какако'),item('D07'),item('D11')])
  self.assertEqual(self.s()['cart'],[]);self.assertEqual(self.s()['last_action'],'offer_add');self.assertIn('1470',r['text'])
  self.send('да');self.assertEqual(self.op.total(self.s()['cart']),1470);self.assertEqual(len(self.s()['cart']),5);self.assertEqual(self.op.store.list_orders(self.c),[])
 def test_challenge_preserves_nonexecuting_draft_then_resume(self):
  self.stage();self.send('что именно непонятно?','challenge');self.assertIn('selection_draft',self.s())
  r=self.send('Хорошо, приготовьте тогда, пожалуйста','choose');self.assertEqual(self.s()['cart'],[]);self.assertIn('480',r['text']);self.send('да');self.assertEqual(self.op.total(self.s()['cart']),480)
 def test_old_suggestion_cannot_supply_draft_evidence(self):
  self.send('Посоветуй напиток','question',reply='Попробуйте латте.')
  self.send('Спасибо, подумаю',draft_items=[item('D05')]);self.assertNotIn('selection_draft',self.s());self.assertEqual(self.s()['cart'],[])
 def test_decline_and_reset_clear_draft(self):
  for text,act in [('нет, не надо','decline'),('/start','unclear'),('/clear','unclear'),('/reset','unclear')]:
   self.stage();self.send(text,act);self.assertNotIn('selection_draft',self.s());self.send('Да');self.assertEqual(self.s()['cart'],[])
 def test_draft_qty_cannot_drop_group_count(self):
  self.send('Пять латте и неизвестный напиток',draft_items=[item('D05',1,'латте')]);self.assertNotIn('selection_draft',self.s())
 def test_bad_second_draft_item_no_partial_stage(self):
  self.send('Латте и какао',draft_items=[item('D05'),item('D99',e='какао')]);self.assertNotIn('selection_draft',self.s());self.assertEqual(self.s()['cart'],[])
 def test_unbound_prose_offer_is_suppressed(self):
  for reply in ['Добавить по одному латте и какао?','Подтвердите, пожалуйста: какао и два латте?']:
   r=self.send('Что по заказу?','unclear',reply=reply);self.assertNotIn(reply,r['text']);self.assertNotEqual(self.s().get('last_action'),'offer_add');self.send('да');self.assertEqual(self.s()['cart'],[])
 def test_draft_then_time_offer_saves_time_only_on_yes(self):
  self.stage();r=self.send('Добавьте какао, будем через час','choose',items=[item('D10')],time={'text':'через час','kind':'pickup'})
  self.assertFalse(self.s().get('requested_pickup_at'));self.assertIn('Самовывоз',r['text']);self.send('да');self.assertTrue(self.s()['requested_pickup_at']);self.assertEqual(self.op.total(self.s()['cart']),770)
 def test_plural_arrival_with_explicit_cups(self):
  self.send('Приготовьте одно какао и два латте, будем через час','choose',items=[item('D10',e='одно какао'),item('D05',2,'два латте')],time={'text':'через час','kind':'pickup'});self.assertEqual(self.op.total(self.s()['cart']),910)
 def test_stale_pickup_cart_is_honest(self):
  self.op._add(self.c,[item('D05')]);s=self.s();s['requested_pickup_at']='2026-01-01T10:00:00+00:00';self.op.store.save_session(self.c,s,expected_version=s['version']);r=self.send('/cart');self.assertIn('уже прошло',r['text']);self.assertNotIn('Желаемое время',r['text'])
if __name__=='__main__':unittest.main()
