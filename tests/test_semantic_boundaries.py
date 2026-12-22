"""Semantic-boundary regressions: fake model, temporary databases, no network."""
import copy
import sqlite3
from datetime import datetime,timedelta,timezone
from pathlib import Path
import tempfile
import unittest

from core.paradnaya import Operator
from core.paradnaya_factual import validate_plan_factual
from core.paradnaya_state import begin_turn
from core.orders import OrderStore

ROOT=Path(__file__).resolve().parents[1]

def plan(*ops,answers=None,**extra):
    value={'plan_version':1,'reply':'Непроверенный текст модели.','operations':list(ops)}
    if answers is not None:value['answers']=answers
    value.update(extra);return value

def add(code='D05',evidence='латте',mods=(),quantity=1):
    return {'op':'add_items','items':[{'code':code,'quantity':quantity,'recipe':list(mods),'evidence':evidence}]}

class Model:
    def __init__(self):self.value={};self.calls=0
    def complete(self,messages):self.calls+=1;return copy.deepcopy(self.value)

class Harness:
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'state.sqlite'
        self.model=Model();self.op=Operator(ROOT/'data/paradnaya.json',self.path,llm=self.model,staff_ids=[])
        self.op.understanding='llm';self.op.semantic_guards='observe';self.c='offline-fix'
    def tearDown(self):self.op.close();self.tmp.cleanup()
    def send(self,text,value):self.model.value=value;return self.op.handle(self.c,text)
    def state(self):return self.op.store.get_session(self.c)
    def quote(self,mods=()):
        return self.send('латте оформите',plan(add(mods=mods),{'op':'checkout_request','evidence':'оформите'},answers=[],workflow={'ready_to_checkout':True,'open_question':False}))

class ContractTests(Harness,unittest.TestCase):
    def test_bad_presentation_options_keep_checked_draft_without_cart_effect(self):
        for options in ([],None,'wrong',[None],['x'*121],['a','b','c','d']):
            state,_=begin_turn({'cart':[],'history':[],'notes':''})
            value=plan(add(evidence='латте'),answers=[],unresolved=[{'slot':'replacement','question':'Чем заменить неизвестный напиток?','options':options}])
            result=validate_plan_factual(value,'латте',state,self.op.catalog)
            self.assertEqual(result.errors,[]);self.assertEqual(len(result.draft_lines),1)
            self.assertIsNone(result.proposed_state);self.assertTrue(result.unresolved)
    def test_invalid_business_item_is_not_repaired_as_a_presentation_hint(self):
        state,_=begin_turn({'cart':[]});result=validate_plan_factual(plan(add('UNKNOWN'),unresolved=[{'slot':'x','question':'Что выбрать?','options':[]}]),'латте',state,self.op.catalog)
        self.assertIn('plan_catalog',result.errors);self.assertIsNone(result.proposed_state)
    def test_mutation_evidence_still_required(self):
        state,_=begin_turn({'cart':[]});value=plan({'op':'add_items','items':[{'code':'D05'}]},answers=[])
        result=validate_plan_factual(value,'сделайте его',state,self.op.catalog)
        self.assertIn('plan_evidence',result.errors)
    def test_readonly_cart_total_needs_no_literal_quote_and_changes_nothing(self):
        self.op._add(self.c,[{'code':'D10'},{'code':'D11'}]);before=self.state()
        result=self.send('Сколько вместе?',plan({'op':'cart_total'},answers=[{'kind':'cart_total'}],workflow={'ready_to_checkout':True,'open_question':False},speech_act='question'))
        after=self.state();self.assertIn('640 ₽',result['text']);self.assertEqual(before['cart'],after['cart'])
        self.assertIsNone(after.get('quote_key'));self.assertEqual(self.op.store.list_orders(self.c),[])
    def test_saved_readonly_refs_need_no_repeated_evidence(self):
        self.op._add(self.c,[{'code':'D03','quantity':2}]);ref=self.state()['dialogue_state']['cart'][0]['line_id']
        result=self.send('Итого?',plan({'op':'catalog_question','topic':'price','text':'Итого?','items':[{'draft_ref':ref}]},answers=[]))
        self.assertIn('460 ₽',result['text']);self.assertEqual(self.state()['cart'][0]['quantity'],2)
    def test_new_response_contract_rejects_price_injection_and_unknown_blocks(self):
        state,_=begin_turn({'cart':[]})
        for answer in [{'kind':'catalog','items':[{'code':'D05','unit_price_rub':1}]}, {'kind':'social','style':'I_have_taken_payment'}, {'kind':'free_text','text':'Оплата прошла'}]:
            result=validate_plan_factual(plan(answers=[answer]),'Что известно?',state,self.op.catalog)
            self.assertTrue(result.render_errors);self.assertEqual(result.answers,[])
            self.assertEqual(result.proposed_state['cart'],[])
    def test_bad_presentation_answer_does_not_destroy_a_valid_customer_choice(self):
        value=plan(add(evidence='латте'),answers=[{'kind':'free_text','text':'Цена один рубль'}],workflow={'ready_to_checkout':True,'open_question':False})
        result=self.send('латте',value)
        self.assertEqual(self.state()['cart'][0]['code'],'D05');self.assertIn('310 ₽',result['text'])
        self.assertNotIn('один рубль',result['text']);self.assertIsNone(self.state().get('quote_key'))
        self.assertTrue(result['trace']['render']['answer_errors'])
    def test_bad_presentation_block_keeps_other_independent_fact_answer(self):
        value=plan(answers=[{'kind':'free_text','text':'Цена один рубль'},{'kind':'policy','topics':['payment']}])
        value['reply']='Мы получили оплату.'
        result=self.send('Оплата?',value)
        self.assertIn('наличными и картой',result['text']);self.assertNotIn('получили оплату',result['text'])
        self.assertEqual(self.state()['cart'],[])
    def test_corrupt_unresolved_question_preserves_safe_nonexecuting_draft(self):
        for unresolved in ([None],[{'slot':False,'question':None}],{'wrong':'shape'}):
            state,_=begin_turn({'cart':[]});result=validate_plan_factual(plan(add(evidence='латте'),answers=[],unresolved=unresolved),'латте',state,self.op.catalog)
            self.assertEqual(result.errors,[]);self.assertEqual(len(result.draft_lines),1)
            self.assertIsNone(result.proposed_state);self.assertTrue(result.unresolved)
    def test_observe_renderer_uses_real_variant_without_silent_substitution(self):
        result=self.send('Карамельный латте без сахара можно?',plan(answers=[{'kind':'catalog','items':[{'code':'D08','recipe':['no_added_sugar']}],'details':['price','composition']}],speech_act='question'))
        self.assertIn('340 ₽',result['text']);self.assertIn('Карамельный латте',result['text'])
        self.assertIn('естественные сахара',result['text']);self.assertNotIn('310 ₽',result['text'])
        self.assertEqual(self.state()['cart'],[])
    def test_agreed_new_choice_prepares_quote_but_does_not_register(self):
        result=self.send('Хочу латте',plan(add(evidence='латте'),answers=[{'kind':'social','style':'acknowledge'}],workflow={'ready_to_checkout':True,'open_question':False}))
        self.assertIn('Подтвердить заказ',str(result.get('reply_markup')))
        pending=copy.deepcopy(self.state()['dialogue_state']['pending_action'])
        self.assertEqual(pending['kind'],'checkout_quote');self.assertEqual(self.op.store.list_orders(self.c),[])
        self.send('Да',plan(answers=[]));self.assertEqual(len(self.op.store.list_orders(self.c)),1)
    def test_open_question_blocks_automatic_quote_without_losing_choice(self):
        self.send('Латте и какой сироп?',plan(add(evidence='Латте'),answers=[{'kind':'clarify','slot':'syrup'}],workflow={'ready_to_checkout':True,'open_question':False}))
        self.assertEqual(len(self.state()['cart']),1);self.assertIsNone(self.state().get('quote_key'))
    def test_change_after_quote_with_open_question_withdraws_old_consent_until_completed(self):
        self.quote();old=self.state()['quote_key']
        result=self.send('Ещё какао, а молоко какое?',plan(add('D10',evidence='какао'),answers=[{'kind':'clarify','slot':'milk'}],workflow={'ready_to_checkout':False,'open_question':True}))
        self.assertEqual(len(self.state()['cart']),2);self.assertIsNone(self.state()['quote_key'])
        self.assertIsNone(self.state()['dialogue_state']['pending_action'])
        self.assertNotIn('p:confirm:',str(result.get('reply_markup')))
        self.op.handle_callback(self.c,'p:confirm:'+old)
        self.send('Да',plan(answers=[],workflow={'ready_to_checkout':False,'open_question':True}))
        self.assertEqual(self.op.store.list_orders(self.c),[])
        result=self.send('Обычное',plan(answers=[{'kind':'social','style':'acknowledge'}],workflow={'ready_to_checkout':True,'open_question':False},speech_act='request'))
        self.assertEqual(self.state()['last_action'],'quote');self.assertIn('600 ₽',result['text'])
        self.send('Да',plan(answers=[]));self.assertEqual(len(self.op.store.list_orders(self.c)),1)
    def test_incomplete_or_absent_new_workflow_never_implies_finished_choice(self):
        for index,workflow in enumerate(({'ready_to_checkout':True},{'open_question':False},None)):
            state,_=begin_turn({'cart':[]});value=plan(add(evidence='Латте'),answers=[])
            if workflow is not None:value['workflow']=workflow
            checked=validate_plan_factual(value,'Латте',state,self.op.catalog)
            self.assertFalse(checked.workflow['ready_to_checkout']);self.assertTrue(checked.workflow['open_question'])
            result=self.send('Латте',value);self.assertIsNone(self.state()['quote_key'])
            self.assertNotIn('p:confirm:',str(result.get('reply_markup')))
    def test_explicit_checkout_cannot_override_typed_open_question(self):
        result=self.send('Латте оформите и молоко какое?',plan(add(evidence='Латте'),{'op':'checkout_request','evidence':'оформите'},answers=[{'kind':'clarify','slot':'milk'}],workflow={'ready_to_checkout':True,'open_question':True}))
        self.assertEqual(len(self.state()['cart']),1);self.assertIsNone(self.state()['quote_key'])
        self.assertNotIn('p:confirm:',str(result.get('reply_markup')));self.assertEqual(self.op.store.list_orders(self.c),[])
    def test_malformed_presentation_cannot_erase_an_existing_incomplete_group(self):
        self.send('Латте и неизвестный напиток',plan(add(evidence='Латте'),answers=[{'kind':'clarify','slot':'replacement'}],unresolved=[{'slot':'replacement','question':'Чем заменить?'}]))
        before=self.state()['dialogue_state']['draft'];self.assertEqual(before[0]['code'],'D05')
        result=self.send('Вместо неизвестного какао',plan(add('D10',evidence='какао'),answers=[{'kind':'invalid'}],workflow={'ready_to_checkout':False,'open_question':True}))
        self.assertEqual(self.state()['cart'],[])
        self.assertEqual([x['code'] for x in self.state()['dialogue_state']['draft']],['D05','D10'])
        self.assertTrue(self.state()['dialogue_state']['unresolved']);self.assertIn('ещё не в корзине',result['text'])
    def test_noop_milk_clarification_closes_only_saved_choice_scope(self):
        from core.paradnaya_state import has_selection_open
        self.send('Латте',plan(add(evidence='Латте'),answers=[{'kind':'clarify','slot':'milk'}],workflow={'ready_to_checkout':False,'open_question':True}))
        self.assertTrue(has_selection_open(self.state()));before=copy.deepcopy(self.state()['cart'])
        result=self.send('Обычное',plan(answers=[{'kind':'social','style':'acknowledge'}],workflow={'ready_to_checkout':True,'open_question':False},speech_act='request'))
        self.assertEqual(self.state()['cart'],before);self.assertEqual(self.state()['last_action'],'quote')
        self.assertIn('Подтвердить заказ',str(result.get('reply_markup')));self.assertFalse(has_selection_open(self.state()))
        self.assertEqual(self.op.store.list_orders(self.c),[])
    def test_readonly_question_does_not_close_choice_or_create_quote_even_if_ready(self):
        from core.paradnaya_state import has_selection_open
        self.send('Латте',plan(add(evidence='Латте'),answers=[{'kind':'clarify','slot':'milk'}],workflow={'ready_to_checkout':False,'open_question':True}))
        self.send('А сколько?',plan({'op':'cart_total'},answers=[{'kind':'cart_total'}],workflow={'ready_to_checkout':True,'open_question':False},speech_act='question'))
        self.assertTrue(has_selection_open(self.state()));self.assertIsNone(self.state().get('quote_key'))
        self.op.handle(self.c,'/reset');self.assertNotIn('selection_open',self.state())
    def test_ready_flag_without_new_choice_or_saved_open_scope_does_not_create_quote(self):
        self.op._add(self.c,[{'code':'D05'}])
        self.send('Да',plan(answers=[{'kind':'social','style':'acknowledge'}],workflow={'ready_to_checkout':True,'open_question':False}))
        self.assertIsNone(self.state().get('quote_key'));self.assertEqual(self.op.store.list_orders(self.c),[])
    def test_saved_choice_marker_is_bound_to_business_revision_and_recipient_ids(self):
        from core.paradnaya_state import has_selection_open
        self.send('Латте',plan(add(evidence='Латте'),answers=[{'kind':'clarify','slot':'milk'}],workflow={'ready_to_checkout':False,'open_question':True}))
        state=self.state();self.assertTrue(has_selection_open(state))
        state['version']+=1;self.assertFalse(has_selection_open(state));state=self.state()
        state['conversation_generation']=123;self.assertFalse(has_selection_open(state));state=self.state()
        state['dialogue_state']['cart'][0]['line_id']='L999';self.assertFalse(has_selection_open(state))
    def test_question_keeps_same_financial_scope_change_gets_new_scope(self):
        self.quote();before=copy.deepcopy(self.state()['dialogue_state']['pending_action'])
        result=self.send('Да, сахар есть?',plan(answers=[{'kind':'policy','topics':['packing']}],speech_act='question',workflow={'ready_to_checkout':False,'open_question':False}))
        after=self.state()['dialogue_state']['pending_action']
        for key in ('id','created_at','ttl','kind','revision','payload'):self.assertEqual(after[key],before[key])
        self.assertIn('Сахар'.casefold(),result['text'].casefold());self.assertEqual(self.op.store.list_orders(self.c),[])
        self.send('Да но ещё латте',plan(add(evidence='латте'),answers=[],workflow={'ready_to_checkout':True,'open_question':False}))
        self.assertNotEqual(self.state()['dialogue_state']['pending_action']['id'],before['id'])
    def test_full_group_selection_survives_unknown_slot_and_separate_consents(self):
        for index,text in enumerate(['Латте, эспрессо, матча, фрапучино','Нам латте эспрессо матча и фрапучино','Давайте латте и эспрессо, матча, фрапучино']):
            c=self.c+str(index);self.model.value=plan({'op':'add_items','items':[{'code':code,'quantity':1,'recipe':[],'evidence':text} for code in ('D05','D01','D11')]},answers=[{'kind':'clarify','slot':'replacement'}],unresolved=[{'slot':'replacement','question':'Чем заменить фрапучино?','options':[]}])
            self.op.handle(c,text);draft=self.op.store.get_session(c)['dialogue_state']['draft'];self.assertEqual(len(draft),3)
            text2='Вместо фрапучино какао, а пятому раф. Эти пять.'
            items=[{'draft_ref':x['line_id'],'evidence':text2} for x in draft]+[{'code':code,'quantity':1,'recipe':[],'evidence':text2} for code in ('D10','D07')]
            self.model.value=plan({'op':'add_items','items':items},answers=[]);offer=self.op.handle(c,text2)
            self.assertIn('1470 ₽',offer['text']);self.assertEqual(self.op.store.get_session(c)['cart'],[])
            self.op.handle(c,'Да');cart=self.op.store.get_session(c)['cart'];self.assertEqual(sum(x['quantity'] for x in cart),5)
            self.model.value=plan({'op':'checkout_request','evidence':'оформите'},answers=[],workflow={'ready_to_checkout':True,'open_question':False});self.op.handle(c,'оформите')
            self.assertEqual(self.op.store.list_orders(c),[]);self.op.handle(c,'Да')
            rows=self.op.store.list_orders(c);self.assertEqual(len(rows),1);self.assertEqual(rows[0]['total_rub'],1470)
    def test_compact_fallback_is_on_demand_with_six_items_max(self):
        self.op.llm=False;result=self.op.handle(self.c,'Хочу латте')
        self.assertEqual(self.state()['cart'],[]);self.assertEqual(sum(len(x) for x in result['reply_markup']['inline_keyboard']),1)
        page=self.op.handle_callback(self.c,'p:catalog:0');buttons=[b for row in page['reply_markup']['inline_keyboard'] for b in row]
        self.assertEqual(len([b for b in buttons if b['callback_data'].startswith('p:add:')]),6)
        self.assertTrue(all(len(row)<=2 for row in page['reply_markup']['inline_keyboard']))
        self.op.handle_callback(self.c,'p:add:D05');self.assertEqual(self.state()['cart'][0]['code'],'D05')
    def test_recipe_offer_withdraws_old_quote_and_needs_two_separate_consents(self):
        self.quote(['oat_milk','syrup:caramel']);old=self.state()['quote_key'];line=self.state()['dialogue_state']['cart'][0]
        reply=self.send('А без карамели?',plan({'op':'offer_recipe','target':line['line_id'],'remove':['syrup:caramel'],'evidence':'без карамели'},answers=[{'kind':'policy','topics':['payment']}],speech_act='question'))
        offered=copy.deepcopy(self.state()['dialogue_state']['pending_action'])
        self.assertEqual(offered['kind'],'recipe_offer');self.assertIsNone(self.state()['quote_key'])
        self.assertIn('syrup:caramel',self.state()['cart'][0]['modifiers']);self.assertIn('370 ₽',reply['text'])
        self.op.handle_callback(self.c,'p:confirm:'+old);self.assertEqual(self.op.store.list_orders(self.c),[])
        self.send('Да',plan(answers=[]));new=self.state()['dialogue_state']['pending_action']
        self.assertEqual(new['kind'],'checkout_quote');self.assertNotEqual(new['id'],offered['id'])
        self.assertNotIn('syrup:caramel',self.state()['cart'][0]['modifiers']);self.assertEqual(self.op.store.list_orders(self.c),[])
        self.send('Да',plan(answers=[]));self.assertEqual(self.op.store.list_orders(self.c)[0]['total_rub'],370)
    def test_recipe_store_is_atomic_stale_and_ack_required(self):
        self.op._add(self.c,[{'code':'D05','modifiers':['syrup:caramel']}]);line=self.state()['dialogue_state']['cart'][0]
        self.op.delivery_guard=lambda *a:True
        self.send('Без карамели?',plan({'op':'offer_recipe','target':line['line_id'],'remove':['syrup:caramel'],'evidence':'Без карамели'},answers=[]))
        pending=self.state()['dialogue_state']['pending_action'];before=copy.deepcopy(self.state()['cart'])
        with self.assertRaises(ValueError):self.op.store.consume_recipe_offer(self.c,pending['id'])
        self.assertEqual(self.state()['cart'],before)
        self.op.store.ack_pending_delivery(self.c,pending['id'],{'message_id':7})
        other=OrderStore(self.path,staff_ids=[])
        try:
            state=other.get_session(self.c);state['cart'].append(self.op.catalog.price_line('D10'));other.save_session(self.c,state,expected_version=state['version'])
            with self.assertRaises(ValueError):self.op.store.consume_recipe_offer(self.c,pending['id'],prepare_checkout=True)
            self.assertEqual(len(self.state()['cart']),2);self.assertIn('syrup:caramel',self.state()['cart'][0]['modifiers'])
        finally:other.close()
    def test_recipe_checkout_sql_failure_rolls_back_cart_and_pending_consumption(self):
        self.op._add(self.c,[{'code':'D05','modifiers':['syrup:caramel']}]);line=self.state()['dialogue_state']['cart'][0]
        self.send('Без карамели?',plan({'op':'offer_recipe','target':line['line_id'],'remove':['syrup:caramel'],'evidence':'Без карамели'},answers=[]))
        before=copy.deepcopy(self.state());pending=before['dialogue_state']['pending_action']
        self.op.store.db.execute("CREATE TEMP TRIGGER reject_recipe_checkout BEFORE UPDATE OF quote_key ON order_sessions WHEN NEW.quote_key IS NOT NULL BEGIN SELECT RAISE(ABORT,'test recipe quote failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.op.store.consume_recipe_offer(self.c,pending['id'],prepare_checkout=True)
        after=self.state()
        self.assertEqual(after['cart'],before['cart']);self.assertEqual(after['version'],before['version'])
        self.assertEqual(after['dialogue_state']['pending_action'],pending);self.assertIsNone(after['quote_key'])
        self.op.store.db.execute('DROP TRIGGER reject_recipe_checkout')
        self.op.store.consume_recipe_offer(self.c,pending['id'],prepare_checkout=True)
        self.assertNotIn('syrup:caramel',self.state()['cart'][0]['modifiers'])
        self.assertEqual(self.state()['dialogue_state']['pending_action']['kind'],'checkout_quote')
    def test_recipe_offer_cannot_be_consumed_by_other_customer(self):
        self.op._add(self.c,[{'code':'D05','modifiers':['syrup:caramel']}]);line=self.state()['dialogue_state']['cart'][0]
        self.send('Без карамели?',plan({'op':'offer_recipe','target':line['line_id'],'remove':['syrup:caramel'],'evidence':'Без карамели'},answers=[]))
        before=copy.deepcopy(self.state());pending=before['dialogue_state']['pending_action']
        with self.assertRaises(ValueError):
            self.op.store.consume_recipe_offer('different-customer',pending['id'],prepare_checkout=True)
        self.assertEqual(self.state()['cart'],before['cart'])
        self.assertEqual(self.state()['dialogue_state']['pending_action'],pending)

if __name__=='__main__':unittest.main()
