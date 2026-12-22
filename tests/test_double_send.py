"""the same guest text again within 10 s of a finished turn changes nothing in Operator.handle (the
calls Operator directly, without the transport). Closed consent/refusal while a step awaits an
answer, commands and buttons are processed as usual.

Scripted fake model, temporary SQLite; no network, no paid calls, no Telegram.
"""
import copy
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.paradnaya import Operator, DOUBLE_SEND
from core.paradnaya_understanding import reply_mode
from core.provider import ProviderError

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / 'data' / 'paradnaya.json'
C = 'telegram:777:1001'
OPEN = {'ready_to_checkout': False, 'open_question': True}
READY = {'ready_to_checkout': True, 'open_question': False}
IDLE = {'ready_to_checkout': False, 'open_question': False}
MARK = 'ВТОРОЙ-ПОЛНЫЙ-ОТВЕТ'


def plan(*ops, workflow=OPEN, customer_reply=None, **extra):
    value = {'plan_version': 1, 'reply': 'Служебная метка.', 'operations': list(ops), 'answers': [],
             'workflow': dict(workflow)}
    if customer_reply is not None:
        value['customer_reply'] = customer_reply
    value.update(extra)
    return value


def latte(workflow=OPEN, reply='Латте записала.'):
    return plan({'op': 'add_items', 'items': [{'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'Латте'}]},
                workflow=workflow, customer_reply=reply)


def pool(key):
    from core.paradnaya_wording import variants
    return list(variants(key))


class Model:
    def __init__(self):
        self.main = []
        self.calls = 0
        self.usage_records = []
        self.max_tokens = 950

    def complete(self, messages):
        self.calls += 1
        value = self.main.pop(0) if self.main else ProviderError('no scripted answer')
        if isinstance(value, BaseException):
            raise value
        self.usage_records.append({'model': 'fake', 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0.0})
        return copy.deepcopy(value)


class DoubleSend:
    mode = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if k not in {'KOFE_REPLY_MODE', 'KOFE_DOUBLE_SEND'}}
        env['KOFE_DOUBLE_SEND'] = 'on'
        if self.mode:
            env['KOFE_REPLY_MODE'] = self.mode
        self.env = patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.model = Model()
        self.op = Operator(CATALOG, Path(self.tmp.name) / 'state.sqlite', llm=self.model, staff_ids=[])
        self.addCleanup(self.op.close)
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'
        # One fake clock for the receive time (core.paradnaya), the pending
        # step and its delivery ACK (core.paradnaya_state, core.orders).
        self.base = datetime.now(timezone.utc).replace(microsecond=0)
        self.offset = 0.0
        test = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                value = test.base + timedelta(seconds=test.offset)
                return value.astimezone(tz) if tz else value.replace(tzinfo=None)
        from core import orders, paradnaya, paradnaya_state
        for module in (paradnaya, paradnaya_state, orders):
            clock = patch.object(module, 'datetime', Clock)
            clock.start()
            self.addCleanup(clock.stop)
        self.turn = 0

    def say(self, text, at, main=None, written=None):
        """A guest text received at base+at s; written (s) is the transport's message
        time when it differs (authored earlier, delivered later)."""
        if main is not None:
            self.model.main.append(main)
        self.turn += 1
        self.offset = at
        self.op.current_turn_id = f'u{self.turn}'
        self.op.current_turn_received_at = None
        # Telegram message.date as int epoch (None without the transport).
        self.op.current_turn_sent_at = None if written is None else int((self.base + timedelta(seconds=written)).timestamp())
        return self.op.handle(C, text)

    def state(self):return self.op.store.get_session(C)

    def cups(self):return [(x['code'], x['quantity']) for x in self.state()['cart']]

    def assert_same_step(self, pending):
        """The same step; the earlier version (verified) shows it again, so only its delivery ACK is newer."""
        now = self.state()['dialogue_state']['pending_action']
        if reply_mode()[0] == 'verified':
            self.assertTrue(now['delivered_ack'])
            self.assertGreaterEqual(now['delivered_ack']['acknowledged_at'], pending['delivered_ack']['acknowledged_at'])
            now, pending = ({k: v for k, v in x.items() if k != 'delivered_ack'} for x in (now, pending))
        self.assertEqual(now, pending)

    def assert_short(self, reply, waiting=None):
        if waiting is None:
            self.assertIn(reply['text'], pool('double_send'))
            self.assertFalse(reply.get('reply_markup'))
        else:
            # a live step is never left silent: nothing was sent, and the same step with its button.
            self.assertTrue(reply['text'].startswith('Сообщение пришло дважды, по нему пока ничего не отправлено.'), reply['text'])
            self.assertIn('Итого: ', reply['text'])
            self.assertIn('p:confirm:' + waiting['payload']['quote_key'],
                          [b['callback_data'] for row in reply['reply_markup']['inline_keyboard'] for b in row])
        self.assertNotIn(MARK, reply['text'])
        self.assertEqual(reply.get('photo_ids'), [])
        self.assertEqual(reply['trace']['path'], 'double_send')
        self.assertEqual(reply['trace']['effects'], [])

    def test_latte_three_times_within_ten_seconds_is_one_latte(self):
        first = self.say('Латте', 0, latte())
        self.assertEqual(self.cups(), [('D05', 1)])
        calls = self.model.calls
        before = copy.deepcopy(self.state())
        second = self.say('латте!', 3, latte(reply='Ещё латте. ' + MARK))
        third = self.say('Латте', 9, latte(reply='Ещё латте. ' + MARK))
        self.assertEqual(self.model.calls, calls)  # no model plan for the copies
        self.assertEqual(self.cups(), [('D05', 1)])
        for reply in (second, third):
            self.assert_short(reply)
            self.assertNotEqual(reply['text'], first['text'])
        after = self.state()
        for key in ('cart', 'notes', 'requested_pickup_at', 'version', 'dialogue_state', 'history'):
            self.assertEqual(after.get(key), before.get(key), key)

    def test_after_eleven_seconds_is_an_ordinary_turn(self):
        self.say('Латте', 0, latte())
        reply = self.say('Латте', 11, latte(reply='Добавила ещё один латте.'))
        self.assertNotEqual(reply['trace']['path'], 'double_send')
        self.assertEqual(sum(q for _, q in self.cups()), 2)

    def test_window_counts_from_the_finished_original_turn(self):
        self.say('Латте', 0, latte())
        self.assert_short(self.say('Латте', 5))
        # 12 s after the original turn (7 s after the copy): ordinary.
        reply = self.say('Латте', 12, latte(reply='Добавила ещё один латте.'))
        self.assertNotEqual(reply['trace']['path'], 'double_send')

    def test_double_latte_with_quote_then_yes_registers_one_order(self):
        first = self.say('Латте', 0, latte(READY, 'Латте 350 мл — 310 ₽. Проверьте состав ниже.'))
        self.assertTrue(any(b['callback_data'].startswith('p:confirm:')
                            for row in first['reply_markup']['inline_keyboard'] for b in row))
        pending = self.state()['dialogue_state']['pending_action']
        self.assert_short(self.say('Латте', 2, latte(READY, MARK)), pending if reply_mode()[0] == 'verified' else None)
        self.assert_same_step(pending)
        done = self.say('Да', 25)
        self.assertIn('№1', done['text'])
        orders = self.op.store.list_orders(C)
        self.assertEqual([(o['id'], o['total_rub']) for o in orders], [(1, 310)])

    def test_yes_on_offer_then_yes_on_quote_is_unchanged(self):
        idle = {'ready_to_checkout': False, 'open_question': False}
        self.say('Что посоветуете?', 0, plan({'op': 'offer_add', 'items': [
            {'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'Что посоветуете'}]}, workflow=idle))
        self.assertEqual(self.state()['dialogue_state']['pending_action']['kind'], 'offer_add')
        first = self.say('Да', 2)
        self.assertNotEqual(first['trace']['path'], 'double_send')
        self.assertEqual(self.cups(), [('D05', 1)])
        quote = self.say('оформите', 4, plan({'op': 'checkout_request', 'evidence': 'оформите'}, workflow=idle))
        self.assertEqual(self.state()['dialogue_state']['pending_action']['kind'], 'checkout_quote', quote['text'])
        second = self.say('Да', 6)
        self.assertNotEqual(second['trace']['path'], 'double_send')
        self.assertIn('№1', second['text'])
        self.assertEqual([(o['id'], o['total_rub']) for o in self.op.store.list_orders(C)], [(1, 310)])

    def test_yes_twice_quote_then_order(self):
        self.say('Латте', 0, latte(READY, 'Латте 350 мл — 310 ₽. Проверьте состав ниже.'))
        done = self.say('Да', 20)
        self.assertIn('№1', done['text'])
        # Nothing awaits an answer now: the copy of «Да» is a double send.
        again = self.say('Да', 22, plan(customer_reply='Хорошо! ' + MARK))
        self.assert_short(again)
        self.assertEqual(len(self.op.store.list_orders(C)), 1)

    def test_double_checkout_request_registers_nothing(self):
        # «Оформите заказ» twice within 2 s; the first shows the quote.
        self.say('Латте', 0, latte(IDLE))
        first = self.say('Оформите заказ', 20, plan({'op': 'checkout_request', 'evidence': 'Оформите заказ'}, workflow=IDLE))
        pending = self.state()['dialogue_state']['pending_action']
        self.assertEqual(pending['kind'], 'checkout_quote', first['text'])
        second = self.say('Оформите заказ', 22, plan({'op': 'checkout_request', 'evidence': 'Оформите заказ'}, workflow=IDLE))
        self.assert_short(second, pending if reply_mode()[0] == 'verified' else None)
        self.assertEqual(self.op.store.list_orders(C), [])
        self.assert_same_step(pending)
        # A real «Да» after seeing the quote still registers exactly one order.
        done = self.say('Да', 40)
        self.assertIn('№1', done['text'])
        self.assertEqual(len(self.op.store.list_orders(C)), 1)

    def test_consent_written_before_the_quote_was_delivered(self):
        # «Да» authored 1 s after «Оформите» (before the quote arrived).
        self.say('Латте', 0, latte(IDLE))
        self.say('оформите', 20, plan({'op': 'checkout_request', 'evidence': 'оформите'}, workflow=IDLE))
        pending = self.state()['dialogue_state']['pending_action']
        self.assertEqual(pending['kind'], 'checkout_quote')
        early = self.say('Да', 30, written=19)
        self.assertEqual(early['trace']['path'], 'consent_before_delivery')
        self.assertEqual(early['trace']['effects'], [])
        self.assertIn('пока ничего не оформляла', early['text'])
        self.assertFalse(early.get('reply_markup'))
        self.assertEqual(self.op.store.list_orders(C), [])
        self.assertEqual(self.state()['dialogue_state']['pending_action'], pending)
        done = self.say('Да', 35, written=34)
        self.assertNotEqual(done['trace']['path'], 'consent_before_delivery')
        self.assertIn('№1', done['text'])

    def test_commands_are_never_double_sends(self):
        self.say('/cart', 0)
        reply = self.say('/cart', 1)
        self.assertNotEqual(reply['trace']['path'], 'double_send')

    def test_different_text_is_ordinary(self):
        self.say('Латте', 0, latte())
        reply = self.say('Капучино', 3, plan({'op': 'add_items', 'items': [
            {'code': 'D01', 'quantity': 1, 'recipe': [], 'evidence': 'Капучино'}]}, customer_reply='Капучино записала.'))
        self.assertNotEqual(reply['trace']['path'], 'double_send')


class VerifiedDoubleSend(DoubleSend, unittest.TestCase):
    mode = None

    def test_short_replies_do_not_repeat_in_a_row(self):
        self.say('Латте', 0, latte())
        texts = [self.say('Латте', i)['text'] for i in (1, 2, 3, 4)]
        allowed = pool('double_send')
        self.assertTrue(set(texts) <= set(allowed))
        if len(allowed) > 1:
            for a, b in zip(texts, texts[1:]):
                self.assertNotEqual(a, b)


class Switch(DoubleSend, unittest.TestCase):
    """KOFE_DOUBLE_SEND: off disables; unset follows the transport-bound message time."""

    def test_off_and_unset_without_transport_time(self):
        for flag in ('off', None):
            with self.subTest(flag=flag):
                if flag is None:
                    os.environ.pop('KOFE_DOUBLE_SEND', None)
                else:
                    os.environ['KOFE_DOUBLE_SEND'] = flag
                self.op.current_turn_received_at = None
                self.op.current_turn_sent_at = None
                self.assertFalse(self.op._double_send_on())
        self.op.current_turn_sent_at = int(self.base.timestamp())
        self.assertTrue(self.op._double_send_on())
        self.op.current_turn_sent_at = True  # not an int date
        self.assertFalse(self.op._double_send_on())
        self.op.current_turn_sent_at = int(self.base.timestamp())
        os.environ['KOFE_DOUBLE_SEND'] = 'off'
        self.assertFalse(self.op._double_send_on())

    def test_fake_or_stale_message_date_is_not_a_message_time(self):
        """Offline fakes send date=1; Telegram never delivers an update older than
        24 h. Such a date neither enables the window nor blocks a consent."""
        os.environ.pop('KOFE_DOUBLE_SEND', None)
        now = int(self.base.timestamp())
        for value in (1, now - 24 * 3600 - 1, now + 301):
            with self.subTest(value=value):
                self.op.current_turn_sent_at = value
                self.assertIsNone(self.op._sent_at())
                self.assertFalse(self.op._double_send_on())
        for value in (now, now - 24 * 3600, now + 300):
            self.op.current_turn_sent_at = value
            self.assertEqual(self.op._sent_at(), value)

    def test_date_one_fakes_keep_the_old_behaviour(self):
        os.environ.pop('KOFE_DOUBLE_SEND', None)
        self.model.main.append(latte())
        self.op.current_turn_sent_at = 1
        self.op.handle(C, 'Латте')
        self.model.main.append(latte())
        self.op.current_turn_sent_at = 1
        reply = self.op.handle(C, 'Латте')
        self.assertNotEqual(reply['trace'].get('path'), 'double_send')
        self.assertEqual(sum(q for _, q in self.cups()), 2)

    def test_transport_time_enables_it_without_env(self):
        os.environ.pop('KOFE_DOUBLE_SEND', None)
        self.say('Латте', 0, latte(), written=0)
        reply = self.say('Латте', 3, latte(reply=MARK), written=2)
        self.assert_short(reply)
        self.assertEqual(self.cups(), [('D05', 1)])


class CodeDoubleSend(DoubleSend, unittest.TestCase):
    mode = 'code'

    def test_code_mode_uses_the_fixed_line(self):
        self.say('Латте', 0, latte())
        for i in (1, 2, 3):
            self.assertEqual(self.say('Латте', i)['text'], DOUBLE_SEND)


if __name__ == '__main__':
    unittest.main()
