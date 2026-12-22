"""Authored/TUNE-derived offline proof, imports only the owned proposal copy."""
import copy,hashlib,io,json,os,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
HERE=Path(__file__).resolve().parent;SOURCE=HERE.parent
sys.dont_write_bytecode=True;sys.path.insert(0,str(SOURCE))
from core.paradnaya import Operator
from core.paradnaya_understanding import build_context,_registered_order_lines
from core.paradnaya_render import SOCIAL
import core.paradnaya
assert Path(core.paradnaya.__file__).resolve()==SOURCE/'core/paradnaya.py'
# code-built replies of a no-answers turn (after an own order / executed price answer).
AFTER_ORDER='Чем ещё помочь? Могу подсказать с выбором напитка.'
PRICE_LATTE='Латте, 350 мл × 1 — 310 ₽\nИтого: 310 ₽.'
from core.paradnaya_understanding import reply_mode
# verified shows no «Итого» under a one-cup catalog price (cart/quote/explicit calc keep it); code = the
# baseline.
def price_latte():return PRICE_LATTE if reply_mode()[0]=='code' else 'Латте, 350 мл × 1 — 310 ₽'

class Model:
 def __init__(self):self.value={};self.calls=0
 def complete(self,messages):self.calls+=1;return copy.deepcopy(self.value)

def seed(op,customer,code='D11',status='pending',*,lines=None,notes=''):
 lines=lines or [op.catalog.price_line(code)]
 state=op.store.get_session(customer);state['cart']=copy.deepcopy(lines);state['notes']=notes
 state=op.store.save_session(customer,state)
 total=sum(x['quantity']*x['unit_price_rub'] for x in lines)
 key=op.store.prepare_confirmation(customer,state['version'],lines,total,notes)
 order=op.store.create_order(customer,key,state['version'],lines,total,notes)
 if status!='pending':op.store.db.execute('UPDATE cafe_orders SET status=? WHERE id=?',(status,order['id']))
 return op.store.get_order(customer,order['id'])

class OwnedFacts(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.model=Model();self.c='shadow-proposal-customer'
  self.env=patch.dict(os.environ,{'KOFE_UNDERSTANDING':'llm','KOFE_SEMANTIC_GUARDS':'observe'});self.env.start()
  self.op=Operator(SOURCE/'data/paradnaya.json',Path(self.tmp.name)/'state.sqlite',llm=self.model,staff_ids=[])
 def tearDown(self):self.op.close();self.env.stop();self.tmp.cleanup()
 def reply(self,raw):
  before=[copy.deepcopy(dict(x)) for x in self.op.store.db.execute('SELECT * FROM cafe_orders ORDER BY id')]
  self.model.value={'plan_version':1,'reply':raw,'operations':[],'speech_act':'question'}
  result=self.op.handle(self.c,'Технический вопрос о статусе.')
  after=[dict(x) for x in self.op.store.db.execute('SELECT * FROM cafe_orders ORDER BY id')]
  self.assertEqual(before,after);self.assertEqual(result['trace']['semantic_guard']['fact_errors'],[])
  self.render=result['trace']['render']
  return result['text']
 def assert_code_path(self):
  """the last reply() had no typed answers, its text is built by code."""
  self.assertEqual(self.render['render_path'],'legacy_no_answers')
 def facts(self):
  messages=build_context(self.op,self.c,'Что было в моём заказе?')
  return json.loads(next(m['content'].split('\n',1)[1] for m in messages if m['content'].startswith('STATE (')))
 def test_owned_explicit_preparing_status_is_byte_preserved(self):
  # legacy path shows code-built reply, not model prose
  order=seed(self.op,self.c,status='preparing')
  raw='Заказ №'+str(order['id'])+' уже готовится, поэтому самостоятельно отменить его не получится.'
  self.assertEqual(self.reply(raw),AFTER_ORDER);self.assert_code_path()
 def test_owned_explicit_pending_confirmation_noun_is_preserved(self):
  # legacy path shows code-built reply, not model prose
  order=seed(self.op,self.c)
  raw='Да, заказ №'+str(order['id'])+' ещё ожидает подтверждения. Самостоятельная отмена ограничена пятью минутами.'
  self.assertEqual(self.reply(raw),AFTER_ORDER);self.assert_code_path()
 def test_wrong_owned_status_remains_blocked(self):
  order=seed(self.op,self.c,status='pending')
  self.assertNotIn('готов',self.reply('Заказ №'+str(order['id'])+' готов к выдаче.').casefold())
 def test_matching_status_on_another_owned_target_does_not_authorize_claim(self):
  seed(self.op,self.c,status='ready');target=seed(self.op,self.c,status='preparing')
  self.assertNotIn('готов',self.reply('Заказ №'+str(target['id'])+' готов к выдаче.').casefold())
 def test_foreign_target_is_not_authorized_by_its_actual_status(self):
  seed(self.op,self.c,status='ready');foreign=seed(self.op,'foreign-proposal-customer',status='ready')
  self.assertNotIn('готов',self.reply('Заказ №'+str(foreign['id'])+' готов к выдаче.').casefold())
 def test_nonexistent_target_remains_blocked(self):
  seed(self.op,self.c,status='ready')
  self.assertNotIn('готов',self.reply('Заказ №999999 готов к выдаче.').casefold())
 def test_generic_status_binds_unique_owned_record_to_canonical_id(self):
  # legacy path shows code-built reply, not model prose
  seed(self.op,self.c,status='ready')
  self.assertEqual(self.reply('Заказ готов к выдаче.'),AFTER_ORDER);self.assert_code_path()
 def test_compound_payment_claim_is_not_smuggled_by_true_status_prefix(self):
  order=seed(self.op,self.c,status='preparing')
  reply=self.reply('Заказ №'+str(order['id'])+' готовится и оплачен.').casefold()
  self.assertNotIn('оплачен',reply);self.assertNotIn('готовится',reply)
 def test_claim_of_performed_action_not_authorized_by_existing_order(self):
  order=seed(self.op,self.c)
  self.assertNotIn('оформила',self.reply('Я оформила заказ №'+str(order['id'])+'.').casefold())
 def test_verified_and_foreign_clauses_are_handled_independently(self):
  # legacy path shows code-built reply, not model prose
  own=seed(self.op,self.c,status='preparing');foreign=seed(self.op,'foreign-proposal-customer',status='ready')
  true='Заказ №'+str(own['id'])+' готовится';false='Заказ №'+str(foreign['id'])+' готов к выдаче'
  reply=self.reply(true+'. '+false+'.');self.assertEqual(reply,AFTER_ORDER)
  self.assert_code_path();self.assertNotIn(false,reply);self.assertNotIn('к выдаче',reply)
 def test_wrong_issued_status_is_blocked_as_whole_clause(self):
  order=seed(self.op,self.c,status='pending')
  self.assertNotIn('выдан',self.reply('Заказ №'+str(order['id'])+' выдан.').casefold())
 def test_context_contains_owned_receipt_lines_not_foreign_or_freeform_notes(self):
  line=self.op.catalog.price_line('D11');line['notes']=['LINE_PRIVATE_TECHNICAL_MARKER']
  own=seed(self.op,self.c,lines=[line],notes='ORDER_PRIVATE_TECHNICAL_MARKER')
  foreign=seed(self.op,'foreign-proposal-customer',code='D05')
  active=self.facts()['active_orders'];self.assertEqual([x['id'] for x in active],[own['id']])
  self.assertNotEqual(active[0]['id'],foreign['id']);self.assertTrue(active[0]['lines_complete'])
  self.assertEqual(active[0]['lines'][0]['code'],'D11');self.assertEqual(active[0]['lines'][0]['quantity'],1)
  self.assertEqual(active[0]['lines'][0]['unit_price_rub'],350)
  self.assertEqual(active[0]['lines'][0]['ingredients'],self.op.catalog.price_line('D11')['ingredients'])
  for field in ['accepted_at','updated_at','pickup_at','requested_pickup_at']:self.assertIn(field,active[0])
  self.assertNotIn('PRIVATE_TECHNICAL_MARKER',json.dumps(active))
  self.assertNotIn('customer_id',json.dumps(active));self.assertNotIn('notes',json.dumps(active))
 def test_projection_limits_and_invalid_data_are_explicit(self):
  line=self.op.catalog.price_line('D05')
  lines,complete=_registered_order_lines({'lines':[line]*21},self.op.catalog)
  self.assertEqual(len(lines),20);self.assertFalse(complete)
  bad=dict(line,code='INVALID');lines,complete=_registered_order_lines({'lines':[bad]},self.op.catalog)
  self.assertEqual(lines,[]);self.assertFalse(complete)
 def test_active_order_context_is_bounded_to_five_receipts(self):
  ids=[seed(self.op,self.c)['id'] for _ in range(6)]
  active=self.facts()['active_orders'];self.assertEqual([x['id'] for x in active],list(reversed(ids))[:5])
  self.assertTrue(all(x['lines_complete'] for x in active));self.assertTrue(all(len(x['lines'])==1 for x in active))


from test_observe_transport import Transport, plan, add
from core.paradnaya_factual import action_reference, structured_time
from datetime import datetime, timedelta, timezone

class ResidualTransport(unittest.TestCase):
 setUp=Transport.setUp
 tearDown=Transport.tearDown
 state=Transport.state
 send=Transport.send
 quote=Transport.quote
 callback=Transport.callback
 def delivered(self):return self.adapter.journal.audit.read(111)[-1]['intended']['text']
 def test_notes_after_delivered_quote_requotes_then_separate_yes(self):
  self.quote();old=self.state()['quote_key']
  self.send('Да, но добавьте салфетки',{'act':'notes','reply':'Пожелание сохранено.','notes':{'target':'cart','text':'добавьте салфетки'}})
  fresh=self.state();self.assertEqual(fresh['last_action'],'quote');self.assertNotEqual(fresh['quote_key'],old)
  self.assertTrue(fresh['dialogue_state']['pending_action']['delivered_ack']);self.assertEqual(self.op.store.list_orders(self.c),[])
  self.callback('p:confirm:'+old);self.assertEqual(self.op.store.list_orders(self.c),[])
  self.send('Да',plan());order=self.op.store.list_orders(self.c)[0];self.assertEqual(order['notes'],'добавьте салфетки')
 def test_typed_price_and_readview_keep_same_delivered_pending(self):
  self.quote();old=copy.deepcopy(self.state()['dialogue_state']['pending_action'])
  self.send('Да, сколько какао? Покажите адрес.',plan({'op':'catalog_question','topic':'price','text':'сколько какао','items':[{'code':'D10','quantity':1,'recipe':[],'evidence':'какао'}]},speech_act='question',view='info',reply='Какао по меню.'))
  result=self.delivered();self.assertIn('290 ₽',result);self.assertIn('Грибоедова',result)
  self.assertEqual(self.state()['dialogue_state']['pending_action']['id'],old['id']);self.assertEqual(self.op.store.list_orders(self.c),[])
 def test_offer_order_consent_gets_model_cart_quote_then_separate_yes(self):
  self.send('хочется латте',{'act':'choose','reply':'Предлагаю латте.','offer':[{'code':'D05','quantity':1,'evidence':'латте'}]})
  pending=self.state()['dialogue_state']['pending_action'];self.assertTrue(pending['delivered_ack']);calls=self.model.calls
  self.send('Да, оформите',plan({'op':'accept_pending','action_ref':action_reference(pending),'evidence':'Да, оформите'}))
  self.assertEqual(self.model.calls,calls+1);self.assertEqual(len(self.state()['cart']),1);self.assertEqual(self.state()['last_action'],'quote')
  self.assertEqual(self.op.store.list_orders(self.c),[]);self.assertTrue(self.state()['dialogue_state']['pending_action']['delivered_ack'])
  self.send('Да',plan());self.assertEqual(len(self.op.store.list_orders(self.c)),1)
 def test_desired_ten_minutes_quote_then_separate_yes(self):
  self.send('латте через 10 минут',plan(add(),{'op':'set_pickup','time':{'kind':'relative','minutes':10},'evidence':'через 10 минут'},{'op':'checkout_request','evidence':'латте через 10 минут'}))
  self.assertEqual(self.state()['last_action'],'quote');self.assertEqual(self.op.store.list_orders(self.c),[])
  self.send('Да',plan());self.assertEqual(len(self.op.store.list_orders(self.c)),1)
 def test_booking_ten_minutes_and_past_at_commit_denied(self):
  self.send('столик на двоих через 10 минут',{'act':'book_table','reply':'Пожелание учтено.','guests':2,'guests_evidence':'двоих','time':{'kind':'table','text':'через 10 минут','value':{'kind':'relative','minutes':10}}})
  self.assertEqual(self.state()['last_action'],'booking_quote');self.assertEqual(self.op.store.list_bookings(self.c),[])
  later=(datetime.now(timezone.utc)+timedelta(minutes=11)).isoformat()
  with patch.object(self.op.store,'_now',return_value=later):self.send('Да',plan())
  self.assertEqual(self.op.store.list_bookings(self.c),[])
 def test_order_time_passed_after_delivered_quote_cannot_commit(self):
  self.send('латте через 10 минут',plan(add(),{'op':'set_pickup','time':{'kind':'relative','minutes':10},'evidence':'через 10 минут'},{'op':'checkout_request','evidence':'латте'}))
  later=(datetime.now(timezone.utc)+timedelta(minutes=11)).isoformat()
  with patch.object(self.op.store,'_now',return_value=later):self.send('Да',plan())
  self.assertEqual(self.op.store.list_orders(self.c),[])

class OutputFacts(OwnedFacts):
 def test_passive_unexecuted_claims_keep_independent_prose(self):
  # legacy path shows code-built reply, not model prose
  for claim in ['Ваш заказ уже зарегистрирован.','Бронь оформлена на вас.','Ваша заявка подтверждена.','Заказ оформлен.','Уже оформлена бронь на вас.','Зарегистрирован ваш заказ.','Создана заявка на столик.']:
   with self.subTest(claim=claim):
    reply=self.reply('Есть Wi-Fi, розетки и уборная. '+claim)
    self.assertEqual(reply,SOCIAL['help']);self.assert_code_path()
    self.assertNotIn(claim,reply)
 def test_conditional_rules_preserved_without_actual_status_claim(self):
  # legacy path shows code-built reply, not model prose
  for raw in ['Если заказ принят сотрудником, ориентир выдачи — через 15 минут.','Если заказ готов, его можно забрать.','Если оформлена заявка на столик, наличие места подтвердит кофейня.','А если заказ принят сотрудником, ориентир выдачи — через 15 минут.']:
   self.assertEqual(self.reply(raw),SOCIAL['help']);self.assert_code_path()
 def test_orphan_consent_morphological_forms_removed(self):
  # legacy path shows code-built reply, not model prose
  for ending in ['Добавим?','Оформим?','Оформлю?','Добавить?','Отправим?','Подтвердите заказ.']:
   reply=self.reply('Есть Wi-Fi. '+ending);self.assertEqual(reply,SOCIAL['help']);self.assert_code_path();self.assertNotIn(ending,reply)
 def test_normal_ruble_formats_are_replaced_without_losing_prose(self):
  # legacy path shows code-built reply, not model prose
  for price in ['1 р.','1 руб.','1 рубль','1,50 ₽','1 000,00 р.','1\u00a0000 р.','1\u202f000 р.']:
   self.model.value={'plan_version':1,'reply':'Латте — '+price+' Оплата на месте.','operations':[{'op':'catalog_question','topic':'price','text':'цена латте','items':[{'code':'D05','quantity':1,'evidence':'латте'}]}]}
   full=self.op.handle(self.c,'цена латте');result=full['text'];self.assertIn('310 ₽',result);self.assertNotIn(price,result);self.assertEqual(result,price_latte())
   self.render=full['trace']['render'];self.assert_code_path()
 def test_modifier_effects_exact_and_no_mutation(self):
  data=copy.deepcopy(self.op.catalog.data);effects=self.op.catalog.modifier_effects()
  for code,mods in effects.items():
   base=self.op.catalog.price_line(code)['ingredients']
   for mod,delta in mods.items():
    changed=self.op.catalog.price_line(code,modifiers=[mod])['ingredients']
    self.assertEqual(delta,{'removed':[x for x in base if x not in changed],'added':[x for x in changed if x not in base]})
  self.assertEqual(data,self.op.catalog.data)
 def test_structured_desired_time_strict_future_and_horizon(self):
  now=datetime(2026,12,8,12,tzinfo=timezone.utc)
  self.assertEqual(structured_time({'kind':'relative','minutes':10},now=now),(now+timedelta(minutes=10)).isoformat())
  for at in [now,now-timedelta(seconds=1),now+timedelta(days=14,seconds=1)]:
   with self.assertRaises(ValueError):structured_time({'kind':'absolute','at':at.isoformat()},now=now)

# Avoid discovering the imported harness and the base suite twice.
del Transport
del OwnedFacts

class CanonicalStatusBinding(OutputFacts):
 def test_historical_receipt_snapshot_survives_current_catalog_changes(self):
  old=self.op.catalog.price_line('D11');old['ingredients']=['исторический состав'];old['unit_price_rub']=123
  row=seed(self.op,self.c,lines=[old])
  self.op.catalog.items['D11']['ingredients'].append('текущий изменённый состав')
  self.op.catalog.items['D11']['base_price_rub']=999
  line=self.facts()['active_orders'][0]['lines'][0]
  self.assertEqual(line['ingredients'],['исторический состав']);self.assertEqual(line['unit_price_rub'],123)
  self.assertEqual(line['ingredients_source'],'stored_receipt');self.assertFalse(line['ingredients_truncated'])
  self.assertEqual(self.op.store.get_order(self.c,row['id'])['lines'][0]['ingredients'],['исторический состав'])
 def test_missing_historical_snapshot_is_unavailable_not_reconstructed(self):
  line=self.op.catalog.price_line('D11');del line['ingredients']
  projected,complete=_registered_order_lines({'lines':[line]},self.op.catalog)
  self.assertFalse(complete);self.assertEqual(projected[0]['ingredients_source'],'unavailable')
  self.assertNotIn('ingredients',projected[0])
 def test_receipt_ingredient_bound_is_explicit(self):
  line=self.op.catalog.price_line('D11');line['ingredients']=['bounded']*33
  projected,complete=_registered_order_lines({'lines':[line]},self.op.catalog)
  self.assertFalse(complete);self.assertTrue(projected[0]['ingredients_truncated']);self.assertEqual(len(projected[0]['ingredients']),32)
 def test_old_recipe_modifier_ids_are_snapshot_not_current_catalog_validation(self):
  line=self.op.catalog.price_line('D11');line['modifiers']=['historical_modifier']
  projected,complete=_registered_order_lines({'lines':[line]},self.op.catalog)
  self.assertTrue(complete);self.assertEqual(projected[0]['modifiers'],['historical_modifier'])

 def test_unique_generic_claim_uses_actual_pending_or_preparing_status(self):
  # legacy path shows code-built reply, not model prose
  row=seed(self.op,self.c,status='pending')
  raw='Есть Wi-Fi. Ваш заказ готов. Оплата на месте.'
  result=self.reply(raw);self.assertEqual(result,AFTER_ORDER);self.assert_code_path()
  self.assertNotIn('заказ готов',result)
  self.op.store.db.execute('UPDATE cafe_orders SET status=? WHERE id=?',('preparing',row['id']))
  result=self.reply('Да, заказ уже готовится, поэтому отменить его нельзя.');self.assertEqual(result,AFTER_ORDER)
  self.assert_code_path()
 def test_multiple_owned_generic_status_requires_clarification(self):
  # legacy path shows code-built reply, not model prose
  seed(self.op,self.c,status='ready');seed(self.op,self.c,status='preparing')
  result=self.reply('Есть Wi-Fi. Заказ готов.');self.assertEqual(result,AFTER_ORDER);self.assert_code_path();self.assertNotIn('Заказ №',result)
 def test_unique_generic_booking_pending_never_means_seat_guarantee(self):
  # legacy path shows code-built reply, not model prose
  when=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()
  key=self.op.store.prepare_booking(self.c,2,when);self.op.store.create_booking(self.c,key)
  result=self.reply('Есть Wi-Fi. Бронь оформлена на вас.')
  self.assertEqual(result,SOCIAL['help']);self.assert_code_path()
  self.assertNotIn('оформлена на вас',result);self.assertNotIn('место гарантировано',result)
 def test_claimed_payment_is_replaced_by_actual_status_never_licensed(self):
  # legacy path shows code-built reply, not model prose
  seed(self.op,self.c,status='pending');result=self.reply('Заказ оплачен.')
  self.assertNotIn('оплачен',result);self.assertEqual(result,AFTER_ORDER);self.assert_code_path()

# Discover the final combined factual class once.
del OutputFacts
