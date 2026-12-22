"""Factual boundaries and honest observe semantics; no provider/network calls."""
import copy
from datetime import datetime,timedelta,timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.paradnaya import Operator
from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_render import SOCIAL
from core.paradnaya_understanding import reply_mode
from core.paradnaya_factual import (validate_plan_factual,validate_intent_factual,
    structured_time,pending_snapshot,action_reference)
from core.paradnaya_state import sync_cart,shown,record_discussed,propose,ack_delivered

ROOT=Path(__file__).resolve().parents[1]
# code-built live-quote reminder of a no-answers turn. verified shows no «Итого» under a one-cup catalog price
# of flat white (not the cart); code = the baseline.
def flat_white_price():return 'Флэт уайт, 200 мл × 1 — 300 ₽'+('\nИтого: 300 ₽.' if reply_mode()[0]=='code' else '')
QUOTE_REMINDER='Заказ ещё не отправлен.\n\nСостав к подтверждению: Латте, 350 мл × 1 — 310 ₽. Итого: 310 ₽.\nПодтвердите заказ: «да» или кнопкой.'


def plan(*ops,reply='Поняла.',**kw):
    return dict(plan_version=1,reply=reply,operations=list(ops),**kw)


def add(code='D05',quantity=1,evidence='латте',recipe=None):
    return {'op':'add_items','items':[{'code':code,'quantity':quantity,'recipe':recipe or [],'evidence':evidence}]}


class Factual(unittest.TestCase):
    def setUp(self):
        self.catalog=ParadnayaCatalog(ROOT/'data/paradnaya.json')
        self.state={'cart':[],'history':[],'notes':'','version':0,'quote_key':None,'requested_pickup_at':None}

    def validate(self,text,payload):
        before=copy.deepcopy(self.state);before_raw=copy.deepcopy(payload)
        result=validate_plan_factual(payload,text,self.state,self.catalog)
        self.assertEqual(self.state,before);self.assertEqual(payload,before_raw)
        return result

    def test_unusual_name_allowed_without_alias_parser(self):
        with patch('core.paradnaya_understanding._codes',side_effect=AssertionError('semantic call')),patch('core.paradnaya_gate.classify',side_effect=AssertionError('semantic call')):
            result=self.validate('Дайте ляттушечку',plan(add(evidence='ляттушечку')))
        self.assertTrue(result.ok,result.errors);self.assertEqual(result.proposed_state['cart'][0]['unit_price_rub'],310)

    def test_quotation_is_provenance_not_semantic_proof(self):
        # Honest boundary: this malicious model misreads a negation. Observe
        # factual validation does not secretly restore a lexical classifier.
        result=self.validate('Не добавляйте латте',plan(add(evidence='латте')))
        self.assertTrue(result.ok,result.errors)
        self.assertEqual(result.proposed_state['cart'][0]['quantity'],1)

    def test_protected_contract_disallows_effect(self):
        for speech in ['question','decline','challenge','smalltalk','unclear']:
            with self.subTest(speech=speech):
                result=self.validate('латте',plan(add(),speech_act=speech))
                self.assertIn('plan_protected_speech',result.errors);self.assertIsNone(result.proposed_state)

    def test_forbidden_authority_fields_and_operations(self):
        for payload in [dict(plan(),price=1),dict(plan(),staff_ids=[1]),plan({'op':'confirm'}),plan({'op':'create_order'}),plan({'op':'create_booking'}),plan({'op':'cancel_order'}),plan({'op':'set_status'}),dict(plan(),source='assistant')]:
            with self.subTest(payload=payload):self.assertFalse(self.validate('латте',payload).ok)

    def test_literal_current_quote_only(self):
        for evidence in ['ЛАТТЕ','старый латте','лат...те','лат…те','лат те','эспрессо','']:
            with self.subTest(evidence=evidence):
                result=self.validate('латте',plan(add(evidence=evidence)))
                self.assertIn('plan_evidence',result.errors);self.assertIsNone(result.proposed_state)

    def test_catalog_quantities_modifiers_limits_unconditional(self):
        for code,q,mods in [('D99',1,[]),('D05',True,[]),('D05',0,[]),('D05',41,[]),('D05',1,['discount']),('D05',1,['syrup:caramel','no_added_sugar'])]:
            with self.subTest(code=code,q=q,mods=mods):
                self.assertFalse(self.validate('латте',plan(add(code,q,recipe=mods))).ok)
        operations=[add('D05',20),add('D10',20),add('D01',1)]
        self.assertFalse(self.validate('латте',plan(*operations)).ok)

    def test_atomic_invalid_second_operation(self):
        result=self.validate('латте',plan(add(),{'op':'set_pickup','time':{'kind':'relative','minutes':0},'evidence':'латте'}))
        self.assertIsNone(result.proposed_state);self.assertIn('plan_time',result.errors)
        self.assertEqual(self.state['cart'],[])

    def test_stale_scope_and_current_turn(self):
        for field,value in [('revision',1),('generation',1),('source_turn','old')]:
            with self.subTest(field=field):self.assertFalse(self.validate('латте',plan(add(),**{field:value})).ok)

    def test_different_recipients_and_stable_target(self):
        result=self.validate('два латте одному кокос второму карамель',plan(
            {'op':'add_items','items':[{'code':'D05','quantity':1,'recipe':['syrup:coconut'],'evidence':'одному кокос'},
                {'code':'D05','quantity':1,'recipe':['syrup:caramel'],'evidence':'второму карамель'}]}))
        self.assertTrue(result.ok,result.errors);self.state=shown(result.proposed_state)
        ids=[x['line_id'] for x in self.state['dialogue_state']['cart']]
        change=self.validate('у второго без карамели',plan({'op':'modify_recipe','target':ids[1],'remove':['syrup:caramel'],'evidence':'у второго без карамели'}))
        self.assertTrue(change.ok,change.errors)
        self.assertEqual(sum(x['quantity']*x['unit_price_rub'] for x in change.proposed_state['cart']),650)
        self.assertEqual(change.proposed_state['dialogue_state']['cart'][1]['line_id'],ids[1])

    def test_converged_recipes_preserve_both_ids_and_second_edit(self):
        self.state['cart']=[self.catalog.price_line('D05',1,['syrup:coconut']),self.catalog.price_line('D05',1,['syrup:caramel'])]
        self.state=shown(sync_cart(self.state));ids=[x['line_id'] for x in self.state['dialogue_state']['cart']]
        for ref,mod in zip(ids,['syrup:coconut','syrup:caramel']):
            result=self.validate('без сиропа',plan({'op':'modify_recipe','target':ref,'remove':[mod],'evidence':'без сиропа'}))
            self.assertTrue(result.ok,result.errors);self.state=result.proposed_state
        self.assertEqual(len(self.state['cart']),2);self.assertEqual([x['line_id'] for x in self.state['dialogue_state']['cart']],ids)
        result=self.validate('второму овсяное',plan({'op':'modify_recipe','target':ids[1],'add':['oat_milk'],'evidence':'второму овсяное'}))
        self.assertTrue(result.ok,result.errors);self.assertEqual(result.proposed_state['cart'][0]['modifiers'],[])
        self.assertEqual(result.proposed_state['cart'][1]['modifiers'],['oat_milk']);self.state=result.proposed_state
        result=self.validate('уберите второго',plan({'op':'remove_item','target':ids[1],'evidence':'уберите второго'}))
        self.assertTrue(result.ok,result.errors);self.assertEqual(len(result.proposed_state['cart']),1)
        self.assertEqual(result.proposed_state['dialogue_state']['cart'][0]['line_id'],ids[0])

    def test_unknown_stale_assistant_reference_forbidden(self):
        self.state=record_discussed(self.state,[self.catalog.price_line('D05')])
        ref=self.state['dialogue_state']['discussed'][0]['line_id']
        for target in [ref,'L999','first',1]:
            with self.subTest(target=target):
                result=self.validate('его',plan({'op':'add_items','items':[{'draft_ref':target,'evidence':'его'}]}))
                self.assertFalse(result.ok);self.assertIsNone(result.proposed_state)

    def test_reference_cannot_forge_recipe_or_source(self):
        self.state['cart']=[self.catalog.price_line('D05')];self.state=sync_cart(self.state)
        ref=self.state['dialogue_state']['cart'][0]['line_id']
        for extra in [{'recipe':['syrup:caramel']},{'source':'assistant'},{'source_turn':'old'},{'code':'D10'}]:
            with self.subTest(extra=extra):self.assertFalse(self.validate('такой',plan({'op':'add_items','items':[dict(draft_ref=ref,evidence='такой',**extra)]})).ok)

    def test_no_automatic_draft_carry(self):
        from core.paradnaya_state import stage_draft
        self.state=stage_draft(self.state,[self.catalog.price_line('D05')])
        result=self.validate('какао',plan(add('D10',evidence='какао')))
        self.assertTrue(result.ok,result.errors);self.assertEqual([x['code'] for x in result.proposed_state['cart']],['D10'])

    def test_partial_unclear_preserves_nonexecuting_verified_draft(self):
        result=self.validate('латте и непонятное',plan(add(),speech_act='unclear',unresolved=[{'slot':'drink:2','question':'Какой второй напиток?'}]))
        self.assertTrue(result.ok,result.errors);self.assertIsNone(result.proposed_state)
        self.assertEqual(result.draft_lines[0]['code'],'D05')

    def test_typed_time_bounds_timezone_and_computation(self):
        now=datetime(2026,12,8,12,tzinfo=timezone.utc)
        self.assertEqual(structured_time({'kind':'relative','minutes':60},now=now),'2026-12-08T13:00:00+00:00')
        for value in [{'kind':'relative','minutes':True},{'kind':'relative','minutes':0},{'kind':'relative','minutes':20161},
                      {'kind':'absolute','at':'2026-12-08T13:00:00'}, {'kind':'absolute','at':'2026-12-08T11:00:00Z'},
                      {'kind':'relative','minutes':60,'price':0}]:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):structured_time(value,now=now)

    def test_accept_pending_only_exact_delivered_live_offer(self):
        self.state=propose(self.state,'offer_add',{'items':[{'code':'D05','quantity':1,'modifiers':[]}]})
        pending=self.state['dialogue_state']['pending_action'];ref=action_reference(pending)
        payload=plan({'op':'accept_pending','action_ref':ref,'evidence':'добавляйте'})
        self.assertFalse(self.validate('добавляйте',payload).ok)
        self.state=ack_delivered(self.state,pending['id'],{'message_id':10})
        self.assertTrue(self.validate('добавляйте',payload).ok)
        self.assertNotIn(pending['id'],str(pending_snapshot(self.state)))
        self.assertFalse(self.validate('добавляйте',plan({'op':'accept_pending','action_ref':'wrong','evidence':'добавляйте'})).ok)

    def test_model_cannot_accept_registration_or_cancellation(self):
        for kind in ['checkout_quote','cancel_quote','booking_quote','cancel_booking_quote']:
            with self.subTest(kind=kind):
                self.state=propose(self.state,kind,{})
                pending=self.state['dialogue_state']['pending_action'];self.state=ack_delivered(self.state,pending['id'],{'message_id':10})
                result=self.validate('да а сахар есть',plan({'op':'accept_pending','action_ref':action_reference(pending),'evidence':'да'}))
                self.assertIn('plan_pending_kind',result.errors);self.assertIsNone(result.proposed_state)

    def test_same_turn_model_accept_forbidden(self):
        self.state=propose(self.state,'offer_add',{'items':[{'code':'D05','quantity':1,'modifiers':[]}]},prepared_receipt={'turn_id':'T1'})
        pending=self.state['dialogue_state']['pending_action'];self.state=ack_delivered(self.state,pending['id'],{'message_id':10})
        result=self.validate('добавляйте',plan({'op':'accept_pending','action_ref':action_reference(pending),'evidence':'добавляйте'},source_turn='T1'))
        # A supplied source_turn cannot nominate another bound turn.
        self.assertFalse(result.ok)
        self.state['dialogue_state']['current_turn']='T1'
        result=self.validate('добавляйте',plan({'op':'accept_pending','action_ref':action_reference(pending),'evidence':'добавляйте'}))
        self.assertIn('plan_pending_same_turn',result.errors)

    def test_factual_intent_booking_notes_schema(self):
        raw={'act':'book_table','reply':'Проверим заявку.','guests':3,'guests_evidence':'трое',
             'time':{'kind':'table','text':'через час','value':{'kind':'relative','minutes':60}}}
        with patch('core.paradnaya_time.pickup_time',side_effect=AssertionError('semantic call')):
            result=validate_intent_factual(raw,'нас трое через час',self.state,self.catalog)
        self.assertEqual(result.errors,[]);self.assertEqual(result.guests,3)
        bad=dict(raw,status='accepted')
        self.assertTrue(validate_intent_factual(bad,'нас трое через час',self.state,self.catalog).errors)
        bad=dict(raw,notes={'text':'трое','target':'order:999'})
        self.assertIn('plan_notes',validate_intent_factual(bad,'нас трое через час',self.state,self.catalog).errors)

    def test_booking_id_only_positive_int_and_cancel_booking_act(self):
        for value in [None,True,0,-1,'1']:
            with self.subTest(value=value):
                result=validate_intent_factual({'act':'cancel_booking','reply':'Проверю.','booking_id':value},'отмените',self.state,self.catalog)
                self.assertIn('plan_booking_id',result.errors)
        for act in ['question','book_table','notes']:
            with self.subTest(act=act):self.assertIn('plan_fields',validate_intent_factual({'act':act,'reply':'Проверю.','booking_id':1},'отмените',self.state,self.catalog).errors)


class Model:
    def __init__(self):self.value={};self.calls=0
    def complete(self,messages):self.calls+=1;return copy.deepcopy(self.value)


class ObserveIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.model=Model()
        self.env=patch.dict(os.environ,{'KOFE_SEMANTIC_GUARDS':'observe','KOFE_UNDERSTANDING':'llm'});self.env.start()
        self.op=Operator(ROOT/'data/paradnaya.json',Path(self.tmp.name)/'state.sqlite',llm=self.model,staff_ids=[])
        # These are execution tests, independent of its text and without creating or tuning that file.
        self.context=patch('core.paradnaya_understanding.build_context',return_value=[]);self.context.start();self.c='simplify-core'

    def tearDown(self):
        self.context.stop();self.op.close();self.env.stop();self.tmp.cleanup()

    def send(self,text,payload):self.model.value=payload;return self.op.handle(self.c,text)
    def state(self):return self.op.store.get_session(self.c)
    def assert_code_path(self,result):
        """no typed answers in this turn, the reply is built by code."""
        self.assertEqual(result['trace']['render']['render_path'],'legacy_no_answers')

    def quote(self):
        self.send('латте',plan(add()))
        return self.send('покажите итог',plan({'op':'checkout_request','evidence':'покажите итог'}))

    def test_extended_yes_question_preserves_exact_pending_no_registration(self):
        # legacy path shows code-built reply, not model prose
        self.quote();before=self.state();pending=copy.deepcopy(before['dialogue_state']['pending_action']);key=before['quote_key']
        result=self.send('Да, а сахар есть?',plan(reply='Сахар можно уточнить у бариста.',speech_act='question'))
        self.assertEqual(self.op.store.list_orders(self.c),[])
        after=self.state();self.assertEqual(after['quote_key'],key);self.assertEqual(after['dialogue_state']['pending_action']['id'],pending['id'])
        self.assertEqual(after['dialogue_state']['pending_action']['created_at'],pending['created_at']);self.assertIn('Подтвердите заказ',result['text'])
        self.assertEqual(result['text'],QUOTE_REMINDER);self.assert_code_path(result);calls=self.model.calls
        self.send('Да',plan());self.assertEqual(len(self.op.store.list_orders(self.c)),1);self.assertEqual(self.model.calls,calls)

    def test_extended_yes_model_accept_cannot_register(self):
        self.quote();pending=self.state()['dialogue_state']['pending_action']
        self.send('Да а сахар есть',plan({'op':'accept_pending','action_ref':action_reference(pending),'evidence':'Да'}))
        self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_actual_change_prepares_fresh_quote_separate_consent(self):
        self.quote();old=self.state()['quote_key']
        self.send('Да но ещё латте',plan(add(evidence='латте')))
        self.assertEqual(sum(x['quantity'] for x in self.state()['cart']),2);self.assertNotEqual(self.state()['quote_key'],old)
        self.assertEqual(self.op.store.list_orders(self.c),[])
        self.op.handle_callback(self.c,'p:confirm:'+old);self.assertEqual(self.op.store.list_orders(self.c),[])
        self.send('Да',plan());self.assertEqual(self.op.store.list_orders(self.c)[0]['total_rub'],620)

    def test_correct_price_and_multiple_topics_preserved_no_automatic_offer(self):
        # legacy path shows code-built reply, not model prose
        result=self.send('Пять латте сколько и оплата?',plan({'op':'catalog_question','topic':'price','text':'Пять латте сколько','items':[{'code':'D05','quantity':5,'evidence':'Пять латте'}]},reply='Итого: 1550 ₽. Оплата наличными и картой на месте.'))
        self.assertIn('Итого: 1550 ₽.',result['text']);self.assertEqual(result['text'],'Латте, 350 мл × 5 — 1550 ₽\nИтого: 1550 ₽.')
        self.assert_code_path(result)
        self.assertFalse(self.state().get('offer'));self.assertEqual(self.state()['cart'],[])

    def test_swapped_valid_prices_do_not_prove_drink_association(self):
        # legacy path shows code-built reply, not model prose
        self.send('латте',plan(add()))
        operation={'op':'catalog_question','topic':'price','text':'цена флэт уайта','items':[{'code':'D06','quantity':1,'recipe':[],'evidence':'флэт уайта'}]}
        bad=self.send('цена флэт уайта',plan(operation,reply='Флэт уайт 310 ₽, латте 300 ₽. Оплата на месте.'))
        self.assertNotIn('310 ₽',bad['text']);self.assertNotIn('латте 300 ₽',bad['text'])
        self.assertIn('300 ₽',bad['text']);self.assertEqual(bad['text'],flat_white_price())
        self.assert_code_path(bad)
        control=self.send('цена флэт уайта',plan(operation,reply='Итого: 300 ₽. Оплата на месте.'))
        self.assertEqual(control['text'],flat_white_price());self.assert_code_path(control)
        self.assertEqual(self.state()['cart'][0]['code'],'D05')

    def test_correct_readonly_prose_is_byte_preserved(self):
        # legacy path shows code-built reply, not model prose
        text='Дайте подумать...\nСахар и салфетки есть.'
        result=self.send('Что есть из мелочей?',plan(reply=text,speech_act='question'))
        self.assertEqual(result['text'],SOCIAL['help']);self.assert_code_path(result)
        self.assertEqual(result['trace']['semantic_guard']['reply_edits'],[])

    def test_observer_has_no_veto_or_duplicate_call_and_closed_projection(self):
        result=self.send('ляттушечку',plan(add(evidence='ляттушечку')))
        self.assertEqual(self.model.calls,1);self.assertEqual(self.state()['cart'][0]['code'],'D05')
        guard=result['trace']['semantic_guard'];self.assertTrue(guard['would_block']);self.assertNotIn('ляттушечку',str(guard));self.assertEqual(guard['fact_errors'],[])
        result=self.send('ляттушечку',{'act':'choose','reply':'Поняла.','items':[{'code':'D05','quantity':1,'evidence':'ляттушечку'}]})
        self.assertEqual(self.model.calls,2)
        self.assertTrue(any(x['reason']=='item_not_referred' for x in result['trace']['semantic_guard']['would_block']))
        self.assertEqual(result['trace']['semantic_guard']['fact_errors'],[])

    def test_false_success_and_price_are_addressed_without_erasing_answer(self):
        # legacy path shows code-built reply, not model prose
        result=self.send('Что по оплате?',plan(reply='Оформила заказ. Оплата на месте. Сахар уточните у бариста. Итого 999 ₽.'))
        self.assertNotIn('Оформила',result['text']);self.assertNotIn('999',result['text'])
        self.assertEqual(result['text'],SOCIAL['help']);self.assert_code_path(result)
        self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_provider_failure_never_uses_legacy_natural_purchase(self):
        from core.provider import ProviderError
        with patch.object(self.model,'complete',side_effect=ProviderError('offline')):
            self.op.handle(self.c,'Добавьте два латте')
        self.assertEqual(self.state()['cart'],[]);self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_booking_model_only_prepares_then_closed_consent_commits(self):
        result=self.send('Столик на троих через час',{'act':'book_table','reply':'Подготовлю заявку.','guests':3,'guests_evidence':'троих',
            'time':{'kind':'table','text':'через час','value':{'kind':'relative','minutes':60}}})
        self.assertEqual(self.op.store.list_bookings(self.c),[]);self.assertIn('Подтвердить заявку',str(result.get('reply_markup')))
        before=self.state()['dialogue_state']['pending_action']['id']
        self.send('Да а места точно будут?',plan(reply='Наличие места подтверждает кофейня.',speech_act='question'))
        self.assertEqual(self.op.store.list_bookings(self.c),[]);self.assertEqual(self.state()['dialogue_state']['pending_action']['id'],before)
        self.send('Да',plan());self.assertEqual(len(self.op.store.list_bookings(self.c)),1)

    def test_notes_cannot_mutate_registered_order(self):
        self.quote();self.send('Да',plan());order=self.op.store.list_orders(self.c)[0]
        self.send('без карамели',{'act':'notes','reply':'Поняла.','notes':{'target':'order:'+str(order['id']),'text':'без карамели'}})
        self.assertEqual(self.op.store.get_order(self.c,order['id']),order)

    def test_new_quote_cannot_revive_old_expired_button(self):
        self.quote();state=self.state();old=state['quote_key']
        state['dialogue_state']['pending_action']['created_at']=(datetime.now(timezone.utc)-timedelta(minutes=6)).isoformat()
        self.op.store.save_session(self.c,state,expected_version=state['version'])
        self.send('/checkout',plan())
        self.assertNotEqual(self.state()['quote_key'],old)
        self.op.handle_callback(self.c,'p:confirm:'+old);self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_model_decline_and_start_do_not_revive_old_quote_key(self):
        for reset,payload in [('не хочу',plan(speech_act='decline')),('/start',plan())]:
            with self.subTest(reset=reset):
                self.quote();old=self.state()['quote_key'];self.send(reset,payload)
                self.send('оформите',plan({'op':'checkout_request','evidence':'оформите'}))
                self.assertNotEqual(self.state()['quote_key'],old)
                self.op.handle_callback(self.c,'p:confirm:'+old);self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_closed_decline_offer_prevents_model_resurrection(self):
        self.send('латте',{'act':'choose','reply':'Могу предложить латте.','offer':[{'code':'D05','quantity':1,'evidence':'латте'}]})
        pending=self.state()['dialogue_state']['pending_action'];ref=action_reference(pending)
        self.send('Нет',plan());self.assertIsNone(self.state()['dialogue_state']['pending_action'])
        self.send('добавляйте',plan({'op':'accept_pending','action_ref':ref,'evidence':'добавляйте'}))
        self.assertEqual(self.state()['cart'],[])

    def test_observer_failure_never_blocks_valid_request(self):
        with patch('core.paradnaya_semantic.legacy_diagnostics',side_effect=RuntimeError('observer failed')):
            result=self.send('латте',plan(add()))
        self.assertEqual(self.state()['cart'][0]['code'],'D05');self.assertEqual(self.model.calls,1)
        self.assertEqual(result['trace']['semantic_guard']['observer_error'],'legacy_validation_failed')

    def test_greeting_is_not_stripped_into_commit_consent(self):
        self.quote();pending=self.state()['dialogue_state']['pending_action']['id'];calls=self.model.calls
        result=self.send('Здравствуйте, да',plan(reply='Здравствуйте.',speech_act='smalltalk'))
        self.assertEqual(self.model.calls,calls+1);self.assertEqual(self.op.store.list_orders(self.c),[])
        self.assertEqual(self.state()['dialogue_state']['pending_action']['id'],pending)
        self.assertTrue(any(x['mechanism_id']=='pending_greeting' for x in result['trace']['semantic_guard']['would_block']))

    def test_remove_callback_preserves_remaining_identical_recipient_id(self):
        self.send('два латте по одному',plan({'op':'add_items','items':[{'code':'D05','quantity':1,'recipe':[],'evidence':'по одному'},
            {'code':'D05','quantity':1,'recipe':[],'evidence':'по одному'}]}))
        state=self.state();ids=[x['line_id'] for x in state['dialogue_state']['cart']]
        self.op.handle_callback(self.c,'p:remove:1:'+str(state['version']))
        self.assertEqual(len(self.state()['cart']),1)
        self.assertEqual(self.state()['dialogue_state']['cart'][0]['line_id'],ids[1])

    def book(self,customer=None,guests=2):
        previous=self.c;self.c=customer or self.c
        try:
            self.send('Столик на '+str(guests)+' через час',{'act':'book_table','reply':'Подготовлю заявку.','guests':guests,'guests_evidence':str(guests),
                'time':{'kind':'table','text':'через час','value':{'kind':'relative','minutes':60}}})
            self.send('Да',plan())
            return self.op.store.list_bookings(self.c)[0]
        finally:self.c=previous

    def test_multiple_own_bookings_cancel_target_only_after_new_yes(self):
        first=self.book(guests=2);second=self.book(guests=3)
        self.send('Отмените одну заявку',{'act':'cancel_booking','reply':'Уточню номер.'})
        self.assertIsNone(self.state()['dialogue_state']['pending_action'])
        self.send('Заявку '+str(second['id']),{'act':'cancel_booking','reply':'Подготовлю подтверждение.','booking_id':second['id']})
        self.assertEqual(self.op.store.get_booking(self.c,second['id'])['status'],'pending')
        self.assertEqual(self.state()['dialogue_state']['pending_action']['kind'],'cancel_booking_quote')
        self.send('Да',plan())
        self.assertEqual(self.op.store.get_booking(self.c,second['id'])['status'],'cancelled')
        self.assertEqual(self.op.store.get_booking(self.c,first['id'])['status'],'pending')

    def test_foreign_booking_id_withdraws_old_pending_never_cancels(self):
        own=self.book();foreign=self.book('foreign-customer')
        self.send('Отмените мою заявку',{'act':'cancel_booking','reply':'Проверю.','booking_id':own['id']})
        self.assertIsNotNone(self.state()['dialogue_state']['pending_action'])
        self.send('Нет другую заявку',{'act':'cancel_booking','reply':'Проверю другую.','booking_id':foreign['id']})
        self.assertIsNone(self.state()['dialogue_state']['pending_action'])
        self.send('Да',plan())
        self.assertEqual(self.op.store.get_booking(self.c,own['id'])['status'],'pending')
        self.assertEqual(self.op.store.get_booking('foreign-customer',foreign['id'])['status'],'pending')

    def test_expired_booking_cancellation_window_never_creates_pending(self):
        booking=self.book();old=(datetime.now(timezone.utc)-timedelta(minutes=6)).isoformat()
        self.op.store.db.execute('UPDATE table_bookings SET created_at=? WHERE id=?',(old,booking['id']))
        self.send('Отмените заявку',{'act':'cancel_booking','reply':'Проверю.','booking_id':booking['id']})
        self.assertIsNone(self.state()['dialogue_state']['pending_action'])
        self.send('Да',plan());self.assertEqual(self.op.store.get_booking(self.c,booking['id'])['status'],'pending')


if __name__=='__main__':unittest.main()
