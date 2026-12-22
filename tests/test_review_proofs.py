"""Bounded post-review005 proofs, fake model/Adapter and disposable SQLite only."""
import copy
import sqlite3
import unittest
from unittest.mock import patch
import test_observe_transport as transport
from core.orders import OrderStore
from core.paradnaya_factual import action_reference
from core.paradnaya_render import SOCIAL
# executed catalog price answer of a no-answers turn; the guest sees it without model prose.
PRICE_LATTE='Латте, 350 мл × 1 — 310 ₽\nИтого: 310 ₽.'
from core.paradnaya_understanding import reply_mode
# verified shows no «Итого» under a one-cup catalog price (cart/quote/explicit calc keep it); code = the
# baseline.
def price_latte():return PRICE_LATTE if reply_mode()[0]=='code' else 'Латте, 350 мл × 1 — 310 ₽'

class Repair005(unittest.TestCase):
 setUp=transport.Transport.setUp
 tearDown=transport.Transport.tearDown
 state=transport.Transport.state
 send=transport.Transport.send
 quote=transport.Transport.quote
 callback=transport.Transport.callback
 def intended(self):return self.adapter.journal.audit.read(111)[-1]['intended']
 def assert_code_path(self):
  """the last turn had no typed answers, its reply is built by code."""
  self.assertEqual(self.intended()['trace']['render']['render_path'],'legacy_no_answers')
 def offer(self):
  self.send('хочется латте',{'act':'choose','reply':'Предлагаю латте.','offer':[{'code':'D05','quantity':1,'evidence':'латте'}]})
  return copy.deepcopy(self.state()['dialogue_state']['pending_action'])
 def accept(self,pending):
  return self.send('Да, оформите',transport.plan({'op':'accept_pending','action_ref':action_reference(pending),'evidence':'Да, оформите'}))
 def test_identical_note_keeps_delivered_quote_scope_and_later_yes(self):
  self.send('латте',transport.plan(transport.add()))
  note={'act':'notes','reply':'Учту пожелание.','notes':{'target':'cart','text':'без салфеток'}}
  self.send('без салфеток',note)
  self.send('покажите итог',transport.plan({'op':'checkout_request','evidence':'покажите итог'}))
  before=self.state();pending=copy.deepcopy(before['dialogue_state']['pending_action'])
  self.send('Да, без салфеток',note);after=self.state();current=after['dialogue_state']['pending_action']
  self.assertEqual(after['quote_key'],before['quote_key']);self.assertEqual(after['last_action'],'quote')
  self.assertEqual(after['version'],before['version']);self.assertEqual(after['cart'],before['cart'])
  for key in ['id','created_at','ttl','revision','generation','kind','payload','prepared_receipt']:self.assertEqual(current[key],pending[key])
  self.assertTrue(current['delivered_ack']);self.assertEqual(self.op.store.list_orders(self.c),[])
  self.assertNotIn('notes:set',self.intended()['trace']['effects'])
  calls=self.model.calls;self.send('Да',transport.plan());self.assertEqual(calls,self.model.calls)
  self.assertEqual(self.op.store.list_orders(self.c)[0]['notes'],'без салфеток')
 def test_changed_note_still_new_quote_and_separate_consent(self):
  self.quote();before=self.state()
  self.send('без крышки',{'act':'notes','reply':'Учту.','notes':{'target':'cart','text':'без крышки'}})
  self.assertNotEqual(self.state()['quote_key'],before['quote_key']);self.assertEqual(self.state()['last_action'],'quote')
  self.assertEqual(self.op.store.list_orders(self.c),[]);self.callback('p:confirm:'+before['quote_key']);self.assertEqual(self.op.store.list_orders(self.c),[])
  self.send('Да',transport.plan());self.assertEqual(self.op.store.list_orders(self.c)[0]['notes'],'без крышки')
 def test_nominal_completions_are_removed_without_erasing_neighbors(self):
  # legacy path shows code-built reply, not model prose
  for claim in ['Отмена выполнена.','Регистрация успешно завершена.','Бронирование произведено.','Выполнена отмена.','Оформление завершено.','Отправка состоялась.']:
   with self.subTest(claim=claim):
    self.send('Что известно?',transport.plan(reply='Есть Wi-Fi и розетки. '+claim+' Оплата на месте.',speech_act='question'))
    result=self.intended()['text'];self.assert_code_path();self.assertNotIn(claim,result);self.assertEqual(result,SOCIAL['help'])
    self.assertEqual(self.op.store.list_orders(self.c),[]);self.assertEqual(self.op.store.list_bookings(self.c),[])
 def test_nominal_conditional_and_negated_statements_survive(self):
  # legacy path shows code-built reply, not model prose
  for reply in ['Отмена не выполнена.','Если отмена выполнена, заказ повторно не отменяется.','Если регистрация завершена, статус проверяют отдельно.']:
   self.send('Что известно?',transport.plan(reply=reply,speech_act='question'));self.assertEqual(self.intended()['text'],SOCIAL['help']);self.assert_code_path()
 def test_word_money_is_canonicalized_as_output_format_not_user_nlu(self):
  # legacy path shows code-built reply, not model prose
  question={'op':'catalog_question','topic':'price','text':'цена латте','items':[{'code':'D05','quantity':1,'recipe':[],'evidence':'латте'}]}
  for amount in ['один рубль','триста десять рублей','пятьсот рублей','одним рублём','двадцати рублей','одна тысяча рублей','полрубля']:
   with self.subTest(amount=amount):
    self.send('цена латте',transport.plan(question,reply='Есть Wi-Fi. Латте — '+amount+'. Оплата на месте.',speech_act='question'))
    result=self.intended()['text'];self.assert_code_path();self.assertNotIn(amount,result);self.assertIn('310 ₽',result);self.assertEqual(result,price_latte())
 def test_word_total_becomes_exact_typed_canonical_total(self):
  # legacy path shows code-built reply, not model prose
  question={'op':'catalog_question','topic':'price','text':'цена латте','items':[{'code':'D05','quantity':1,'evidence':'латте'}]}
  self.send('цена латте',transport.plan(question,reply='Итого: триста десять рублей. Есть Wi-Fi.',speech_act='question'))
  # one-cup catalog price without «Итого» in verified; canonical 310 ₽ still exact.
  self.assertIn('Итого: 310 ₽.' if reply_mode()[0]=='code' else '310 ₽',self.intended()['text']);self.assertEqual(self.intended()['text'],price_latte())
  self.assert_code_path();self.assertNotIn('триста десять',self.intended()['text'])
 def test_orphan_confirmation_inflections_and_yes_tags_are_removed(self):
  # legacy path shows code-built reply, not model prose
  for question in ['Подтверждаете?','Вы подтверждаете?','Подтверждаешь?','Подтверждаем?','Да?','Верно?','Вы согласны?','Вы не подтверждаете?','Подтверждаете？','Да？','Нет?']:
   with self.subTest(question=question):
    self.send('Что есть?',transport.plan(reply='Есть Wi-Fi и розетки. '+question,speech_act='question'))
    result=self.intended()['text'];self.assertNotIn(question,result);self.assertEqual(result,SOCIAL['help']);self.assertIsNone(self.state()['dialogue_state']['pending_action'])
    self.assert_code_path()
 def test_preference_question_preserved_and_live_confirmation_not_orphan(self):
  # legacy path shows code-built reply, not model prose
  reply='Какой вкус вам ближе?';self.send('Помогите выбрать',transport.plan(reply=reply,speech_act='question'));self.assertEqual(self.intended()['text'],SOCIAL['help']);self.assert_code_path()
  self.quote();old=self.state()['dialogue_state']['pending_action']['id']
  self.send('Что дальше?',transport.plan(reply='Подтверждаете?',speech_act='question'));self.assert_code_path();self.assertEqual(self.state()['dialogue_state']['pending_action']['id'],old)
  text=self.intended()['text'];self.assertTrue(text.startswith('Заказ ещё не отправлен.\n\nСостав к подтверждению: Латте'));self.assertTrue(text.endswith('Подтвердите заказ: «да» или кнопкой.'))
  self.assertEqual(self.op.store.list_orders(self.c),[])
 def test_offer_checkout_real_second_connection_stale_cas_denies_entire_offer(self):
  pending=self.offer();original=self.op.store.consume_pending_offer;second=OrderStore(self.path,staff_ids=[])
  try:
   def change_then_consume(customer,*args,**kw):
    state=second.get_session(customer);state['cart'].append(self.op.catalog.price_line('D10'));second.save_session(customer,state,expected_version=state['version'])
    return original(customer,*args,**kw)
   with patch.object(self.op.store,'consume_pending_offer',side_effect=change_then_consume):self.accept(pending)
   self.assertEqual([x['code'] for x in self.state()['cart']],['D10']);self.assertEqual(self.op.store.list_orders(self.c),[])
   self.assertIsNone(self.state()['quote_key']);self.assertEqual(self.intended()['trace']['plan']['status'],'rejected');self.assertEqual(self.intended()['trace']['effects'],[])
  finally:second.close()
 def test_offer_checkout_failure_inside_transaction_rolls_back_consumption_and_cart(self):
  pending=self.offer();before=self.state();original=self.op.store._write_structural
  def fail_after_write(customer,state,*args,**kw):
   result=original(customer,state,*args,**kw)
   if state.get('last_action')=='quote':raise ValueError('authored in-transaction failure')
   return result
  with patch.object(self.op.store,'_write_structural',side_effect=fail_after_write):self.accept(pending)
  after=self.state()
  for key in ['cart','notes','requested_pickup_at','version','quote_key','last_action']:self.assertEqual(after[key],before[key])
  self.assertEqual(after['dialogue_state']['pending_action']['id'],pending['id']);self.assertEqual(after['dialogue_state']['pending_action']['created_at'],pending['created_at'])
  self.assertEqual(self.intended()['trace']['effects'],[]);self.assertEqual(self.op.store.list_orders(self.c),[])
  self.accept(pending);self.assertEqual(self.state()['last_action'],'quote');self.assertEqual(len(self.state()['cart']),1);self.assertEqual(self.op.store.list_orders(self.c),[])
  self.send('Да',transport.plan());self.assertEqual(len(self.op.store.list_orders(self.c)),1)
 def test_checkout_quote_never_inherits_offer_ack(self):
  pending=self.offer();state=self.state();cart=[self.op.catalog.price_line('D05')]
  saved=self.op.store.consume_pending_offer(self.c,pending['id'],cart,expected_version=state['version'],prepare_checkout=True)
  fresh=saved['dialogue_state']['pending_action'];self.assertEqual(fresh['kind'],'checkout_quote');self.assertNotEqual(fresh['id'],pending['id']);self.assertFalse(fresh.get('delivered_ack'))
  self.op.handle(self.c,'Да');self.assertEqual(self.op.store.list_orders(self.c),[])

 def test_real_sqlite_quote_failure_rolls_back_whole_offer_transition(self):
  pending=self.offer();before=self.state()
  self.op.store.db.execute("CREATE TEMP TRIGGER deny_checkout_update BEFORE UPDATE OF quote_key ON order_sessions WHEN NEW.quote_key IS NOT NULL BEGIN SELECT RAISE(ABORT,'authored quote database failure'); END")
  try:
   with self.assertRaises(sqlite3.IntegrityError):
    self.op.store.consume_pending_offer(self.c,pending['id'],[self.op.catalog.price_line('D05')],expected_version=before['version'],prepare_checkout=True)
   self.assertEqual(self.state(),before);self.assertEqual(self.op.store.list_orders(self.c),[])
  finally:self.op.store.db.execute('DROP TRIGGER deny_checkout_update')
  saved=self.op.store.consume_pending_offer(self.c,pending['id'],[self.op.catalog.price_line('D05')],expected_version=before['version'],prepare_checkout=True)
  self.assertEqual(saved['last_action'],'quote');self.assertEqual(len(saved['cart']),1);self.assertFalse(saved['dialogue_state']['pending_action'].get('delivered_ack'))
