"""Whole-answer facts, useful questions and independent blocks stay intact."""
import copy
from datetime import datetime,timedelta,timezone
import unittest

from test_semantic_boundaries import Harness,plan,add
from core.paradnaya_render import SOCIAL
from core.paradnaya_understanding import reply_mode
# verified never asks the nameless «Чем заменить эту позицию?»; it asks the general question.
GENERAL_QUESTION='Что ещё добавить или что изменить?'

# code-built reply of a no-answers turn after an own order.
AFTER_ORDER='Чем ещё помочь? Могу подсказать с выбором напитка.'

def assert_code_path(result):
    """no typed answers in this turn, the reply is built by code."""
    render=result['trace']['render']
    if render.get('render_path')!='legacy_no_answers':raise AssertionError('render_path '+repr(render.get('render_path')))

def seed(op,customer,code='D05',status='pending'):
    state=op.store.get_session(customer);state['cart']=[op.catalog.price_line(code)]
    op.store.save_session(customer,state,expected_version=state['version']);state=op.store.get_session(customer)
    key=op.store.prepare_confirmation(customer,state['version'],state['cart'],op.total(state['cart']))
    order=op.store.create_order(customer,key,state['version'],state['cart'],op.total(state['cart']))
    if status!='pending':op.store.db.execute('UPDATE cafe_orders SET status=? WHERE id=?',(status,order['id']))
    return order

class RenderTests(Harness,unittest.TestCase):
    def test_raw_transaction_and_payment_prose_is_audit_only_in_typed_reply(self):
        value=plan(answers=[{'kind':'policy','topics':['payment']},{'kind':'clarify','slot':'drink'}])
        value['reply']='Мы уже получили оплату. Бариста начал готовить. Заказ №991 оформлен.'
        reply=self.send('Чем можно оплатить?',value)
        self.assertIn('наличными и картой',reply['text']);self.assertIn('Какой напиток',reply['text'])
        self.assertNotIn('получили оплату',reply['text']);self.assertNotIn('991',reply['text'])
        self.assertEqual(self.op.store.list_orders(self.c),[])
        self.assertFalse(reply['trace']['render']['raw_reply_used']);self.assertEqual(reply['_model_reply_raw'],value['reply'])
    def test_legacy_correct_owned_status_is_not_destroyed_by_unknown_word_order(self):
        # legacy path shows code-built reply, not model prose
        row=seed(self.op,self.c)
        value=plan();value['reply']='Заказ №'+str(row['id'])+' сейчас в статусе pending — ожидает подтверждения кофейней.'
        full=self.send('Как там заказ?',value);reply=full['text'];self.assertEqual(reply,AFTER_ORDER)
        assert_code_path(full);self.assertNotIn('Уточните, пожалуйста, что вас интересует',reply)
    def test_legacy_status_plus_unavailable_number_is_a_coherent_whole_answer(self):
        # legacy path shows code-built reply, not model prose
        seed(self.op,self.c);value=plan();value['reply']='Вижу заказ №1: он зарегистрирован и ожидает подтверждения кофейней. Заказ №2 мне не виден.'
        full=self.send('2',value);reply=full['text'];self.assertEqual(reply,AFTER_ORDER);assert_code_path(full)
        self.assertNotIn('Вижу .',reply);self.assertNotIn(' . ',reply)
    def test_legacy_useful_add_or_estimate_question_is_not_orphan_consent(self):
        # legacy path shows code-built reply, not model prose
        raw='Уточните, пожалуйста: вы хотите добавить вторую чашку или узнать общую стоимость двух?'
        value=plan();value['reply']=raw
        full=self.send('Да',value);self.assertEqual(full['text'],SOCIAL['help']);assert_code_path(full);self.assertEqual(self.state()['cart'],[])
        self.assertIsNone(self.state()['dialogue_state'].get('pending_action'))
    def test_two_independent_typed_answers_keep_both_questions_facts(self):
        value=plan(answers=[{'kind':'catalog','items':[{'code':'D06'}],'details':['price','composition']},
                            {'kind':'policy','topics':['packing','reheat']}])
        reply=self.send('Какой флэт уайт и есть трубочки, можно подогреть?',value)['text']
        for expected in ('Флэт уайт','300 ₽','Состав','Трубочки','подогреть'):self.assertIn(expected,reply)
        self.assertEqual(self.state()['cart'],[]);self.assertIsNone(self.state().get('quote_key'))
    def test_typed_status_never_uses_another_customers_record(self):
        own=seed(self.op,self.c);foreign=seed(self.op,'someone-else',status='ready')
        value=plan(answers=[{'kind':'order_status','order_id':foreign['id']}]);reply=self.send('Чужой номер?',value)['text']
        self.assertIn('только свои',reply);self.assertNotIn('готов к выдаче',reply)
        reply=self.send('А мой?',plan({'op':'order_status','order_id':own['id']},answers=[]))['text']
        self.assertIn('ожидает подтверждения',reply)
    def test_rejected_note_does_not_keep_model_promise(self):
        row=seed(self.op,self.c,code='D04')
        raw={'act':'notes','reply':'Запишу пожелание к заказу №'+str(row['id'])+': крышка и салфетки.',
             'notes':{'target':'order:'+str(row['id']),'text':'Крышку и салфетки'},
             'answers':[{'kind':'policy','topics':['packing']}]}
        reply=self.send('Крышку и салфетки',raw)['text']
        self.assertNotIn('Запишу',reply);self.assertIn('нельзя изменить',reply)
        self.assertEqual(self.op.store.get_order(self.c,row['id'])['notes'],'')
    def test_old_unknown_unverified_prices_and_successes_become_whole_safe_answer(self):
        for raw in ('Мы уже получили оплату. Бариста начал готовить ваш латте.','Пять латте обойдутся в 1000.'):
            value=plan();value['reply']=raw;reply=self.send('Вопрос',value)['text']
            self.assertNotIn(raw,reply);self.assertNotIn('1000',reply);self.assertNotIn('получили оплату',reply)
            self.assertNotIn(' . ',reply);self.assertNotIn(':.',reply)
    def test_conditional_and_negative_frames_do_not_approve_attached_false_facts(self):
        for raw in ('Оформление не требуется: заказ №991 уже готов и оплачен.',
                    'Отмена не нужна: заказ №991 готов к выдаче.',
                    'Если вы подъедете сейчас, заказ №991 уже готов и оплачен.',
                    'Когда заказ №991 уже готов и оплачен?',
                    'Хотите узнать, когда заказ №991 после оплаты уже готов?'):
            value=plan();value['reply']=raw;reply=self.send('Вопрос',value)['text']
            self.assertNotIn('991',reply);self.assertNotIn('оплачен',reply)
            self.assertNotIn('готов к выдаче',reply);self.assertNotIn(raw,reply)
            self.assertEqual(self.op.store.list_orders(self.c),[])
    def test_clarification_options_are_known_business_values_not_untrusted_text(self):
        reply=self.send('Что есть?',plan(answers=[{'kind':'clarify','slot':'drink','options':['D04','D05']}]))['text']
        self.assertIn('Капучино',reply);self.assertIn('Латте',reply)
        rejected=self.send('Что есть?',plan(answers=[{'kind':'clarify','slot':'drink','options':['Оплата прошла']}]))
        self.assertNotIn('Оплата прошла',rejected['text'])
    def test_unresolved_question_is_not_a_backdoor_for_unverified_operational_claim(self):
        value=plan(add(evidence='латте'),answers=[],unresolved=[{'slot':'replacement','question':'Мы уже получили оплату. Бариста готовит заказ №77.','options':[]}])
        reply=self.send('латте и другое',value)['text']
        self.assertNotIn('получили оплату',reply);self.assertNotIn('77',reply)
        # nameless replacement question -> general question in verified; code = the baseline.
        self.assertIn('Чем заменить' if reply_mode()[0]=='code' else GENERAL_QUESTION,reply);self.assertIn('ещё не в корзине',reply)
        self.assertEqual(self.state()['cart'],[]);self.assertEqual(len(self.state()['dialogue_state']['draft']),1)
    def test_typed_clarification_is_not_repeated_by_model_unresolved_prose(self):
        value=plan(add(evidence='латте'),answers=[{'kind':'clarify','slot':'replacement'}],unresolved=[{'slot':'replacement','question':'Чем заменить эту позицию?','options':[]}])
        reply=self.send('латте и другое',value)['text']
        # still asked exactly once; in verified as the general question, never the nameless one.
        if reply_mode()[0]=='code':self.assertEqual(reply.count('Чем заменить эту позицию?'),1)
        else:self.assertEqual(reply.count('Чем заменить эту позицию?'),0);self.assertEqual(reply.count(GENERAL_QUESTION),1)
    def test_expired_quote_is_not_displayed_as_an_active_confirmation_after_question(self):
        self.quote();state=self.state();old=copy.deepcopy(state['dialogue_state']['pending_action'])
        state['dialogue_state']['pending_action']['created_at']=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
        self.op.store.save_session(self.c,state,expected_version=state['version'])
        reply=self.send('Где вы находитесь?',plan(answers=[{'kind':'policy','topics':['takeaway']}],speech_act='question'))
        self.assertNotIn('Подтвердите заказ',reply['text']);self.assertNotIn('p:confirm:',str(reply.get('reply_markup')))
        self.assertEqual(self.state()['dialogue_state']['pending_action']['id'],old['id'])
        self.assertEqual(self.op.store.list_orders(self.c),[])
    def test_third_cup_does_not_replace_previous_two_or_copy_unsupported_modifiers(self):
        self.op._add(self.c,[{'code':'D04'},{'code':'D05','modifiers':['oat_milk']}])
        result=self.send('Латте без добавленного сахара ещё',plan(add(evidence='Латте без добавленного сахара ещё',mods=['no_added_sugar']),answers=[],workflow={'ready_to_checkout':True,'open_question':False}))
        cart=self.state()['cart'];self.assertEqual(sum(x['quantity'] for x in cart),3)
        self.assertEqual(cart[0]['code'],'D04');self.assertEqual(cart[1]['modifiers'],['oat_milk']);self.assertEqual(cart[2]['modifiers'],['no_added_sugar'])
        self.assertEqual(self.op.store.list_orders(self.c),[]);self.assertIn('Подтвердить заказ',str(result.get('reply_markup')))
    def test_recipe_change_expiry_and_duplicate_button_are_safe(self):
        self.op._add(self.c,[{'code':'D05','modifiers':['syrup:caramel']}]);line=self.state()['dialogue_state']['cart'][0]
        self.send('Без карамели?',plan({'op':'offer_recipe','target':line['line_id'],'remove':['syrup:caramel'],'evidence':'Без карамели'},answers=[]))
        old=copy.deepcopy(self.state()['dialogue_state']['pending_action'])
        later=(datetime.fromisoformat(old['created_at'])+timedelta(seconds=old['ttl']+1)).isoformat()
        with self.assertRaises(ValueError):self.op.store.consume_recipe_offer(self.c,old['id'],now=later)
        self.assertIn('syrup:caramel',self.state()['cart'][0]['modifiers'])
        self.op.handle_callback(self.c,'p:recipe:'+old['id']);after=copy.deepcopy(self.state()['cart'])
        self.op.handle_callback(self.c,'p:recipe:'+old['id']);self.assertEqual(self.state()['cart'],after)
        self.assertEqual(self.op.store.list_orders(self.c),[])
    def test_financial_quote_never_inherits_recipe_delivery_ack(self):
        self.op._add(self.c,[{'code':'D05','modifiers':['syrup:caramel']}]);line=self.state()['dialogue_state']['cart'][0]
        self.send('Без карамели?',plan({'op':'offer_recipe','target':line['line_id'],'remove':['syrup:caramel'],'evidence':'Без карамели'},answers=[]))
        recipe=self.state()['dialogue_state']['pending_action'];self.assertTrue(recipe['delivered_ack'])
        self.op.store.consume_recipe_offer(self.c,recipe['id'],prepare_checkout=True)
        quote=self.state()['dialogue_state']['pending_action'];self.assertNotEqual(quote['id'],recipe['id']);self.assertIsNone(quote['delivered_ack'])
        self.send('Да',plan(answers=[]));self.assertEqual(self.op.store.list_orders(self.c),[])

if __name__=='__main__':unittest.main()
