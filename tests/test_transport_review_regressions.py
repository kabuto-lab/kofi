"""Offline delivery certainty and mode transitions, with temporary SQLite only."""
import copy
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.paradnaya import Operator
from core.telegram import Adapter, TelegramError, TelegramHTTP


ROOT = Path(__file__).resolve().parents[1]
BOT = 1234567890


class HTTP:
    def __init__(self):
        self.calls = []
        self.failures = {}
        self.send_count = 0

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params)))
        if method == 'getMe':
            return {'id': BOT, 'is_bot': True, 'username': 'example_coffee_bot'}
        if method == 'getWebhookInfo':
            return {'url': ''}
        if method.startswith('send'):
            self.send_count += 1
            failure = self.failures.get(self.send_count)
            if isinstance(failure, Exception):
                raise failure
            if failure == 'invalid_receipt':
                return {}
        return {'message_id': len(self.calls)}


class StubOperator:
    catalog = SimpleNamespace(photos={})

    def handle(self, *args):
        return {'mode': 'stub', 'text': 'я' * 5000, 'photo_ids': []}


class DeliveryRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.http = HTTP()
        self.environment = patch.dict('os.environ', {
            'KOFE_EXPECTED_BOT_ID': str(BOT),
            'KOFE_EXPECTED_BOT_USERNAME': 'example_coffee_bot'})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.adapter = Adapter(StubOperator(), self.http, self.path / 'journal.sqlite', ROOT)
        self.addCleanup(self.adapter.journal.close)
        self.adapter.startup()

    @staticmethod
    def incoming():
        return {'update_id': 1, 'message': {'message_id': 1,
                'chat': {'id': 123, 'type': 'private'},
                'from': {'id': 123, 'is_bot': False}, 'text': 'test'}}

    def test_explicit_second_chunk_rejection_is_known_partial_without_replay(self):
        self.http.failures[2] = TelegramError('sendMessage', 400, False)
        self.assertEqual(self.adapter.process(self.incoming()), 'partial')
        row = self.adapter.journal.audit.read(123)[0]
        self.assertEqual(row['status'], 'partial')
        self.assertEqual(len(row['delivered']), 1)
        self.assertEqual(len(row['attempted']), 2)
        self.assertEqual(self.adapter.journal.db.execute('SELECT state FROM updates').fetchone()[0], 'failed')
        self.assertEqual(self.adapter.process(self.incoming()), 'duplicate')
        self.assertEqual(self.http.send_count, 2)

    def test_unknown_second_chunk_stays_unknown_without_replay(self):
        self.http.failures[2] = TelegramError('sendMessage', uncertain=True)
        self.assertEqual(self.adapter.process(self.incoming()), 'uncertain')
        self.assertEqual(self.adapter.journal.audit.read(123)[0]['status'], 'uncertain')
        self.assertEqual(self.adapter.process(self.incoming()), 'duplicate')
        self.assertEqual(self.http.send_count, 2)

    def photo_reply(self):
        operator = Operator(ROOT / 'data/paradnaya.json', self.path / 'orders.sqlite', llm=False, staff_ids=[])
        self.addCleanup(operator.close)
        self.adapter.operator = operator
        value = self.incoming()
        value['message']['text'] = 'Покажи фото латте'
        return value

    def test_photo_rejection_and_known_notice_rejection_are_partial(self):
        self.http.failures[2] = TelegramError('sendPhoto', 400, False)
        self.http.failures[3] = TelegramError('sendMessage', 403, False)
        self.assertEqual(self.adapter.process(self.photo_reply()), 'partial')
        self.assertEqual(self.adapter.journal.audit.read(123)[0]['status'], 'partial')

    def test_unknown_notice_after_known_photo_rejection_stays_unknown(self):
        self.http.failures[2] = TelegramError('sendPhoto', 400, False)
        self.http.failures[3] = TelegramError('sendMessage', uncertain=True)
        self.assertEqual(self.adapter.process(self.photo_reply()), 'uncertain')
        self.assertEqual(self.adapter.journal.audit.read(123)[0]['status'], 'uncertain')

    def test_invalid_notice_receipt_after_known_photo_rejection_is_unknown(self):
        self.http.failures[2] = TelegramError('sendPhoto', 400, False)
        self.http.failures[3] = 'invalid_receipt'
        self.assertEqual(self.adapter.process(self.photo_reply()), 'uncertain')
        self.assertEqual(self.adapter.journal.audit.read(123)[0]['status'], 'uncertain')

    def test_api_timeout_has_same_uncertainty_as_http_timeout(self):
        client = TelegramHTTP('123456:' + 'x' * 32)
        client._opener = SimpleNamespace(open=lambda *a, **k: io.BytesIO(
            json.dumps({'ok': False, 'error_code': 408}).encode()))
        with self.assertRaises(TelegramError) as caught:
            client.request('sendMessage', {'chat_id': 123, 'text': 'test'})
        self.assertTrue(caught.exception.uncertain)


class ModeResetRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.live = Operator(ROOT / 'data/paradnaya.json', self.path / 'live.sqlite', llm=False, staff_ids=[])
        self.sandbox = Operator(ROOT / 'data/paradnaya.json', self.path / 'test.sqlite', llm=False, staff_ids=[])
        self.addCleanup(self.live.close)
        self.addCleanup(self.sandbox.close)
        self.http = HTTP()
        self.adapter = Adapter(self.live, self.http, self.path / 'journal.sqlite', ROOT,
                               test_operator=self.sandbox)
        self.addCleanup(self.adapter.journal.close)
        self.environment = patch.dict('os.environ', {
            'KOFE_EXPECTED_BOT_ID': str(BOT), 'KOFE_EXPECTED_BOT_USERNAME': 'example_coffee_bot'})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.adapter.startup()
        self.customer = f'telegram:{BOT}:123'
        self.update_id = 0

    def say(self, value, callback=False):
        self.update_id += 1
        message = {'message_id': self.update_id, 'chat': {'id': 123, 'type': 'private'},
                   'from': {'id': 123, 'is_bot': False}, 'text': value}
        update = {'update_id': self.update_id, 'message': message}
        if callback:
            message['from'] = {'id': BOT, 'is_bot': True}
            update = {'update_id': self.update_id, 'callback_query': {
                'id': str(self.update_id), 'from': {'id': 123, 'is_bot': False},
                'message': message, 'data': value}}
        self.assertEqual(self.adapter.process(update), 'sent')
        return [params for method, params in self.http.calls if method == 'sendMessage'][-1]

    def test_start_rejects_old_demo_question_and_preserves_its_cart(self):
        class Client:
            def __init__(self):
                self.questions = iter(['Латте, пожалуйста', 'Оформите заказ', 'Да, оформляйте'])

            def complete(self, messages):
                return {'reply': next(self.questions)}

        self.adapter.modes.client_model = Client()
        self.say('mode:test', True)
        reply = self.say('demo:angry', True)
        for _ in range(2):
            reply = self.say(reply['reply_markup']['inline_keyboard'][0][0]['callback_data'], True)
        stale = reply['reply_markup']['inline_keyboard'][0][0]['callback_data']
        demo_customer = self.adapter.modes.context(123)['customer']
        self.assertEqual(self.sandbox.store.get_session(demo_customer)['last_action'], 'quote')
        self.say('/start')
        reply = self.say(stale, True)
        self.assertIn('уже использована', reply['text'])
        self.assertEqual(self.sandbox.store.list_orders(demo_customer), [])
        state = self.sandbox.store.get_session(demo_customer)
        self.assertEqual(state['cart'][0]['code'], 'D05')
        self.assertIsNone(state['quote_key'])

    def test_mode_choices_do_not_append_undisplayed_start_replies(self):
        self.say('Латте, пожалуйста')
        original = self.live.store.get_session(self.customer)
        self.say('/start')
        self.say('mode:order', True)
        self.say('mode:order', True)
        state = self.live.store.get_session(self.customer)
        self.assertEqual(state['history'], original['history'])
        self.assertEqual(state['cart'], original['cart'])

    def test_mode_switch_invalidates_old_live_confirmation_without_deleting_cart(self):
        self.say('Латте, пожалуйста')
        reply = self.say('Оформите заказ')
        stale = reply['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.say('mode:test', True)
        self.say('mode:order', True)
        self.say(stale, True)
        self.assertEqual(self.live.store.list_orders(self.customer), [])
        self.assertEqual(len(self.live.store.get_session(self.customer)['cart']), 1)

    def test_start_revokes_old_order_cancel_button_but_fresh_cancel_works(self):
        self.say('Латте, пожалуйста')
        self.say('Оформите заказ')
        self.say('Да')
        number = self.live.store.list_orders(self.customer)[0]['id']
        reply = self.say('Отмените заказ')
        stale = reply['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.say('/start')
        self.say(stale, True)
        self.assertEqual(self.live.store.get_order(self.customer, number)['status'], 'pending')
        self.say('Отмените заказ')
        self.say('Да, отмените')
        self.assertEqual(self.live.store.get_order(self.customer, number)['status'], 'cancelled')

    def test_mode_switch_revokes_old_booking_cancel_button_but_fresh_cancel_works(self):
        self.say('Забронируйте столик завтра в 18:30 на 2')
        self.say('Да')
        number = self.live.store.list_bookings(self.customer)[0]['id']
        reply = self.say('Отмените заявку на столик')
        stale = reply['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.say('mode:test', True)
        self.say('mode:order', True)
        self.say(stale, True)
        self.assertEqual(self.live.store.get_booking(self.customer, number)['status'], 'pending')
        self.say('Отмените заявку на столик')
        self.say('Да, отмените')
        self.assertEqual(self.live.store.get_booking(self.customer, number)['status'], 'cancelled')


if __name__ == '__main__':
    unittest.main()
