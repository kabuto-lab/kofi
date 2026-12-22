"""Telegram "typing…" chat action around the model call.

sendChatAction(action="typing") is started by the first model call of a guest
turn (in parallel with the model) and repeated while the model still works;
every chat action precedes the reply.  It is never a delivery:
no dialogue_audit/journal writes, no effect on ACK/receipt/dedup/offset;
failures are logged and ignored; KOFE_TYPING=off disables it; it does not
depend on KOFE_REPLY_MODE.  Commands, callbacks without a model call and
relayed texts answered by code while consent is open get no typing.

Real Operator + Adapter, fake model and transport, temporary SQLite; no
network and no paid calls.
"""
import contextlib
import copy
import io
import json
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core import telegram
from core.paradnaya import Operator
from core.telegram import RELAYED_NOT_CONSENT, Adapter, TelegramError, TelegramHTTP

ROOT = Path(__file__).resolve().parents[1]
BOT = 1234567890
CHAT = 111
CUSTOMER = f'telegram:{BOT}:{CHAT}'
FRIEND = {'id': 777, 'is_bot': False, 'first_name': 'Друг'}
FORWARD = {'forward_origin': {'type': 'user', 'date': 1, 'sender_user': FRIEND},
           'forward_from': FRIEND, 'forward_date': 1}
TYPING = ('sendChatAction', {'chat_id': CHAT, 'action': 'typing'})
CLEAN_ENV = {'KOFE_UNDERSTANDING': 'llm', 'KOFE_SEMANTIC_GUARDS': 'observe',
             'KOFE_EXPECTED_BOT_ID': '', 'KOFE_EXPECTED_BOT_USERNAME': '',
             'KOFE_TYPING': ''}  # KOFE_REPLY_MODE inherited: gates run both modes


def plan(*ops, **extra):
    value = {'plan_version': 1, 'reply': 'Поняла.', 'operations': list(ops)}
    value.update(extra)
    return value


def add(code='D05', evidence='латте'):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': 1, 'recipe': [], 'evidence': evidence}]}


class Model:
    """Fake model; logs into the shared event log to check call order."""

    def __init__(self, log):
        self.log = log
        self.calls = 0
        self.value = plan()
        self.delay = 0

    def complete(self, messages):
        self.calls += 1
        self.log.append(('model', None))
        if self.delay:
            time.sleep(self.delay)
        return copy.deepcopy(self.value)


class HTTP:
    """Fake Telegram transport that declares sendChatAction like TelegramHTTP."""

    METHODS = TelegramHTTP.METHODS

    def __init__(self, log):
        self.log = log
        self.lock = threading.Lock()
        self.texts = 0
        self.typing_attempts = 0
        self.typing_error = None
        self.typing_fail_from = 1

    def request(self, method, params, files=None):
        assert method in self.METHODS
        with self.lock:
            self.log.append((method, copy.deepcopy(params)))
            if method == 'getMe':
                return {'id': BOT, 'is_bot': True, 'username': 'example_coffee_bot'}
            if method == 'getWebhookInfo':
                return {'url': ''}
            if method == 'sendChatAction':
                self.typing_attempts += 1
                if self.typing_error is not None and self.typing_attempts >= self.typing_fail_from:
                    raise self.typing_error
                return True
            if method == 'sendMessage':
                self.texts += 1
                return {'message_id': 5000 + self.texts}
            return True


class LegacyHTTP:
    """Regression cases."""

    def __init__(self, log):
        self.log = log
        self.texts = 0

    def request(self, method, params, files=None):
        self.log.append((method, copy.deepcopy(params)))
        if method == 'getMe':
            return {'id': BOT, 'is_bot': True}
        if method == 'getWebhookInfo':
            return {'url': ''}
        self.texts += 1
        return {'message_id': 5000 + self.texts}


class Base(unittest.TestCase):
    http_class = HTTP
    test_mode = False

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='kofe-v07-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict('os.environ', CLEAN_ENV)
        env.start()
        self.addCleanup(env.stop)
        self.log = []
        self.model = Model(self.log)
        self.op = Operator(ROOT / 'data/paradnaya.json', self.root / 'state.sqlite', llm=self.model, staff_ids=[])
        self.addCleanup(self.op.close)
        self.sandbox = None
        if self.test_mode:
            self.sandbox = Operator(ROOT / 'data/paradnaya.json', self.root / 'sandbox.sqlite', llm=self.model,
                                    staff_ids=[])
            self.addCleanup(self.sandbox.close)
        self.http = self.http_class(self.log)
        self.adapter = Adapter(self.op, self.http, self.root / 'journal.sqlite', ROOT, test_operator=self.sandbox)
        self.addCleanup(self.adapter.journal.close)
        self.adapter.startup()
        self.uid = 0

    def update(self, text, extra=None):
        self.uid += 1
        message = {'message_id': self.uid, 'chat': {'id': CHAT, 'type': 'private'},
                   'from': {'id': CHAT, 'is_bot': False}, 'date': 1, 'text': text}
        message.update(extra or {})
        return {'update_id': self.uid, 'message': message}

    def callback(self, data):
        self.uid += 1
        return {'update_id': self.uid, 'callback_query': {
            'id': 'q' + str(self.uid), 'from': {'id': CHAT, 'is_bot': False}, 'data': data,
            'message': {'message_id': 1, 'chat': {'id': CHAT, 'type': 'private'},
                        'from': {'id': BOT, 'is_bot': True}, 'text': '…'}}}

    def turn(self, update, value=None, expected='sent'):
        if value is not None:
            self.model.value = value
        start = len(self.log)
        self.assertEqual(self.adapter.process(update), expected)
        return self.log[start:]

    def say(self, text, value=None, extra=None, expected='sent'):
        return self.turn(self.update(text, extra), value, expected)

    @staticmethod
    def methods(events):
        return [name for name, _ in events]

    def assert_typing_before_reply(self, events):
        names = self.methods(events)
        self.assertIn('sendChatAction', names)
        self.assertIn('model', names)
        self.assertIn('sendMessage', names)
        first_send = names.index('sendMessage')
        last_typing = len(names) - 1 - names[::-1].index('sendChatAction')
        self.assertLess(last_typing, first_send, 'every typing precedes the reply')
        self.assertTrue(all(e == TYPING for e in events if e[0] == 'sendChatAction'))
        if 'claim' in names:
            self.assertLess(names.index('claim'), names.index('sendChatAction'), 'typing follows the claim')

    def assert_no_typing(self, events):
        self.assertNotIn('sendChatAction', self.methods(events))

    def assert_model_unwrapped(self):
        self.assertNotIn('complete', vars(self.model), 'model.complete restored after the turn')
        self.assertFalse([t for t in threading.enumerate() if t.name == 'kofe-typing'],
                         'no typing thread outlives the turn')


class OrderModeTyping(Base):
    def test_text_turn_sends_typing_before_model_and_reply(self):
        events = self.say('латте', plan(add()))
        self.assert_typing_before_reply(events)
        self.assertEqual(self.methods(events).count('sendChatAction'), 1)
        self.assert_model_unwrapped()

    def test_typing_follows_update_claim(self):
        # Nothing is sent before the update is journaled and the offset moved.
        original = self.adapter.journal.claim

        def claim(update_id, chat_id):
            claimed = original(update_id, chat_id)
            self.log.append(('claim', self.adapter.journal.offset))
            return claimed
        with patch.object(self.adapter.journal, 'claim', claim):
            events = self.say('латте', plan(add()))
        self.assertEqual(events[0], ('claim', self.uid + 1))
        self.assert_typing_before_reply(events)

    def test_typing_iff_model_called_per_turn(self):
        turns = [('латте', plan(add())), ('а что ещё есть?', plan()),
                 ('хочется латте', {'act': 'choose', 'reply': 'Могу предложить латте.',
                                    'offer': [{'code': 'D05', 'quantity': 1, 'evidence': 'латте'}]}),
                 ('Да', plan()), ('/cart', plan()), ('/id', plan())]
        for text, value in turns:
            with self.subTest(text=text):
                before = self.model.calls
                events = self.say(text, value)
                called = self.model.calls > before
                self.assertEqual('sendChatAction' in self.methods(events), called and not text.startswith('/'))
                if called and not text.startswith('/'):
                    self.assert_typing_before_reply(events)

    def test_command_never_types_even_if_model_is_called(self):
        original = self.op.handle

        def handle(customer, text):
            self.model.complete([])
            return original(customer, text)
        with patch.object(self.op, 'handle', handle):
            for command in ('/id', '/start', '/cart', '  /help'):
                with self.subTest(command=command):
                    events = self.say(command)
                    self.assertIn('model', self.methods(events))
                    self.assert_no_typing(events)

    def test_callback_without_model_has_no_typing(self):
        canned = {'text': 'Готово.', 'mode': 'paradnaya', 'photo_ids': [], 'trace': {'path': 'callback'}}
        with patch.object(self.op, 'handle_callback', lambda customer, data: copy.deepcopy(canned)):
            events = self.turn(self.callback('cart:show'))
        self.assert_no_typing(events)
        self.assertEqual(self.methods(events), ['answerCallbackQuery', 'sendMessage'])

    def test_callback_that_calls_the_model_types_first(self):
        canned = {'text': 'Готово.', 'mode': 'paradnaya', 'photo_ids': [], 'trace': {'path': 'callback'}}

        def handle_callback(customer, data):
            self.model.complete([])
            return copy.deepcopy(canned)
        with patch.object(self.op, 'handle_callback', handle_callback):
            events = self.turn(self.callback('cart:show'))
        names = self.methods(events)
        self.assertEqual(sorted(names[:2]), ['model', 'sendChatAction'])
        self.assertEqual(names[2:], ['answerCallbackQuery', 'sendMessage'])

    def test_relayed_text_with_open_consent_has_no_typing(self):
        self.say('хочется латте', {'act': 'choose', 'reply': 'Могу предложить латте.',
                                   'offer': [{'code': 'D05', 'quantity': 1, 'evidence': 'латте'}]})
        self.assertEqual(self.op.store.get_session(CUSTOMER)['dialogue_state']['pending_action']['kind'], 'offer_add')
        calls = self.model.calls
        events = self.say('Да', plan({'op': 'checkout_request', 'evidence': 'Да'}), FORWARD)
        self.assertEqual(self.methods(events), ['sendMessage'])
        self.assertEqual(events[0][1]['text'], RELAYED_NOT_CONSENT)
        self.assertEqual(self.model.calls, calls)

    def test_duplicate_update_sends_nothing(self):
        update = self.update('латте')
        self.turn(update, plan(add()))
        events = self.turn(update, expected='duplicate')
        self.assertEqual(events, [])

    def test_kofe_typing_off(self):
        for value in ('off', 'OFF', ' Off ', '0', 'false', 'no'):
            with self.subTest(value=value), patch.dict('os.environ', {'KOFE_TYPING': value}):
                events = self.say('латте', plan(add()))
                self.assertIn('model', self.methods(events))
                self.assert_no_typing(events)
        with patch.dict('os.environ', {'KOFE_TYPING': 'on'}):
            self.assert_typing_before_reply(self.say('латте', plan(add())))

    def test_independent_of_reply_mode(self):
        for mode in ('verified', 'code', 'bogus', ''):
            with self.subTest(mode=mode), patch.dict('os.environ', {'KOFE_REPLY_MODE': mode}):
                self.assert_typing_before_reply(self.say('латте', plan(add())))

    def test_model_restored_after_operator_failure(self):
        def handle(customer, text):
            self.model.complete([])
            raise RuntimeError('operator failed')
        with patch.object(self.op, 'handle', handle):
            events = self.say('латте', expected='failed')
        self.assertEqual(sorted(self.methods(events)), ['model', 'sendChatAction'])
        self.assert_model_unwrapped()

    def test_model_own_complete_attribute_is_preserved(self):
        own = self.model.complete
        self.model.complete = own  # instance attribute, as some fakes do
        self.assert_typing_before_reply(self.say('латте', plan(add())))
        self.assertIs(vars(self.model)['complete'], own)


class TypingFailures(Base):
    def check_failure(self, error):
        self.http.typing_error = error
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            events = self.say('латте', plan(add()))
        names = self.methods(events)
        self.assertEqual(names.count('sendChatAction'), 1, 'one failed attempt, no retry')
        self.assertLess(names.index('sendChatAction'), names.index('sendMessage'))
        row = self.adapter.journal.audit.read(CHAT)[-1]
        self.assertEqual(row['status'], 'sent')
        self.assertTrue(row['delivered'])
        logged = [json.loads(line.split(' ', 2)[2]) for line in out.getvalue().splitlines()
                  if line.startswith('KOFE diagnostic ')]
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0]['event'], 'typing_failed')
        self.assertEqual(logged[0]['phase'], 'typing')
        self.assertNotIn('secret', out.getvalue())
        self.assert_model_unwrapped()
        return logged[0]

    def test_telegram_rejection_is_ignored(self):
        logged = self.check_failure(TelegramError('sendChatAction', code=400))
        self.assertEqual((logged['method'], logged['code'], logged['uncertain']), ('sendChatAction', 400, False))

    def test_timeout_is_ignored(self):
        self.check_failure(TimeoutError('secret timed out'))

    def test_unexpected_error_is_ignored(self):
        self.check_failure(RuntimeError('secret token in message'))

    def test_failure_stops_repeats(self):
        self.http.typing_error = TelegramError('sendChatAction', code=429)
        self.http.typing_fail_from = 2
        self.model.delay = 0.3
        with patch.object(telegram, 'TYPING_REPEAT_SECONDS', 0.02), contextlib.redirect_stdout(io.StringIO()):
            events = self.say('латте', plan(add()))
        self.assertEqual(self.http.typing_attempts, 2)
        self.assertEqual(self.methods(events).count('sendMessage'), 1)
        self.assert_model_unwrapped()


class TypingRepeats(Base):
    def test_repeats_while_model_thinks_and_stops_before_reply(self):
        self.model.delay = 0.3
        with patch.object(telegram, 'TYPING_REPEAT_SECONDS', 0.02):
            events = self.say('латте', plan(add()))
        self.assertGreaterEqual(self.methods(events).count('sendChatAction'), 3)
        self.assert_typing_before_reply(events)
        self.assert_model_unwrapped()
        count = len(self.log)
        time.sleep(0.1)
        self.assertEqual(len(self.log), count, 'nothing is sent after the turn')

    def test_repeats_are_bounded(self):
        self.model.delay = 0.3
        with patch.object(telegram, 'TYPING_REPEAT_SECONDS', 0.01), patch.object(telegram, 'TYPING_MAX_REPEATS', 2):
            events = self.say('латте', plan(add()))
        self.assertEqual(self.methods(events).count('sendChatAction'), 3)

    def test_fast_model_has_single_typing(self):
        events = self.say('латте', plan(add()))
        self.assertEqual(self.methods(events).count('sendChatAction'), 1)


class TypingIsNotDelivery(unittest.TestCase):
    """Same conversation with typing on and off: identical journal and audit."""

    TURNS = [('латте', plan(add())), ('а что ещё есть?', plan()),
             ('хочется латте', {'act': 'choose', 'reply': 'Могу предложить латте.',
                                'offer': [{'code': 'D05', 'quantity': 1, 'evidence': 'латте'}]}),
             ('Да', plan()), ('/id', plan())]

    def run_conversation(self, typing_value, failing=False):
        with tempfile.TemporaryDirectory(prefix='kofe-v07-audit-') as tmp, \
                patch.dict('os.environ', dict(CLEAN_ENV, KOFE_TYPING=typing_value)), \
                contextlib.redirect_stdout(io.StringIO()):
            root = Path(tmp)
            log = []
            model = Model(log)
            op = Operator(ROOT / 'data/paradnaya.json', root / 'state.sqlite', llm=model, staff_ids=[])
            http = HTTP(log)
            if failing:
                http.typing_error = TelegramError('sendChatAction', code=None)
            adapter = Adapter(op, http, root / 'journal.sqlite', ROOT)
            try:
                adapter.startup()
                for uid, (text, value) in enumerate(self.TURNS, 1):
                    model.value = value
                    adapter.process({'update_id': uid, 'message': {
                        'message_id': uid, 'chat': {'id': CHAT, 'type': 'private'},
                        'from': {'id': CHAT, 'is_bot': False}, 'date': 1, 'text': text}})
                db = adapter.journal.db
                # Wall-clock jitter only: latency_ms is a number or a {"understanding":…, "repair":…} dict
                # (voice trace).
                audit = [tuple(re.sub(r'"latency_ms":\s*(?:-?\d+|\{[^{}]*\})', '"latency_ms":0', v)
                               if isinstance(v, str) else v
                               for v in row) for row in db.execute('SELECT update_id,input_kind,input_text,intended,delivered,attempted,status,reason '
                                   'FROM dialogue_audit ORDER BY update_id')]
                updates = db.execute('SELECT update_id,state,outcome FROM updates ORDER BY update_id').fetchall()
                pending = op.store.get_session(CUSTOMER)['dialogue_state'].get('pending_action')
                return {'audit': audit, 'updates': updates, 'offset': adapter.journal.offset,
                        'orders': op.store.list_orders(CUSTOMER), 'pending': pending,
                        'typing': [m for m, _ in log].count('sendChatAction')}
            finally:
                adapter.journal.close()
                op.close()

    def test_audit_journal_and_ack_identical_with_and_without_typing(self):
        on, off, failing = self.run_conversation('on'), self.run_conversation('off'), self.run_conversation('on', True)
        self.assertGreater(on['typing'], 0)
        self.assertEqual(off['typing'], 0)
        self.assertGreater(failing['typing'], 0)
        for other in (off, failing):
            for key in ('audit', 'updates', 'offset', 'orders', 'pending'):
                self.assertEqual(on[key], other[key], key)
        self.assertNotIn('sendChatAction', json.dumps(on['audit'], ensure_ascii=False))
        self.assertNotIn('typing', json.dumps(on['audit'], ensure_ascii=False))


class LegacyFakeTransport(Base):
    http_class = LegacyHTTP

    def test_transport_without_chat_action_support_is_skipped_silently(self):
        events = self.say('латте', plan(add()))
        self.assertEqual(self.methods(events), ['model', 'sendMessage'])
        self.assert_model_unwrapped()


class TestModeTyping(Base):
    test_mode = True

    def test_test_mode_text_types_and_mode_button_does_not(self):
        events = self.turn(self.callback('mode:test'))
        self.assert_no_typing(events)
        events = self.say('латте', plan(add()))
        self.assert_typing_before_reply(events)
        self.assertTrue(events[-1][1]['text'].startswith('Сценарий · учебный заказ\n'))
        self.assert_model_unwrapped()

    def test_order_mode_selection_and_text(self):
        self.assert_no_typing(self.turn(self.callback('mode:order')))
        self.assert_typing_before_reply(self.say('латте', plan(add())))


class HTTPTransportChatAction(unittest.TestCase):
    def setUp(self):
        self.http = TelegramHTTP('123456:' + 'A' * 30)
        self.timeouts = []

        def fail(request, timeout=None):
            self.timeouts.append(timeout)
            raise OSError('network down')
        self.http._opener.open = fail

    def test_chat_action_is_supported_short_and_not_a_delivery(self):
        self.assertIn('sendChatAction', TelegramHTTP.METHODS)
        with self.assertRaises(TelegramError) as caught:
            self.http.request('sendChatAction', {'chat_id': CHAT, 'action': 'typing'})
        self.assertEqual(self.timeouts, [telegram.TYPING_RPC_TIMEOUT])
        self.assertLessEqual(telegram.TYPING_RPC_TIMEOUT, 5)
        self.assertFalse(caught.exception.uncertain, 'chat action failure is never an unknown delivery')
        with self.assertRaises(TelegramError) as caught:
            self.http.request('sendMessage', {'chat_id': CHAT, 'text': 'x'})
        self.assertEqual(self.timeouts[-1], 15)
        self.assertTrue(caught.exception.uncertain)


if __name__ == '__main__':
    unittest.main()
