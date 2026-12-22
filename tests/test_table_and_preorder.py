"""a table request and a preorder live together, the preorder takes the known visit time, a repeated
«Как выглядят?» after an album is «фото выше», the «Заказ ещё не оформлен» disclaimer is never in
two replies in a row and a repeated mode:order reply differs from the recent ones.

Puppet model (scripted plans), temporary SQLite, the Telegram adapter with a fake HTTP client. No
network, no paid calls, nothing is sent to people. Verified mode only for the new behaviour; code
mode stays the baseline.
"""
import copy
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.paradnaya import Operator
from core.telegram import Adapter

ROOT = Path(__file__).resolve().parents[1]
BOT = 1234567890
CHAT = 4242
CLOSED = {'ready_to_checkout': False, 'open_question': False}
READY = {'ready_to_checkout': True, 'open_question': False}
OPEN = {'ready_to_checkout': False, 'open_question': True}
SERVICE = re.compile(r'напишите\s+«', re.I)
DISCLAIMER = re.compile(r'заказ\w*\s+(?:ещё|еще|пока)\s+не\s+оформлен', re.I)


def P(*ops, answers=(), workflow=CLOSED, reply=None, **extra):
    value = {'plan_version': 1, 'reply': 'Служебная метка.', 'operations': list(ops), 'answers': list(answers),
             'workflow': dict(workflow)}
    if reply is not None:
        value['customer_reply'] = reply
    value.update(extra)
    return value


def add(*items):
    return {'op': 'add_items', 'items': [dict(code=c, quantity=q, recipe=[], evidence=e) for c, q, e in items]}


def pickup(minutes, evidence):
    return {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': minutes}, 'evidence': evidence}


def book(minutes, text, guests=None, evidence=None):
    value = {'act': 'book_table', 'reply': 'Заявка на стол', 'answers': [], 'workflow': dict(CLOSED),
             'time': {'kind': 'table', 'text': text, 'value': {'kind': 'relative', 'minutes': minutes}}}
    if guests is not None:
        value.update(guests=guests, guests_evidence=evidence)
    return value


class HTTP:
    def __init__(self):
        self.calls = []

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params)))
        if method == 'getMe':
            return {'id': BOT, 'is_bot': True, 'username': 'example_coffee_bot'}
        if method == 'getWebhookInfo':
            return {'url': ''}
        if method == 'sendMediaGroup':
            return [{'message_id': len(self.calls) * 10 + i} for i in range(len(params.get('media') or []))]
        return {'message_id': len(self.calls)}


class Model:
    def __init__(self):
        self.value = None

    def complete(self, messages, *args, **kwargs):
        if self.value is None:
            from core.provider import ProviderError
            raise ProviderError('no scripted answer')
        return copy.deepcopy(self.value)


class Base(unittest.TestCase):
    MODE = 'verified'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if k not in {'KOFE_REPLY_MODE', 'OPENROUTER_API_KEY'}}
        env.update(KOFE_REPLY_MODE=self.MODE, KOFE_UNDERSTANDING='llm', KOFE_SEMANTIC_GUARDS='observe',
                   KOFE_TYPING='off', KOFE_EXPECTED_BOT_ID=str(BOT), KOFE_EXPECTED_BOT_USERNAME='example_coffee_bot')
        self.env = patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        path = Path(self.tmp.name)
        self.model = Model()
        self.live = Operator(ROOT / 'data/paradnaya.json', path / 'live.sqlite', llm=self.model, staff_ids=[])
        self.live.understanding = 'llm'
        self.live.semantic_guards = 'observe'
        self.test = Operator(ROOT / 'data/paradnaya.json', path / 'test.sqlite', llm=False, staff_ids=[])
        self.addCleanup(self.live.close)
        self.addCleanup(self.test.close)
        self.http = HTTP()
        self.ad = Adapter(self.live, self.http, path / 'journal.sqlite', ROOT, test_operator=self.test)
        self.addCleanup(self.ad.journal.close)
        self.ad.startup()
        self.uid = 0
        self.say('/start')
        self.say('mode:order', callback=True)

    @property
    def c(self):
        return f'telegram:{BOT}:{CHAT}'

    def say(self, text, plan=None, callback=False):
        """One guest turn -> (all bot texts of the turn, last buttons, photos sent)."""
        self.model.value = plan
        self.uid += 1
        before = len(self.http.calls)
        msg = {'message_id': self.uid, 'chat': {'id': CHAT, 'type': 'private'}, 'from': {'id': CHAT, 'is_bot': False},
               # a reply written in the second its question was delivered counts as written before it; the
               # guest answers later.
               'date': int(datetime.now(timezone.utc).timestamp()) + 1, 'text': text}
        update = {'update_id': self.uid, 'message': msg}
        if callback:
            msg['from'] = {'id': BOT, 'is_bot': True}
            update = {'update_id': self.uid, 'callback_query': {'id': str(self.uid), 'from': {'id': CHAT, 'is_bot': False},
                                                                'message': msg, 'data': text}}
        self.assertEqual(self.ad.process(update), 'sent')
        calls = self.http.calls[before:]
        texts = [p.get('text') or p.get('caption') or '' for m, p in calls if m in {'sendMessage', 'sendPhoto'}]
        for m, p in calls:
            if m == 'sendMediaGroup':
                texts += [x.get('caption') or '' for x in p.get('media') or []]
        buttons = []
        for m, p in calls:
            for row in (p.get('reply_markup') or {}).get('inline_keyboard', []) if isinstance(p.get('reply_markup'), dict) else []:
                buttons += [re.sub(r'^m:o:', '', b.get('callback_data', '')) for b in row]
        photos = sum(1 for m, _ in calls if m == 'sendPhoto') + sum(len(p.get('media') or []) for m, p in calls if m == 'sendMediaGroup')
        self.last_buttons = buttons
        self.raw_buttons = [b.get('callback_data', '') for m, p in calls if isinstance(p.get('reply_markup'), dict)
                            for row in p['reply_markup'].get('inline_keyboard', []) for b in row]
        return '\n'.join(t for t in texts if t), buttons, photos

    def state(self):
        return self.live.store.get_session(self.c)

    def orders(self):
        return [dict(x) for x in self.live.store.db.execute('SELECT id, total_rub, requested_pickup_at FROM cafe_orders')]

    def bookings(self):
        return [dict(x) for x in self.live.store.db.execute('SELECT id, guests, starts_at FROM table_bookings')]

    def button(self, prefix):
        found = [b for b in self.raw_buttons if re.sub(r'^m:o:', '', b).startswith(prefix)]
        self.assertTrue(found, (prefix, self.raw_buttons))
        return found[-1]


class TableAndPreorder(Base):
    """(a) the table request is kept when drinks are preordered."""

    def table_then_drinks(self):
        self.say('Нас пятеро', P(answers=[{'kind': 'clarify', 'slot': 'drink'}], workflow=OPEN, reply='Рада вам!'))
        text, buttons, _ = self.say('Хотим посидеть через час', book(60, 'через час'))
        self.assertTrue(any(b.startswith('p:bookconfirm:') for b in buttons), text)
        key = self.state()['booking_key']
        text, buttons, _ = self.say('И заказать заранее: два латте, три какао',
                                    P(add(('D05', 2, 'два латте'), ('D10', 3, 'три какао')), workflow=READY,
                                      reply='Два латте и три какао.'))
        return key, text, buttons

    def test_s12_both_summaries_each_with_its_button(self):
        key, text, buttons = self.table_then_drinks()
        state = self.state()
        self.assertEqual(sum(x['unit_price_rub'] * x['quantity'] for x in state['cart']), 1490)
        self.assertEqual(state['booking_key'], key)  # the table request is not lost
        self.assertNotRegex(text, SERVICE)            # no «напишите «…»» service phrase
        self.assertIn('Итого: 1490 ₽', text)
        self.assertIn('Заявка на столик: 5 гостей', text)
        self.assertTrue(any(b.startswith('p:confirm:') for b in buttons), buttons)
        self.assertTrue(any(b.startswith('p:bookside:') for b in buttons), buttons)
        self.assertEqual((self.orders(), self.bookings()), ([], []))  # a summary is never a commit

    def test_bare_yes_asks_which_step(self):
        self.table_then_drinks()
        text, buttons, _ = self.say('Да')
        self.assertIn('Отправить и заказ, и заявку на столик?', text)
        self.assertIn('«оба»', text)
        self.assertEqual(sorted(b.split(':')[1] for b in buttons), ['bookside', 'confirm'])
        self.assertEqual((self.orders(), self.bookings()), ([], []))
        self.assertEqual(self.state()['dialogue_state']['pending_action']['kind'], 'checkout_quote')

    def test_both_commits_both_with_the_visit_time(self):
        self.table_then_drinks()
        self.say('Да')
        text, _, _ = self.say('оба')
        orders, bookings = self.orders(), self.bookings()
        self.assertEqual(len(orders), 1)
        self.assertEqual(len(bookings), 1)
        self.assertEqual(orders[0]['total_rub'], 1490)
        self.assertTrue(orders[0]['requested_pickup_at'])
        self.assertEqual(datetime.fromisoformat(orders[0]['requested_pickup_at']),
                         datetime.fromisoformat(bookings[0]['starts_at']))
        self.assertIn('Заказ №1 зарегистрирован', text)
        self.assertIn('Заявка на столик №1', text)

    def test_side_button_registers_only_the_table(self):
        self.table_then_drinks()
        text, _, _ = self.say(self.button('p:bookside:'), callback=True)
        self.assertEqual((len(self.orders()), len(self.bookings())), (0, 1))
        self.assertIn('Заявка на столик №1', text)
        self.assertIn('Заказ напитков ещё ждёт подтверждения', text)
        self.say(self.button('p:confirm:'), callback=True)
        self.assertEqual((len(self.orders()), len(self.bookings())), (1, 1))

    def test_order_button_keeps_the_table_request(self):
        self.table_then_drinks()
        text, buttons, _ = self.say(self.button('p:confirm:'), callback=True)
        self.assertEqual((len(self.orders()), len(self.bookings())), (1, 0))
        self.assertIn('Заявка на столик ещё ждёт подтверждения', text)
        self.say(self.button('p:bookconfirm:'), callback=True)
        self.assertEqual((len(self.orders()), len(self.bookings())), (1, 1))

    def test_stale_side_button_does_nothing(self):
        self.table_then_drinks()
        side = self.button('p:bookside:')
        self.say(side, callback=True)
        text, _, _ = self.say(side, callback=True)
        self.assertEqual(len(self.bookings()), 1)
        self.assertEqual(len(self.orders()), 0)

    def test_r29_echo_consent_is_the_table(self):
        self.say('Нас двое, хотим прийти через час и посидеть', book(60, 'через час', 2, 'Нас двое'))
        self.say('И заранее закажем два флэт уайта к этому времени',
                 P(add(('D06', 2, 'два флэт уайта')), pickup(60, 'к этому времени'), workflow=READY))
        self.say('Да')
        self.say('Да, на двоих через час')
        self.assertEqual((len(self.orders()), len(self.bookings())), (0, 1))
        self.say('Да')
        self.assertEqual((len(self.orders()), len(self.bookings())), (1, 1))

    def test_echo_with_other_details_is_not_consent(self):
        self.say('Нас двое, хотим прийти через час и посидеть', book(60, 'через час', 2, 'Нас двое'))
        self.say('И заранее закажем два флэт уайта', P(add(('D06', 2, 'два флэт уайта')), workflow=READY))
        self.say('Да, на троих через час')
        self.say('Да, на двоих через три часа')
        self.assertEqual((self.orders(), self.bookings()), ([], []))

    def test_no_refuses_both(self):
        self.table_then_drinks()
        text, _, _ = self.say('Нет')
        self.assertIn('ни заказ, ни заявку', text)
        self.assertEqual((self.orders(), self.bookings()), ([], []))
        self.assertTrue(self.state()['cart'])

    def test_question_yes_is_not_consent(self):
        self.table_then_drinks()
        self.say('да?', P(answers=[{'kind': 'social', 'style': 'acknowledge'}], speech_act='question', reply='Слушаю.'))
        self.assertEqual((self.orders(), self.bookings()), ([], []))

    def test_table_question_shows_the_table_summary(self):
        self.table_then_drinks()
        text, buttons, _ = self.say('А столик?', P(speech_act='question', reply='Заявка на столик ждёт подтверждения.'))
        self.assertIn('Заявка на столик: 5 гостей', text)
        self.assertNotRegex(text, SERVICE)
        self.assertTrue(any(b.startswith('p:bookside:') for b in buttons), buttons)
        self.assertEqual((self.orders(), self.bookings()), ([], []))

    def test_book_table_beside_a_shown_order(self):
        self.say('Два латте', P(add(('D05', 2, 'Два латте')), workflow=READY))
        quote = self.state()['quote_key']
        text, buttons, _ = self.say('А столик на двоих через час?', book(60, 'через час', 2, 'на двоих'))
        state = self.state()
        self.assertEqual(state['quote_key'], quote)
        self.assertEqual(state['last_action'], 'quote')
        self.assertIn('Заявка на столик: 2 гостя', text)
        self.assertTrue(any(b.startswith('p:bookside:') for b in buttons), buttons)
        self.assertTrue(any(b == 'p:confirm:' + quote for b in buttons), buttons)

    def test_explicit_checkout_still_withdraws_the_table_request(self):
        self.say('Два латте', P(add(('D05', 2, 'Два латте')), workflow=CLOSED))
        self.say('Столик на двоих через час', book(60, 'через час', 2, 'на двоих'))
        text, _, _ = self.say('Лучше оформите заказ', P({'op': 'checkout_request', 'evidence': 'оформите заказ'}, workflow=READY))
        self.assertIn('Заявку на столик пока не отправляю.', text)
        self.assertEqual(self.state()['dialogue_state']['pending_action']['kind'], 'checkout_quote')
        self.assertNotIn('side_actions', self.state()['dialogue_state'])


class PreorderTime(Base):
    """(b) the preorder takes the visit time, no «самовывоз» without «с собой»."""

    def test_visit_time_goes_to_the_preorder(self):
        self.say('Мы вдвоём хотим зайти посидеть через час', P(answers=[{'kind': 'social', 'style': 'acknowledge'}],
                                                              reply='Будем рады вашему визиту!'))
        text, buttons, _ = self.say('Закажем заранее два капучино', P(add(('D04', 2, 'два капучино')), workflow=READY))
        self.assertIn('Приготовим к', text)
        self.assertNotIn('самовывоз', text.casefold())
        when = datetime.fromisoformat(self.state()['requested_pickup_at'])
        self.assertLess(abs((when - datetime.now(timezone.utc)).total_seconds() - 3600), 180)
        self.say('Да')
        self.assertTrue(self.orders()[0]['requested_pickup_at'])

    def test_takeaway_words_bring_samovyvoz(self):
        self.say('Мы вдвоём хотим зайти посидеть через час', P(answers=[{'kind': 'social', 'style': 'acknowledge'}]))
        self.say('Два капучино с собой', P(add(('D04', 2, 'два капучино')), workflow=READY))
        self.assertEqual(self.live._visit_mode(self.state()), 'takeaway')

    def test_guest_can_change_the_time(self):
        self.say('Мы вдвоём хотим зайти посидеть через час', P(answers=[{'kind': 'social', 'style': 'acknowledge'}]))
        self.say('Закажем заранее два капучино', P(add(('D04', 2, 'два капучино')), workflow=READY))
        first = datetime.fromisoformat(self.state()['requested_pickup_at'])
        self.say('Лучше через полчаса', P(pickup(30, 'через полчаса'), workflow=READY))
        second = datetime.fromisoformat(self.state()['requested_pickup_at'])
        self.assertLess(second, first - timedelta(minutes=20))

    def test_no_visit_time_no_invented_time(self):
        self.say('Закажем два капучино', P(add(('D04', 2, 'два капучино')), workflow=READY))
        self.assertFalse(self.state().get('requested_pickup_at'))


class AlbumRepeat(Base):
    """(c) a repeated «Как выглядят?» of an album already shown -> «фото выше»."""

    def test_album_then_repeat(self):
        _, _, photos = self.say('Что есть без кофе?', P(speech_act='question', browse_category='no_coffee',
                                                         reply='Без кофе есть какао, чаи и лимонад.'))
        self.assertGreaterEqual(photos, 2)
        text, _, photos = self.say('Как выглядят?', P(speech_act='question', photo_codes=['D10', 'D14', 'D15', 'D20'],
                                                      reply='Можно сравнить по фото.'))
        self.assertEqual(photos, 0)
        self.assertIn('выше', text)

    def test_one_drink_of_the_album_once_then_above(self):
        self.say('Что есть без кофе?', P(speech_act='question', browse_category='no_coffee', reply='Без кофе есть какао.'))
        _, _, photos = self.say('Как выглядит какао?', P(speech_act='question', photo_codes=['D10'], reply='Вот какао.'))
        self.assertEqual(photos, 1)
        text, _, photos = self.say('Как выглядит какао?', P(speech_act='question', photo_codes=['D10'], reply='Вот какао.'))
        self.assertEqual(photos, 0)
        self.assertIn('выше', text)


class DisclaimerOnce(Base):
    """(d) «Заказ ещё не оформлен» is never in two replies in a row."""

    TURNS = (('Латте', ('D05', 1, 'Латте'), 'Отличный выбор! Заказ ещё не оформлен — дальше появится сводка.'),
             ('И капучино', ('D04', 1, 'капучино'), 'Добавим капучино. Заказ ещё не оформлен — появится обновлённая сводка.'),
             ('А ещё какао', ('D10', 1, 'какао'), 'Добавим какао. Заказ пока не оформлен — дальше появится новая сводка.'),
             ('И раф', ('D07', 1, 'раф'), 'Добавим раф, заказ пока не оформлен.'))

    def run_turns(self):
        hits = []
        for text, item, reply in self.TURNS:
            shown, _, _ = self.say(text, P(add(item), workflow=READY, reply=reply))
            hits.append(bool(DISCLAIMER.search(shown)))
        return hits

    def test_never_twice_in_a_row(self):
        hits = self.run_turns()
        self.assertEqual(hits, [True, False, True, False])
        self.assertEqual(len(self.state()['cart']), 4)


class ModeOrderDistinct(Base):
    """(e) a repeated mode:order differs from each of the recent replies."""

    def cycle(self, times):
        replies = []
        for _ in range(times):
            replies.append(self.say('/start')[0])
            replies.append(self.say('mode:order', callback=True)[0])
        return replies

    def test_with_a_saved_basket(self):
        self.say('Латте', P(add(('D05', 1, 'Латте')), workflow=CLOSED))
        replies = self.cycle(4)
        orders = replies[1::2]
        for i, reply in enumerate(orders):
            for previous in orders[max(0, i - 3):i]:
                self.assertNotEqual(reply, previous)
            self.assertIn('Заказ ещё не отправлен: 1 напиток', reply)

    def test_with_an_empty_basket(self):
        orders = self.cycle(4)[1::2]
        for i, reply in enumerate(orders):
            for previous in orders[max(0, i - 3):i]:
                self.assertNotEqual(reply, previous)
            self.assertTrue(reply.startswith('Здравствуйте!'), reply)


class ModeOrderCode(ModeOrderDistinct):
    MODE = 'code'

    def test_with_a_saved_basket(self):
        self.say('/add D05')
        orders = self.cycle(3)[1::2]
        self.assertEqual(len(set(orders)), 1)
        self.assertTrue(orders[0].startswith('Здравствуйте! Что вам приготовить? ☕'))
        self.assertIn('У вас осталась корзина (заказ ещё не отправлен)', orders[0])
        self.assertNotIn('recent_variants', self.state())

    def test_with_an_empty_basket(self):
        orders = self.cycle(3)[1::2]
        self.assertEqual(set(orders), {'Здравствуйте! Что вам приготовить? ☕'})


if __name__ == '__main__':
    unittest.main()
