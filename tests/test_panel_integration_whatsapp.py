"""WhatsApp guests and the operator panel, end to end over a fake bridge.

The same paths as in test_panel_integration.py, but the guest writes through the
bridge (tests/fake_bridge.py of the WhatsApp stream) and the bot answers through
it.  No WhatsApp, no Telegram, no network, no paid model.
"""
import contextlib
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
import unittest
from unittest.mock import patch

import test_panel_integration_kit as kit
from test_panel_integration_kit import CHAT, ROOT, World, advance, environment, free_port, panel_on, plan, rows

NEED = kit.missing('panel_contract', 'panel_auth', 'panel_channels', 'panel_handoff', 'panel_chats',
                   'panel_decisions', 'panel_stats', 'panel_service', 'whatsapp')
if not (ROOT / 'tests/fake_bridge.py').is_file():
    NEED.append('tests/fake_bridge')
PHONE, SECOND = '79990000001', '79990000002'
CHAT_ID = 'wa_' + PHONE


@unittest.skipIf(NEED, 'modules of the stage are not in this tree yet: ' + ', '.join(NEED))
class WhatsAppCase(unittest.TestCase):
    panel = True

    def setUp(self):
        from fake_bridge import FakeBridge
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        secret = secrets.token_hex(32)
        self.bridge = FakeBridge(secret, bot_port=free_port(), clock=kit.Clock.epoch).start()
        self.addCleanup(self.bridge.stop)
        extra = dict(KOFE_WHATSAPP='on', KOFE_BRIDGE_SECRET=secret, KOFE_BRIDGE_PORT=str(self.bridge.port),
                     KOFE_BRIDGE_BOT_PORT=str(self.bridge.bot_port))
        stack.enter_context(patch.dict(os.environ, (panel_on if self.panel else environment)(**extra), clear=True))
        stack.enter_context(kit.virtual_clock())
        self.start()

    def start(self, **kw):
        self.w = World(self.tmp / 'state', **kw)
        self.addCleanup(self.w.stop)
        self.w.start()
        self.assertEqual(len(self.w.extensions), 2 if self.panel else 1, 'a service did not start')

    def restart(self):
        self.w.stop()
        keys, http = self.w.keys, self.w.http
        self.start(http=http)
        self.w.keys = keys

    def handled(self):
        return rows(self.w.state / 'whatsapp.sqlite3', "SELECT count(*) AS n FROM updates WHERE state<>'processing'")[0]['n']

    def say(self, text, answer=None, phone=PHONE, **fields):
        """The guest writes; returns what he has read in answer."""
        self.w.model.arm(answer)
        done, since = self.handled(), len(self.bridge.texts(phone))
        self.bridge.guest(phone, text, name='Лиза', **fields)
        self.w.wait(lambda: self.handled() > done, 'the turn of the bot')
        advance(2)
        return self.bridge.texts(phone)[since:]

    def quote(self, phone=PHONE):
        out = self.say(kit.ORDER_TEXT, kit.ORDER_PLAN, phone)
        self.assertIn('310 ₽', '\n'.join(out))
        return out

    def order(self, phone=PHONE):
        self.quote(phone)
        self.say('да', phone=phone)
        return self.w.orders()[-1]['id']

    def due(self, since, phone=PHONE):
        advance(31)
        self.w.wait(lambda: self.bridge.texts(phone)[since:], 'the notice')
        self.w.ticks()
        advance(120)
        self.w.ticks()
        found = self.bridge.texts(phone)[since:]
        self.assertEqual(len(found), 1, found)
        return found[0]


class Channel(WhatsAppCase):
    def test_order_accept_ready(self):
        number = self.order()
        self.assertEqual([(o['customer_id'], o['status']) for o in self.w.orders()], [('whatsapp:' + PHONE, 'pending')])
        card, = self.w.ok('getOverview')['decisions']
        self.assertEqual((card['id'], card['chatId'], card['channel'], card['clientName'], card['amount']),
                         (f'order_{number}', CHAT_ID, 'whatsapp', 'Лиза', 310))
        chat, = self.w.ok('getChats')
        self.assertEqual((chat['id'], chat['channel'], chat['phone'], chat['status']), (CHAT_ID, 'whatsapp', '+' + PHONE, 'needs_decision'))
        self.assertEqual(self.w.ok('getAccount')['whatsapp']['status'], 'connected')
        since = len(self.bridge.texts(PHONE))
        self.w.ok('decide', {'id': f'order_{number}', 'decision': 'approved'})
        advance(27)
        self.w.ticks()
        self.assertEqual(self.bridge.texts(PHONE)[since:], [])
        self.assertIn(f'№{number} принят', self.due(since))
        since += 1
        self.w.ok('markReady', {'id': f'order_{number}'})
        self.w.wait(lambda: self.bridge.texts(PHONE)[since:], 'the ready notice')
        self.w.ticks()
        self.assertEqual(len(self.bridge.texts(PHONE)[since:]), 1)
        self.assertEqual([c for c in self.w.http.calls], [], 'a WhatsApp guest was answered in Telegram')
        joined = '\n'.join(self.bridge.texts(PHONE)).casefold()
        for word in ('кнопк', 'telegram', 'нажмите', '/cart', '/menu'):
            self.assertNotIn(word, joined)

    def test_table_rejected_with_a_reason(self):
        self.say(kit.TABLE_TEXT, kit.TABLE_PLAN)
        self.say('да')
        self.assertEqual([b['customer_id'] for b in self.w.bookings()], ['whatsapp:' + PHONE])
        since = len(self.bridge.texts(PHONE))
        self.w.ok('decide', {'id': 'booking_1', 'decision': 'rejected', 'reason': 'no_time'})
        self.assertIn('№1', self.due(since))
        self.assertEqual(self.w.bookings()[0]['status'], 'cancelled')

    def test_guest_cancels_within_five_minutes(self):
        self.order()
        self.w.ok('decide', {'id': 'order_1', 'decision': 'approved'})
        self.say('Отмените заказ', plan({'op': 'cancel_request', 'order_id': None, 'evidence': 'Отмените заказ'},
                                        honest='Проверьте отмену.'))
        self.say('да')
        since = len(self.bridge.texts(PHONE))
        advance(40)
        self.w.ticks()
        self.assertEqual((self.w.orders()[0]['status'], self.bridge.texts(PHONE)[since:]), ('cancelled', []))

    def test_repeated_message_is_one_turn(self):
        self.quote()
        message = self.bridge.message(PHONE, 'да')
        self.w.model.arm(None)
        done = self.handled()
        for _ in range(3):
            self.assertEqual(self.bridge.deliver(message)[0], 200)
        self.w.wait(lambda: self.handled() > done, 'the turn')
        self.restart()
        self.assertEqual(self.bridge.deliver(message)[0], 200)
        self.w.ticks()
        self.assertEqual(len(self.w.orders()), 1)

    def test_not_the_guests_own_words(self):
        self.quote()
        self.say('да', forwarded=True)
        self.assertEqual(self.w.orders(), [])
        self.assertEqual(self.bridge.deliver(self.bridge.message(PHONE, 'да'), secret='x' * 64)[0], 401)
        self.w.ticks()
        self.assertEqual(self.w.orders(), [])

    def test_pause_reply_and_return(self):
        self.quote()
        self.w.ok('setChatAutoreply', {'chatId': CHAT_ID, 'enabled': False})
        models = self.w.model.calls
        self.assertEqual(self.say('да'), [])
        self.assertEqual(self.say('А печенье есть?'), [])
        self.assertEqual((self.w.model.calls, self.w.orders()), (models, []))
        payload = {'chatId': CHAT_ID, 'text': 'Это Анна, бариста. Печенье есть.', 'clientMessageId': 'client-0001'}
        since = len(self.bridge.texts(PHONE))
        first = self.w.ok('sendOperatorReply', payload)
        self.assertEqual(self.w.ok('sendOperatorReply', payload)['id'], first['id'])
        self.assertEqual(self.bridge.texts(PHONE)[since:], [payload['text']])
        self.w.ok('setChatAutoreply', {'chatId': CHAT_ID, 'enabled': True})
        self.say('да', plan(honest='Хорошо.'))
        self.assertEqual(self.w.orders(), [], 'the old summary was confirmed after the barista')
        self.say('Спасибо', plan(honest='Пожалуйста!'))
        seen = self.w.model.seen[-1]
        order = [seen.find(t) for t in ('А печенье есть?', 'Печенье есть.')]
        self.assertNotIn(-1, order)
        self.assertEqual(order, sorted(order))
        shown = [(m['from'], m['text']) for m in self.w.ok('getChatMessages', {'chatId': CHAT_ID, 'limit': 50})['messages']]
        self.assertEqual((shown.count(('guest', 'А печенье есть?')), shown.count(('operator', payload['text']))), (1, 1))
        # The guest is not locked out: a fresh summary and a fresh «да».
        self.say('Оформите заказ', plan({'op': 'checkout_request', 'evidence': 'Оформите заказ'},
                                        workflow=kit.READY, honest='Проверьте заказ.'))
        self.say('да')
        self.assertEqual(len(self.w.orders()), 1)

    def test_guest_with_a_hidden_number(self):
        """WhatsApp gives only an internal «lid»: the barista still sees, answers and decides; no invented phone."""
        hidden = {'jid': '123456789012345@lid', 'chatKey': 'lid123456789012345'}
        chat_id = 'wa_lid123456789012345'
        self.say(kit.ORDER_TEXT, kit.ORDER_PLAN, None, **hidden)
        self.say('да', None, None, **hidden)
        card, = self.w.ok('getOverview')['decisions']
        self.assertEqual((card['id'], card['chatId'], card['channel']), ('order_1', chat_id, 'whatsapp'))
        chat, = self.w.ok('getChats')
        self.assertEqual((chat['id'], chat['phone']), (chat_id, None))
        since = len(self.bridge.texts())
        self.w.ok('decide', {'id': 'order_1', 'decision': 'approved'})
        advance(31)
        self.w.wait(lambda: self.bridge.texts()[since:], 'the notice')
        self.w.ok('setChatAutoreply', {'chatId': chat_id, 'enabled': False})
        self.w.ok('sendOperatorReply', {'chatId': chat_id, 'text': 'Это Анна', 'clientMessageId': 'client-0001'})
        found = self.bridge.texts()[since:]
        self.assertEqual((len(found), found[-1]), (2, 'Это Анна'))
        self.assertIn('№1 принят', found[0])

    def test_barista_answers_from_the_phone_itself(self):
        """Words typed on the cafe's phone count as the barista's: «да» after them is not about the old summary."""
        self.quote()
        message = self.bridge.message(PHONE, 'Здравствуйте, это Анна. Вам ещё круассан?', event='own_message')
        self.assertEqual(self.bridge.deliver(message)[0], 200)
        self.w.ticks()
        self.say('да', plan(honest='Хорошо.'))
        self.assertEqual(self.w.orders(), [])

    def again(self):
        """A new summary and a new «да» register exactly one more order."""
        before = len(self.w.orders())
        self.assertIn('310 ₽', '\n'.join(self.say('Оформите заказ', plan(
            {'op': 'checkout_request', 'evidence': 'Оформите заказ'}, workflow=kit.READY, honest='Проверьте заказ.'))))
        self.say('да')
        self.assertEqual(len(self.w.orders()), before + 1)

    def test_old_yes_after_a_notice(self):
        for outcome in ('sent', 'unknown'):
            with self.subTest(outcome=outcome):
                number = self.order()
                self.quote()
                tried = lambda: [1 for p, b in self.bridge.calls if p == '/send/text' and f'№{number} принят' in (b.get('text') or '')]
                if outcome == 'unknown':
                    self.bridge.next('/send/text', status='unknown', applied=True)
                self.w.ok('decide', {'id': f'order_{number}', 'decision': 'approved'})
                advance(31)
                self.w.wait(tried, 'the notice')
                self.w.ticks()
                advance(2)
                before = self.w.orders()
                self.say('да', plan(honest='Хорошо.'))
                self.assertEqual(self.w.orders(), before, 'the older summary was registered')
                self.again()

    def test_stale_message_gets_no_answer_and_agrees_to_nothing(self):
        """The line was down: «да» written right after the summary arrives much later."""
        for seconds, event in ((16 * 60, None), (16 * 60, 'stale_inbound'), (5 * 3600, None), (25 * 3600, None)):
            with self.subTest(late=seconds, event=event):
                self.quote()
                before, models, since = self.w.orders(), self.w.model.calls, len(self.bridge.sent)
                written = int(kit.Clock.epoch())
                advance(seconds)
                fields = {'timestamp': written, **({'event': event} if event else {})}
                # The owner's one-day rule rejects the orders nobody answered, and says only that. It does
                # not wait for the guest's message, so a part of it may come while «да» is being read.
                told = [f"Кофейня не успела подтвердить заказ №{x['id']}. Если он ещё нужен, напишите — соберём заново."
                        for x in before if x['status'] == 'pending'] if seconds > 24 * 3600 else []
                self.assertEqual([x for x in self.say('да', **fields) if x not in told], [])
                if told:
                    self.w.wait(lambda: len(self.bridge.sent) >= since + len(told), 'the automatic rejections')
                    self.w.ticks()
                    self.assertEqual([x['text'] for x in self.bridge.sent[since:]], told)
                    self.assertEqual([(x['id'], x['status']) for x in self.w.orders()],
                                     [(x['id'], 'cancelled' if x['status'] == 'pending' else x['status']) for x in before])
                    self.assertEqual(self.w.model.calls, models)
                    self.again()
                    continue
                self.w.ticks()
                self.assertEqual((self.w.orders(), self.w.model.calls, len(self.bridge.sent)), (before, models, since))
                if seconds < 24 * 3600:
                    # Without the order lines: they have Python's time, which this test moves, while the lines of
                    # the conversation have CURRENT_TIMESTAMP of SQLite (dialogue_audit), which it cannot move.
                    shown = [m['text'] for m in self.w.ok('getChatMessages', {'chatId': CHAT_ID, 'limit': 50})['messages'] if m['from'] != 'system']
                    self.assertEqual(shown[-1], 'да', 'the barista does not see the unanswered message')
                    self.assertEqual(self.w.ok('getChats')[0]['status'], 'error', 'the chat does not ask for attention')
                    self.say('да', plan(honest='Хорошо.'))
                    self.assertEqual(self.w.orders(), before, 'the summary from before the break was registered')
                self.again()

    def test_common_switch_covers_both_channels_and_chats_stay_separate(self):
        self.w.open(int(PHONE))  # a Telegram guest whose number looks like this phone
        self.say('Здравствуйте', plan(honest='Добрый день!'))
        self.w.ok('setChatAutoreply', {'chatId': CHAT_ID, 'enabled': False})
        self.assertTrue(self.w.say('Здравствуйте', plan(honest='Добрый день!'), chat=int(PHONE)))
        self.assertEqual(self.say('Ау'), [])
        self.assertTrue(self.say('Здравствуйте', plan(honest='Добрый день!'), phone=SECOND))
        self.assertEqual({c['id'] for c in self.w.ok('getChats')}, {CHAT_ID, 'wa_' + SECOND, 'tg_' + PHONE})
        self.w.ok('setChatAutoreply', {'chatId': CHAT_ID, 'enabled': True})
        self.w.ok('setAutoreplies', {'enabled': False}, role='admin')
        self.assertEqual(self.say('Ау'), [])
        self.assertEqual(self.w.say('Ау', chat=int(PHONE), expect=None), [])
        self.w.ok('setAutoreplies', {'enabled': True}, role='admin')
        self.assertTrue(self.say('Теперь?', plan(honest='Да, слушаю.')))

    def test_unknown_notice_is_not_repeated(self):
        self.order()
        tried = lambda: [b for p, b in self.bridge.calls if p == '/send/text' and 'принят кофейней' in (b.get('text') or '')]
        self.bridge.next('/send/text', status='unknown', applied=True)
        self.w.ok('decide', {'id': 'order_1', 'decision': 'approved'})
        advance(31)
        self.w.wait(tried, 'the notice')
        self.w.ticks()
        advance(600)
        self.w.ticks()
        self.assertEqual(sum('принят кофейней' in t for t in self.bridge.texts(PHONE)), 1)
        self.assertEqual(len({b['clientId'] for b in tried()}), 1)

    def test_session_is_lost(self):
        self.say('Здравствуйте', plan(honest='Добрый день!'))
        self.w.ok('setChatAutoreply', {'chatId': CHAT_ID, 'enabled': False})
        for status in ('disconnected', 'blocked'):
            self.bridge.session(status)
            self.assertEqual(self.w.ok('getAccount')['whatsapp']['status'], status)
            self.assertEqual(self.w.ok('getAccount')['bot']['status'], 'connected')
        payload = {'chatId': CHAT_ID, 'text': 'Вы тут?', 'clientMessageId': 'client-0009'}
        status, answer = self.w.call('sendOperatorReply', payload, timeout=40)
        delivered = answer['data']['delivery'] if status == 200 else answer['error']['code']
        self.assertIn(delivered, {'failed', 'channel_unavailable', 'delivery_unknown'})
        self.assertNotIn('Вы тут?', self.bridge.texts(PHONE))
        self.assertEqual(self.w.error('getWhatsappQr'), (403, 'forbidden'))
        self.bridge.session('connecting')
        self.bridge.qr = 'qr-of-the-test'
        self.assertEqual(self.w.ok('getWhatsappQr', role='admin'), {'status': 'connecting', 'qr': 'qr-of-the-test'})
        self.w.open()  # Telegram does not notice any of it
        self.assertTrue(self.w.say('Здравствуйте', plan(honest='Добрый день!')))

    def test_bridge_is_gone(self):
        self.bridge.stop()
        self.assertEqual(self.w.ok('getAccount', timeout=20)['whatsapp']['status'], 'disconnected')
        self.w.open()
        self.assertTrue(self.w.say('Здравствуйте', plan(honest='Добрый день!')))
        number = self.w.order()
        since = len(self.w.http.calls)
        self.w.ok('decide', {'id': f'order_{number}', 'decision': 'approved'})
        advance(31)
        self.w.wait(lambda: self.w.http.texts(CHAT, since), 'the notice in Telegram')


class WithoutPanel(WhatsAppCase):
    """WhatsApp alone (step 2 without step 1 is possible after a rollback of the panel)."""
    panel = False

    def test_channel_works_and_makes_no_panel_files(self):
        self.order()
        self.assertEqual(len(self.w.orders()), 1)
        self.assertEqual(sorted(p.name for p in self.w.state.iterdir() if p.suffix in {'.sqlite', '.sqlite3'}),
                         ['paradnaya-test.sqlite', 'paradnaya.sqlite', 'telegram.sqlite3', 'whatsapp.sqlite3'])


@unittest.skipIf(NEED, 'modules of the stage are not in this tree yet: ' + ', '.join(NEED))
class WhatsAppFails(unittest.TestCase):
    def test_bad_configuration_never_stops_telegram(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, socket.socket() as busy:
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                busy.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            busy.bind(('127.0.0.1', 0))
            busy.listen()
            for i, extra in enumerate(({}, {'KOFE_BRIDGE_SECRET': 'short'},
                                       {'KOFE_BRIDGE_SECRET': 's' * 64, 'KOFE_BRIDGE_BOT_PORT': str(busy.getsockname()[1])})):
                with self.subTest(extra=sorted(extra)), kit.virtual_clock(), \
                        patch.dict(os.environ, panel_on(KOFE_WHATSAPP='on', **extra), clear=True):
                    world = World(Path(tmp) / str(i))
                    try:
                        world.start()
                        world.open()
                        self.assertTrue(world.say('Здравствуйте', plan(honest='Добрый день!')))
                        self.assertEqual(world.ok('getAccount')['whatsapp']['status'], 'disconnected')
                        self.assertNotIn('s' * 64, json.dumps(world.ok('getAccount')))
                    finally:
                        world.stop()


if __name__ == '__main__':
    unittest.main()
