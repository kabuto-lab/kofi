"""Model-first integration: real stores and modes, no network or paid calls."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.paradnaya import Operator
from core.provider import ProviderError
from core.telegram import Adapter, TelegramError

ROOT = Path(__file__).resolve().parents[1]
C = 'telegram:1234567890:123'


class Model:
    def __init__(self, value=None, error=False):
        self.value = value or {'act':'smalltalk','reply':'Здравствуйте! Какой кофе вы любите?'}
        self.error, self.calls = error, []

    def complete(self, messages):
        self.calls.append(copy.deepcopy(messages))
        if self.error:raise ProviderError('offline')
        return copy.deepcopy(self.value)


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ops = []
        self.addCleanup(lambda: [op.close() for op in self.ops])

    def op(self, model=None, mode='llm'):
        with patch.dict(os.environ, {'KOFE_UNDERSTANDING':mode}):
            op = Operator(ROOT/'data/paradnaya.json',Path(self.tmp.name)/(str(len(self.ops))+'.sqlite'),llm=model or Model(),staff_ids=[])
        self.ops.append(op)
        return op

    def test_every_plain_message_reaches_model_before_old_greeting_and_cards(self):
        m = Model()
        op = self.op(m)
        for text in ['Здрасте','Расскажите о латте','Где вы находитесь?']:
            op.handle(C,text)
        self.assertEqual(len(m.calls),3)
        self.assertEqual(op.store.get_session(C)['cart'],[])

    def test_history_is_visible_and_written_once(self):
        m = Model();op = self.op(m)
        op.handle(C,'Здравствуйте');op.handle(C,'А вы давно открылись?')
        h = op.store.get_session(C)['history']
        self.assertEqual([x['role'] for x in h],['user','assistant','user','assistant'])
        self.assertEqual(sum(x['content']=='А вы давно открылись?' for x in m.calls[-1]),1)

    def test_slash_commands_and_pending_confirmation_do_not_need_model(self):
        m = Model(error=True);op = self.op(m)
        op.handle(C,'/add D05');op.handle(C,'/checkout')
        op.handle(C,'Да, оформляйте, пожалуйста')
        self.assertEqual(len(m.calls),0)
        self.assertEqual(len(op.store.list_orders(C)),1)

    def test_shadow_cart_runs_on_copy(self):
        m=Model({'act':'choose','reply':'С удовольствием.','items':[{'code':'D05','quantity':1,'modifiers':[],'evidence':'Латте'}]})
        op=self.op(m,'shadow')
        result=op.handle(C,'Латте')
        self.assertEqual(len(op.store.get_session(C)['cart']),1)
        self.assertEqual(op.store.get_session(C)['cart'][0]['quantity'],1)
        self.assertIn('shadow',result['trace'])
        self.assertEqual(op.store.db.execute('SELECT COUNT(*) FROM understanding_shadow').fetchone()[0],1)

    def test_shadow_never_registers_a_model_order(self):
        m=Model({'act':'confirm','reply':'Заказ №999 оформлен.'})
        op=self.op(m,'shadow');op.handle(C,'Здравствуйте')
        self.assertEqual(op.store.list_orders(C),[])

    def test_flag_rollback_keeps_cart_and_returns_to_model_first(self):
        m=Model({'act':'choose','reply':'Хорошо.','items':[{'code':'D05','quantity':1,'modifiers':[],'evidence':'Латте'}]})
        op=self.op(m);op.handle(C,'Латте')
        op.understanding='legacy';op.handle(C,'/cart')
        op.understanding='llm';op.handle(C,'Латте')
        self.assertEqual(sum(x['quantity'] for x in op.store.get_session(C)['cart']),2)

    def test_offline_core_flow_price_pickup_order_cancel(self):
        op=self.op(Model(error=True))
        result=op.handle(C,'Сколько стоят пять латте?')
        self.assertIn('1550',result['text'].replace(' ',''))
        op.handle(C,'Хочу латте')
        op.handle(C,'Добавьте кокосовый и карамельный сироп')
        self.assertEqual(op.total(op.store.get_session(C)['cart']),370)
        op.handle(C,'Заберу через час');op.handle(C,'Оформите заказ');op.handle(C,'Да')
        self.assertEqual(len(op.store.list_orders(C)),1)
        op.handle(C,'Отмените мой заказ');op.handle(C,'Да, отмените')
        self.assertEqual(op.store.list_orders(C)[0]['status'],'cancelled')

    def test_offline_objection_and_vague_coffee_cannot_purchase(self):
        op=self.op(Model(error=True))
        for text in ['Кофя','А с чего вы взяли, что я хочу двойной эспрессо?','Латте не буду','Может быть латте, не знаю']:
            result=op.handle(C,text)
            self.assertEqual(op.store.get_session(C)['cart'],[])
            self.assertNotIn('Добавлено',result['text'])
            self.assertNotIn('offer',op.store.get_session(C))

    def test_question_cannot_prepare_hidden_checkout_when_offline(self):
        op=self.op(Model(error=True));op.handle(C,'/add D05')
        op.handle(C,'А если оформить заказ?')
        self.assertEqual(op.store.list_orders(C),[])

    def test_two_customers_never_share_history(self):
        m=Model();op=self.op(m)
        op.handle(C,'Секретное пожелание первого клиента')
        op.handle('telegram:1234567890:456','Здравствуйте')
        self.assertNotIn('Секретное пожелание первого клиента',str(m.calls[-1]))

    def test_refusal_revokes_offer_before_stray_yes(self):
        m=Model({'act':'question','reply':'Могу предложить латте.','offer':[{'code':'D05','quantity':1,'modifiers':[],'evidence':'Латте'}]})
        op=self.op(m);op.handle(C,'Латте вкусный?')
        m.value={'act':'decline','reply':'Хорошо, не добавляю.'}
        op.handle(C,'Не хочу латте');op.handle(C,'Да')
        self.assertEqual(op.store.get_session(C)['cart'],[])

    def test_new_question_revokes_old_order_button(self):
        op=self.op();op.handle(C,'/add D05');quote=op.handle(C,'/checkout')
        data=quote['reply_markup']['inline_keyboard'][0][0]['callback_data']
        op.handle(C,'А вы давно открылись?');op.handle_callback(C,data)
        self.assertEqual(op.store.list_orders(C),[])

    def test_promised_specific_photo_is_actually_attached(self):
        op=self.op(Model({'act':'question','reply':'Вот фото флэт уайта.'}))
        result=op.handle(C,'Покажите фото флэт уайта')
        self.assertEqual(result['photo_ids'],['D06'])
        self.assertEqual(op.store.get_session(C)['cart'],[])

    def test_identity_does_not_depend_on_model_self_description(self):
        op=self.op(Model({'act':'question','reply':'Да, я живая хозяйка кафе.'}))
        result=op.handle(C,'Вы живой сотрудник или бот?')
        self.assertIn('автоматический',result['text'])
        self.assertNotIn('живая хозяйка',result['text'])

    def test_delivery_memory_contains_only_acknowledged_reply_and_photo_failure_notice(self):
        op=self.op(Model({'act':'question','reply':'Вот фото флэт уайта.','photo_codes':['D06']}))
        class HTTP:
            calls=0
            def request(self,method,params,files=None):
                self.calls+=1
                if method=='getMe':return {'id':1234567890,'is_bot':True,'username':'example_coffee_bot'}
                if method=='getWebhookInfo':return {'url':''}
                if method=='sendPhoto':raise TelegramError('sendPhoto',code=400,uncertain=False)
                return {'message_id':self.calls}
        with patch.dict(os.environ,{'KOFE_EXPECTED_BOT_ID':'1234567890','KOFE_EXPECTED_BOT_USERNAME':'example_coffee_bot'}):
            adapter=Adapter(op,HTTP(),Path(self.tmp.name)/'journal.sqlite',ROOT)
            try:
                adapter.startup()
                update={'update_id':1,'message':{'message_id':1,'chat':{'id':123,'type':'private'},'from':{'id':123,'is_bot':False},'text':'Покажите фото флэт уайта'}}
                self.assertEqual(adapter.process(update),'partial')
                history=op.store.get_session(C)['history']
                self.assertEqual([x['role'] for x in history],['user','assistant'])
                self.assertIn('Фото сейчас не загрузилось',history[-1]['content'])
                self.assertEqual(adapter.process(update),'duplicate')
                self.assertEqual(op.store.get_session(C)['history'],history)
            finally:adapter.journal.close()

    def test_uncertain_reply_is_not_recorded_as_seen(self):
        op=self.op(Model())
        class HTTP:
            def request(self,method,params,files=None):
                if method=='getMe':return {'id':1234567890,'is_bot':True,'username':'example_coffee_bot'}
                if method=='getWebhookInfo':return {'url':''}
                raise TelegramError('sendMessage',uncertain=True)
        with patch.dict(os.environ,{'KOFE_EXPECTED_BOT_ID':'1234567890','KOFE_EXPECTED_BOT_USERNAME':'example_coffee_bot'}):
            adapter=Adapter(op,HTTP(),Path(self.tmp.name)/'journal2.sqlite',ROOT)
            try:
                adapter.startup()
                update={'update_id':1,'message':{'message_id':1,'chat':{'id':123,'type':'private'},'from':{'id':123,'is_bot':False},'text':'Здравствуйте'}}
                self.assertEqual(adapter.process(update),'uncertain')
                self.assertEqual([x['role'] for x in op.store.get_session(C)['history']],['user'])
            finally:adapter.journal.close()

    def test_group_price_binds_followup_to_the_actual_shown_five_cups(self):
        m=Model({'act':'question','reply':'Посчитаю по одному каждому.',
                 'estimate':[{'code':'D05','quantity':5,'modifiers':[],'evidence':'пять латте'}]})
        op=self.op(m);result=op.handle(C,'Сколько пять латте?')
        self.assertIn('1550',result['text'])
        self.assertEqual(op.store.get_session(C)['cart'],[])
        op.handle(C,'Да, добавьте')
        self.assertEqual(op.store.get_session(C)['cart'][0]['quantity'],5)
        self.assertEqual(op.store.list_orders(C),[])

    def test_vague_recommendation_asks_one_preference_without_selecting_for_customer(self):
        op=self.op(Model({'act':'question','reply':'Могу предложить латте: в нём много молока.'}))
        result=op.handle(C,'Мне что-нибудь мягкое, без горечи')
        self.assertIn('?',result['text'])
        self.assertEqual(op.store.get_session(C)['cart'],[])
        self.assertNotIn('offer',op.store.get_session(C))

    def test_unknown_slash_is_not_an_escape_into_old_model_actions(self):
        m=Model({'reply':'Добавила латте.','cart_action':{'kind':'add','items':[{'code':'D05','quantity':1,'modifiers':[]}]}})
        op=self.op(m)
        for text in ['/почему вы добавили латте','/checkout А с чего вы взяли что я хочу латте?','/remove это не мой выбор']:
            op.handle(C,text)
        self.assertEqual(m.calls,[])
        self.assertEqual(op.store.get_session(C)['cart'],[])
        self.assertEqual(op.store.list_orders(C),[])

    def test_crash_before_quote_delivery_cannot_authorize_stray_yes_after_restart(self):
        class HTTP:
            calls=0
            def request(self,method,params,files=None):
                self.calls+=1
                if method=='getMe':return {'id':1234567890,'is_bot':True,'username':'example_coffee_bot'}
                if method=='getWebhookInfo':return {'url':''}
                return {'message_id':self.calls}
        def update(number,text):
            return {'update_id':number,'message':{'message_id':number,'chat':{'id':123,'type':'private'},'from':{'id':123,'is_bot':False},'text':text}}
        op=self.op();path=Path(self.tmp.name)/'crash-journal.sqlite'
        with patch.dict(os.environ,{'KOFE_EXPECTED_BOT_ID':'1234567890','KOFE_EXPECTED_BOT_USERNAME':'example_coffee_bot'}):
            adapter=Adapter(op,HTTP(),path,ROOT);adapter.startup()
            self.assertEqual(adapter.process(update(1,'/add D05')),'sent')
            self.assertTrue(adapter.journal.claim(2,123))
            adapter.journal.audit.begin(2,123,'Оформите заказ',message_id=2)
            quote=op._cart(C,quote=True)
            old=quote['reply_markup']['inline_keyboard'][0][0]['callback_data']
            # Simulated process loss: prepared business quote, no send receipt.
            adapter.journal.close();op.close()
            reopened=Operator(ROOT/'data/paradnaya.json',Path(self.tmp.name)/'0.sqlite',llm=Model(),staff_ids=[])
            reopened.understanding='llm';self.ops.append(reopened)
            adapter=Adapter(reopened,HTTP(),path,ROOT)
            try:
                adapter.startup()
                self.assertEqual(adapter.process(update(3,'Да')),'sent')
                self.assertEqual(reopened.store.list_orders(C),[])
                self.assertIsNone(reopened.store.get_session(C)['quote_key'])
                callback={'update_id':4,'callback_query':{'id':'old','data':old,'from':{'id':123,'is_bot':False},'message':{'message_id':2,'chat':{'id':123,'type':'private'},'from':{'id':1234567890,'is_bot':True}}}}
                adapter.process(callback)
                self.assertEqual(reopened.store.list_orders(C),[])
                adapter.process(update(5,'/checkout'));adapter.process(update(6,'Да'))
                self.assertEqual(len(reopened.store.list_orders(C)),1)
            finally:adapter.journal.close()


if __name__ == '__main__':unittest.main()
