"""Observe delivery/rollback/audit boundaries against fake HTTP only."""
import copy
import ast
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.paradnaya import Operator
from core.paradnaya_dialogue import affirmative
from core.orders import OrderStore
from core.paradnaya_factual import action_reference
from core.paradnaya_semantic import event,projection
from core.dialogue_audit import sanitize_semantic_guard,sanitize_plan_trace,PLAN_REASONS
from core.telegram import Adapter,TelegramError

ROOT=Path(__file__).resolve().parents[1]
# code-built live consent reminder of a no-answers question turn, per pending kind.
REMINDER={
    'checkout_quote':'Заказ ещё не отправлен.\n\nСостав к подтверждению: Латте, 350 мл × 1 — 310 ₽. Итого: 310 ₽.\nПодтвердите заказ: «да» или кнопкой.',
    'booking_quote':'Заявка на столик ещё не отправлена.\n\nПодтвердите заявку на столик: «да» или кнопкой.',
    'cancel_quote':'Заказ пока не отменён.\n\nПодтвердите отмену заказа: «да» или кнопкой.',
    'cancel_booking_quote':'Заявка на столик пока не отменена.\n\nПодтвердите отмену заявки: «да» или кнопкой.',
}


def plan(*ops,reply='Поняла.',**kw):return dict(plan_version=1,reply=reply,operations=list(ops),**kw)
def add(e='латте'):return {'op':'add_items','items':[{'code':'D05','quantity':1,'recipe':[],'evidence':e}]}


class Model:
    def __init__(self):self.value={};self.calls=0
    def complete(self,messages):self.calls+=1;return copy.deepcopy(self.value)


class HTTP:
    def __init__(self):self.calls=[];self.fail=False
    def request(self,method,params,files=None):
        assert method in {'getMe','getWebhookInfo','sendMessage','sendPhoto','answerCallbackQuery'},method
        self.calls.append((method,copy.deepcopy(params)))
        if method=='getMe':return {'id':777,'is_bot':True,'username':'test_coffee_bot'}
        if method=='getWebhookInfo':return {'url':''}
        if self.fail and method=='sendMessage':raise TelegramError(method,uncertain=True)
        return {'message_id':len(self.calls)}


class Transport(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.model=Model();self.c='telegram:777:111';self.uid=0
        self.env=patch.dict(os.environ,{'KOFE_SEMANTIC_GUARDS':'observe','KOFE_UNDERSTANDING':'llm','KOFE_EXPECTED_BOT_ID':'','KOFE_EXPECTED_BOT_USERNAME':''});self.env.start()
        self.context=patch('core.paradnaya_understanding.build_context',return_value=[]);self.context.start()
        self.path=Path(self.tmp.name)/'state.sqlite';self.op=Operator(ROOT/'data/paradnaya.json',self.path,llm=self.model,staff_ids=[])
        self.http=HTTP();self.adapter=Adapter(self.op,self.http,Path(self.tmp.name)/'journal.sqlite',ROOT);self.adapter.startup()

    def tearDown(self):self.adapter.journal.close();self.op.close();self.context.stop();self.env.stop();self.tmp.cleanup()
    def state(self):return self.op.store.get_session(self.c)
    def send(self,text,payload):
        self.uid+=1;self.model.value=payload
        return self.adapter.process({'update_id':self.uid,'message':{'message_id':self.uid,'chat':{'id':111,'type':'private'},'from':{'id':111,'is_bot':False},'text':text}})
    def quote(self):
        self.send('латте',plan(add()));return self.send('оформите',plan({'op':'checkout_request','evidence':'оформите'}))

    def prepare_commit(self,kind):
        if kind in {'checkout_quote','cancel_quote'}:
            self.quote()
            if kind=='cancel_quote':
                self.send('Да',plan());order=self.op.store.list_orders(self.c)[0]
                self.send('/cancel '+str(order['id']),plan())
        else:
            self.send('Столик на троих через час',{'act':'book_table','reply':'Подготовлю заявку.','guests':3,
                'guests_evidence':'троих','time':{'kind':'table','text':'через час','value':{'kind':'relative','minutes':60}}})
            if kind=='cancel_booking_quote':
                self.send('Да',plan());booking=self.op.store.list_bookings(self.c)[0]
                self.send('/cancel_booking '+str(booking['id']),plan())
        pending=copy.deepcopy(self.state()['dialogue_state']['pending_action'])
        self.assertEqual(pending['kind'],kind);self.assertTrue(pending['delivered_ack'])
        return pending

    def callback(self,data):
        self.uid+=1
        return self.adapter.process({'update_id':self.uid,'callback_query':{'id':'consent-'+str(self.uid),'data':data,
            'from':{'id':111,'is_bot':False},'message':{'message_id':self.uid-1,'chat':{'id':111,'type':'private'},'from':{'id':777,'is_bot':True}}}})

    def reminder(self,kind):
        """in verified mode the brief reminder also names what «да» would do (the order already did);
        KOFE_REPLY_MODE=code keeps the old strings."""
        from core.paradnaya_understanding import reply_mode
        if reply_mode()[0]!='verified' or kind=='checkout_quote':return REMINDER[kind]
        state=self.state();key=state[{'booking_quote':'booking_key','cancel_quote':'cancel_key','cancel_booking_quote':'cancel_booking_key'}[kind]]
        details=self.op.dialogue.step_details(self.c,kind,key)
        self.assertTrue(details.startswith({'booking_quote':'Заявка на столик: 3 гостя, ','cancel_quote':'Заказ №1: Латте, 350 мл × 1 — 310 ₽. Итого: 310 ₽.',
            'cancel_booking_quote':'Заявка на столик №1: 3 гостя, '}[kind]),details)
        return REMINDER[kind].replace('\n\n','\n\n'+details+'\n')
    def assert_questions_then_plain_yes(self,kind,verb):
        pending=self.prepare_commit(kind)
        orders=copy.deepcopy(self.op.store.list_orders(self.c));bookings=copy.deepcopy(self.op.store.list_bookings(self.c))
        texts=['Да, можно '+verb+mark for mark in ['?','？','﹖','⁇','⁈','⁉']]
        texts+=['Да, можно?','Да, а можно?','Да!?？﹖⁇⁈⁉']
        answer='Возможность подтверждается отдельно; сейчас отвечаю на ваш вопрос.'
        for text in texts:
            with self.subTest(kind=kind,text=text):
                calls=self.model.calls
                with patch('core.paradnaya_understanding.build_context',side_effect=lambda op,customer,original:[{'role':'user','content':original}]) as context:
                    self.assertEqual(self.send(text,plan(reply=answer,speech_act='question')),'sent')
                    self.assertEqual(context.call_args.args[2],text)
                self.assertEqual(self.model.calls,calls+1)
                self.assertEqual(self.op.store.list_orders(self.c),orders);self.assertEqual(self.op.store.list_bookings(self.c),bookings)
                current=self.state()['dialogue_state']['pending_action']
                for field in ['id','created_at','ttl','kind','generation','revision','payload']:
                    self.assertEqual(current[field],pending[field])
                self.assertTrue(current['delivered_ack'])
                intended=self.adapter.journal.audit.read(111)[-1]['intended']
                delivered=intended['text']
                # the model answer is not delivered; the code-built consent reminder is
                self.assertNotIn(answer,delivered);self.assertIn('«да» или кнопкой',delivered)
                self.assertEqual(delivered,self.reminder(kind))
                self.assertEqual(intended['model_reply_raw'],answer);self.assertEqual(intended['trace']['render']['render_path'],'legacy_no_answers')
                if affirmative(text):
                    # the earlier would consume these closed-positive forms, so its non-consent revoke must
                    # not be reported as a veto.
                    self.assertFalse(any(x.get('mechanism_id')=='pending_revoke' and x.get('reason')=='non_consent_turn'
                        for x in intended['trace']['semantic_guard']['would_block']))
        calls=self.model.calls;self.assertEqual(self.send('Да',plan()),'sent');self.assertEqual(self.model.calls,calls)
        if kind=='checkout_quote':self.assertEqual(len(self.op.store.list_orders(self.c)),1)
        elif kind=='booking_quote':self.assertEqual(len(self.op.store.list_bookings(self.c)),1)
        elif kind=='cancel_quote':self.assertEqual(self.op.store.list_orders(self.c)[0]['status'],'cancelled')
        else:self.assertEqual(self.op.store.list_bookings(self.c)[0]['status'],'cancelled')

    def test_order_question_punctuation_keeps_ack_quote_until_plain_yes(self):
        # legacy path shows code-built reply, not model prose (live consent reminder only)
        self.assert_questions_then_plain_yes('checkout_quote','оформить')

    def test_booking_question_punctuation_keeps_ack_quote_until_plain_yes(self):
        # legacy path shows code-built reply, not model prose (live consent reminder only)
        self.assert_questions_then_plain_yes('booking_quote','забронировать')

    def test_order_cancel_question_punctuation_keeps_ack_quote_until_plain_yes(self):
        # legacy path shows code-built reply, not model prose (live consent reminder only)
        self.assert_questions_then_plain_yes('cancel_quote','отменить')

    def test_booking_cancel_question_punctuation_keeps_ack_quote_until_plain_yes(self):
        # legacy path shows code-built reply, not model prose (live consent reminder only)
        self.assert_questions_then_plain_yes('cancel_booking_quote','отменить')

    def test_question_does_not_change_explicit_confirmation_button(self):
        self.quote();key=self.state()['quote_key']
        self.send('Да, можно оформить?',plan(reply='Подтвердите отдельно.',speech_act='question'))
        calls=self.model.calls
        self.assertEqual(self.callback('p:confirm:'+key),'sent')
        self.assertEqual(self.model.calls,calls);self.assertEqual(len(self.op.store.list_orders(self.c)),1)

    def test_question_punctuation_does_not_skip_closed_refusal(self):
        self.quote();calls=self.model.calls
        self.assertEqual(self.send('Нет?',plan(reply='Этот ответ не должен вызываться.')),'sent')
        self.assertEqual(self.model.calls,calls);self.assertIsNone(self.state()['dialogue_state']['pending_action'])
        self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_question_with_actual_change_prepares_fresh_quote_not_registration(self):
        self.quote();old=self.state()['quote_key'];old_pending=self.state()['dialogue_state']['pending_action']['id']
        calls=self.model.calls
        self.send('Да, можно оформить? Ещё латте',plan(add()))
        state=self.state();self.assertEqual(self.model.calls,calls+1)
        self.assertEqual(sum(x['quantity'] for x in state['cart']),2);self.assertNotEqual(state['quote_key'],old)
        self.assertNotEqual(state['dialogue_state']['pending_action']['id'],old_pending)
        self.assertEqual(self.op.store.list_orders(self.c),[])
        self.callback('p:confirm:'+old);self.assertEqual(self.op.store.list_orders(self.c),[])
        self.send('Да',plan());self.assertEqual(self.op.store.list_orders(self.c)[0]['total_rub'],620)

    def test_question_cannot_make_model_accept_registration_pending(self):
        pending=self.prepare_commit('checkout_quote');calls=self.model.calls
        self.send('Да, можно оформить?',plan({'op':'accept_pending','action_ref':action_reference(pending),'evidence':'Да'}))
        self.assertEqual(self.model.calls,calls+1);self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_question_does_not_disable_model_offer_add_acceptance(self):
        self.send('хочется латте',{'act':'choose','reply':'Могу предложить латте.','offer':[{'code':'D05','quantity':1,'evidence':'латте'}]})
        pending=self.state()['dialogue_state']['pending_action'];calls=self.model.calls
        self.send('Да, а можно добавить?',plan({'op':'accept_pending','action_ref':action_reference(pending),'evidence':'Да'}))
        self.assertEqual(self.model.calls,calls+1);self.assertEqual(sum(x['quantity'] for x in self.state()['cart']),1)
        self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_question_delivery_preserves_consent_guard_and_audit_projection(self):
        self.quote();pending=copy.deepcopy(self.state()['dialogue_state']['pending_action'])
        self.assertTrue(pending['delivered_ack'])
        self.assertEqual(self.send('Да а сахар есть',plan(reply='Сахар уточните у бариста.',speech_act='question')),'sent')
        after=self.state()['dialogue_state']['pending_action'];self.assertEqual(after['id'],pending['id'])
        rows=self.adapter.journal.audit.read(111);row=rows[-1]
        guard=row['intended']['trace']['semantic_guard']
        self.assertTrue(guard['would_block']);self.assertIsInstance(guard['would_block'][0],dict)
        self.assertNotIn(pending['id'],json.dumps(rows));self.assertNotIn('Сахар',json.dumps(guard,ensure_ascii=False))
        self.assertEqual(row['intended']['model_reply_raw'],'Сахар уточните у бариста.')
        self.assertIn('Подтвердите заказ',row['intended']['text'])
        self.send('Да',plan());self.assertEqual(len(self.op.store.list_orders(self.c)),1)

    def test_uncertain_question_delivery_does_not_authorize_later_yes(self):
        self.quote();self.http.fail=True
        self.assertEqual(self.send('Да а сахар есть',plan(reply='Сахар уточните у бариста.',speech_act='question')),'uncertain')
        self.http.fail=False;self.send('Да',plan())
        self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_request_cancellation_then_extended_answer_is_not_cancel(self):
        self.quote();self.send('Да',plan());order=self.op.store.list_orders(self.c)[0]
        self.send('отмените',plan({'op':'cancel_request','order_id':order['id'],'evidence':'отмените'}))
        ref=self.state()['dialogue_state']['pending_action']['id']
        self.send('Да а вернуться можно',plan(reply='Позже можно собрать новый заказ.',speech_act='question'))
        self.assertEqual(self.op.store.get_order(self.c,order['id'])['status'],'pending')
        self.assertEqual(self.state()['dialogue_state']['pending_action']['id'],ref)
        self.send('Да',plan());self.assertEqual(self.op.store.get_order(self.c,order['id'])['status'],'cancelled')

    def test_model_offer_accept_is_single_atomic_effect_and_replay_stale(self):
        self.send('хочется латте',{'act':'choose','reply':'Могу предложить латте.','offer':[{'code':'D05','quantity':1,'evidence':'латте'}]})
        state=self.state();pending=state['dialogue_state']['pending_action'];self.assertEqual(pending['kind'],'offer_add')
        ref=action_reference(pending)
        payload=plan({'op':'accept_pending','action_ref':ref,'evidence':'добавляйте'})
        self.send('добавляйте пожалуйста',payload);self.assertEqual(sum(x['quantity'] for x in self.state()['cart']),1)
        self.send('добавляйте пожалуйста',payload);self.assertEqual(sum(x['quantity'] for x in self.state()['cart']),1)
        self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_restart_before_ack_fails_closed(self):
        self.op.delivery_guard=lambda *args:True
        self.model.value=plan(add());self.op.handle(self.c,'латте')
        self.model.value=plan({'op':'checkout_request','evidence':'оформите'});self.op.handle(self.c,'оформите')
        self.assertIsNone(self.state()['dialogue_state']['pending_action']['delivered_ack'])
        self.op.close();self.op=Operator(ROOT/'data/paradnaya.json',self.path,llm=self.model,staff_ids=[])
        self.op.handle(self.c,'Да');self.assertEqual(self.op.store.list_orders(self.c),[])

    def test_missing_structural_offer_never_uses_legacy_consent_add(self):
        state=self.state();state.update(last_action='offer_add',offer={'items':[{'code':'D05','quantity':1,'modifiers':[]}]})
        self.op.store.save_session(self.c,state,expected_version=state['version'])
        self.op.handle(self.c,'Да');self.assertEqual(self.state()['cart'],[])

    def test_plain_mode_label_goes_to_model_callback_still_selects_mode(self):
        self.send('латте',plan(add()));before=self.state()
        sandbox=Operator(ROOT/'data/paradnaya.json',Path(self.tmp.name)/'sandbox.sqlite',llm=self.model,staff_ids=[])
        self.adapter.journal.close();self.adapter=Adapter(self.op,self.http,Path(self.tmp.name)/'mode-journal.sqlite',ROOT,test_operator=sandbox);self.adapter.startup()
        try:
            calls=self.model.calls
            self.send('Сделать заказ',plan(reply='В корзине уже есть напиток. Могу показать состав.',speech_act='question'))
            self.assertEqual(self.model.calls,calls+1);self.assertEqual(self.state()['cart'],before['cart'])
            self.assertEqual(self.state()['conversation_generation'] if 'conversation_generation' in self.state() else 0,before.get('conversation_generation',0))
            row=self.adapter.journal.audit.read(111)[-1]
            self.assertTrue(any(x['mechanism_id']=='mode_router' for x in row['intended']['trace']['semantic_guard']['would_block']))
            self.uid+=1
            self.adapter.process({'update_id':self.uid,'callback_query':{'id':'mode-test','data':'mode:test','from':{'id':111,'is_bot':False},'message':{'message_id':self.uid-1,'chat':{'id':111,'type':'private'},'from':{'id':777,'is_bot':True}}}})
            self.assertEqual(self.adapter.modes.mode(111),'test')
        finally:sandbox.close()


class AuditAndConfig(unittest.TestCase):
    def store_with_cleanup(self,*args,**kwargs):
        # Constructor rejection returns no Operator instance to close. Retain
        # the allocated store until unittest cleanup, including failed asserts.
        store=OrderStore(*args,**kwargs);self.addCleanup(store.close);return store

    def test_bounded_closed_projection_removes_arbitrary_data(self):
        trace={'semantic_guard':projection()}
        for i in range(60):event(trace,'plan_scoped_veto','plan_no_choice',operation_index=i)
        self.assertEqual(len(trace['semantic_guard']['would_block']),50);self.assertTrue(trace['semantic_guard']['truncated'])
        raw=trace['semantic_guard'];raw['would_block'].append({'mechanism_id':'client text','reason':'secret','evidence':'nonce'})
        raw['fact_errors']=['plan_notes','private secret'];raw['reply_edits']=[{'kind':'money','reason':'unsupported_money','evidence':'secret'}]
        out=sanitize_semantic_guard(raw)
        self.assertNotIn('secret',json.dumps(out));self.assertLessEqual(len(out['would_block']),12)
        self.assertEqual(out['fact_errors'],['plan_notes']);self.assertEqual(out['reply_edits'],[{'kind':'money','reason':'unsupported_money'}])

    def test_every_new_factual_reason_survives_closed_plan_projection(self):
        tree=ast.parse((ROOT/'core/paradnaya_factual.py').read_text(encoding='utf-8'))
        reasons={node.args[0].value for node in ast.walk(tree) if isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id=='fail' and node.args and isinstance(node.args[0],ast.Constant)}
        self.assertTrue(reasons<=PLAN_REASONS)
        for reason in reasons:
            out=sanitize_plan_trace({'errors':[reason],'operations':[{'op':'accept_pending','action_ref':'secret'}]})
            self.assertEqual(out['errors'],[reason]);self.assertNotIn('secret',json.dumps(out));self.assertNotIn('unknown_errors',out)

    def test_observe_never_silently_routes_as_legacy(self):
        for mode in ['legacy','shadow']:
            with self.subTest(mode=mode),patch.dict(os.environ,{'KOFE_SEMANTIC_GUARDS':'observe','KOFE_UNDERSTANDING':mode}),patch('core.paradnaya.OrderStore',side_effect=self.store_with_cleanup):
                with self.assertRaises(ValueError):Operator(ROOT/'data/paradnaya.json',':memory:',llm=False,staff_ids=[])

    def test_invalid_guard_value_rejected(self):
        with patch.dict(os.environ,{'KOFE_SEMANTIC_GUARDS':'skip','KOFE_UNDERSTANDING':'llm'}),patch('core.paradnaya.OrderStore',side_effect=self.store_with_cleanup):
            with self.assertRaises(ValueError):Operator(ROOT/'data/paradnaya.json',':memory:',llm=False,staff_ids=[])

    def test_missing_observe_prompt_fails_closed_before_model_call(self):
        model=Model()
        with patch.dict(os.environ,{'KOFE_SEMANTIC_GUARDS':'observe','KOFE_UNDERSTANDING':'llm'}):
            operator=Operator(ROOT/'data/paradnaya.json',':memory:',llm=model,staff_ids=[])
        original=Path.read_text
        def read(path,*args,**kwargs):
            if path.name=='understanding.ru.txt':raise FileNotFoundError('missing')
            return original(path,*args,**kwargs)
        try:
            with patch.object(Path,'read_text',read):result=operator.handle('prompt-missing','Добавьте латте')
            self.assertEqual(model.calls,0);self.assertEqual(operator.store.get_session('prompt-missing')['cart'],[])
            self.assertIn('Корзина сохранена',result['text'])
        finally:operator.close()

    def test_observe_context_has_all_public_guidance_and_compact_nutrition(self):
        from core.paradnaya_understanding import build_context
        with patch.dict(os.environ,{'KOFE_SEMANTIC_GUARDS':'observe','KOFE_UNDERSTANDING':'llm'}):
            operator=Operator(ROOT/'data/paradnaya.json',':memory:',llm=False,staff_ids=[])
        try:
            context=build_context(operator,'facts-context','здрясте')
            catalog=json.loads(context[1]['content'].split('\n',1)[1])
            self.assertEqual(len(catalog['consultation_guidance']),len(operator.catalog.data['consultation_guidance']))
            self.assertEqual(len(catalog['menu']),20)
            for value in catalog['menu']:
                original=operator.catalog.items[value['code']]['nutrition_approximate']
                self.assertEqual(value['nutrition_approximate'],{k:v for k,v in original.items() if k in {'kcal','protein_g_source','fat_g_source','carbs_g_source'}})
                self.assertNotIn('source_page',value['nutrition_approximate'])
        finally:operator.close()


if __name__=='__main__':unittest.main()
