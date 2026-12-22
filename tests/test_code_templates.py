"""code templates of paradnaya.py / paradnaya_dialogue.py / dialogue_modes.py.

«самовывоз» only after the guest's own takeaway words; otherwise neutral «Приготовим к …» / «Адрес:
…». code phrases vary only in observe + KOFE_REPLY_MODE=verified, never the same variant twice in a
row; code mode keeps the baseline strings. «N гостя/напитков» through count_ru.

Temporary SQLite, llm=False or no model call; no network, no Telegram.
"""
import copy
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from core import paradnaya as paradnaya_module
from core.paradnaya import Operator, ADDRESS
from core.paradnaya_wording import count_ru

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / 'data' / 'paradnaya.json'
MSK = ZoneInfo('Europe/Moscow')
C = 'telegram:777:1001'
BOT = 1234567890


def when(pickup):
    """The notice stamp exactly as dialogue_modes.cart_notice builds it: « к HH:MM»
    today, « DD.MM к HH:MM» for another Moscow date (now+2h after 22:00 MSK)."""
    local = pickup.astimezone(MSK)
    today = datetime.now(timezone.utc).astimezone(MSK).date()
    return ('' if local.date() == today else local.strftime(' %d.%m')) + ' к ' + local.strftime('%H:%M')


def pool(key):
    from core.paradnaya_wording import variants
    return list(variants(key))


class Env:
    """Operator in one of the three reply modes; KOFE_REPLY_MODE is read per turn."""

    def make(self, mode):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if k != 'KOFE_REPLY_MODE'}
        if mode == 'code':
            env['KOFE_REPLY_MODE'] = 'code'
        self.env = patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        op = Operator(CATALOG, Path(self.tmp.name) / 'state.sqlite', llm=False, staff_ids=[555])
        self.addCleanup(op.close)
        if mode in {'verified', 'code'}:
            op.understanding = 'llm'
            op.semantic_guards = 'observe'
        return op

    def put(self, op, codes=('D05',), pickup=None, customer=C):
        state = op.store.get_session(customer)
        state['cart'] = [op.catalog.price_line(code, 1, []) for code in codes]
        state['requested_pickup_at'] = pickup.isoformat() if pickup else None
        op.store.save_session(customer, state, expected_version=state['version'])

    def takeaway(self, op, customer=C, text='заберу с собой'):
        op._note_visit_mode(customer, text)
        self.assertEqual(op._visit_mode(op.store.get_session(customer)), 'takeaway')


class NoSamovyvozWhenUnknown(Env, unittest.TestCase):
    """T: 0 «самовывоз» in every code path of verified mode (production) while the guest never said
    takeaway words. KOFE_REPLY_MODE=code/enforce/legacy are the baseline rollback and keep the earlier
    literals byte for byte."""

    def assert_h3_lines(self, texts):
        self.assertIn('\nЖелаемое время самовывоза: ', texts[0])
        self.assertIn(' по Петербургу; подтверждает кофейня.', texts[0])
        self.assertIn('\nСамовывоз: ' + ADDRESS + '.\nПосле отправки заказ ожидает подтверждения кофейней.', texts[1])
        self.assertIn('Ранее указанное время уже прошло. Укажите новое время самовывоза.', texts[2])
        self.assertTrue(texts[3].startswith('Желаемое время самовывоза сохранено:'), texts[3])
        for text in texts[4:]:
            self.assertIn('\nСамовывоз: ' + ADDRESS + '.', text)

    def check_rollback(self, mode):
        self.assert_h3_lines(self.paths(self.make(mode)))

    def paths(self, op):
        texts = []
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
        self.put(op, ('D05', 'D01'), future)
        texts.append(op._cart(C)['text'])
        quote = op._cart(C, 'Проверьте заказ:', quote=True)
        texts.append(quote['text'])
        # Expired desired time in the cart.
        self.put(op, ('D05',), datetime.now(timezone.utc) - timedelta(hours=1))
        texts.append(op._cart(C)['text'])
        # Dialogue: time saved for an unsubmitted cart.
        self.put(op, ('D05',))
        texts.append(op.dialogue.apply_time(C, 'через час', future.isoformat())['text'])
        # Registered order and its status.
        state = op.store.get_session(C)
        key = op.store.prepare_confirmation(C, state['version'], state['cart'], op.total(state['cart']), '')
        order = op.store.create_order(C, key, state['version'], state['cart'], op.total(state['cart']), '')
        texts.append(op._order_result(order, registered=True)['text'])
        texts.append(op._order_result(order)['text'])
        texts.append(op._order_result(order, staff=True)['text'])
        return texts

    def check(self, mode):
        op = self.make(mode)
        texts = self.paths(op)
        for text in texts:
            self.assertNotIn('самовывоз', text.casefold(), (mode, text))
        self.assertIn('Приготовим к ', texts[0])
        self.assertIn('по Петербургу; время подтверждает кофейня.', texts[0])
        self.assertIn('\nАдрес: ' + ADDRESS + '.', texts[1])
        self.assertIn('Ранее указанное время уже прошло. Укажите новое время.', texts[2])
        self.assertTrue(texts[3].startswith('Желаемое время сохранено:'), texts[3])
        for text in texts[4:]:
            self.assertIn('\nАдрес: ' + ADDRESS + '.', text)

    def test_legacy_keeps_h3(self):self.check_rollback('legacy')

    def test_observe_code_mode_keeps_h3(self):self.check_rollback('code')

    def test_observe_verified(self):self.check('verified')

    def test_expired_time_on_confirm_is_neutral(self):
        op = self.make('verified')
        pickup = datetime.now(timezone.utc) + timedelta(minutes=30)
        self.put(op, ('D05',), pickup)
        quote = op._attach_pending(C, op._cart(C, 'Проверьте заказ:', quote=True))
        self.assertTrue(quote.get('_pending_action_id'))
        key = next(b['callback_data'] for row in quote['reply_markup']['inline_keyboard'] for b in row
                   if b['callback_data'].startswith('p:confirm:'))[len('p:confirm:'):]
        real = datetime

        class Later(real):
            @classmethod
            def now(cls, tz=None):return real.now(tz) + timedelta(hours=1)
        with patch.object(paradnaya_module, 'datetime', Later):
            reply = op._confirm(C, key)
        self.assertIn('уже прошло, поэтому заказ не отправлен', reply['text'])
        self.assertIn('«через 30 минут»', reply['text'])
        self.assertNotIn('самовывоз', reply['text'].casefold())
        self.assertNotIn('заберу', reply['text'])
        self.assertEqual(op.store.list_orders(C), [])


class TakeawayKeepsOldLines(NoSamovyvozWhenUnknown):
    """«с собой» / «заберу» from the guest -> exactly the previous the baseline strings."""

    def check(self, mode):
        op = self.make(mode)
        self.takeaway(op)
        self.assert_h3_lines(self.paths(op))

    def test_rollback_expired_confirm_keeps_h3(self):
        op = self.make('legacy')
        pickup = datetime.now(timezone.utc) + timedelta(minutes=30)
        self.put(op, ('D05',), pickup)
        quote = op._cart(C, 'Проверьте заказ:', quote=True)
        key = next(b['callback_data'] for row in quote['reply_markup']['inline_keyboard'] for b in row
                   if b['callback_data'].startswith('p:confirm:'))[len('p:confirm:'):]
        real = datetime

        class Later(real):
            @classmethod
            def now(cls, tz=None):return real.now(tz) + timedelta(hours=1)
        with patch.object(paradnaya_module, 'datetime', Later):
            reply = op._confirm(C, key)
        self.assertIn('Желаемое время самовывоза (', reply['text'])
        self.assertIn('«заберу через 30 минут»', reply['text'])

    def test_expired_time_on_confirm_is_neutral(self):
        op = self.make('legacy')
        self.takeaway(op)
        pickup = datetime.now(timezone.utc) + timedelta(minutes=30)
        self.put(op, ('D05',), pickup)
        quote = op._cart(C, 'Проверьте заказ:', quote=True)
        key = next(b['callback_data'] for row in quote['reply_markup']['inline_keyboard'] for b in row
                   if b['callback_data'].startswith('p:confirm:'))[len('p:confirm:'):]
        real = datetime

        class Later(real):
            @classmethod
            def now(cls, tz=None):return real.now(tz) + timedelta(hours=1)
        with patch.object(paradnaya_module, 'datetime', Later):
            reply = op._confirm(C, key)
        self.assertIn('Желаемое время самовывоза (', reply['text'])
        self.assertIn('«заберу через 30 минут»', reply['text'])


class NoWhereQuestion(Env, unittest.TestCase):
    """with a cart and a table booking a bare time is the drinks' ready time; the bot never asks «забрать
    напитки или прийти к столику?»."""

    def test_rollback_keeps_the_f6_question(self):
        for mode in ('legacy', 'code'):
            with self.subTest(mode=mode):
                op = self.make(mode)
                starts = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).isoformat()
                op.store.create_booking(C, op.store.prepare_booking(C, 2, starts))
                self.put(op, ('D05',))
                when = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
                reply = op.dialogue.apply_time(C, 'через час', when)
                self.assertEqual(reply['text'], 'К этому времени хотите забрать напитки или прийти к столику?')

    def test_time_with_cart_and_booking_sets_ready_time(self):
        for mode in ('verified',):
            with self.subTest(mode=mode):
                op = self.make(mode)
                starts = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).isoformat()
                op.store.create_booking(C, op.store.prepare_booking(C, 2, starts))
                self.put(op, ('D05',))
                when = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(second=0, microsecond=0)
                reply = op.dialogue.apply_time(C, 'через час', when.isoformat())
                self.assertNotIn('столик', reply['text'])
                self.assertNotIn('забрать', reply['text'])
                self.assertNotIn('самовывоз', reply['text'].casefold())
                self.assertIn('Приготовим к ' + when.astimezone(MSK).strftime('%d.%m в %H:%M'), reply['text'])
                state = op.store.get_session(C)
                self.assertEqual(datetime.fromisoformat(state['requested_pickup_at']), when)
                self.assertNotIn('pending_time_target', state)
                self.assertEqual([b['starts_at'] for b in op.store.list_bookings(C)], [starts])

    def test_explicit_table_words_still_reach_the_booking(self):
        op = self.make('legacy')
        starts = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        op.store.create_booking(C, op.store.prepare_booking(C, 2, starts))
        self.put(op, ('D05',))
        when = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        reply = op.dialogue.apply_time(C, 'к столику через час', when)
        self.assertIn('Желаемое время вашего прихода', reply['text'])
        self.assertIsNone(op.store.get_session(C).get('requested_pickup_at'))


class NoteVisitMode(Env, unittest.TestCase):
    def test_written_only_on_takeaway_words_and_change(self):
        op = self.make('verified')
        self.put(op)
        saves = []
        real = op.store.save_session

        def counting(*args, **kwargs):
            saves.append(args[1].get('visit_mode'))
            return real(*args, **kwargs)
        with patch.object(op.store, 'save_session', counting):
            op._note_visit_mode(C, 'посидим у вас, будем через час')
            op._note_visit_mode(C, 'не с собой')
            op._note_visit_mode(C, '/start')
            self.assertEqual(saves, [])
            version = op.store.get_session(C)['version']
            op._note_visit_mode(C, 'заберу с собой через 20 минут')
            self.assertEqual(len(saves), 1)
            op._note_visit_mode(C, 'да, на вынос')
            self.assertEqual(len(saves), 1)
        state = op.store.get_session(C)
        self.assertEqual(op._visit_mode(state), 'takeaway')
        # visit_mode is not cart/notes/time: the session version (quote scope) is unchanged.
        self.assertEqual(state['version'], version)
        self.assertEqual(len(state['cart']), 1)

    def test_handle_calls_it_before_the_turn(self):
        op = self.make('legacy')
        self.put(op)
        seen = []
        real = op._handle

        def spy(customer, text):
            seen.append(op._visit_mode(op.store.get_session(customer)))
            return real(customer, text)
        with patch.object(op, '_handle', spy):
            op.handle(C, 'латте на вынос')  # a question is not takeaway
        self.assertEqual(seen, ['takeaway'])


class Variants(Env, unittest.TestCase):
    """verified -> pool variants without a repeat in a row; code/enforce -> the baseline strings."""

    def quotes(self, op, n=8):
        out = []
        self.put(op, ('D05',))
        for i in range(n):
            op.current_turn_id = f'turn-{i % 3}'  # a repeated seed must still not repeat in a row
            text = op._cart(C, 'Проверьте заказ:', quote=True)['text']
            out.append(text.rsplit('\n', 1)[-1])
        return out

    def adds(self, op, n=8):
        out = []
        for i in range(n):
            op.current_turn_id = f'add-{i % 2}'
            out.append(op._add(C, [{'code': 'D05', 'quantity': 1, 'modifiers': []}])['text'].split('\n', 1)[0])
            state = op.store.get_session(C)
            state['cart'] = state['cart'][:1]
            op.store.save_session(C, state, expected_version=state['version'])
        return out

    def assert_varied(self, values, key):
        allowed = set(pool(key))
        self.assertTrue(set(values) <= allowed, (values, allowed))
        for a, b in zip(values, values[1:]):
            self.assertNotEqual(a, b, values)
        self.assertGreater(len(set(values)), 1)

    def test_verified_send_order_question_varies(self):
        op = self.make('verified')
        values = self.quotes(op)
        self.assert_varied(values, 'send_order_q')
        self.assertEqual(op.store.get_session(C)['last_variant']['send_order_q'], values[-1])
        # The scoped confirmation button is unchanged by the wording.
        quote = op._cart(C, 'Проверьте заказ:', quote=True)
        self.assertTrue(any(b['callback_data'].startswith('p:confirm:')
                            for row in quote['reply_markup']['inline_keyboard'] for b in row))

    def test_verified_added_lead_varies(self):
        op = self.make('verified')
        self.assert_varied(self.adds(op), 'added_to_cart')

    def test_code_and_enforce_keep_f6_strings(self):
        for mode in ('code', 'enforce', 'legacy'):
            with self.subTest(mode=mode):
                op = self.make(mode)
                if mode == 'enforce':
                    op.understanding = 'llm'
                    op.semantic_guards = 'enforce'
                self.assertEqual(set(self.quotes(op, 4)), {'Отправить заказ?'})
                self.assertEqual(set(self.adds(op, 3)), {'Добавлено. Текущая корзина:'})
                self.assertNotIn('last_variant', op.store.get_session(C))

    def booking_quote(self, op, guests, customer=C):
        when = (datetime.now(timezone.utc) + timedelta(days=1)).astimezone(MSK).strftime('%d.%m в 18:30')
        state = op.store.get_session(customer)
        state.pop('booking_form', None)
        op.store.save_session(customer, state, expected_version=state['version'])
        return op.dialogue.booking(customer, f'столик на {guests} гостей {when}')['text']

    def test_table_request_question(self):
        op = self.make('verified')
        values = []
        for i in range(6):
            op.current_turn_id = f'b{i % 2}'
            text = self.booking_quote(op, 2)
            tail = text[text.index('Грибоедова, 106. ') + len('Грибоедова, 106. '):]
            if tail.startswith('Наличие места подтвердит кофейня. '):
                tail = tail[len('Наличие места подтвердит кофейня. '):]
            self.assertEqual(text.count('Наличие места подтвердит кофейня.'), 1, text)
            values.append(tail)
        self.assert_varied(values, 'table_request_q')
        op = self.make('code')
        text = self.booking_quote(op, 2)
        self.assertTrue(text.endswith('Наличие места подтвердит кофейня. Отправить заявку?'), text)


class Plurals(Env, unittest.TestCase):
    CASES = {1: '1 гость', 2: '2 гостя', 5: '5 гостей', 11: '11 гостей', 21: '21 гость', 22: '22 гостя'}

    def test_count_ru_forms(self):
        for n, expected in self.CASES.items():
            self.assertEqual(count_ru(n, 'гость'), expected)
        self.assertEqual(count_ru(2, 'напиток'), '2 напитка')
        self.assertEqual(count_ru(5, 'напиток'), '5 напитков')
        self.assertEqual(count_ru(21, 'напиток'), '21 напиток')

    def test_booking_quote_guests(self):
        op = self.make('code')
        for n in (1, 2, 5, 11, 20):
            with self.subTest(n=n):
                text = Variants.booking_quote(self, op, n)
                self.assertIn('Заявка на столик: ' + count_ru(n, 'гость') + ', ', text)
        self.assertIn('5 гостей', Variants.booking_quote(self, op, 5))

    def test_booking_lists(self):
        op = self.make('legacy')
        starts = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        for n in (1, 5, 11):
            key = op.store.prepare_booking(C, n, starts)
            op.store.create_booking(C, key)
        staff = op._staff('telegram:777:555')['text']
        for n in (1, 5, 11):
            self.assertIn(': ' + count_ru(n, 'гость') + ', ', staff)
        self.assertNotIn('5 гостя', staff)
        self.assertNotIn('1 гостя', staff)
        mine = op.dialogue.route(C, 'мои заявки')
        if mine is not None:
            for n in (1, 5, 11):
                self.assertIn(': ' + count_ru(n, 'гость') + ', ', mine['text'])

    def test_estimate_total_cups(self):
        op = self.make('legacy')
        reply = op.dialogue.estimate(C, 'посчитайте два латте и капучино')
        self.assertIn('Итого: 900 ₽ за 3 напитка.', reply['text'])
        reply = op.dialogue.estimate(C, 'сколько стоят 2 латте и 3 капучино')
        self.assertIn(' за 5 напитков.', reply['text'])


class StartCartNotice(Env, unittest.TestCase):
    """/start with a saved basket (dialogue_modes.cart_notice)."""

    class HTTP:
        def __init__(self):self.calls = []

        def request(self, method, params, files=None):
            self.calls.append((method, copy.deepcopy(params)))
            if method == 'getMe':return {'id': BOT, 'is_bot': True, 'username': 'example_coffee_bot'}
            if method == 'getWebhookInfo':return {'url': ''}
            return {'message_id': len(self.calls)}

    def adapter(self, mode):
        from core.telegram import Adapter
        self.live = self.make(mode)
        env = patch.dict('os.environ', {'KOFE_EXPECTED_BOT_ID': str(BOT), 'KOFE_EXPECTED_BOT_USERNAME': 'example_coffee_bot'})
        env.start()
        self.addCleanup(env.stop)
        test = Operator(CATALOG, Path(self.tmp.name) / 'test.sqlite', llm=False, staff_ids=[])
        self.addCleanup(test.close)
        self.http = self.HTTP()
        self.ad = Adapter(self.live, self.http, Path(self.tmp.name) / 'journal.sqlite', ROOT, test_operator=test)
        self.addCleanup(self.ad.journal.close)
        self.ad.startup()
        self.uid = 0
        return self.ad

    def start(self):
        self.uid += 1
        msg = {'message_id': self.uid, 'chat': {'id': 123, 'type': 'private'}, 'from': {'id': 123, 'is_bot': False}, 'text': '/start'}
        self.assertEqual(self.ad.process({'update_id': self.uid, 'message': msg}), 'sent')
        return [p for m, p in self.http.calls if m == 'sendMessage'][-1]['text']

    def customer(self):return f'telegram:{BOT}:123'

    def text(self, value, extra=None):
        self.uid += 1
        msg = {'message_id': self.uid, 'chat': {'id': 123, 'type': 'private'}, 'from': {'id': 123, 'is_bot': False},
               'date': int(datetime.now(timezone.utc).timestamp()), 'text': value}
        msg.update(extra or {})
        return self.ad.process({'update_id': self.uid, 'message': msg})

    def test_forwarded_takeaway_words_are_data_not_the_guest(self):
        """a forwarded «заберу с собой» (relayed_message, the consent guard's marker) never sets visit_mode;
        the guest's own words still do."""
        for mode in ('legacy', 'verified'):
            with self.subTest(mode=mode):
                self.adapter(mode)
                self.put(self.live, ('D05',), customer=self.customer())
                self.start()
                forwarded = {'forward_origin': {'type': 'user', 'date': 1, 'sender_user': {'id': 77, 'is_bot': False, 'first_name': 'X'}}}
                for extra in (forwarded, {'via_bot': {'id': 78, 'is_bot': True, 'first_name': 'B'}}):
                    self.text('заберу с собой', extra)
                    self.assertTrue(self.live.current_turn_relayed)
                    self.assertEqual(self.live._visit_mode(self.live.store.get_session(self.customer())), 'unknown')
                # A different own text: the same one within 10 s is an double send.
                self.text('я сам заберу с собой')
                self.assertFalse(self.live.current_turn_relayed)
                self.assertEqual(self.live._visit_mode(self.live.store.get_session(self.customer())), 'takeaway')

    def test_relayed_flag_on_the_operator_alone(self):
        op = self.make('verified')
        self.put(op, ('D05',))
        op.current_turn_relayed = True
        op._note_visit_mode(C, 'заберу с собой')
        self.assertEqual(op._visit_mode(op.store.get_session(C)), 'unknown')
        op.current_turn_relayed = False
        op._note_visit_mode(C, 'заберу с собой')
        self.assertEqual(op._visit_mode(op.store.get_session(C)), 'takeaway')

    def test_rollback_keeps_h3_sentence(self):
        for mode in ('legacy', 'code'):
            with self.subTest(mode=mode):
                self.adapter(mode)
                pickup = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
                self.put(self.live, ('D05', 'D01'), pickup, customer=self.customer())
                text = self.start()
                self.assertIn('У вас осталась корзина (заказ ещё не отправлен): 2 напитка на ', text)
                self.assertIn(', самовывоз' + when(pickup) + '.', text)
                self.put(self.live, ('D05',), datetime.now(timezone.utc) - timedelta(hours=1), customer=self.customer())
                self.assertIn('; время самовывоза устарело — укажите новое.', self.start())

    def test_unknown_visit_mode_is_neutral(self):
        for mode in ('verified',):
            with self.subTest(mode=mode):
                self.adapter(mode)
                pickup = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
                self.put(self.live, ('D05', 'D01', 'D11', 'D16', 'D10'), pickup, customer=self.customer())
                text = self.start()
                self.assertNotIn('самовывоз', text.casefold())
                self.assertIn('приготовим' + when(pickup), text)
                self.assertIn('5 напитков', text)
                self.assertIn('Продолжить или начать заново?', text)
                self.put(self.live, ('D05',), datetime.now(timezone.utc) - timedelta(hours=1), customer=self.customer())
                text = self.start()
                self.assertIn('указанное время устарело — укажите новое', text)
                self.assertNotIn('самовывоз', text.casefold())

    def test_takeaway_then_start_is_a_new_visit_in_verified(self):
        # The code rollback always prints the baseline «самовывоз к».
        self.adapter('verified')
        self.takeaway(self.live, self.customer())
        pickup = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
        self.put(self.live, ('D05', 'D01'), pickup, customer=self.customer())
        text = self.start()
        self.assertIn('Заказ ещё не отправлен: 2 напитка на ', text)
        if 'visit_mode' in self.live.store.get_session(self.customer()):
            self.assertIn(', самовывоз' + when(pickup) + '.', text)
        else:
            self.assertIn(', приготовим' + when(pickup) + '.', text)
            self.assertNotIn('самовывоз', text.casefold())
        self.adapter('code')
        self.takeaway(self.live, self.customer())
        self.put(self.live, ('D05', 'D01'), pickup, customer=self.customer())
        self.assertIn(', самовывоз' + when(pickup) + '.', self.start())

    def test_verified_variants_without_repeat(self):
        self.adapter('verified')
        openings = [re.split(r'(?<=[.!?])\s+', t.strip(), maxsplit=1)[0] for t in pool('start_cart_notice')]
        self.put(self.live, ('D05', 'D01'), customer=self.customer())
        total = sum(x['unit_price_rub'] for x in self.live.store.get_session(self.customer())['cart'])
        seen = []
        for i in range(6):
            self.live.current_turn_id = f's{i % 2}'
            notice = self.start().split('\n\n', 1)[1]
            self.assertIn(f'Заказ ещё не отправлен: 2 напитка на {total} ₽.', notice)
            self.assertTrue(notice.endswith('Продолжить или начать заново?'), notice)
            self.assertEqual(notice.count('?'), 1, notice)
            opening = notice.split(' Заказ ещё не отправлен', 1)[0]
            self.assertIn(opening, openings)
            seen.append(opening)
        for a, b in zip(seen, seen[1:]):
            self.assertNotEqual(a, b)
        self.assertGreater(len(set(seen)), 1)

    def test_code_mode_sentence_unchanged(self):
        self.adapter('code')
        self.put(self.live, ('D05', 'D01'), customer=self.customer())
        for _ in range(3):
            text = self.start()
            self.assertIn('У вас осталась корзина (заказ ещё не отправлен): 2 напитка на ', text)
        self.assertNotIn('last_variant', self.live.store.get_session(self.customer()))




if __name__ == '__main__':
    unittest.main()
