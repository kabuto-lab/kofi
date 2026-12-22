"""

The main rule: after any reply of the barista, or any message of a paused chat,
nothing that waited for a consent before it can be confirmed, by a «да» or by an
old button. The cart stays. Without KOFE_OPERATOR_API no line of this runs.

The real adapter and operator with a fake HTTP client, a puppet model, a
temporary SQLite and the virtual clock of test_consent_timing. No network,
no paid calls, nothing is sent to people; names and numbers are invented.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import panel_handoff, telegram
from core.panel_channels import TelegramSender, registry
from core.panel_handoff import Handoff, NOTICE_MARK, OPERATOR_MARK, PanelError
from core.telegram import TelegramError
from test_consent_timing import (BOT, CHAT, CODE_MODE, HTTP, READY, ROOT, Base, P, VDatetime,
                                       advance, checkout, timezone)

BARISTA = SimpleNamespace(key_id=3, name='Ирина', role='operator')
GUEST = f'telegram:{BOT}:{CHAT}'


class Sender:
    """A channel with a chosen outcome; hook runs while the request is in flight."""

    def __init__(self, outcome='sent', hook=None):
        self.outcome, self.hook, self.texts = outcome, hook, []

    def send_text(self, customer_id, text):
        self.texts.append((customer_id, text))
        if self.hook is not None:
            self.hook()
        return {'status': self.outcome, 'message_id': 900 + len(self.texts)}


class PanelBase(Base):
    def setUp(self):
        # Base restores the environment it found, and that one has the flag on:
        # this cleanup runs after it and leaves nothing for the next tests.
        outer = patch.dict(os.environ)
        outer.start()
        self.addCleanup(outer.stop)
        with patch.dict(os.environ, {'KOFE_OPERATOR_API': 'on'}):
            super().setUp()
        self.addCleanup(panel_handoff.PANEL_DOWN.clear)
        self.handoff = self.ad.handoff
        self.addCleanup(self.handoff.close)
        self.ids = 0

    def pause(self, enabled=False, scope=None):
        if scope == '*':
            return self.handoff.set_global(BARISTA, enabled)
        return self.handoff.set_chat(BARISTA, self.c, enabled)

    def resume(self):
        advance(20)
        self.pause(True)

    def reply(self, text='Здравствуйте, это бариста. Минуту, уточню.', sender=None, key=None):
        self.ids += 1
        return self.handoff.send_reply(BARISTA, self.c, text, key or 'client-%04d' % self.ids,
                                       sender or TelegramSender(self.ad))

    def update(self, text=None, data=None):
        self.uid += 1
        sender = {'id': CHAT, 'is_bot': False, 'first_name': 'Мария'}
        chat = {'id': CHAT, 'type': 'private'}
        if data is None:
            return {'update_id': self.uid, 'message': {
                'message_id': self.uid, 'chat': chat, 'from': sender, 'text': text,
                'date': int(VDatetime.now(timezone.utc).timestamp())}}
        return {'update_id': self.uid, 'callback_query': {
            'id': 'cb-%d' % self.uid, 'data': data, 'from': sender, 'message': {
                'message_id': self.http.next_id, 'chat': chat, 'from': {'id': BOT, 'is_bot': True},
                'reply_markup': {'inline_keyboard': [[{'text': 'Подтвердить заказ', 'callback_data': data}]]}}}}

    def held(self, text=None, data=None):
        """One guest message or button of a paused chat; -> HTTP calls it caused."""
        before, calls = len(self.http.calls), self.model.calls
        self.assertEqual(self.ad.process(self.update(text, data)), 'paused')
        self.assertEqual(self.model.calls, calls)
        return self.http.calls[before:]

    def cart(self):
        return [(x['code'], x['quantity']) for x in self.state()['cart']]

    def words(self, source='operator'):
        return [x['content'] for x in self.state()['history'] if x.get('source') == source]

    def notice(self, text='Заказ №5 готов к выдаче: латте.', sender=None):
        return self.handoff.send_notice(self.c, text, sender or TelegramSender(self.ad))

    def assert_nothing_waits(self):
        state = self.state()
        data = state.get('dialogue_state') or {}
        self.assertIsNone(data.get('pending_action'))
        self.assertFalse(data.get('side_actions'))
        self.assertIsNone(state['quote_key'])
        for key in ('offer', 'cancel_key', 'booking_key', 'cancel_booking_key', 'step_parked'):
            self.assertNotIn(key, state)
        for sql in ('SELECT count(*) FROM booking_quotes WHERE customer_id=? AND active=1',
                    'SELECT count(*) FROM customer_cancellations WHERE customer_id=? AND consumed_at IS NULL',
                    'SELECT count(*) FROM booking_cancellations WHERE customer_id=? AND consumed_at IS NULL'):
            self.assertEqual(self.live.store.db.execute(sql, (self.c,)).fetchone()[0], 0, sql)

    def statuses(self):
        db = self.live.store.db
        return ([r[0] for r in db.execute('SELECT status FROM cafe_orders ORDER BY id')],
                [r[0] for r in db.execute('SELECT status FROM table_bookings ORDER BY id')])


class Paused(PanelBase):
    def test_yes_on_a_pause_is_kept_for_the_barista_and_orders_nothing(self):
        self.quote()
        advance(5)
        self.pause()
        self.assertEqual(self.held('да'), [])
        self.assertEqual(self.ledger(), ([], []))
        self.assertEqual(self.cart(), [('D05', 1)])
        self.assert_nothing_waits()
        row = self.ad.journal.audit.read(CHAT)[-1]
        self.assertEqual((row['status'], row['reason'], row['input_text']), ('ignored', 'operator_paused', 'да'))
        self.assertEqual(self.ad.journal.db.execute('SELECT state FROM updates WHERE update_id=?',
                                                    (self.uid,)).fetchone()[0], 'ignored')
        [message] = self.handoff.messages(self.c)
        self.assertEqual({k: message[k] for k in ('from', 'text', 'delivery', 'ref', 'kind')},
                         {'from': 'guest', 'text': 'да', 'delivery': None, 'ref': self.uid, 'kind': 'text'})

    def test_a_button_on_a_pause_only_stops_its_spinner(self):
        self.quote()
        key = self.state()['quote_key']
        self.pause()
        self.assertEqual(self.held(data='m:o:p:confirm:' + key),
                         [('answerCallbackQuery', {'callback_query_id': 'cb-%d' % self.uid})])
        self.assertEqual(self.ledger(), ([], []))
        messages = self.handoff.messages(self.c)
        self.assertEqual([(x['kind'], x['text']) for x in messages], [('button', 'Подтвердить заказ')])
        self.assertNotIn(key, json.dumps(messages, ensure_ascii=False))

    def test_commands_are_silent_and_the_same_update_is_a_duplicate(self):
        self.pause()
        for text in ('/start', '/clear', '/checkout'):
            self.assertEqual(self.held(text), [])
        self.uid -= 1
        self.assertEqual(self.ad.process(self.update('/checkout')), 'duplicate')
        self.assertEqual(len(self.handoff.messages(self.c)), 3)

    def test_the_common_switch_holds_every_chat_and_one_chat_only_itself(self):
        other = f'telegram:{BOT}:55'
        self.pause(scope='*')
        self.assertTrue(self.handoff.is_paused(self.c))
        self.assertTrue(self.handoff.is_paused(other))
        self.assertTrue(self.handoff.chat_autoreply(self.c))
        self.pause(True, scope='*')
        self.pause()
        self.assertTrue(self.handoff.autoreplies())
        self.assertFalse(self.handoff.is_paused(other))
        self.assertEqual(self.handoff.paused_chats(), [self.c])
        again = Handoff(self.handoff.path)  # a restart keeps the switches
        self.addCleanup(again.close)
        self.assertTrue(again.is_paused(self.c))


class ConsentAfterTheBarista(PanelBase):
    def test_yes_after_the_baristas_words_orders_nothing(self):
        self.quote()
        advance(5)
        self.pause()
        self.reply('Латте сегодня только на овсяном, подойдёт?')
        self.resume()
        self.msg('да', P(honest='Что вам приготовить?'))
        self.assertEqual(self.ledger(), ([], []))
        self.assertEqual(self.cart(), [('D05', 1)])
        # A new summary and a new consent work as always.
        advance(20)
        self.msg('Оформите заказ', P(checkout('Оформите заказ'), workflow=READY, honest='Проверьте заказ.'))
        self.assertEqual(self.ledger(), ([], []))
        advance(20)
        self.msg('да')
        self.assertEqual(self.ledger(), ([1], []))

    def test_yes_right_after_the_switch_without_new_words_shows_the_summary_again(self):
        self.quote()
        advance(5)
        self.pause()
        self.resume()
        reply, datas = self.msg('да')
        self.assertEqual(self.ledger(), ([], []))
        self.assertIn('310 ₽', reply)
        self.assertTrue(any('p:confirm:' in x for x in datas), datas)
        advance(20)
        self.msg('да')
        self.assertEqual(self.ledger(), ([1], []))

    def test_the_common_switch_withdraws_consent_as_well(self):
        self.quote()
        advance(5)
        self.pause(scope='*')
        advance(20)
        self.pause(True, scope='*')
        self.msg('да')
        self.assertEqual(self.ledger(), ([], []))

    def test_an_old_order_button_is_stale(self):
        self.quote()
        order = 'm:o:p:confirm:' + self.state()['quote_key']
        self.pause()
        self.reply()
        self.resume()
        reply, _ = self.button(order)
        self.assertIn('устарел', reply)
        self.assertEqual(self.ledger(), ([], []))
        self.assertEqual(self.cart(), [('D05', 1)])

    def test_an_order_cancellation_is_not_confirmed(self):
        self.quote()
        advance(5)
        self.msg('да')
        advance(20)
        self.msg('/cancel')
        key = self.state().get('cancel_key')
        self.assertTrue(key, self.state().get('last_action'))
        self.pause()
        self.reply('Мы уже начали готовить ваш латте.')
        self.resume()
        self.msg('да', P(honest='Поняла.'))
        self.button('m:o:p:cancel:' + key)
        self.assertEqual(self.statuses(), (['pending'], []))
        self.assert_nothing_waits()

    @unittest.skipIf(CODE_MODE, 'the table path is verified-mode')
    def test_a_table_request_and_its_cancellation_are_not_confirmed(self):
        self.table()
        key = self.state()['booking_key']
        self.pause()
        self.reply('На это время свободен только стол у входа.')
        self.resume()
        self.msg('да', P(honest='Поняла.'))
        self.button('m:o:p:bookconfirm:' + key)
        self.assertEqual(self.ledger(), ([], []))
        advance(20)
        self.table()
        advance(20)
        self.msg('да')
        self.assertEqual(self.statuses(), ([], ['pending']))
        advance(20)
        self.msg('/cancel_booking')
        key = self.state().get('cancel_booking_key')
        self.assertTrue(key, self.state().get('last_action'))
        self.pause()
        self.held('да')
        self.resume()
        self.msg('да', P(honest='Поняла.'))
        self.button('m:o:p:bookcancel:' + key)
        self.assertEqual(self.statuses(), ([], ['pending']))

    @unittest.skipIf(CODE_MODE, 'two waiting steps are verified-mode')
    def test_an_order_and_a_table_waiting_together_are_both_withdrawn(self):
        self.quote(latency=1.0)
        advance(5)
        self.table('А столик на двоих через 2 часа?')
        state = self.state()
        side = state['dialogue_state']['side_actions'][0]['id']
        order = state['quote_key']
        self.pause()
        self.reply()
        self.resume()
        for text in ('оба', 'да'):
            self.msg(text, P(honest='Поняла.'))
            advance(20)
        self.button('m:o:p:bookside:' + side)
        self.button('m:o:p:confirm:' + order)
        self.assertEqual(self.ledger(), ([], []))
        self.assert_nothing_waits()

    @unittest.skipIf(CODE_MODE, 'two waiting steps are verified-mode')
    def test_both_waiting_steps_are_gone_before_the_next_turn_begins(self):
        self.quote(latency=1.0)
        advance(5)
        self.table('А столик на двоих через 2 часа?')
        self.assertTrue(self.state()['dialogue_state']['side_actions'])
        self.pause()
        self.held('оба')
        self.assert_nothing_waits()
        self.assertEqual(self.cart(), [('D05', 1)])

    def test_an_offer_is_withdrawn_and_the_cart_is_kept(self):
        self.quote()
        state = self.state()
        items = [{'code': 'D01', 'quantity': 1, 'modifiers': []}]
        state.update(last_action='offer_add', offer={'items': items})
        self.live.store.save_session(self.c, state, expected_version=state['version'])
        prepared = self.live.store.propose_pending_action(self.c, 'offer_add', {'items': items})
        action = prepared['dialogue_state']['pending_action']['id']
        self.live.store.ack_pending_delivery(self.c, action, {'message_id': self.http.next_id})
        self.pause()
        self.reply()
        self.resume()
        self.msg('да', P(honest='Поняла.'))
        self.button('m:o:p:offer:' + action)
        self.assertEqual(self.cart(), [('D05', 1)])

    def test_a_turn_begun_before_the_pause_is_finished_and_its_summary_is_not_confirmed(self):
        done = []
        original = self.model.complete

        def complete(messages, *args, **kwargs):
            if not done:
                done.append(self.pause())
            return original(messages, *args, **kwargs)
        self.model.complete = complete
        self.quote()
        self.assertEqual(done, [False])
        self.assertEqual(self.http.calls[-1][0], 'sendMessage')  # the turn was answered
        self.assertEqual(self.state()['last_action'], 'quote')
        self.held('да')
        self.assertEqual(self.ledger(), ([], []))
        self.resume()
        self.msg('да', P(honest='Поняла.'))
        self.assertEqual(self.ledger(), ([], []))

    def test_a_reply_sent_while_the_bot_answers(self):
        """The guest reads the barista first; the history keeps the bot's whole turn and
        then the barista's words; the summary of that turn cannot be confirmed."""
        done = []
        original = self.model.complete

        def other_thread():
            self.pause()
            self.reply('Бариста: сейчас отвечу сама.')
            self.handoff.close()

        def complete(messages, *args, **kwargs):
            if not done:
                done.append(1)
                thread = threading.Thread(target=other_thread)
                thread.start()
                thread.join()
            return original(messages, *args, **kwargs)
        self.model.complete = complete
        self.quote()
        texts = [p['text'] for m, p in self.http.calls if m == 'sendMessage'][-2:]
        self.assertEqual(texts[0], 'Бариста: сейчас отвечу сама.')
        self.assertIn('310 ₽', texts[1])
        self.resume()
        self.msg('да', P(honest='Поняла.'))
        self.assertEqual(self.ledger(), ([], []))
        self.assertEqual([(x['role'], x['source']) for x in self.state()['history'][-5:]],
                         [('user', 'delivered'), ('assistant', 'label'), ('assistant', 'operator'),
                          ('user', 'delivered'), ('assistant', 'delivered')])

    def test_a_reply_in_flight_withdraws_consent_on_every_turn_until_it_is_known(self):
        release, sending = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.pause()
        sender = Sender(hook=lambda: (sending.set(), release.wait(20)))

        def send():
            self.reply('Одну минуту', sender=sender)
            self.handoff.close()
        thread = threading.Thread(target=send)
        thread.start()
        self.assertTrue(sending.wait(20))
        self.resume()
        self.quote()
        self.assertEqual(self.words(), [])  # not proved yet: not in the history
        advance(5)
        self.msg('да', P(honest='Поняла.'))
        self.assertEqual(self.ledger(), ([], []))
        advance(20)
        self.msg('Оформите заказ', P(checkout('Оформите заказ'), workflow=READY, honest='Проверьте заказ.'))
        release.set()
        thread.join(20)
        advance(20)
        self.msg('да', P(honest='Поняла.'))  # its words arrived after that summary
        self.assertEqual(self.ledger(), ([], []))
        self.assertEqual(self.words(), [OPERATOR_MARK + '\nОдну минуту'])

    def test_in_a_training_dialogue_the_bot_is_silent_and_both_stores_lose_consent(self):
        demo = self.c + ':demo:1'
        self.ad.modes.save_context(CHAT, {'customer': demo, 'scenario': 'angry', 'history': [], 'turns': 0,
                                          'pending': None})
        with self.ad.journal.db as db:
            db.execute("INSERT INTO metadata VALUES(?,'test') ON CONFLICT(key) DO UPDATE SET value='test'",
                       ('dialogue_mode:%d' % CHAT,))
        sessions = ((self.live, self.c), (self.test, self.c), (self.test, demo))
        for operator, name in sessions:
            state = operator.store.get_session(name)
            state['cart'] = [operator.catalog.price_line('D05', 1, [])]
            state, _ = operator.store.save_plan_with_quote(name, state, state['version'])
            operator.store.ack_pending_delivery(name, state['dialogue_state']['pending_action']['id'], {'message_id': 5})
        self.pause()
        self.assertEqual(self.held('да'), [])
        # A training message is marked in the journal and is not shown to the barista.
        self.assertEqual(self.handoff.messages(self.c), [])
        row = self.ad.journal.db.execute('SELECT state_before,reason FROM dialogue_audit WHERE update_id=?', (self.uid,)).fetchone()
        self.assertEqual((json.loads(row[0]), row[1]), ({'dialogue_mode': 'test'}, 'operator_paused'))
        self.reply('Мы открыты до десяти.')
        self.resume()
        self.msg('да', P(honest='Поняла.'))
        for operator, name in sessions:
            state = operator.store.get_session(name)
            self.assertEqual(operator.store.list_orders(name), [], name)
            self.assertIsNone(state['quote_key'], name)
            self.assertEqual([x['code'] for x in state['cart']], ['D05'])
        # The barista's words are part of the real conversation only.
        self.assertEqual(len(self.words()), 1)
        self.assertNotIn('да', [x['content'] for x in self.state()['history']])
        for name in (self.c, demo):
            self.assertNotIn('operator', [x.get('source') for x in self.test.store.get_session(name)['history']])

    def test_the_ordinary_mode_creates_no_training_session(self):
        rows = lambda: self.test.store.db.execute('SELECT customer_id,state FROM order_sessions').fetchall()
        with self.test.store.db as db:
            db.execute('DELETE FROM order_sessions')
        self.pause()
        self.held('да')
        self.resume()
        self.msg('Спасибо', P(honest='Пожалуйста.'))
        self.assertEqual(rows(), [])


class ConsentAfterAPhoneReply(PanelBase):
    """The cafe answered from its own phone: no panel, no pause, the bot is switched on."""

    def phone(self, text='Сделаем к семи, хорошо?', ref=70001):
        self.handoff.record_phone_reply(self.c, text, int(VDatetime.now(timezone.utc).timestamp()), ref)

    def test_an_old_yes_and_an_old_button_place_nothing(self):
        for by_button in (False, True):
            with self.subTest(by_button=by_button):
                self.quote()
                order = 'm:o:p:confirm:' + self.state()['quote_key']
                advance(20)
                self.phone(ref=70001 + by_button)
                if by_button:
                    reply, _ = self.button(order)
                    self.assertIn('устарел', reply)
                else:
                    self.msg('да', P(honest='Хорошо.'))
                self.assertEqual(self.ledger(), ([], []))
                self.assertEqual(self.cart()[0][0], 'D05')
                self.assertEqual(len(self.words()), 1 + by_button)
                advance(20)

    def test_an_order_cancellation_is_not_confirmed(self):
        self.quote()
        advance(5)
        self.msg('да')
        advance(20)
        self.msg('/cancel')
        key = self.state().get('cancel_key')
        self.assertTrue(key, self.state().get('last_action'))
        advance(20)
        self.phone('Уже готовим ваш латте.')
        self.msg('да', P(honest='Поняла.'))
        self.button('m:o:p:cancel:' + key)
        self.assertEqual(self.statuses(), (['pending'], []))

    @unittest.skipIf(CODE_MODE, 'the table path is verified-mode')
    def test_a_table_request_is_not_confirmed(self):
        self.table()
        key = self.state()['booking_key']
        advance(20)
        self.phone('Свободен только стол у входа.')
        self.msg('да', P(honest='Поняла.'))
        self.button('m:o:p:bookconfirm:' + key)
        self.assertEqual(self.ledger(), ([], []))

    def test_the_same_ref_is_one_row_with_the_number_of_the_journal(self):
        self.phone()
        self.phone()
        self.phone('Другой текст')
        [message] = self.handoff.messages(self.c)
        self.assertEqual({k: message[k] for k in ('from', 'text', 'delivery', 'ref', 'operatorName')},
                         {'from': 'operator', 'text': 'Сделаем к семи, хорошо?', 'delivery': 'sent', 'ref': 70001,
                          'operatorName': 'С телефона кофейни'})
        self.msg('Спасибо', P(honest='Пожалуйста.'))
        self.phone()  # repeated after the bot has taken it
        advance(20)
        self.msg('Хорошо', P(honest='Ждём вас.'))
        self.assertEqual(self.words(), [OPERATOR_MARK + '\nСделаем к семи, хорошо?'])
        # The same number of another guest is another message.
        self.handoff.record_phone_reply('whatsapp:lid123456789', 'Здравствуйте', None, 70001)
        self.assertEqual(len(self.handoff.messages('whatsapp:lid123456789')), 1)


class ConsentAfterANotice(PanelBase):
    """A notice of the cafe about another order or table, the bot is switched on."""

    def test_yes_after_a_delivered_notice_does_not_place_the_waiting_order(self):
        self.quote()
        advance(20)
        self.assertEqual(self.notice()['status'], 'sent')
        self.msg('да', P(honest='Хорошо.'))
        self.assertEqual(self.ledger(), ([], []))
        self.assertEqual(self.cart(), [('D05', 1)])
        self.assertEqual(self.words('cafe'), [NOTICE_MARK + '\nЗаказ №5 готов к выдаче: латте.'])
        # The price of it: one more summary, then the order is placed as always.
        advance(20)
        self.msg('Оформите заказ', P(checkout('Оформите заказ'), workflow=READY, honest='Проверьте заказ.'))
        self.assertEqual(self.ledger(), ([], []))
        advance(20)
        self.msg('да')
        self.assertEqual(self.ledger(), ([1], []))

    def test_yes_after_a_notice_with_an_unknown_outcome_only_shows_the_summary_again(self):
        self.quote()
        old = self.state()['quote_key']
        advance(20)
        self.assertEqual(self.notice(sender=Sender('unknown'))['status'], 'unknown')
        reply, _ = self.msg('да')
        self.assertEqual(self.ledger(), ([], []))
        self.assertIn('310 ₽', reply)
        self.assertNotIn(self.state()['quote_key'], (None, old))
        self.assertEqual(self.cart(), [('D05', 1)])
        self.assertEqual(self.words('cafe'), [])  # not proved: not the bot's memory
        advance(20)
        self.msg('да')
        self.assertEqual(self.ledger(), ([1], []))

    def test_an_old_button_after_a_notice_is_stale(self):
        for status in ('sent', 'unknown'):
            with self.subTest(status=status):
                self.quote()
                order = 'm:o:p:confirm:' + self.state()['quote_key']
                self.notice(sender=Sender(status))
                reply, _ = self.button(order)
                self.assertIn('устарел', reply)
                self.assertEqual(self.ledger(), ([], []))
                advance(20)

    def test_a_cancellation_is_not_confirmed_after_a_notice(self):
        self.quote()
        advance(5)
        self.msg('да')
        for status, by_button in (('sent', False), ('unknown', False), ('sent', True)):
            with self.subTest(status=status, by_button=by_button):
                advance(20)
                self.msg('/cancel')
                key = self.state().get('cancel_key')
                self.assertTrue(key, self.state().get('last_action'))
                advance(20)
                self.notice('Заказ №1 принят кофейней.', Sender(status))
                if by_button:
                    self.button('m:o:p:cancel:' + key)
                else:
                    self.msg('да', P(honest='Поняла.'))
                self.assertEqual(self.statuses(), (['pending'], []))
                self.assert_nothing_waits()

    @unittest.skipIf(CODE_MODE, 'the table path is verified-mode')
    def test_a_table_request_and_its_cancellation_are_not_confirmed_after_a_notice(self):
        for status in ('sent', 'unknown'):
            self.table()
            key = self.state()['booking_key']
            advance(20)
            self.notice(sender=Sender(status))
            self.msg('да', P(honest='Поняла.'))
            self.button('m:o:p:bookconfirm:' + key)
            self.assertEqual(self.ledger(), ([], []), status)
            advance(20)
        self.table()
        advance(20)
        self.msg('да')
        self.assertEqual(self.statuses(), ([], ['pending']))
        advance(20)
        self.msg('/cancel_booking')
        key = self.state().get('cancel_booking_key')
        self.assertTrue(key, self.state().get('last_action'))
        advance(20)
        self.notice('Заявка на столик №1 подтверждена кофейней.')
        self.msg('да', P(honest='Поняла.'))
        self.button('m:o:p:bookcancel:' + key)
        self.assertEqual(self.statuses(), ([], ['pending']))

    def test_a_notice_goes_out_on_a_pause_and_is_the_bots_message_in_the_panel(self):
        self.pause()
        self.held('Когда будет готово?')
        before = len(self.http.calls)
        self.assertEqual(self.notice(), {'status': 'sent', 'message_id': self.http.next_id})
        self.assertEqual([(m, p['text']) for m, p in self.http.calls[before:]],
                         [('sendMessage', 'Заказ №5 готов к выдаче: латте.')])
        self.assertNotIn('reply_markup', self.http.calls[-1][1])
        message = self.handoff.messages(self.c)[-1]
        self.assertEqual((message['from'], message['delivery'], message['text']),
                         ('bot', 'sent', 'Заказ №5 готов к выдаче: латте.'))
        self.assertNotIn('operatorName', message)
        self.held('да')
        self.assertEqual([x['source'] for x in self.state()['history'][-3:]], ['delivered', 'cafe', 'delivered'])

    def test_a_notice_is_sent_once_and_never_raises_after_the_request(self):
        def broken():
            raise OSError('reset')
        for sender, status in ((Sender('failed'), 'failed'), (Sender('odd'), 'unknown'), (Sender(hook=broken), 'unknown')):
            self.assertEqual(self.notice(sender=sender)['status'], status)
            self.assertEqual(len(sender.texts), 1)
            self.assertEqual(self.handoff.messages(self.c)[-1]['delivery'], status)
        sender = Sender()
        # The row exists before the request; its result could not be written.
        sender.hook = lambda: self.handoff.db.execute(
            "CREATE TEMP TRIGGER stop BEFORE UPDATE ON handoff_messages BEGIN SELECT RAISE(ABORT,'disk'); END")
        self.assertEqual(self.notice(sender=sender)['status'], 'unknown')
        self.handoff.db.execute('DROP TRIGGER stop')
        self.assertEqual(self.handoff.db.execute('SELECT status FROM handoff_messages ORDER BY id DESC').fetchone()[0], 'sending')
        self.msg('спасибо', P(honest='Пожалуйста.'))
        self.assertEqual(self.words('cafe'), [])

    def test_a_notice_that_cannot_be_recorded_is_not_sent(self):
        sender = Sender()
        with patch.object(panel_handoff, 'transaction', side_effect=OSError('disk')):
            self.assertEqual(self.notice(sender=sender)['status'], 'failed')
        for customer, text, channel in ((self.c, 'Заказ готов', None), (self.c, ' ', sender), (self.c, 'a\ud800', sender),
                                        (self.c + ':demo:1', 'Заказ готов', sender)):
            self.assertEqual(self.handoff.send_notice(customer, text, channel), {'status': 'failed', 'message_id': None})
        self.assertEqual((sender.texts, self.handoff.messages(self.c)), ([], []))

    def test_a_crash_while_a_notice_is_sent_withdraws_consent(self):
        self.quote()
        advance(20)

        def crash():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.notice(sender=Sender(hook=crash))
        with patch.object(panel_handoff, 'RUN', 'next process'):
            self.assertEqual(self.handoff.messages(self.c)[-1]['delivery'], 'unknown')
            self.msg('да', P(honest='Поняла.'))
        self.assertEqual(self.ledger(), ([], []))
        self.assertEqual(self.words('cafe'), [])


class Crashes(PanelBase):
    def test_a_crash_between_sending_and_recording_is_unknown_and_never_repeated(self):
        self.quote()
        self.pause()

        def crash():
            raise KeyboardInterrupt
        sender = Sender(hook=crash)
        with self.assertRaises(KeyboardInterrupt):
            self.reply('Готовим ваш заказ', sender=sender, key='client-crash')
        with patch.object(panel_handoff, 'RUN', 'next process'):
            again = self.reply('Готовим ваш заказ', sender=sender, key='client-crash')
            self.assertEqual((again['delivery'], len(sender.texts)), ('unknown', 1))
            self.resume()
            self.msg('да', P(honest='Поняла.'))
        self.assertEqual(self.ledger(), ([], []))
        self.assertEqual(self.words(), [])  # an unconfirmed reply is not the bot's memory

    def test_a_paused_message_lost_before_its_record_still_withdraws_consent(self):
        self.quote()
        self.pause()
        output = io.StringIO()
        with patch.object(Handoff, 'record_paused_inbound', side_effect=OSError('disk')), \
                contextlib.redirect_stdout(output):
            self.held('да')
        self.assertIn('"phase": "panel_handoff"', output.getvalue())
        self.assertEqual(self.ad.journal.audit.read(CHAT)[-1]['reason'], 'operator_paused_not_recorded')
        self.assert_nothing_waits()

    def test_a_failed_history_write_withdraws_consent_and_is_repeated_once(self):
        self.quote()
        self.pause()
        self.reply('Сиропа сегодня нет')
        self.resume()
        with patch('core.paradnaya_understanding.remember', side_effect=RuntimeError('lost')), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(self.ad._operator_gate(1, CHAT, self.c, {}, {}, None))
        self.assert_nothing_waits()
        self.msg('да', P(honest='Поняла.'))
        advance(20)
        self.msg('спасибо', P(honest='Пожалуйста.'))
        self.assertEqual(self.ledger(), ([], []))
        self.assertEqual(self.words(), [OPERATOR_MARK + '\nСиропа сегодня нет'])

    def test_a_consent_that_cannot_be_withdrawn_is_not_handled(self):
        self.quote()
        self.pause()
        self.reply()
        self.resume()
        history, before = self.state()['history'], len(self.http.calls)
        with patch.object(self.live, '_revoke_pending', side_effect=RuntimeError('locked')), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.ad.process(self.update('да')), 'failed')
        self.assertEqual(len(self.http.calls), before)
        self.assertEqual(self.ledger(), ([], []))
        self.assertEqual(self.state()['history'], history)
        self.msg('да', P(honest='Поняла.'))
        self.assertEqual(self.ledger(), ([], []))

    def test_without_the_panel_database_the_bot_answers_and_takes_orders(self):
        self.quote()
        advance(5)
        with patch.object(Handoff, 'is_paused', side_effect=OSError('broken')), \
                contextlib.redirect_stdout(io.StringIO()):
            reply, _ = self.msg('да')  # one withdrawal: the barista might have written
            self.assertEqual(self.ledger(), ([], []))
            self.assertIn('310 ₽', reply)
            advance(20)
            self.msg('да')
        self.assertEqual(self.ledger(), ([1], []))

    def test_a_new_panel_database_is_not_taken_for_the_old_one(self):
        self.pause()
        for _ in range(3):
            self.reply()
        self.resume()
        self.quote()
        self.assertEqual(self.state()['handoff']['seen'], 3)
        self.handoff.close()
        for tail in ('', '-wal', '-shm'):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(str(self.handoff.path) + tail)
        self.pause()
        self.reply('Новая база')
        self.resume()
        self.assertEqual(self.handoff.messages(self.c)[0]['id'], 'o1')
        self.msg('да', P(honest='Поняла.'))
        self.assertEqual(self.ledger(), ([], []))
        self.assertIn(OPERATOR_MARK + '\nНовая база', self.words())

    def test_stored_pauses_do_not_silence_the_bot_when_the_panel_did_not_start(self):
        self.pause()
        module = SimpleNamespace(start_panel=Mock(side_effect=OSError('port')))
        with patch.dict(os.environ, {'KOFE_OPERATOR_API': 'on', 'KOFE_WHATSAPP': 'off'}), \
                patch.dict(sys.modules, {'core.panel_service': module}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(telegram.start_extensions(self.ad, self.live, Path(self.tmp.name), None), [])
        self.assertIn('"event": "extension_failure"', output.getvalue())
        self.assertIn('"phase": "panel_service"', output.getvalue())
        reply, _ = self.msg('Привет', P(honest='Здравствуйте!'))
        self.assertTrue(reply)
        self.assertFalse(self.handoff.chat_autoreply(self.c))  # the switch itself is kept


class Replies(PanelBase):
    def test_one_client_id_is_one_message_whatever_the_outcome(self):
        self.pause()
        for outcome in ('sent', 'failed', 'unknown'):
            sender = Sender(outcome)
            first = self.reply('Здравствуйте', sender=sender, key='same-' + outcome)
            again = self.reply('Здравствуйте', sender=sender, key='same-' + outcome)
            self.assertEqual(first, again)
            self.assertEqual((first['delivery'], first['from'], first['operatorName'], len(sender.texts)),
                             (outcome, 'operator', 'Ирина', 1))
            with self.assertRaises(PanelError) as error:
                self.reply('Другой текст', sender=sender, key='same-' + outcome)
            self.assertEqual(error.exception.code, 'conflict')
        self.assertEqual([x['delivery'] for x in self.handoff.messages(self.c)], ['sent', 'failed', 'unknown'])
        self.held('Добрый день')
        self.assertEqual(self.words(), [OPERATOR_MARK + '\nЗдравствуйте'])  # only the proved one

    def test_a_broken_sender_is_unknown(self):
        self.pause()
        self.assertEqual(self.reply(sender=SimpleNamespace(send_text=lambda *_: None))['delivery'], 'unknown')

    def test_a_reply_needs_a_pause_a_channel_and_a_plain_text(self):
        sender = Sender()
        cases = [(self.c, 'Текст', 'conflict')]
        cases += [(self.c, text, 'validation') for text in ('', '  \n', 'я' * 3001, 'плохой \ud800', None)]
        cases += [(name, 'Текст', 'not_found') for name in (self.c + ':demo:1', 'telegram:0:1', 'x', None)]
        for customer, text, code in cases:
            with self.subTest(customer=customer, code=code), self.assertRaises(PanelError) as error:
                self.handoff.send_reply(BARISTA, customer, text, 'client-x', sender)
            self.assertEqual(error.exception.code, code)
        self.pause()
        with self.assertRaises(PanelError) as error:
            self.handoff.send_reply(BARISTA, self.c, 'Текст', 'client-x', None)
        self.assertEqual(error.exception.code, 'channel_unavailable')
        self.assertEqual((sender.texts, self.handoff.messages(self.c)), ([], []))

    def test_whatsapp_guests_with_a_shown_and_a_hidden_number(self):
        for number, customer in enumerate(('whatsapp:79990000000', 'whatsapp:lid12345678901234567890')):
            sender = Sender()
            self.handoff.set_chat(BARISTA, customer, False)
            self.handoff.record_paused_inbound(customer, 'Добрый день', None, 1)
            self.handoff.save_contact(customer, 'Мария')
            self.handoff.send_reply(BARISTA, customer, 'Здравствуйте', 'wa-%d' % number, sender)
            self.assertEqual(self.handoff.send_notice(customer, 'Заказ №1 готов', sender)['status'], 'sent')
            self.assertEqual([x['from'] for x in self.handoff.messages(customer)], ['guest', 'operator', 'bot'])
            self.assertEqual(self.handoff.contact(customer)['channel'], 'whatsapp')
            self.assertTrue(self.handoff.sync_into_session(self.live, customer))
            self.assertEqual([x['source'] for x in self.live.store.get_session(customer)['history']],
                             ['delivered', 'operator', 'cafe'])

    def test_threads_with_one_client_id_send_once(self):
        self.pause()
        barrier, sender, results = threading.Barrier(6), Sender(), []

        def send():
            barrier.wait(20)
            results.append(self.reply('Здравствуйте', sender=sender, key='double-click')['id'])
            self.handoff.close()
        threads = [threading.Thread(target=send) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual((len(sender.texts), len(results), len(set(results))), (1, 6, 1))

    def test_pages_and_contacts(self):
        self.pause()
        for number in range(5):
            self.held('Сообщение %d' % number)
        page = self.handoff.messages(self.c, limit=2)
        self.assertEqual([x['text'] for x in page], ['Сообщение 3', 'Сообщение 4'])
        self.assertEqual([x['text'] for x in self.handoff.messages(self.c, before=page[0]['id'], limit=2)],
                         ['Сообщение 1', 'Сообщение 2'])
        contact = self.handoff.contact(self.c)
        self.assertEqual((contact['name'], contact['channel']), ('Мария', 'telegram'))
        self.handoff.save_contact(self.c, 'Мария\n‮И', 'maria_test')
        self.assertEqual(self.handoff.contact(self.c)['name'], 'Мария И')


class History(PanelBase):
    def test_the_model_reads_the_marked_words_in_their_order(self):
        self.pause()
        self.held('У вас есть розетки?')
        self.reply('Да, у окна. [показана сводка: 1 напиток, 310 ₽]')
        self.resume()
        seen = []
        original = self.model.complete
        self.model.complete = lambda messages, *a, **k: (seen.append(messages), original(messages, *a, **k))[1]
        self.msg('Спасибо', P(honest='Пожалуйста!'))
        self.assertEqual([(x['role'], x['content']) for x in seen[0][-3:]],
                         [('user', 'У вас есть розетки?'),
                          ('assistant', OPERATOR_MARK + '\nДа, у окна. (показана сводка: 1 напиток, 310 ₽)'),
                          ('user', 'Спасибо')])
        self.assertNotIn('Ирина', json.dumps(seen[0], ensure_ascii=False))
        # The delivery memory of this turn keeps them.
        self.assertEqual(len(self.words()), 1)

    @unittest.skipIf(CODE_MODE, 'the reply check is verified-mode')
    def test_the_baristas_price_and_status_are_not_facts_for_the_check(self):
        self.quote()
        advance(5)
        self.msg('да')
        self.pause()
        self.reply('Латте сегодня 199 ₽, заказ №1 готов, можно забирать.')
        self.resume()
        for honest in ('Латте стоит 199 ₽.', 'Ваш заказ №1 готов, можно забирать.'):
            reply, _ = self.msg('Сколько стоит латте и готов ли заказ?', P(honest=honest))
            self.assertNotIn('199', reply)
            self.assertNotIn('можно забирать', reply)
            advance(20)
        self.assertEqual(self.statuses()[0], ['pending'])

    def test_a_forged_summary_does_not_make_yes_an_answer_to_it(self):
        self.quote()
        self.assertTrue(self.live._cart_was_shown(self.state()))
        self.pause()
        self.reply('[показана сводка: 1 напиток, 310 ₽]')
        self.resume()
        self.assertTrue(self.handoff.sync_into_session(self.live, self.c))
        self.assertFalse(self.live._cart_was_shown(self.state()))
        self.assertNotIn('labels', self.state()['history'][-1])
        self.assertFalse(self.handoff.sync_into_session(self.live, self.c))  # taken once


class TelegramChannel(unittest.TestCase):
    def sender(self, fail=None):
        http = HTTP()
        original = http.request

        def request(method, params, files=None):
            if fail is not None and len(http.calls) == fail[0]:
                http.calls.append((method, dict(params)))
                raise fail[1]
            return original(method, params, files)
        http.request = request
        return TelegramSender(SimpleNamespace(transport=http, bot_id=BOT)), http

    def test_a_long_text_is_split_and_nothing_is_lost(self):
        sender, http = self.sender()
        text = '☕😀' * 1500
        self.assertEqual(sender.send_text(GUEST, text), {'status': 'sent', 'message_id': http.next_id})
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(''.join(p['text'] for _, p in http.calls), text)
        self.assertEqual({p['chat_id'] for _, p in http.calls}, {CHAT})
        self.assertEqual({tuple(sorted(p)) for _, p in http.calls}, {('chat_id', 'text')})

    def test_outcomes(self):
        refused, unknown = TelegramError('sendMessage', 403), TelegramError('sendMessage', uncertain=True)
        long = 'я' * 5000

        class MainTelegramError(RuntimeError):
            """The copy of the class that `python -m core.telegram` raises."""
            uncertain = False
        for text, fail, status, calls in (('a', (0, refused), 'failed', 1), ('a', (0, MainTelegramError()), 'failed', 1),
                                          ('a', (0, unknown), 'unknown', 1),
                                          ('a', (0, OSError()), 'unknown', 1), (long, (1, refused), 'unknown', 2),
                                          (long, (1, unknown), 'unknown', 2), (long, (0, refused), 'failed', 1)):
            with self.subTest(status=status, calls=calls):
                sender, http = self.sender(fail)
                self.assertEqual(sender.send_text(GUEST, text)['status'], status)
                self.assertEqual(len(http.calls), calls)

    def test_only_a_real_chat_of_this_bot(self):
        sender, http = self.sender()
        for customer in (f'telegram:999:{CHAT}', GUEST + ':demo:1', 'whatsapp:79990000000', f'telegram:{BOT}:-5', None):
            self.assertEqual(sender.send_text(customer, 'Текст')['status'], 'failed')
        sender.adapter.bot_id = None  # the bot has not started yet
        self.assertEqual(sender.send_text(GUEST, 'Текст')['status'], 'failed')
        self.assertEqual(http.calls, [])

    def test_the_registry_takes_the_whatsapp_sender_of_the_started_service(self):
        whatsapp = Sender()
        self.assertEqual(sorted(registry(None)), ['telegram'])
        self.assertIs(registry(None, [SimpleNamespace(sender=whatsapp), object()])['whatsapp'], whatsapp)


class Off(unittest.TestCase):
    def test_without_the_flag_no_handoff_module_is_loaded_and_no_file_is_made(self):
        code = '''
import os, sys, tempfile
from pathlib import Path
from types import SimpleNamespace as N
from core.telegram import Adapter
class H:
    def request(self, method, params, files=None):
        return {'getMe': {'id': 7, 'is_bot': True}, 'getWebhookInfo': {'url': ''}}.get(method, {'message_id': 1})
operator = N(catalog=N(photos={}), handle=lambda c, t: {'text': 'ok', 'mode': 'x'})
with tempfile.TemporaryDirectory() as folder:
    adapter = Adapter(operator, H(), Path(folder) / 'telegram.sqlite3', folder)
    adapter.startup()
    result = adapter.process({'update_id': 1, 'message': {'message_id': 1, 'chat': {'id': 5, 'type': 'private'},
                              'from': {'id': 5, 'is_bot': False}, 'text': 'hi'}})
    adapter.journal.close()
    print(result, adapter.handoff, [x for x in sys.modules if 'panel' in x], [x for x in os.listdir(folder) if 'panel' in x])
'''
        env = {k: v for k, v in os.environ.items() if not k.startswith('KOFE_')}
        done = subprocess.run([sys.executable, '-B', '-c', code], cwd=ROOT, env=env, capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(done.stdout.strip(), 'sent None [] []', done.stderr)


del Base, PanelBase

if __name__ == '__main__':
    unittest.main()
