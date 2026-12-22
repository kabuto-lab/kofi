"""Start buttons, generated dialogue and physical order isolation (no network)."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from core.paradnaya import Operator
from core.telegram import Adapter

ROOT = Path(__file__).resolve().parents[1]
BOT = 1234567890

class HTTP:
    def __init__(self):self.calls=[]
    def request(self, method, params, files=None):
        self.calls.append((method,copy.deepcopy(params)))
        if method=='getMe':return {'id':BOT,'is_bot':True,'username':'example_coffee_bot'}
        if method=='getWebhookInfo':return {'url':''}
        return {'message_id':len(self.calls)}

class Client:
    def __init__(self):self.calls=[]
    def complete(self,messages):
        self.calls.append(messages)
        return {'reply':('Латте с кокосовым и карамельным сиропами, пожалуйста' if len(self.calls)==1 else
                         'Кофе остыл! Можно подогреть?' if len(self.calls)==2 else 'А корзина где?')}

class ModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name);self.http=HTTP();self.uid=0
        self.env=patch.dict('os.environ',{'KOFE_EXPECTED_BOT_ID':str(BOT),'KOFE_EXPECTED_BOT_USERNAME':'example_coffee_bot'})
        self.env.start();self.addCleanup(self.env.stop)
        self.live=Operator(ROOT/'data/paradnaya.json',self.path/'live.sqlite',llm=False,staff_ids=[])
        self.test=Operator(ROOT/'data/paradnaya.json',self.path/'test.sqlite',llm=False,staff_ids=[])
        self.addCleanup(self.live.close);self.addCleanup(self.test.close)
        self.ad=Adapter(self.live,self.http,self.path/'journal.sqlite',ROOT,test_operator=self.test)
        self.addCleanup(self.ad.journal.close);self.ad.startup();self.client=Client();self.ad.modes.client_model=self.client
    def say(self,value,callback=False,chat=123):
        self.uid+=1
        msg={'message_id':self.uid,'chat':{'id':chat,'type':'private'},'from':{'id':chat,'is_bot':False},'text':value}
        update={'update_id':self.uid,'message':msg}
        if callback:
            msg['from']={'id':BOT,'is_bot':True}
            update={'update_id':self.uid,'callback_query':{'id':str(self.uid),'from':{'id':chat,'is_bot':False},'message':msg,'data':value}}
        self.assertEqual(self.ad.process(update),'sent')
        self.assertEqual(self.ad.process(copy.deepcopy(update)),'duplicate')
        return [p for m,p in self.http.calls if m=='sendMessage'][-1]
    def test_exact_start_and_two_client_buttons(self):
        reply=self.say('/start');buttons=reply['reply_markup']['inline_keyboard'][0]
        self.assertEqual([x['text'] for x in buttons],['Заказать','Сценарий'])
        reply=self.say('mode:test',True)
        self.assertEqual(reply['text'],'Выберите сценарий:')
        # both old clients are catalogue scenarios (data/scenarios.ru.json).
        shown=[x for row in reply['reply_markup']['inline_keyboard']+self.say('demo:page:1',True)['reply_markup']['inline_keyboard'] for x in row]
        self.assertEqual([x['text'] for x in shown if x['callback_data'] in {'demo:s:good','demo:s:angry'}],['Хороший клиент','Злой клиент'])
    def test_good_client_starts_its_scenario_without_placeholder(self):
        self.say('mode:test',True);reply=self.say('demo:good',True)
        self.assertNotIn('Пока не придумали',reply['text']);self.assertIn('Хороший клиент',reply['text'])
        self.assertEqual(len(self.client.calls),1)
    def test_order_button_accepts_order_in_conversation_without_menu_or_start_loop(self):
        self.say('/start');reply=self.say('mode:order',True)
        self.assertIn('Что вам приготовить',reply['text']);self.assertNotIn('D01.',reply['text'])
        self.assertNotIn('отправьте /start',reply['text']);self.assertNotIn('reply_markup',reply)
        reply=self.say('Латте, пожалуйста');self.assertIn('310',reply['text'])
        self.assertEqual(self.live.store.get_session(f'telegram:{BOT}:123')['cart'][0]['code'],'D05')
    def test_nemotron_questions_actual_hostess_and_journal_are_isolated(self):
        self.say('mode:test',True);reply=self.say('demo:angry',True)
        question=reply['reply_markup']['inline_keyboard'][0][0]
        self.assertIn('Латте с кокосовым',reply['text']);self.assertEqual(question['text'],'Отправить');self.assertEqual(len(self.client.calls),1)
        self.assertEqual(self.test.store.db.execute('select count(*) from cafe_orders').fetchone()[0],0)
        reply=self.say(question['callback_data'],True)
        self.assertIn('Клиент:',reply['text']);self.assertIn('Хозяйка кафе:',reply['text']);self.assertIn('370',reply['text'])
        self.assertEqual(len(self.client.calls),2);self.assertIn('370',self.client.calls[1][1]['content'])
        self.assertEqual(self.live.store.db.execute('select count(*) from cafe_orders').fetchone()[0],0)
        self.assertEqual(self.live.store.get_session(f'telegram:{BOT}:123')['cart'],[])
        row=self.ad.journal.audit.read(123)[-1]
        self.assertEqual(row['state_after']['dialogue_mode'],'test');self.assertEqual(row['state_after']['total_rub'],370)
        self.assertEqual(row['intended']['trace']['client'],'angry')
        self.say(question['callback_data'],True)
        self.assertEqual(len(self.client.calls),2)
        self.assertIn('уже использована',[p for m,p in self.http.calls if m=='sendMessage'][-1]['text'])
    def test_test_choice_cannot_run_in_live_mode_or_other_chat(self):
        self.say('mode:test',True,123);self.say('demo:angry',True,456)
        self.assertEqual(self.client.calls,[]);self.assertEqual(self.ad.modes.mode(456),'order')
    def test_mode_survives_reopen_and_other_mode_callback_cannot_mutate(self):
        self.say('mode:test',True)
        self.assertEqual(self.ad.modes.mode(123),'test')
        reply=self.say('m:o:p:checkout',True)
        self.assertIn('другому режиму',reply['text']);self.assertEqual(self.test.store.list_orders(f'telegram:{BOT}:123'),[])
    def test_scoped_audit_action_does_not_keep_token(self):
        from core.dialogue_audit import callback_action
        self.assertEqual(callback_action('m:t:p:confirm:private-token'),'m:t:p:confirm')
