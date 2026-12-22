"""/start keeps an unfinished basket visible, never clears it silently (no network)."""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo
from core.paradnaya import Operator
from core.telegram import Adapter, validated_keyboard

ROOT = Path(__file__).resolve().parents[1]
BOT = 1234567890
MSK = ZoneInfo('Europe/Moscow')


class HTTP:
    def __init__(self):self.calls=[]
    def request(self, method, params, files=None):
        self.calls.append((method,copy.deepcopy(params)))
        if method=='getMe':return {'id':BOT,'is_bot':True,'username':'example_coffee_bot'}
        if method=='getWebhookInfo':return {'url':''}
        return {'message_id':len(self.calls)}


class StartWithCartTests(unittest.TestCase):
    ENV={}
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name);self.http=HTTP();self.uid=0
        self.env=patch.dict('os.environ',{'KOFE_EXPECTED_BOT_ID':str(BOT),'KOFE_EXPECTED_BOT_USERNAME':'example_coffee_bot',**self.ENV})
        self.env.start();self.addCleanup(self.env.stop)
        self.live=Operator(ROOT/'data/paradnaya.json',self.path/'live.sqlite',llm=False,staff_ids=[])
        self.test=Operator(ROOT/'data/paradnaya.json',self.path/'test.sqlite',llm=False,staff_ids=[])
        self.addCleanup(self.live.close);self.addCleanup(self.test.close)
        self.ad=Adapter(self.live,self.http,self.path/'journal.sqlite',ROOT,test_operator=self.test)
        self.addCleanup(self.ad.journal.close);self.ad.startup()

    def customer(self,chat=123):return f'telegram:{BOT}:{chat}'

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

    def fill_cart(self,pickup=None,chat=123):
        """Regression cases."""
        for code in ('D05','D01','D11','D16','D10'):
            self.say('/add '+code,chat=chat)
        state=self.live.store.get_session(self.customer(chat))
        if pickup is not None:
            state['requested_pickup_at']=pickup.isoformat()
            self.live.store.save_session(self.customer(chat),state,expected_version=state['version'])
        state=self.live.store.get_session(self.customer(chat))
        self.assertEqual(sum(x['quantity'] for x in state['cart']),5)
        return state

    def cart(self,chat=123):return self.live.store.get_session(self.customer(chat))['cart']
    def total(self,chat=123):return sum(x['unit_price_rub']*x['quantity'] for x in self.cart(chat))
    def orders(self):return self.live.store.db.execute('select count(*) from cafe_orders').fetchone()[0]

    def notice_buttons(self,reply):
        rows=reply['reply_markup']['inline_keyboard']
        row=next(r for r in rows if [b['text'] for b in r]==['Продолжить','Начать заново'])
        return row[0]['callback_data'],row[1]['callback_data']

    def test_start_with_saved_cart_reports_it_without_clearing(self):
        pickup=(datetime.now(timezone.utc)+timedelta(hours=2)).replace(second=0,microsecond=0)
        self.fill_cart(pickup);before=copy.deepcopy(self.cart());total=self.total()
        reply=self.say('/start')
        local=pickup.astimezone(MSK)
        self.assertIn(f'5 напитков на {total} ₽',reply['text'])
        self.assertIn('к '+local.strftime('%H:%M'),reply['text'])
        self.assertIn('Продолжить или начать заново?',reply['text'])
        self.assertIn('ещё не отправлен',reply['text'])
        # The existing mode choice stays first; the notice adds exactly one row.
        rows=reply['reply_markup']['inline_keyboard']
        self.assertEqual([b['text'] for b in rows[0]],['Заказать','Сценарий'])
        resume,restart=self.notice_buttons(reply)
        self.assertRegex(resume,r'^mode:resume:[0-9a-f]{16}$');self.assertRegex(restart,r'^mode:restart:[0-9a-f]{16}$')
        self.assertEqual(validated_keyboard(reply['reply_markup']),reply['reply_markup'])
        self.assertEqual(self.cart(),before);self.assertEqual(self.orders(),0)
        # Private tokens never enter the audit action log.
        from core.dialogue_audit import callback_action
        self.assertEqual(callback_action(restart),'mode:restart')

    def test_expired_pickup_is_not_confirmed_as_current(self):
        self.fill_cart(datetime.now(timezone.utc)-timedelta(hours=3))
        reply=self.say('/start')
        if self.live._verified():
            # verified only: no «самовывоз» without takeaway words.
            self.assertIn('указанное время устарело — укажите новое',reply['text'])
            self.assertNotIn('самовывоз',reply['text'].casefold())
        else:
            self.assertIn('время самовывоза устарело — укажите новое',reply['text'])
            self.assertNotIn('самовывоз к',reply['text'])
        self.assertIsNone(self.live.store.get_session(self.customer()).get('requested_pickup_at'))
        self.assertEqual(len(self.cart()),5)

    def test_pickup_on_another_day_shows_date(self):
        pickup=datetime.now(timezone.utc)+timedelta(days=1,hours=1)
        self.fill_cart(pickup)
        reply=self.say('/start')
        # verified says «приготовим», the code rollback «самовывоз».
        word='приготовим ' if self.live._verified() else 'самовывоз '
        self.assertIn(word+pickup.astimezone(MSK).strftime('%d.%m к %H:%M'),reply['text'])

    def test_empty_cart_start_has_no_notice(self):
        reply=self.say('/start')
        self.assertEqual(len(reply['reply_markup']['inline_keyboard']),1)
        self.assertNotIn('корзина',reply['text'])

    def test_continue_shows_same_cart_once(self):
        self.fill_cart();before=copy.deepcopy(self.cart())
        resume,_=self.notice_buttons(self.say('/start'))
        reply=self.say(resume,True)
        self.assertIn(f'Итого: {self.total()} ₽',reply['text'])
        self.assertEqual(self.cart(),before);self.assertEqual(self.ad.modes.mode(123),'order')
        # Cart buttons are scoped to order mode like any other live reply.
        self.assertTrue(all(b['callback_data'].startswith('m:o:p:')
                            for r in reply['reply_markup']['inline_keyboard'] for b in r))
        again=self.say(resume,True)
        self.assertIn('устарела',again['text']);self.assertEqual(self.cart(),before)

    def test_start_over_clears_only_on_press_and_only_once(self):
        self.fill_cart(datetime.now(timezone.utc)+timedelta(hours=1))
        _,restart=self.notice_buttons(self.say('/start'))
        self.assertEqual(len(self.cart()),5)  # no auto-clear before the press
        reply=self.say(restart,True)
        self.assertIn('Корзина очищена',reply['text']);self.assertIn('Что вам приготовить',reply['text'])
        self.assertEqual(self.cart(),[])
        self.assertIsNone(self.live.store.get_session(self.customer()).get('requested_pickup_at'))
        # A new basket is not cleared by replaying the old button.
        self.say('/add D05')
        again=self.say(restart,True)
        self.assertIn('устарела',again['text']);self.assertEqual(len(self.cart()),1)
        self.assertEqual(self.orders(),0)

    def test_button_from_older_start_is_stale(self):
        self.fill_cart()
        _,old=self.notice_buttons(self.say('/start'))
        resume,new=self.notice_buttons(self.say('/start'))
        self.assertNotEqual(old,new)
        reply=self.say(old,True)
        self.assertIn('устарела',reply['text']);self.assertEqual(len(self.cart()),5)
        self.assertIn('Корзина очищена',self.say(new,True)['text']);self.assertEqual(self.cart(),[])

    def test_cart_change_after_notice_makes_restart_stale(self):
        self.fill_cart()
        _,restart=self.notice_buttons(self.say('/start'))
        self.say('mode:order',True)  # explicit new order conversation issues a fresh notice
        self.say('/add D05')
        reply=self.say(restart,True)
        self.assertIn('устарела',reply['text']);self.assertEqual(sum(x['quantity'] for x in self.cart()),6)

    def test_explicit_new_order_conversation_repeats_notice(self):
        self.fill_cart()
        self.say('/start')
        reply=self.say('mode:order',True)
        self.assertIn('Что вам приготовить',reply['text']);self.assertIn('5 напитков',reply['text'])
        resume,restart=self.notice_buttons(reply)
        self.assertIn('Корзина очищена',self.say(restart,True)['text']);self.assertEqual(self.cart(),[])

    def test_switching_to_test_mode_invalidates_notice_and_keeps_live_cart(self):
        self.fill_cart()
        resume,restart=self.notice_buttons(self.say('/start'))
        self.say('mode:test',True)
        reply=self.say(restart,True)
        self.assertIn('устарела',reply['text']);self.assertEqual(len(self.cart()),5)
        self.assertEqual(self.ad.modes.mode(123),'test')

    def test_notice_from_test_mode_start_returns_to_order(self):
        self.fill_cart()
        self.say('mode:test',True)
        reply=self.say('/start')
        resume,_=self.notice_buttons(reply)
        cart=self.say(resume,True)
        self.assertEqual(self.ad.modes.mode(123),'order');self.assertIn('Итого:',cart['text'])
        self.assertNotIn('Сценарий',cart['text']);self.assertEqual(len(self.cart()),5)

    def test_other_chat_cannot_use_notice_buttons(self):
        self.fill_cart();self.fill_cart(chat=456)
        resume,restart=self.notice_buttons(self.say('/start'))
        self.say('/start',chat=456)
        reply=self.say(restart,True,chat=456)
        self.assertIn('устарела',reply['text'])
        self.assertEqual(len(self.cart(123)),5);self.assertEqual(len(self.cart(456)),5)
        self.assertIn('Корзина очищена',self.say(restart,True)['text'])
        self.assertEqual(self.cart(123),[]);self.assertEqual(len(self.cart(456)),5)

    def test_forged_notice_callback_does_nothing(self):
        self.fill_cart();self.say('/start')
        for forged in ('mode:restart:0123456789abcdef','mode:restart:','mode:restart:XYZ'):
            reply=self.say(forged,True)
            self.assertNotIn('Корзина очищена',reply['text'])
        self.assertEqual(len(self.cart()),5)

    def test_old_confirm_after_start_is_stale_and_no_duplicate_order(self):
        self.fill_cart()
        quote=self.say('m:o:p:checkout',True)
        confirm=next(b['callback_data'] for r in quote['reply_markup']['inline_keyboard'] for b in r
                     if b['callback_data'].startswith('m:o:p:confirm:'))
        resume,_=self.notice_buttons(self.say('/start'))
        self.say(confirm,True)
        self.assertEqual(self.orders(),0);self.assertEqual(len(self.cart()),5)
        self.say(resume,True)
        quote=self.say('m:o:p:checkout',True)
        fresh=next(b['callback_data'] for r in quote['reply_markup']['inline_keyboard'] for b in r
                   if b['callback_data'].startswith('m:o:p:confirm:'))
        self.assertNotEqual(fresh,confirm)
        self.say(fresh,True);self.assertEqual(self.orders(),1)
        self.say(fresh,True);self.say(confirm,True);self.assertEqual(self.orders(),1)
        # After the order the basket is empty: /start has nothing to report.
        reply=self.say('/start')
        self.assertEqual(len(reply['reply_markup']['inline_keyboard']),1)

    def needs_memory(self):
        if self.live.understanding=='legacy':self.skipTest('legacy understanding keeps no conversational memory')

    def test_notice_is_delivered_speech_in_new_conversation_only(self):
        self.needs_memory();self.fill_cart()
        self.say('/start')
        state=self.live.store.get_session(self.customer())
        history=state['history'][state.get('conversation_boundary',0):]
        self.assertEqual([x['role'] for x in history],['user','assistant'])
        self.assertIn('Продолжить или начать заново?',history[-1]['content'])

    def test_unknown_delivery_of_notice_does_not_enter_memory_or_clear(self):
        self.fill_cart()
        original=self.http.request
        def fail(method,params,files=None):
            if method=='sendMessage':raise OSError('network down')
            return original(method,params,files)
        self.http.request=fail
        self.uid+=1
        msg={'message_id':self.uid,'chat':{'id':123,'type':'private'},'from':{'id':123,'is_bot':False},'text':'/start'}
        self.assertNotEqual(self.ad.process({'update_id':self.uid,'message':msg}),'sent')
        self.http.request=original
        state=self.live.store.get_session(self.customer())
        history=state['history'][state.get('conversation_boundary',0):]
        self.assertFalse(any('Продолжить или начать заново' in x['content'] for x in history))
        self.assertEqual(len(self.cart()),5)


class ObserveStartWithCartTests(StartWithCartTests):
    """Production configuration: llm understanding with observe semantic guards."""
    ENV={'KOFE_UNDERSTANDING':'llm','KOFE_SEMANTIC_GUARDS':'observe'}


if __name__=='__main__':
    unittest.main()
