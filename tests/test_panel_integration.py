"""Operator panel of the cafe, end to end on puppets (Telegram channel).

Guest -> bot process -> real HTTP of the panel -> bot process -> guest.  Written
from the stage contract, independently of the modules under test.  The clock is
moved by the tests; nobody is messaged and no model is paid for.
"""
import contextlib
import importlib
import json
import os
import re
import socket
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import test_panel_integration_kit as kit
from test_panel_integration_kit import (ADMIN_KEY, API, BOT, CHAT, ORDER_PLAN, OTHER, STAFF, World,
                                        advance, panel_on, plan, rows)

NEED = kit.missing('panel_contract', 'panel_auth', 'panel_channels', 'panel_handoff', 'panel_chats',
                   'panel_decisions', 'panel_stats', 'panel_service')
ISO = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)')
TODAY = {'repliesSent', 'newDialogs', 'decisionsMade', 'avgReplySeconds', 'hourly', 'events'}
DECISION = {'id', 'kind', 'number', 'chatId', 'channel', 'clientName', 'hue', 'title', 'amount', 'items', 'guests',
            'requestedAt', 'notes', 'createdAt', 'status', 'pickupAt'}
CHAT_KEYS = {'id', 'channel', 'name', 'phone', 'hue', 'lastMessage', 'lastMessageAt', 'status', 'autoreply',
             'stage', 'mood', 'summary'}
OPERATOR = {'getOverview': {}, 'getChats': {}, 'getAccount': {}, 'getToday': {},
            'getChatMessages': {'chatId': f'tg_{CHAT}', 'limit': 10}, 'refreshSummary': {'chatId': f'tg_{CHAT}'},
            'decide': {'id': 'order_1', 'decision': 'approved'}, 'undoDecision': {'receiptId': 'x' * 32},
            'markReady': {'id': 'order_1'}, 'markIssued': {'id': 'order_1'},
            'setChatAutoreply': {'chatId': f'tg_{CHAT}', 'enabled': False},
            'sendOperatorReply': {'chatId': f'tg_{CHAT}', 'text': 'Здравствуйте', 'clientMessageId': 'probe-0001'}}
ADMIN = {'setAutoreplies': {'enabled': False}, 'reconnect': {}, 'getWhatsappQr': {}, 'listKeys': {},
         'issueKey': {'name': 'Новый', 'role': 'admin'}, 'revokeKey': {'keyId': 1}, 'getAudit': {'limit': 10}}


@unittest.skipIf(NEED, 'modules of the panel are not in this tree yet: ' + ', '.join(NEED))
class PanelCase(unittest.TestCase):
    env = {}

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        stack.enter_context(patch.dict(os.environ, panel_on(**self.env), clear=True))
        stack.enter_context(kit.virtual_clock())
        self.w = self.world()
        self.w.start()

    def world(self, **kw):
        world = World(self.tmp / 'state', **kw)
        self.addCleanup(world.stop)
        return world

    def restart(self):
        """A clean stop and a new process on the same state."""
        self.w.stop()
        keys, http = self.w.keys, self.w.http
        self.w = self.world(http=http)
        self.w.keys = keys
        return self.w.start()

    def decide(self, number, decision='approved', kind='order', **extra):
        return self.w.ok('decide', {'id': f'{kind}_{number}', 'decision': decision, **extra})

    def notices(self, since, chat=CHAT):
        return self.w.http.texts(chat, since)

    def mark(self):
        return len(self.w.http.calls)

    def run_due(self, since, chat=CHAT):
        """Past the undo time: exactly one message reaches the guest, and no more later."""
        advance(31)
        self.w.wait(lambda: self.notices(since, chat), 'the notice to the guest')
        self.w.ticks()
        advance(120)
        self.w.ticks()
        found = self.notices(since, chat)
        self.assertEqual(len(found), 1, found)
        return found[0]


class Decisions(PanelCase):
    def test_order_from_guest_to_issued(self):
        number = self.w.order()
        view = self.w.ok('getOverview')
        self.assertEqual(set(view), {'autoreplies', 'counts', 'decisions', 'accepted'})
        self.assertIs(view['autoreplies'], True)
        self.assertEqual(set(view['counts']), {'active', 'waitingClient', 'needsDecision', 'errors'})
        self.assertEqual(view['counts']['needsDecision'], 1)
        self.assertEqual(view['accepted'], [])
        card, = view['decisions']
        self.assertEqual(set(card), DECISION)
        self.assertEqual((card['id'], card['kind'], card['number'], card['chatId'], card['channel'], card['status']),
                         (f'order_{number}', 'order', number, f'tg_{CHAT}', 'telegram', 'pending'))
        self.assertEqual((card['clientName'], card['amount'], card['guests'], card['pickupAt']), ('Вера', 310, None, None))
        self.assertEqual(card['items'], [{'name': 'Латте', 'details': None, 'quantity': 1, 'sumRub': 310}])
        self.assertRegex(card['createdAt'], ISO)
        chat, = self.w.ok('getChats')
        self.assertEqual(set(chat), CHAT_KEYS)
        self.assertEqual((chat['id'], chat['status'], chat['autoreply'], chat['phone'], chat['name']),
                         (f'tg_{CHAT}', 'needs_decision', True, None, 'Вера'))

        since = self.mark()
        receipt = self.decide(number)
        self.assertEqual(set(receipt), {'receiptId', 'decision', 'index', 'previousStatus', 'undoUntil'})
        self.assertRegex(receipt['undoUntil'], ISO)
        self.assertEqual((receipt['decision']['id'], receipt['index'], receipt['previousStatus']),
                         (f'order_{number}', 0, 'needs_decision'))
        advance(27)
        self.w.ticks()
        self.assertEqual(self.notices(since), [], 'the guest was told before the undo time ended')
        self.assertEqual(self.w.orders()[0]['status'], 'pending')
        notice = self.run_due(since)
        self.assertIn(f'№{number}', notice)
        self.assertIn('принят', notice)
        order = self.w.orders()[0]
        self.assertEqual(order['status'], 'accepted')
        self.assertTrue(order['pickup_at'])
        changes = [e for e in self.w.events() if e['status'] == 'accepted']
        self.assertEqual(len(changes), 1)
        self.assertLessEqual(int(changes[0]['actor_id']), -1001, 'a staff key must never look like a Telegram id')
        view = self.w.ok('getOverview')
        self.assertEqual((view['decisions'], [c['id'] for c in view['accepted']]), ([], [f'order_{number}']))
        self.assertRegex(view['accepted'][0]['pickupAt'], ISO)

        since = self.mark()
        view = self.w.ok('markReady', {'id': f'order_{number}'})
        self.assertEqual([c['status'] for c in view['accepted']], ['ready'])
        self.w.wait(lambda: self.notices(since), 'the ready notice')
        with contextlib.suppress(AssertionError):  # A repeated press may be refused, never sent twice.
            self.w.ok('markReady', {'id': f'order_{number}'})
        self.w.ticks()
        found = self.notices(since)
        self.assertEqual(len(found), 1, found)
        self.assertIn('готов', found[0])
        self.assertNotIn('Готовность подтверждается', found[0])

        since = self.mark()
        view = self.w.ok('markIssued', {'id': f'order_{number}'})
        self.assertEqual((view['decisions'], view['accepted']), ([], []))
        self.w.ticks()
        self.assertEqual(self.notices(since), [])
        self.assertEqual([e['status'] for e in self.w.events()], ['pending', 'accepted', 'ready', 'issued'])

    def test_reject_with_every_reason(self):
        texts = {}
        for i, reason in enumerate(('no_item', 'no_time', 'other')):
            chat = 100101 + i
            number = self.w.order(chat)
            since = self.mark()
            self.decide(number, 'rejected', reason=reason)
            self.w.ticks()
            self.assertEqual(self.notices(since, chat), [])
            texts[reason] = self.run_due(since, chat)
            self.assertIn(f'№{number}', texts[reason])
            self.assertNotIn('принят кофейней', texts[reason])
            self.assertEqual(self.w.orders()[i]['status'], 'cancelled')
        self.assertEqual(len({re.sub(r'\d', '', t) for t in texts.values()}), 3, 'the reason must be visible to the guest')
        self.assertEqual(self.w.ok('getOverview')['decisions'], [])

    def test_bad_decisions_change_nothing(self):
        number = self.w.order()
        before, since = self.w.guest_tables(), self.mark()
        for payload, codes in (({'id': f'order_{number}', 'decision': 'rejected', 'reason': 'rude'}, {(422, 'validation')}),
                               ({'id': f'order_{number}', 'decision': 'maybe'}, {(422, 'validation')}),
                               ({'id': f'order_{number}'}, {(422, 'validation')}),
                               ({'id': 'order_99', 'decision': 'approved'}, {(404, 'not_found')}),
                               ({'id': f'order_{number} OR 1=1', 'decision': 'approved'}, {(422, 'validation'), (404, 'not_found')}),
                               ({'id': f'booking_{number}', 'decision': 'approved'}, {(404, 'not_found')})):
            with self.subTest(payload=payload):
                self.assertIn(self.w.error('decide', payload), codes)
        self.assertIn(self.w.error('markReady', {'id': f'order_{number}'}), {(409, 'conflict')})
        self.assertIn(self.w.error('markIssued', {'id': f'order_{number}'}), {(409, 'conflict')})
        self.assertEqual(self.w.error('undoDecision', {'receiptId': 'f' * 32}), (404, 'not_found'))
        advance(31)
        self.w.ticks()
        self.assertEqual((self.w.guest_tables(), self.notices(since)), (before, []))

    def test_undo_in_time_and_too_late(self):
        number = self.w.order()
        before, since = self.w.guest_tables(), self.mark()
        receipt = self.decide(number)
        advance(20)
        view = self.w.ok('undoDecision', {'receiptId': receipt['receiptId']})
        self.assertEqual([c['id'] for c in view['decisions']], [f'order_{number}'])
        advance(60)
        self.w.ticks()
        self.assertEqual((self.w.guest_tables(), self.notices(since)), (before, []))
        # The barista changes his mind: the other decision works and is final after 30 s.
        receipt = self.decide(number, 'rejected', reason='no_time')
        self.run_due(since)
        self.assertEqual(self.w.error('undoDecision', {'receiptId': receipt['receiptId']}), (409, 'too_late'))
        self.assertEqual(self.w.orders()[0]['status'], 'cancelled')

    def test_two_baristas_press_at_once(self):
        number, since, results = self.w.order(), self.mark(), []
        self.w.key()
        barrier = threading.Barrier(6)

        def press(i):
            barrier.wait()
            results.append(self.w.call('decide', {'id': f'order_{number}', 'decision': 'approved' if i % 2 else 'rejected',
                                                  **({} if i % 2 else {'reason': 'other'})}))
        threads = [threading.Thread(target=press, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual({s for s, _ in results}, {200, 409}, results)
        self.assertEqual(len({a['data']['receiptId'] for s, a in results if s == 200}), 1, 'two decisions are open on one card')
        self.run_due(since)
        self.assertEqual(len(self.w.events()), 2)

    def test_guest_cancels_while_the_decision_waits(self):
        number = self.w.order()
        self.decide(number)
        self.w.say('Отмените заказ', plan({'op': 'cancel_request', 'order_id': None, 'evidence': 'Отмените заказ'},
                                          honest='Проверьте отмену.'))
        self.w.say('да')
        self.assertEqual(self.w.orders()[0]['status'], 'cancelled')
        since = self.mark()
        advance(40)
        self.w.ticks()
        self.assertEqual(self.notices(since), [], 'a cancelled order was announced as accepted')
        self.assertEqual(self.w.orders()[0]['status'], 'cancelled')
        view = self.w.ok('getOverview')
        self.assertEqual((view['decisions'], view['accepted']), ([], []))

    def test_table_request(self):
        number = self.w.booking()
        card, = self.w.ok('getOverview')['decisions']
        self.assertEqual((card['id'], card['kind'], card['guests'], card['amount'], card['items']),
                         (f'booking_{number}', 'booking', 2, None, None))
        self.assertRegex(card['requestedAt'], ISO)
        since = self.mark()
        self.decide(number, kind='booking')
        self.assertIn('столик', self.run_due(since).casefold())
        self.assertEqual(self.w.bookings()[0]['status'], 'accepted')
        self.assertIn(self.w.error('markReady', {'id': f'booking_{number}'})[0], {409, 422})
        other = self.w.booking(OTHER)
        since = self.mark()
        self.decide(other, 'rejected', kind='booking', reason='no_time')
        self.assertIn(f'№{other}', self.run_due(since, OTHER))
        self.assertEqual([b['status'] for b in self.w.bookings()], ['accepted', 'cancelled'])

    def test_unknown_delivery_is_not_repeated(self):
        for outcome in ('unknown', 'delivered_unknown', 'reject'):
            with self.subTest(outcome=outcome):
                chat = {'unknown': 100201, 'delivered_unknown': 100202, 'reject': 100203}[outcome]
                number = self.w.order(chat)
                tried = []
                self.w.http.hook = lambda m, p, stage: tried.append(1) if m == 'sendMessage' and stage == 'before' else None
                self.w.http.fail.append(('', outcome))
                self.decide(number)
                advance(31)
                self.w.wait(lambda: self.w.orders()[-1]['status'] == 'accepted' and tried, 'the decision')
                self.w.ticks()
                advance(300)
                self.w.ticks()
                self.w.http.hook = None
                self.assertEqual(len(tried), 1, 'a notice with an unknown or final outcome was sent again')
                self.assertEqual([e['status'] for e in self.w.events() if e['order_id'] == number], ['pending', 'accepted'])
                self.assertNotIn(('', outcome), self.w.http.fail)

    def test_decision_survives_a_clean_restart(self):
        number, since = self.w.order(), self.mark()
        receipt = self.decide(number)
        self.restart()
        self.assertEqual(self.notices(since), [])
        self.w.ok('undoDecision', {'receiptId': receipt['receiptId']})
        self.decide(number)
        self.restart()
        self.assertIn('принят', self.run_due(since))
        self.restart()
        self.w.ticks()
        self.assertEqual(len(self.notices(since)), 1)


    def test_guest_blocked_the_bot(self):
        """A clear refusal of Telegram is «failed», not «unknown»: the barista must know it did not arrive."""
        self.w.open()
        self.w.ok('setChatAutoreply', {'chatId': f'tg_{CHAT}', 'enabled': False})
        self.w.http.fail.append(('Анна', 'reject'))
        status, answer = self.w.call('sendOperatorReply', {'chatId': f'tg_{CHAT}', 'text': 'Это Анна',
                                                           'clientMessageId': 'client-0001'})
        self.assertNotEqual((answer.get('error') or {}).get('code'), 'delivery_unknown', status)
        shown = [m for m in self.w.ok('getChatMessages', {'chatId': f'tg_{CHAT}', 'limit': 50})['messages']
                 if m['from'] == 'operator']
        self.assertEqual([m['delivery'] for m in shown], ['failed'])


class Staff(PanelCase):
    env = {'KOFE_STAFF_IDS': str(STAFF)}

    def test_colleague_accepts_in_telegram_first(self):
        """Both ways of work stay: whoever is first commits, the panel does not undo it."""
        number, since = self.w.order(), self.mark()
        self.decide(number, 'rejected', reason='other')
        self.w.say('/staff', chat=STAFF)
        self.w.press(f'm:o:p:staff:{number}:accepted', chat=STAFF)
        self.assertEqual(self.w.orders()[0]['status'], 'accepted')
        advance(40)
        self.w.ticks()
        self.assertEqual(self.w.orders()[0]['status'], 'accepted', 'an accepted order was rejected by a stale press')
        self.assertFalse([t for t in self.notices(since) if 'не смогла' in t])
        self.w.ok('markReady', {'id': f'order_{number}'})
        self.w.wait(lambda: self.notices(since), 'the ready notice')


class Pause(PanelCase):
    def pause(self, enabled=False, chat=CHAT):
        return self.w.ok('setChatAutoreply', {'chatId': f'tg_{chat}', 'enabled': enabled})

    def reply(self, text='Это Анна, бариста. Овсяное молоко есть.', client='client-0001', chat=CHAT):
        return self.w.ok('sendOperatorReply', {'chatId': f'tg_{chat}', 'text': text, 'clientMessageId': client})

    def history(self, chat=CHAT):
        return self.w.ok('getChatMessages', {'chatId': f'tg_{chat}', 'limit': 100})['messages']

    def basket(self):
        state = json.loads(self.w.session()['state'])
        return {k: state.get(k) for k in ('cart', 'notes', 'requested_pickup_at')}

    def test_paused_bot_is_silent_and_nothing_changes(self):
        self.w.open()
        self.w.say('Добавьте латте', plan(kit.add('D05', 'латте'), honest='Добавила латте.'))
        self.w.open(OTHER)
        chat = self.pause()
        self.assertEqual((chat['id'], chat['autoreply']), (f'tg_{CHAT}', False))
        basket, tables, models, since = self.basket(), self.w.guest_tables(), self.w.model.calls, self.mark()
        for text in ('А овсяное молоко есть?', 'да', '/start', '/cart', 'Оформите заказ', '/staff'):
            self.w.say(text, ORDER_PLAN, expect=None)
        self.w.press('m:o:p:cart', expect=None)
        self.w.press('m:o:p:add:D04', expect=None)
        calls = self.w.http.calls[since:]
        self.assertEqual({c['method'] for c in calls}, {'answerCallbackQuery'}, calls)
        self.assertEqual(len(calls), 2)
        self.assertFalse([c for c in calls if c['params'].get('text')], 'the spinner answer carries a text')
        self.assertEqual(self.w.model.calls, models, 'the model was called in a paused chat')
        self.assertEqual((self.basket(), self.w.guest_tables()), (basket, tables))
        journal = rows(self.w.state / 'telegram.sqlite3', "SELECT state FROM updates WHERE chat_id=? ORDER BY update_id DESC LIMIT 8", CHAT)
        self.assertEqual(len(journal), 8)
        self.assertFalse([r for r in journal if r['state'] in {'processing', 'uncertain', 'failed'}], journal)
        shown = [m['text'] for m in self.history() if m['from'] == 'guest']
        for text in ('А овсяное молоко есть?', 'Оформите заказ'):
            self.assertEqual(shown.count(text), 1, shown)
        # The neighbour chat works as before.
        self.assertTrue(self.w.say('Здравствуйте', plan(honest='Добрый день!'), chat=OTHER))

    def test_global_switch(self):
        self.w.open()
        self.w.open(OTHER)
        self.assertEqual(self.w.error('setAutoreplies', {'enabled': False}), (403, 'forbidden'))
        self.assertTrue(self.w.say('Здравствуйте', plan(honest='Добрый день!')))
        view = self.w.ok('setAutoreplies', {'enabled': False}, role='admin')
        self.assertIs(view['autoreplies'], False)
        since = self.mark()
        for chat in (CHAT, OTHER, 100300):  # a new guest too
            self.w.say('Есть кто?', plan(honest='Да!'), chat=chat, expect=None)
        self.assertEqual(self.w.http.calls[since:], [])
        self.assertIn('Есть кто?', [m['text'] for m in self.history(100300)])
        # One chat switched on does not beat the common switch.
        self.pause(True)
        self.w.say('Ау', plan(honest='Да!'), expect=None)
        self.assertEqual(self.w.http.calls[since:], [])
        self.restart()
        self.w.say('Ау?', plan(honest='Да!'), expect=None)
        self.assertEqual(self.w.http.calls[since:], [], 'the pause was lost at restart')
        self.w.ok('setAutoreplies', {'enabled': True}, role='admin')
        self.assertTrue(self.w.say('Теперь?', plan(honest='Да, слушаю.')))

    def test_barista_reply(self):
        self.w.open()
        payload = {'chatId': f'tg_{CHAT}', 'text': 'Здравствуйте!', 'clientMessageId': 'client-0001'}
        since = self.mark()
        self.assertEqual(self.w.error('sendOperatorReply', payload), (409, 'conflict'))
        self.assertEqual(self.notices(since), [], 'two voices in one chat')
        self.pause()
        text = 'Это Анна, бариста.\nЛатте <b>на овсяном</b> есть, 370 ₽.'
        answer = self.reply(text)
        self.assertLessEqual({'id', 'at', 'from', 'text', 'delivery'}, set(answer))
        self.assertEqual((answer['from'], answer['operatorName'], answer['text'], answer['delivery']),
                         ('operator', 'Бариста', text, 'sent'))
        self.assertEqual(self.notices(since), [text], 'the guest must get exactly the words of the barista')
        again = self.reply(text)
        self.assertEqual((again['id'], self.notices(since)), (answer['id'], [text]))
        for bad in ({'text': ''}, {'text': ' \n '}, {'text': 'я' * 3001}, {'clientMessageId': ''}):
            self.assertEqual(self.w.error('sendOperatorReply', {**payload, 'clientMessageId': 'client-0002', **bad}),
                             (422, 'validation'), bad)
        self.assertEqual(self.w.error('sendOperatorReply', {**payload, 'chatId': 'tg_555', 'clientMessageId': 'client-0003'})[0], 404)
        self.assertEqual(self.notices(since), [text])
        shown = [m for m in self.history() if m['from'] == 'operator']
        self.assertEqual([(m['text'], m['operatorName'], m['delivery']) for m in shown], [(text, 'Бариста', 'sent')])
        # An unknown outcome is said honestly and never repeated by itself.
        self.w.http.fail.append(('Минутку', 'delivered_unknown'))
        lost = {**payload, 'text': 'Минутку', 'clientMessageId': 'client-0004'}
        self.assertEqual(self.w.error('sendOperatorReply', lost), (502, 'delivery_unknown'))
        self.w.call('sendOperatorReply', lost)
        self.assertEqual(self.notices(since).count('Минутку'), 1)
        self.assertEqual([m['delivery'] for m in self.history() if m['text'] == 'Минутку'], ['unknown'])

    def test_bot_returns_with_the_whole_history(self):
        self.w.open()
        self.w.say('Добавьте латте', plan(kit.add('D05', 'латте'), honest='Добавила латте.'))
        self.pause()
        self.w.say('А миндальное печенье свежее?', expect=None)
        self.reply('Печенье сегодня утреннее.', 'client-0001')
        self.w.say('Супер, зайду в шесть', expect=None)
        self.reply('Ждём вас!', 'client-0002')
        self.pause(True)
        out = self.w.say('Напомните, что у меня в корзине?', plan(honest='У вас один латте.'))
        self.assertTrue(out)
        seen = self.w.model.seen[-1]
        order = [seen.find(t) for t in ('Добавьте латте', 'А миндальное печенье свежее?', 'Печенье сегодня утреннее.',
                                        'Супер, зайду в шесть', 'Ждём вас!', 'Напомните, что у меня в корзине?')]
        self.assertNotIn(-1, order, 'the model does not see a part of the conversation')
        self.assertEqual(order, sorted(order), 'the conversation order is broken')
        for text in ('Печенье сегодня утреннее.', 'Супер, зайду в шесть'):
            history = json.loads(self.w.session()['state'])['history']
            self.assertEqual(sum(text in str(h.get('content')) for h in history), 1)
        self.assertEqual(len(json.loads(self.w.session()['state'])['cart']), 1, 'the basket was lost')
        panel = [(m['from'], m['text']) for m in self.history()]
        words = [t for _, t in panel]
        self.assertEqual(panel[words.index('Печенье сегодня утреннее.')][0], 'operator')
        self.assertEqual([words.count(t) for t in ('А миндальное печенье свежее?', 'Ждём вас!')], [1, 1])
        self.assertLess(words.index('А миндальное печенье свежее?'), words.index('Печенье сегодня утреннее.'))
        # The next turn does not get the same messages twice.
        self.w.say('Спасибо', plan(honest='Пожалуйста!'))
        history = json.loads(self.w.session()['state'])['history']
        self.assertEqual(sum('Ждём вас!' in str(h.get('content')) for h in history), 1)

    def test_turn_in_progress_finishes(self):
        self.w.open()
        self.w.key()
        self.w.model.gate = threading.Event()
        self.w.model.entered.clear()
        done = []

        def switch():
            self.w.model.entered.wait(10)
            try:
                done.append(self.pause())
            finally:
                self.w.model.gate.set()
        thread = threading.Thread(target=switch)
        thread.start()
        out = self.w.say('Посоветуйте что-нибудь', plan(honest='Попробуйте латте.'))
        thread.join(10)
        self.w.model.gate = None
        self.assertEqual(len(done), 1, 'the panel waited for the turn of the bot')
        self.assertTrue(out, 'a turn begun before the pause must be finished')
        since = self.mark()
        self.w.say('А ещё?', plan(honest='Капучино.'), expect=None)
        self.assertEqual(self.w.http.calls[since:], [])

    def test_messages_are_paged(self):
        self.w.open()
        for i in range(6):
            self.w.say(f'Вопрос {i}', plan(honest=f'Ответ {i}.'))
        whole = self.history()
        self.assertEqual([m['at'] for m in whole], sorted(m['at'] for m in whole))
        page = self.w.ok('getChatMessages', {'chatId': f'tg_{CHAT}', 'limit': 5})
        self.assertEqual((page['hasMore'], page['messages']), (True, whole[-5:]))
        rest, before = [], page['messages'][0]['id']
        while True:
            page = self.w.ok('getChatMessages', {'chatId': f'tg_{CHAT}', 'limit': 5, 'before': before})
            rest = page['messages'] + rest
            if not page['hasMore']:
                break
            before = page['messages'][0]['id']
        self.assertEqual(rest + whole[-5:], whole)


class Consent(PanelCase):
    """No action of the panel creates an order or a table, or agrees for the guest."""

    def switch(self, chat=CHAT, enabled=False):
        self.w.ok('setChatAutoreply', {'chatId': f'tg_{chat}', 'enabled': enabled})

    def answer(self, text, client, chat=CHAT):
        self.w.ok('sendOperatorReply', {'chatId': f'tg_{chat}', 'text': text, 'clientMessageId': client})

    def test_yes_after_the_barista_does_not_register_the_old_summary(self):
        for i, (prepare, label) in enumerate(((lambda c: self.w.quote(c), 'Подтвердить заказ'),
                                              (lambda c: self.w.say(kit.TABLE_TEXT, kit.TABLE_PLAN, chat=c), 'Подтвердить заявку'))):
            for j, way in enumerate(('text', 'button', 'reply')):
                with self.subTest(step=label, way=way):
                    chat = 100400 + i * 10 + j
                    self.w.open(chat)
                    prepare(chat)
                    summary = self.w.http.next_id
                    self.assertIn((chat, label), self.w.http.buttons)
                    self.switch(chat)
                    self.answer('Здравствуйте! Вам ещё круассан положить?', f'client-{i}{j}00', chat)
                    self.switch(chat, True)
                    if way == 'text':
                        self.w.say('да', plan(honest='Хорошо.'), chat=chat)
                    elif way == 'button':
                        self.w.press(label, chat=chat)
                    else:
                        self.w.say('да', plan(honest='Хорошо.'), chat=chat, reply_to_message={
                            'message_id': summary, 'from': {'id': BOT, 'is_bot': True},
                            'chat': {'id': chat, 'type': 'private'}, 'date': 1, 'text': 'Сводка'})
                    self.assertEqual((self.w.orders(), self.w.bookings()), ([], []))

    def test_yes_during_the_pause_registers_nothing_now_or_later(self):
        self.w.open()
        self.w.quote()
        self.switch()
        self.w.say('да', expect=None)
        self.w.press('Подтвердить заказ', expect=None)
        self.assertEqual(self.w.orders(), [])
        self.switch(enabled=True)
        self.w.say('Вы тут?', plan(honest='Да, слушаю вас.'))
        self.w.say('да', plan(honest='Хорошо.'))
        self.assertEqual(self.w.orders(), [])

    def test_fresh_consent_works_after_the_return(self):
        """The guard must not lock the guest out: a new summary and a new «да» register one order."""
        self.w.open()
        self.w.quote()
        self.switch()
        self.answer('Сейчас вернётся наш помощник.', 'client-0001')
        self.switch(enabled=True)
        self.w.say('Оформите заказ', plan({'op': 'checkout_request', 'evidence': 'Оформите заказ'},
                                          workflow=kit.READY, honest='Проверьте заказ.'))
        self.w.say('да')
        self.assertEqual(len(self.w.orders()), 1)

    # -- the cafe's notice between a summary and the guest's «да»
    CANCEL = plan({'op': 'cancel_request', 'order_id': None, 'evidence': 'Отмените заказ'}, honest='Проверьте отмену.')
    AGAIN = plan({'op': 'checkout_request', 'evidence': 'Оформите заказ'}, workflow=kit.READY, honest='Проверьте заказ.')

    def notice(self, chat, number, ready, outcome=None):
        """One notice about order `number`; returns after its only attempt."""
        tried = []
        if ready:
            self.w.ok('decide', {'id': f'order_{number}', 'decision': 'approved'})
            advance(31)
            self.w.wait(lambda: any('принят кофейней' in t for t in self.w.http.texts(chat)), 'acceptance')
            self.w.ticks()
        yield  # the guest asks for a new summary here
        self.w.http.hook = lambda m, p, stage: tried.append(p['chat_id']) if m == 'sendMessage' and stage == 'before' else None
        if outcome:
            self.w.http.fail.append((f'№{number}', outcome))
        if ready:
            self.w.ok('markReady', {'id': f'order_{number}'})
        else:
            self.w.ok('decide', {'id': f'order_{number}', 'decision': 'approved'})
            advance(31)
        self.w.wait(lambda: tried, 'the notice')
        self.w.ticks()
        self.w.http.hook = None
        self.assertEqual(tried, [chat])
        self.assertEqual(self.w.http.fail, [])
        advance(2)
        yield

    def cart(self, chat):
        return json.loads(self.w.session(chat)['state'])['cart']

    def old_consent(self, chat, label, way):
        """The old «да» and the old button, in both orders."""
        data = self.w.http.buttons[(chat, label)]
        for step in ((way, 'button') if way == 'text' else (way, 'text')):
            if step == 'text':
                self.w.say('да', plan(honest='Хорошо.'), chat=chat)
            else:
                self.w.http.buttons[(chat, 'old')] = data
                self.w.press('old', chat=chat)

    def mine(self, found, chat):
        return [(x['id'], x['status']) for x in found if x['customer_id'].endswith(f':{chat}')]

    def test_old_yes_after_a_notice_second_basket(self):
        cases = [(r, None) for r in (False, True)] + [(r, o) for r in (False, True) for o in ('unknown', 'delivered_unknown')]
        for i, (ready, outcome) in enumerate(cases):
            for j, way in enumerate(('text', 'button')):
                with self.subTest(notice='ready' if ready else 'accepted', outcome=outcome or 'sent', way=way):
                    chat, status = 100500 + i * 10 + j, 'ready' if ready else 'accepted'
                    number = self.w.order(chat)
                    steps = self.notice(chat, number, ready, outcome)
                    next(steps)
                    self.w.quote(chat)
                    basket = self.cart(chat)
                    self.assertTrue(basket)
                    next(steps)
                    self.old_consent(chat, 'Подтвердить заказ', way)
                    self.assertEqual(self.mine(self.w.orders(), chat), [(number, status)], 'the older summary was registered')
                    self.assertEqual(self.cart(chat), basket, 'the basket was lost')
                    self.assertIn('310 ₽', '\n'.join(self.w.say('Оформите заказ', self.AGAIN, chat=chat)))
                    self.w.say('да', chat=chat)
                    self.assertEqual([s for _, s in self.mine(self.w.orders(), chat)], [status, 'pending'])

    def test_old_yes_after_a_notice_table(self):
        for i, (ready, outcome) in enumerate(((False, None), (True, None), (False, 'unknown'), (True, 'delivered_unknown'))):
            for j, way in enumerate(('text', 'button')):
                with self.subTest(notice='ready' if ready else 'accepted', outcome=outcome or 'sent', way=way):
                    chat = 100600 + i * 10 + j
                    steps = self.notice(chat, self.w.order(chat), ready, outcome)
                    next(steps)
                    self.w.say(kit.TABLE_TEXT, kit.TABLE_PLAN, chat=chat)
                    self.assertIn((chat, 'Подтвердить заявку'), self.w.http.buttons)
                    next(steps)
                    self.old_consent(chat, 'Подтвердить заявку', way)
                    self.assertEqual(self.mine(self.w.bookings(), chat), [])
                    self.w.say(kit.TABLE_TEXT, kit.TABLE_PLAN, chat=chat)
                    self.w.say('да', chat=chat)
                    self.assertEqual([s for _, s in self.mine(self.w.bookings(), chat)], ['pending'])

    def test_old_yes_after_a_notice_cancellation(self):
        """The guest is asked «отменить №1?», the notice about №1 comes, then «да»."""
        for i, outcome in enumerate((None, 'unknown', 'delivered_unknown')):
            for j, way in enumerate(('text', 'button')):
                with self.subTest(outcome=outcome or 'sent', way=way):
                    chat = 100700 + i * 10 + j
                    number = self.w.order(chat)
                    steps = self.notice(chat, number, False, outcome)
                    next(steps)
                    self.w.say('Отмените заказ', self.CANCEL, chat=chat)
                    next(steps)
                    self.old_consent(chat, 'Да, отменить заказ', way)
                    self.assertEqual(self.mine(self.w.orders(), chat), [(number, 'accepted')])
                    self.w.say('Отмените заказ', self.CANCEL, chat=chat)
                    self.w.say('да', chat=chat)
                    self.assertEqual(self.mine(self.w.orders(), chat), [(number, 'cancelled')])

    def test_no_operation_creates_or_agrees(self):
        """Every operation with every key while a summary and a table question wait for their guests."""
        self.w.open()
        self.w.quote()
        self.w.open(OTHER)
        self.w.say(kit.TABLE_TEXT, kit.TABLE_PLAN, chat=OTHER)
        before = self.w.guest_tables()
        for role in ('operator', 'admin'):
            for operation, payload in {**OPERATOR, **ADMIN}.items():
                if operation in {'revokeKey', 'issueKey'}:
                    continue
                for chat in (CHAT, OTHER):
                    value = {**payload, **({'chatId': f'tg_{chat}'} if 'chatId' in payload else {})}
                    if operation == 'sendOperatorReply':
                        value.update(text='да', clientMessageId=f'say-yes-{role}-{chat}')
                    self.w.call(operation, value, role=role)
                if 'id' in payload:
                    for number in (1, 2):
                        for kind in ('order', 'booking'):
                            self.w.call(operation, {**payload, 'id': f'{kind}_{number}'}, role=role)
        advance(60)
        self.w.ticks()
        self.assertEqual(self.w.guest_tables(), before)


class Access(PanelCase):
    def test_every_operation_needs_a_valid_key(self):
        self.w.order()
        before = self.w.guest_tables()
        operator = self.w.key()
        since = self.mark()
        self.w.ok('revokeKey', {'keyId': next(k['keyId'] for k in self.w.ok('listKeys', role='admin') if k['role'] == 'operator')},
                  role='admin')
        for i, key in enumerate(('', 'kofe_' + 'A' * 43, operator, operator[:-1], 'x')):
            for j, (operation, payload) in enumerate({**OPERATOR, **ADMIN}.items()):
                with self.subTest(operation=operation, key=key[:6]):
                    # Another address each time: here it is the key that must stop the request, not the limiter.
                    status, answer = self.w.call(operation, payload, key=key, ip=f'198.51.{i}.{j + 1}')
                    self.assertEqual((status, answer['error']['code']), (401, 'unauthorized'))
                    self.assertNotIn('data', answer)
        advance(60)
        self.w.ticks()
        self.assertEqual((self.w.guest_tables(), self.notices(since)), (before, []))

    def test_guessing_is_limited_and_does_not_lock_the_staff_out(self):
        self.w.key()
        found = {self.w.call('getOverview', key='kofe_' + f'{i:043d}', ip='198.51.100.7')[0] for i in range(40)}
        self.assertEqual(found, {401, 429})
        self.assertTrue(self.w.ok('getOverview', ip='198.51.100.7')['autoreplies'])

    def test_operator_cannot_do_admin_actions(self):
        self.w.open()
        keys = len(self.w.ok('listKeys', role='admin')) + 1
        for operation, payload in ADMIN.items():
            with self.subTest(operation=operation):
                self.assertEqual(self.w.error(operation, payload), (403, 'forbidden'))
        self.assertEqual(len(self.w.ok('listKeys', role='admin')), keys)
        self.assertIs(self.w.ok('getOverview')['autoreplies'], True)
        self.assertEqual(self.w.ok('getAccount')['role'], 'operator')
        self.assertEqual(self.w.ok('getAccount', role='admin')['role'], 'admin')

    def test_answers_carry_no_secrets_and_the_audit_names_the_person(self):
        with patch.dict(os.environ, KOFE_TELEGRAM_TOKEN='123456:' + 'S' * 35, KOFE_LLM_API_KEY='llm-secret-value-000'):
            number = self.w.order()
            self.decide(number)
            texts = []
            for role in ('operator', 'admin'):
                for operation, payload in {**OPERATOR, **ADMIN}.items():
                    if operation not in {'issueKey', 'revokeKey'}:
                        texts.append(json.dumps(self.w.call(operation, payload, role=role)[1], ensure_ascii=False))
            joined = '\n'.join(texts)
            for secret in ('S' * 35, 'llm-secret-value-000', ADMIN_KEY, self.w.key(), str(self.w.state), 'Traceback', 'quote_key',
                           os.environ['KOFE_PANEL_ADMIN_KEY_SHA256']):
                self.assertNotIn(secret, joined)
        entries = self.w.ok('getAudit', {'limit': 100}, role='admin')['entries']
        self.assertTrue([e for e in entries if e['action'] == 'decide' and e['target'] == f'order_{number}'
                         and e['staffName'] == 'Бариста'], entries[:3])
        self.assertNotIn('Здравствуйте', json.dumps(entries, ensure_ascii=False), 'guest texts are in the action journal')

    def test_http_surface(self):
        status, body, _ = self.w.raw('GET', '/kofe-operator/health')
        self.assertEqual(status, 200)
        self.assertLess(len(body), 200)
        auth = {'Authorization': 'Bearer ' + self.w.key(), 'Content-Type': 'application/json'}
        for method, path, data, codes in (('GET', API + 'getOverview', None, {404, 405}),
                                          ('POST', API + 'dropTables', b'{}', {404}),
                                          ('POST', API + '../../etc/passwd', b'{}', {400, 404}),
                                          ('POST', API + 'getOverview', b'{bad', {400, 422}),
                                          ('POST', API + 'getOverview', b'[]', {400, 422}),
                                          ('POST', API + 'getOverview', b'{"x":"' + b'a' * 300_000 + b'"}', {400, 413, 422})):
            with self.subTest(method=method, path=path):
                try:
                    status, body, _ = self.w.raw(method, path, data, auth)
                except ConnectionError:
                    continue  # An oversized body may be cut off without an answer.
                self.assertIn(status, codes, body[:200])
                self.assertNotIn(b'Traceback', body)
        self.assertEqual(self.w.call('reset', {}, role='admin')[0], 404, '«reset» belongs to the demo only')
        self.assertTrue(self.w.ok('getOverview')['autoreplies'])

    def test_listens_on_localhost_only(self):
        outside = [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET) if not a[4][0].startswith('127.')]
        for address in outside[:2]:
            with socket.socket() as s:
                s.settimeout(1)
                self.assertNotEqual(s.connect_ex((address, self.w.port)), 0, 'the panel is reachable from the network')

    def test_training_dialogues_are_not_shown(self):
        self.w.say('/start')
        self.w.press('mode:test')
        self.w.press('demo:s:good', expect=None)
        self.w.open(OTHER)
        text = json.dumps([self.w.ok('getOverview'), self.w.ok('getChats')], ensure_ascii=False)
        self.assertNotIn(':demo:', text)
        self.assertNotIn('учебный', text)
        self.assertIn(f'tg_{OTHER}', text)


class Reading(PanelCase):
    def test_account_today_and_summary(self):
        self.w.order()
        self.w.say('Спасибо!', plan(honest='Приходите!'))
        account = self.w.ok('getAccount')
        self.assertEqual((account['name'], account['staffName'], account['bot']['status']), ('Парадная', 'Бариста', 'connected'))
        self.assertEqual(account['whatsapp'], {'status': 'off', 'phone': None})
        today = self.w.ok('getToday')
        self.assertEqual(set(today), TODAY)
        self.assertGreaterEqual(today['repliesSent'], 1)
        self.assertGreaterEqual(today['newDialogs'], 1)
        self.assertEqual(sum(h['replies'] for h in today['hourly']), today['repliesSent'])
        calls = self.w.model.calls
        self.w.model.arm(plan(honest='Гость заказал латте.'))
        before = (self.w.session(), self.w.guest_tables())
        chat = self.w.ok('refreshSummary', {'chatId': f'tg_{CHAT}'})
        self.assertEqual(set(chat), CHAT_KEYS)
        self.assertLessEqual(self.w.model.calls - calls, 1)
        calls = self.w.model.calls
        self.w.ok('refreshSummary', {'chatId': f'tg_{CHAT}'})
        self.assertEqual(self.w.model.calls, calls, 'an unchanged dialogue was summed up twice')
        self.assertEqual((self.w.session(), self.w.guest_tables()), before)

    def test_reading_does_not_touch_the_bot_state(self):
        self.w.order()
        files = {name: self.all_rows(name) for name in ('paradnaya.sqlite', 'telegram.sqlite3')}
        since = self.mark()
        for operation in ('getOverview', 'getChats', 'getAccount', 'getToday', 'getChatMessages'):
            self.w.ok(operation, OPERATOR[operation])
        self.assertEqual({name: self.all_rows(name) for name in files}, files)
        self.assertEqual(self.w.http.calls[since:], [])

    def all_rows(self, name):
        db = sqlite3.connect(f'file:{(self.w.state / name).as_posix()}?mode=ro', uri=True)
        try:
            tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return [(t, *r) for t in tables for r in db.execute(f'SELECT * FROM "{t}" ORDER BY rowid')]
        finally:
            db.close()


class PanelFails(PanelCase):
    """The panel is optional: whatever happens to it, guests are served."""

    def alive(self, chat=CHAT):
        self.w.open(chat)
        self.assertTrue(self.w.say('Здравствуйте', plan(honest='Добрый день!'), chat=chat))

    def broken_start(self, spoil):
        self.w.stop()
        spoil()
        self.w = self.world()
        self.w.start()
        self.alive()

    def test_port_is_taken(self):
        with socket.socket() as busy:
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                busy.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            busy.bind(('127.0.0.1', 0))
            busy.listen()
            self.broken_start(lambda: os.environ.update(KOFE_PANEL_PORT=str(busy.getsockname()[1])))

    def test_panel_database_is_damaged(self):
        def spoil():
            for path in self.w.state.glob('operator-panel.sqlite3*'):
                path.unlink()
            (self.w.state / 'operator-panel.sqlite3').write_bytes(b'not a database ' * 400)
        self.broken_start(spoil)

    def test_start_raises(self):
        service = importlib.import_module('core.panel_service')
        with patch.object(service, 'start_panel', side_effect=RuntimeError('boom')):
            self.broken_start(lambda: None)

    def test_pause_check_fails(self):
        from core import panel_handoff
        with patch.object(panel_handoff.Handoff, 'is_paused', side_effect=sqlite3.OperationalError('database is locked')):
            self.alive()
        self.assertTrue(self.w.say('Ещё тут?', plan(honest='Да.')))

    def test_return_of_history_fails(self):
        from core import panel_handoff
        self.w.open()
        self.w.ok('setChatAutoreply', {'chatId': f'tg_{CHAT}', 'enabled': False})
        self.w.say('Есть кто?', expect=None)
        self.w.ok('setChatAutoreply', {'chatId': f'tg_{CHAT}', 'enabled': True})
        with patch.object(panel_handoff.Handoff, 'sync_into_session', side_effect=sqlite3.OperationalError('locked')):
            self.assertIsNotNone(self.w.say('Ау', plan(honest='Слушаю.'), expect=None))
        self.assertTrue(self.w.say('Теперь слышно?', plan(honest='Да, слушаю.')))

    def test_tick_fails_and_recovers(self):
        from core import panel_decisions
        number, since = self.w.order(), self.mark()
        with patch.object(panel_decisions.Decisions, 'tick', side_effect=RuntimeError('boom')):
            self.decide(number)
            self.w.ticks()
            self.alive(OTHER)
            self.assertTrue(self.w.ok('getOverview')['autoreplies'])
        self.assertIn('принят', self.run_due(since))

    def test_stop_frees_the_port_and_the_threads(self):
        before = set(threading.enumerate())
        self.w.ok('getOverview')
        self.w.stop()
        with socket.socket() as s:
            s.settimeout(1)
            self.assertNotEqual(s.connect_ex(('127.0.0.1', self.w.port)), 0)
        left = [t.name for t in before if t.is_alive() and t is not threading.main_thread()]
        self.assertEqual(left, [])


if __name__ == '__main__':
    unittest.main()
