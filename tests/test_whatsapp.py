"""WhatsApp channel: the real channel code against a fake bridge, no model calls.

Everything goes the production way: POST /inbound with the secret, the stored
queue, the channel's own thread and Operator on the shared paradnaya.sqlite,
and the bridge's HTTP answers. See whatsapp_base.py for the harness."""
import ast
import contextlib
import http.client
import io
import json
import os
import re
import sqlite3
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import core.whatsapp as wa
from core.panel_channels import registry
from core.panel_handoff import Handoff
from core.paradnaya_dialogue import both_steps, closed_consent, declined
from core.telegram import Adapter, start_extensions
from fake_bridge import HEADER
from whatsapp_base import C, GUEST, P, READY, ROOT, SECRET, Base, add, advance, checkout, now

LEFT = re.compile(r'кнопк|нажм|telegram|телеграм|(?<![\w/.<])/[a-z_]{2,}', re.I)
BARISTA = SimpleNamespace(key_id=1, name='Анна', role='operator')


class Wording(unittest.TestCase):
    """Nothing a guest can read names a button, a slash command or Telegram."""

    def literals(self):
        for path in sorted((ROOT / 'core').glob('paradnaya*.py')) + [ROOT / 'core/telegram.py']:
            if path.name == 'paradnaya_reply_check.py':  # reasons and patterns, never shown
                continue
            tree = ast.parse(path.read_text(encoding='utf-8'))
            docs = {id(node.body[0].value) for node in ast.walk(tree)
                    if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body
                    and isinstance(node.body[0], ast.Expr)}
            for node in ast.walk(tree):
                if (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs
                        and re.search('[а-яё]', node.value, re.I) and '\\' not in node.value and ' ' in node.value.strip()):
                    yield path.name, node.lineno, node.value

        def walk(value):
            if isinstance(value, str):
                yield value
            for child in ([v for k, v in value.items() if k != 'note'] if isinstance(value, dict) else value if isinstance(value, list) else ()):
                yield from walk(child)
        for name in ('phrase_variants.ru.json', 'identity_pool.ru.json'):
            for text in walk(json.loads((ROOT / 'data' / name).read_text(encoding='utf-8'))):
                yield name, 0, text

    def test_every_code_phrase_is_reworded(self):
        found, seen = 0, ''
        for name, line, text in self.literals():
            seen += text + '\n'
            if not LEFT.search(text):
                continue
            found += 1
            with self.subTest(file=name, line=line):
                for offer in (False, True):
                    result = wa.neutral(text, offer=offer)
                    self.assertIsNone(LEFT.search(result), result)
                    self.assertEqual(wa.neutral(result), result)
        self.assertGreater(found, 40)
        for source, _ in wa.PHRASES:  # a phrase changed in core must be changed here too
            self.assertIn(source, seen)

    def test_model_sentences_lose_only_the_button(self):
        for text, expected in (
                ('Нажмите «Оформить заказ», и я передам его.', 'Напишите «Оформить заказ», и я передам его.'),
                ('Если всё верно, нажмите кнопку ниже.', 'Если всё верно, напишите сообщением.'),
                ('Напишите «да» или нажмите кнопку.', 'Напишите «да».'),
                ('Латте — 310 ₽, адрес: наб. канала Грибоедова, 106. Работаем 24/7.',
                 'Латте — 310 ₽, адрес: наб. канала Грибоедова, 106. Работаем 24/7.')):
            self.assertEqual(wa.neutral(text), expected)

    def test_aliases_are_never_consent(self):
        for words in wa.ALIASES:
            self.assertIsNone(closed_consent(words))
            self.assertFalse(both_steps(words) or declined(words))

    def test_every_suggested_answer_is_in_the_closed_lexicon(self):
        for words in ('да', 'да, заказ', 'да, столик', 'да, заявку', 'оформите заказ', 'отправьте заявку'):
            self.assertIn(closed_consent(words), {(True, None), (True, 'order')})
        for words in ('отмените заказ', 'отмените заявку'):
            self.assertEqual(closed_consent(words), (True, 'cancel'))
        self.assertTrue(both_steps('оба') and declined('нет'))

    def test_captions(self):
        self.assertEqual(wa.photo_captions('Латте — 310 ₽\nКакао — 290 ₽\nесть ещё: Мокка', ['Какао', 'Латте']),
                         ['Какао — 290 ₽', 'Латте — 310 ₽\nесть ещё: Мокка'])
        self.assertEqual(wa.photo_captions('Наши напитки', ['Какао', 'Латте']), ['Наши напитки', None])
        self.assertEqual(wa.photo_captions(None, ['Какао', 'Латте']), [None, None])


class Orders(Base):
    def test_full_order_by_text(self):
        reply = self.quote(name='Мария')
        self.assertIn('Латте, 350 мл × 1 — 310 ₽', reply)
        self.assertIn('Ответьте «да» — отправлю заказ в кофейню, или «нет».', reply)
        self.assertIsNone(LEFT.search(reply))
        self.assertEqual(self.orders(), [])
        done = self.say('Да')
        self.assertIn('Заказ №1 зарегистрирован.', done)
        self.assertIn('напишите «мои заказы»', done)
        self.assertEqual(self.orders(), [(1, 'pending', 310)])
        self.main.store.set_status(900, 1, 'accepted')  # the barista, in another connection
        self.assertIn('Принят кофейней', self.say('мои заказы'))
        self.assertEqual(self.outcomes(), ['sent'] * 3)
        # The model's history repeats what the guest saw, not the Telegram wording.
        history = ' '.join(x['content'] for x in self.session()['history'])
        self.assertIn('показана сводка: ', history)
        self.assertIn('Ответьте «да»', history)
        self.assertIsNone(LEFT.search(history))
        self.assertEqual({x['chatKey'] for x in self.bridge.sent}, {GUEST})

    def test_refusal_and_words_outside_the_lexicon_do_not_order(self):
        self.quote()
        for text in ('Да?', 'ну да', 'ага, конечно', 'да ладно', '👍', 'плюс'):
            with self.subTest(text=text):
                self.say(text)
                self.assertEqual(self.orders(), [])
        self.assertIn('заказ не отправляю', self.say('Нет'))
        self.say('Да')
        self.assertEqual(self.orders(), [])

    def test_paused_step_names_words_that_bring_it_back(self):
        self.quote()
        reply = self.say('А может добавить сироп?', P(
            honest='Можно с карамелью или ванилью. Какой сироп вам ближе?',
            workflow={'ready_to_checkout': False, 'open_question': True}))
        self.assertIn('напишите «оформите заказ»', reply)
        self.assertIn('Ответьте «да»', self.say('оформите заказ'))
        self.assertEqual(self.orders(), [])
        self.say('Да')
        self.assertEqual(self.orders(), [(1, 'pending', 310)])

    def test_table_by_text(self):
        reply = self.ask_table()
        self.assertIn('Ответьте «да» — передам заявку в кофейню, или «нет».', reply)
        self.assertIsNone(LEFT.search(reply))
        self.say('Да')
        self.assertEqual(self.bookings(), [(1, 'pending', 2)])
        self.assertRegex(self.say('мои заявки'), r'№1: 2 гостя, \d\d\.\d\d в \d\d:\d\d, ожидает подтверждения кофейней')
        self.assertIn('Ответьте «да» — отменю, или «нет».', self.say('/cancel_booking'))
        self.say('Да')
        self.assertEqual(self.bookings(), [(1, 'cancelled', 2)])

    def test_order_and_table_wait_together(self):
        self.ask_table()
        self.assertIn('Ответьте «да, заказ», «да, столик» или «оба».', self.quote('Капучино, оформите'))
        self.assertIn('Можно ответить «да» или «оба», «только заказ», «только столик».', self.say('Да'))
        self.assertEqual((self.orders(), self.bookings()), ([], []))
        self.assertIn('напишите «мои заказы» или «мои заявки»', self.say('оба'))
        self.assertEqual((len(self.orders()), len(self.bookings())), (1, 1))

    def test_each_of_two_steps_by_its_own_words(self):
        self.ask_table()
        self.quote('Капучино, оформите')
        self.say('да, столик')
        self.assertEqual((self.orders(), len(self.bookings())), ([], 1))
        self.say('да, заказ')
        self.assertEqual((len(self.orders()), len(self.bookings())), (1, 1))

    def test_cancel_within_five_minutes(self):
        self.quote()
        self.say('Да')
        advance(200)
        self.assertIn('Отменить весь заказ №1?\nОтветьте «да» — отменю, или «нет».', self.say('/cancel'))
        self.assertEqual(self.orders(), [(1, 'pending', 310)])
        self.assertIn('Статус: Отменён.', self.say('Да'))
        self.assertEqual(self.orders(), [(1, 'cancelled', 310)])

    def test_cancel_is_refused_after_five_minutes(self):
        self.quote()
        self.say('Да')
        advance(290)
        self.say('/cancel')
        self.say('Да', step=20)
        self.assertEqual(self.orders(), [(1, 'pending', 310)])
        self.assertIn('первые 5 минут', self.say('/cancel'))

    def test_the_model_is_down(self):
        self.assertIn('написать «меню»', self.say('Что посоветуете?'))
        self.assertIn('D05. Латте', self.say('Меню'))

    def test_staff_commands_do_nothing(self):
        for text in ('/staff', '/id', '/staff 1 accepted'):
            self.assertIn('WhatsApp', self.say(text))
        self.assertIsNone(self.main.actor(C))


class Transport(Base):
    def test_repeated_message_is_handled_once(self):
        self.quote()
        advance(5)
        yes = self.bridge.message(GUEST, 'Да')
        answers = [self.bridge.deliver(yes) for _ in range(3)]
        self.assertEqual(answers, [(200, {'ok': True, 'duplicate': False})] + [(200, {'ok': True, 'duplicate': True})] * 2)
        self.settle()
        self.assertTrue(self.bridge.deliver(yes)[1]['duplicate'])
        self.settle()
        self.assertEqual(self.orders(), [(1, 'pending', 310)])
        self.assertEqual(len(self.bridge.texts()), 2)

    def test_late_yes_written_before_the_summary_confirms_nothing(self):
        early = int(now())
        self.quote()
        self.assertIn('пришло раньше, чем сводка заказа', self.say('Да', timestamp=early))
        self.assertEqual(self.orders(), [])
        self.say('Да')
        self.assertEqual(len(self.orders()), 1)

    def test_waiting_messages_are_taken_in_the_order_they_were_written(self):
        self.say('меню')
        advance(5)
        self.bridge.next('/send/text', delay=0.5)
        self.bridge.guest(GUEST, 'меню')
        time.sleep(0.1)
        stamp = int(now())
        # The later message overtakes the earlier one while the bot is busy.
        self.bridge.guest(GUEST, 'мои заказы', timestamp=stamp)
        self.bridge.guest(GUEST, 'корзина', timestamp=stamp - 1)
        self.settle()
        self.assertEqual([x.split('\n')[0][:12] for x in self.bridge.texts()[-2:]], ['Корзина пока', 'У вас пока н'])

    def test_yes_during_a_slow_delivery_is_not_consent(self):
        self.bridge.next('/send/text', delay=0.6)
        self.model.arm('Латте, оформите', P(add('D05', 'Латте'), checkout('оформите'), workflow=READY, honest='Проверьте заказ.'))
        self.bridge.guest(GUEST, 'Латте, оформите')
        time.sleep(0.2)
        self.bridge.guest(GUEST, 'Да')  # written before the summary has arrived
        self.settle()
        self.assertEqual(self.orders(), [])
        self.say('Да')
        self.assertEqual(len(self.orders()), 1)

    def test_unknown_summary_is_not_repeated_and_not_confirmed(self):
        for number, case in enumerate(({'status': 'unknown'}, {'status': 'sent', 'drop': True},
                                       {'status': 'unknown', 'applied': False, 'http': 500})):
            with self.subTest(case=case):
                phone = '7999000010%d' % number
                advance(60)
                self.bridge.next('/send/text', **case)
                calls = len(self.bridge.calls)
                self.quote(phone=phone)
                self.assertEqual(self.outcomes()[-1], 'uncertain')
                self.assertEqual(len(self.bridge.calls), calls + 1)
                # Words the guest may not have seen are not the bot's memory.
                self.assertNotIn('показана сводка', str(self.session('whatsapp:' + phone)['history']))
                self.say('Да', phone=phone)
                self.assertEqual(self.orders('whatsapp:' + phone), [])

    def test_receipt_without_an_id_is_unknown(self):
        with patch.object(self.bridge, 'send', lambda path, body: (200, {'status': 'sent', 'messageId': None, 'timestamp': 1})):
            self.quote()
        self.assertEqual(self.outcomes(), ['uncertain'])
        self.say('Да')
        self.assertEqual(self.orders(), [])

    def test_lost_session(self):
        self.say('меню')
        self.bridge.session('disconnected', reason='closed')
        self.quote()
        self.assertEqual(self.outcomes()[-1], 'failed')
        self.assertEqual(self.channel.status()['status'], 'disconnected')
        self.bridge.session('connected')
        self.say('Да')
        self.assertEqual(self.orders(), [])

    def test_short_loss_is_retried_only_when_nothing_was_sent(self):
        self.bridge.next('/send/text', status='failed', reason='not_connected', retryable=True)
        self.quote()
        calls = [body['clientId'] for path, body in self.bridge.calls if path == '/send/text']
        self.assertEqual((len(calls), len(set(calls)), len(self.bridge.texts())), (2, 1, 1))
        self.say('Да')
        self.assertEqual(len(self.orders()), 1)

    def test_bridge_is_down(self):
        self.say('меню')
        self.bridge.stop()
        self.assertEqual(self.bridge.deliver(self.bridge.message(GUEST, 'корзина'))[0], 200)
        self.settle()
        self.assertEqual(self.outcomes(), ['sent', 'failed'])
        self.assertEqual(self.channel.status(), {'status': 'disconnected', 'phone': None, 'reason': 'bridge_unavailable'})

    def test_forwarded_yes(self):
        self.quote()
        self.assertEqual(self.say('Да', forwarded=True),
                         'Пересланное сообщение не считается ответом. Чтобы подтвердить, напишите «Да» сами.')
        self.assertEqual(self.orders(), [])
        self.say('Да')
        self.assertEqual(len(self.orders()), 1)

    def test_quoted_answers(self):
        self.quote()
        old = self.bridge.sent[-1]['messageId']
        self.say('ну да')  # the summary is shown again: the former message is not the step
        self.assertIn('прежнее сообщение', self.say('Да', quotedId=old, quotedFromMe=True))
        self.assertIn('прежнее сообщение', self.say('Да', quotedId='TYPED-ON-PHONE', quotedFromMe=True))
        self.assertIn('из другого чата', self.say('Да', quotedId='GROUP-MESSAGE', quotedFromMe=False))
        self.assertEqual(self.orders(), [])
        self.say('Да', quotedId=self.bridge.sent[-1]['messageId'], quotedFromMe=True)
        self.assertEqual(len(self.orders()), 1)

    def test_own_earlier_message_may_be_quoted(self):
        self.quote()
        self.say('Да', quotedId=self.last, quotedFromMe=False)
        self.assertEqual(len(self.orders()), 1)

    def test_voice_messages_are_ignored(self):
        self.quote()
        self.assertEqual(self.say(None, type='other'), '')
        self.assertEqual(self.outcomes(), ['sent', 'ignored'])
        self.say('Да')
        self.assertEqual(len(self.orders()), 1)

    def test_typing(self):
        os.environ['KOFE_TYPING'] = 'on'
        self.quote()
        self.assertEqual(self.bridge.typing, [(GUEST, True)])
        self.assertEqual(self.outcomes(), ['sent'])

    def test_age_of_messages(self):
        self.quote()
        self.assertEqual(self.say('Да', timestamp=int(now()) - 24 * 3600 - 60), '')
        self.assertEqual(self.outcomes()[-1], 'ignored')
        self.assertEqual(self.orders(), [])
        # A clock ahead of ours and milliseconds are brought to the receipt time.
        self.say('корзина', timestamp=(int(now()) + 4000) * 1000)
        sent, received = self.rows('SELECT sent_at, received_at FROM wa_inbound ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual(sent, received)

    def test_written_on_the_phone_withdraws_the_waiting_yes(self):
        self.quote()
        self.say('Сделаем завтра за 200?', event='own_message')
        self.say('Да')
        self.assertEqual(self.orders(), [])
        self.assertIn('Сделаем завтра за 200?', str(self.session()['history']))
        self.assertEqual(len(self.session()['cart']), 1)

    def test_guest_with_a_hidden_number(self):
        # The bridge allows lids of 5-20 digits; 20 digits do not fit the journal's integer.
        lids = ('99999999999999999999', '00012', '123456789012345')
        for text in ('Латте, оформите', 'Да'):
            for lid in lids:
                fields = {'phone': None, 'jid': lid + '@lid', 'chatKey': 'lid' + lid}
                self.model.arm('Латте, оформите', P(add('D05', 'Латте'), checkout('оформите'), workflow=READY, honest='Проверьте заказ.'))
                self.assertEqual(self.bridge.deliver({**self.bridge.message(GUEST, text), **fields})[0], 200)
                self.settle()
            advance(5)
        for lid in lids:
            self.assertEqual([x[2] for x in self.orders('whatsapp:lid' + lid)], [310])
            self.assertEqual(self.channel.sender.send_text('whatsapp:lid' + lid, 'Готово')['status'], 'sent')
        self.assertEqual({x['jid'] for x in self.bridge.sent}, {lid + '@lid' for lid in lids})
        rows = self.rows('SELECT chat_id, chat_key FROM wa_contacts ORDER BY chat_id')
        self.assertEqual(rows, [(wa.HIDDEN_BASE + i, 'lid' + lid) for i, lid in enumerate(lids, 1)])
        self.assertEqual({x[0] for x in self.rows('SELECT DISTINCT chat_id FROM dialogue_audit')}, {x[0] for x in rows})
        self.assertEqual(self.session()['history'], [])  # the same device, another guest
        # The number became known later: the key of the chat stays.
        known = {**self.bridge.message(GUEST, 'меню'), 'chatKey': 'lid00012'}
        self.assertEqual(self.bridge.deliver(known)[0], 200)
        self.settle()
        self.assertEqual(self.session()['history'], [])
        self.assertEqual(self.session('whatsapp:lid00012')['history'][-2]['content'], 'меню')
        self.assertEqual(self.bridge.sent[-1]['jid'], GUEST + '@s.whatsapp.net')
        for wrong in ('lid1234', 'lid' + '9' * 21):
            message = {**self.bridge.message(GUEST, 'меню'), 'chatKey': wrong}
            self.assertEqual(self.bridge.deliver(message)[0], 400)


class Stale(Base):
    """15 minutes - 24 hours old: the barista sees it, the bot only remembers it."""

    def check(self):
        self.quote()
        before, calls = self.session(), self.model.calls
        texts = len(self.bridge.texts())
        # Marked by the bridge, and an ordinary message found old by the bot itself.
        self.say('Да', timestamp=int(now()) - 16 * 60, event='stale_inbound')
        self.say('А печенье есть?', timestamp=int(now()) - 23 * 3600)
        self.say('оформите', timestamp=int(now()) - 60, event='stale_inbound')
        self.assertEqual((self.orders(), self.model.calls, len(self.bridge.texts())), ([], calls, texts))
        self.assertEqual(self.session()['cart'], before['cart'])
        rows = self.rows('SELECT u.state, a.status, a.reason, a.input_text, a.delivered FROM updates u '
                         'JOIN dialogue_audit a USING(update_id) ORDER BY update_id')[1:]
        self.assertEqual(rows, [('ignored', 'ignored', 'stale_not_answered', text, '[]')
                                for text in ('Да', 'А печенье есть?', 'оформите')])
        # A fresh «да» belongs to the summary from before the break: not confirmed.
        self.assertNotEqual(self.say('Да'), '')
        self.assertEqual(self.orders(), [])
        said = [x['content'] for x in self.session()['history'] if x['role'] == 'user']
        self.assertEqual(said, ['Латте, оформите', 'Да', 'А печенье есть?', 'оформите', 'Да'])
        self.assertIn('Ответьте «да»', self.say('оформите заказ', P(
            checkout('оформите заказ'), workflow=READY, honest='Проверьте заказ.')))
        self.say('Да')
        self.assertEqual(len(self.orders()), 1)

    def test_without_the_panel(self):
        self.check()

    def test_border_of_fifteen_minutes(self):
        self.assertIn('Меню', self.say('меню', timestamp=int(now()) - 14 * 60))
        self.assertEqual(self.say('меню', timestamp=int(now()) - 16 * 60), '')

    def test_voice_message_is_only_journaled(self):
        self.say(None, type='other', event='stale_inbound')
        self.assertEqual(self.outcomes(), ['ignored'])
        self.assertEqual(self.session()['history'], [])


class StaleInPanel(Stale):
    panel = 'on'

    test_without_the_panel = None  # the panel is on here

    def test_barista_sees_it(self):
        self.check()
        handoff = Handoff(self.state / 'operator-panel.sqlite3')
        self.addCleanup(handoff.close)
        self.assertEqual([(x['from'], x['text']) for x in handoff.messages(C)],
                         [('guest', 'Да'), ('guest', 'А печенье есть?'), ('guest', 'оформите')])

    def test_panel_database_fails(self):
        with patch.object(Handoff, 'record_paused_inbound', side_effect=sqlite3.OperationalError('disk')), \
                contextlib.redirect_stdout(io.StringIO()):
            self.check()

    def test_reply_from_the_phone_follows_the_waiting_question(self):
        self.quote()
        handoff = Handoff(self.state / 'operator-panel.sqlite3')
        self.addCleanup(handoff.close)
        handoff.set_chat(BARISTA, C, False)
        self.assertEqual(self.say('А печенье есть?'), '')
        self.say('Есть, овсяное', event='own_message')
        handoff.set_chat(BARISTA, C, True)
        self.say('Да')
        self.assertEqual(self.orders(), [])
        history = str(self.session()['history'])
        self.assertLess(history.index('А печенье есть?'), history.index('Есть, овсяное'))
        self.assertEqual(history.count('Есть, овсяное'), 1)
        self.assertIn('ответ сотрудника кофейни', history)
        self.assertEqual([(x['from'], x['text'], x['delivery'], x.get('operatorName')) for x in handoff.messages(C)],
                         [('guest', 'А печенье есть?', None, None), ('operator', 'Есть, овсяное', 'sent', 'С телефона кофейни')])

    def test_reply_from_the_phone_without_a_pause(self):
        self.quote()
        handoff = Handoff(self.state / 'operator-panel.sqlite3')
        self.addCleanup(handoff.close)
        message = self.bridge.message(GUEST, 'Сделаем к семи', event='own_message')
        for _ in range(2):  # the bridge repeats an event it has no answer to
            self.assertEqual(self.bridge.deliver(message)[0], 200)
        self.settle()
        self.say(None, type='other', caption='Наше меню', event='own_message')
        self.say(None, type='other', event='own_message')
        self.assertEqual([x['text'] for x in handoff.messages(C)],
                         ['Сделаем к семи', 'Наше меню', 'Ответ с телефона, текст недоступен'])
        # The same numbers as in the channel journal: the statistics count each reply once.
        self.assertEqual([(x['ref'],) for x in handoff.messages(C)], self.rows(
            "SELECT update_id FROM updates WHERE json_extract(outcome,'$.reason')='written_from_the_phone' ORDER BY 1"))
        self.say('Да')
        self.assertEqual(self.orders(), [])
        self.assertEqual([x['source'] for x in self.session()['history']].count('operator'), 3)
        self.assertEqual(len(self.session()['cart']), 1)

    def test_phone_reply_is_not_lost_with_the_panel_database(self):
        self.quote()
        with patch.object(Handoff, 'record_phone_reply', side_effect=sqlite3.OperationalError('disk'), create=True), \
                contextlib.redirect_stdout(io.StringIO()):
            self.say('Сделаем к семи', event='own_message')
        self.say('Да')
        self.assertEqual(self.orders(), [])
        self.assertIn('Сделаем к семи', str(self.session()['history']))
        self.assertEqual(self.rows("SELECT json_extract(outcome,'$.reason') FROM updates WHERE state='ignored'"),
                         [('written_from_the_phone',)])


class Photos(Base):
    PLAN = P(honest='Вот фото.', photo_codes=['D04', 'D05', 'D06'])

    def show(self):
        return self.say('Покажите фото капучино, латте и флэт уайта', self.PLAN)

    def test_each_photo_has_its_caption(self):
        self.show()
        self.assertEqual([x['caption'] for x in self.bridge.photos()],
                         ['Капучино — 280 ₽', 'Латте — 310 ₽', 'Флэт уайт — 300 ₽'])
        self.assertTrue(all(x['mime'] == 'image/jpeg' and x['bytes'] > 10000 for x in self.bridge.photos()))
        self.assertEqual(self.outcomes(), ['sent'])
        self.assertEqual(self.session()['shown_photo_codes'], ['D04', 'D05', 'D06'])

    def test_at_most_four_photos_and_the_rest_next_time(self):
        codes = ['D01', 'D02', 'D03', 'D04', 'D05', 'D06']
        name = lambda code: self.main.catalog.items[code]['name']
        self.say('Покажите фото всего кофе, латте оформите', P(
            add('D05', 'латте'), checkout('оформите'), workflow=READY, honest='Проверьте заказ.', photo_codes=codes))
        captions = [x['caption'] for x in self.bridge.photos()]
        self.assertEqual([x.split(' — ')[0] for x in captions], [name(code) for code in codes[:4]])
        self.assertTrue(captions[-1].endswith('\nесть ещё: ' + ', '.join(map(name, codes[4:]))), captions)
        self.assertEqual(self.outcomes(), ['sent'])
        self.assertEqual(self.session()['shown_photo_codes'], codes[:4])
        self.assertNotIn('показано фото: ' + ', '.join(map(name, codes)), str(self.session()['history']))
        self.say('Покажите остальные фото', P(honest='Вот остальные.', photo_codes=codes))
        self.assertEqual([x['caption'].split(' — ')[0] for x in self.bridge.photos()[4:]], [name(code) for code in codes[4:]])
        self.assertEqual(self.session()['shown_photo_codes'], codes)

    def test_photo_limit_keeps_the_waiting_summary(self):
        self.say('Фото кофе, латте оформите', P(
            add('D05', 'латте'), checkout('оформите'), workflow=READY, honest='Проверьте заказ.',
            photo_codes=['D01', 'D02', 'D03', 'D04', 'D06']))
        self.assertEqual(len(self.bridge.photos()), 4)
        self.say('Да')
        self.assertEqual(len(self.orders()), 1)

    def test_one_photo(self):
        self.say('Покажите фото латте', P(honest='Вот латте.', photo_codes=['D05']))
        self.assertEqual(len(self.bridge.photos()), 1)
        self.assertEqual(self.outcomes(), ['sent'])

    def test_refused_second_photo_never_doubles_the_first(self):
        self.bridge.next('/send/photo')
        self.bridge.next('/send/photo', status='failed', reason='bad_photo')
        self.show()
        self.assertEqual([x['caption'] for x in self.bridge.photos()], ['Капучино — 280 ₽'])
        self.assertEqual(self.outcomes(), ['sent'])

    def test_unknown_photo_is_not_repeated_and_not_shown(self):
        self.bridge.next('/send/photo')
        self.bridge.next('/send/photo', status='unknown')
        self.show()
        self.assertEqual(len([1 for path, _ in self.bridge.calls if path == '/send/photo']), 2)
        self.assertEqual(self.outcomes(), ['uncertain'])
        self.assertNotIn('показано фото', str(self.session()['history']))


class Restart(Base):
    def test_shown_summary_survives_a_restart(self):
        self.quote()
        first = self.last
        self.channel.stop()
        self.start()
        self.assertTrue(self.bridge.deliver(self.bridge.message(GUEST, 'Латте, оформите', id=first))[1]['duplicate'])
        self.say('Да')
        self.assertEqual(len(self.orders()), 1)
        self.assertEqual(len(self.bridge.texts()), 2)

    def test_accepted_message_is_answered_after_a_restart(self):
        self.telegram.stopping = True  # SIGTERM: no new turn starts, the inbox still accepts
        self.channel._worker.join(5)
        self.bridge.guest(GUEST, 'меню')
        self.assertEqual(self.bridge.texts(), [])
        self.channel.stop()
        self.telegram.stopping = False
        self.start()
        self.settle()
        self.assertEqual(len(self.bridge.texts()), 1)

    def test_interrupted_turn_is_not_repeated(self):
        self.quote()
        self.channel.stop()
        store = wa.Store(self.state / 'whatsapp.sqlite3')
        store.receive(wa.parse_inbound(self.bridge.message(GUEST, 'Да')))
        update = store.next()['update_id']
        store.db.execute("INSERT INTO updates(update_id,chat_id,state) VALUES(?,?,'processing')", (update, int(GUEST)))
        store.close()
        self.start()
        self.settle()
        self.assertEqual(self.outcomes(), ['sent', 'uncertain'])
        self.assertEqual((self.orders(), len(self.bridge.texts())), ([], 1))

    def test_a_failure_inside_a_turn_does_not_stop_the_channel(self):
        with contextlib.redirect_stdout(io.StringIO()) as log, \
                patch.object(wa.WhatsAppAdapter, 'process', side_effect=sqlite3.OperationalError('database is locked')):
            self.bridge.guest(GUEST, 'меню')
            self.settle()
        self.assertEqual(self.outcomes(), ['uncertain'])
        self.assertIn('OperationalError', log.getvalue())
        self.assertNotIn(GUEST, log.getvalue())
        self.assertIn('Меню', self.say('меню'))


class Inbound(Base):
    def post(self, body, *, secret=SECRET, path='/inbound', method='POST'):
        link = http.client.HTTPConnection('127.0.0.1', self.channel.port, timeout=5)
        try:
            link.request(method, path, body, {HEADER: secret} if secret else {})
            return link.getresponse().status
        finally:
            link.close()

    def test_refusals(self):
        good = self.bridge.message(GUEST, 'меню')
        raw = json.dumps(good)
        self.assertEqual(self.post(raw, secret=None), 401)
        self.assertEqual(self.post(raw, secret='x' * 38), 401)
        self.assertEqual(self.post(raw, secret='секрет'.encode()), 401)
        self.assertEqual(self.post(raw, path='/status'), 404)
        self.assertEqual(self.post(None, method='GET'), 501)
        self.assertEqual(self.post('{'), 400)
        self.assertEqual(self.post('[' * 100000), 400)
        for change in ({'jid': '12036304@g.us'}, {'jid': 'status@broadcast'}, {'phone': None, 'chatKey': None}, {'phone': '12', 'chatKey': None}, {'id': ''},
                       {'timestamp': 0}, {'timestamp': '1'}, {'type': 'image'}, {'text': 5}, {'forwarded': 'no'},
                       {'event': 'other'}, {'chatKey': 'group1'}, {'text': '\ud800'}):
            with self.subTest(change=change):
                self.assertEqual(self.post(json.dumps({**good, **change})), 400)
        self.assertEqual(self.rows('SELECT COUNT(*) FROM wa_inbound'), [(0,)])
        self.assertEqual(self.post(raw), 200)

    def test_200_only_after_the_message_is_stored(self):
        with patch.object(wa.Store, 'receive', side_effect=sqlite3.OperationalError('disk')), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.post(json.dumps(self.bridge.message(GUEST, 'меню'))), 503)
        self.assertEqual(self.rows('SELECT COUNT(*) FROM wa_inbound'), [(0,)])

    def test_the_inbox_keeps_no_text_after_the_answer(self):
        self.say('меню')
        self.assertEqual(self.rows('SELECT payload, done FROM wa_inbound'), [(None, 1)])


class Service(Base):
    def test_status_qr_reconnect(self):
        self.assertEqual(self.channel.status(), {'status': 'connected', 'phone': '79990009999', 'reason': None})
        self.bridge.qr = 'QR-DATA'
        self.assertEqual(self.channel.qr(), {'status': 'connected', 'qr': None})
        self.bridge.session('disconnected', reason='logged_out')
        self.assertEqual(self.channel.qr(), {'status': 'disconnected', 'qr': 'QR-DATA'})
        self.assertEqual(self.channel.reconnect()['status'], 'connecting')
        self.bridge.session('blocked', reason='account_blocked_403')
        calls = len(self.bridge.calls)
        self.assertEqual(self.channel.reconnect()['status'], 'blocked')
        self.assertEqual((self.channel.qr()['qr'], len(self.bridge.calls)), (None, calls))

    def test_sender(self):
        send = registry(self.telegram, [self.channel])['whatsapp'].send_text
        self.assertEqual(send(C, 'Здравствуйте')['status'], 'failed')  # the guest has not written yet
        self.assertEqual(self.bridge.calls, [])
        self.say('меню')
        result = send(C, 'Кнопка /cart — как есть')
        self.assertEqual((result['status'], type(result['message_id'])), ('sent', int))
        self.assertEqual(self.bridge.texts()[-1], 'Кнопка /cart — как есть')
        self.bridge.next('/send/text', status='unknown')
        self.assertEqual(send(C, 'Минуту')['status'], 'unknown')
        for customer, text in (('telegram:1:2', 'a'), (C, ' '), (C, 'x' * 4001), (None, 'a')):
            self.assertEqual(send(customer, text)['status'], 'failed')
        count = len(self.bridge.texts())
        self.assertEqual([send(C, 'Раз', 'one')['status'] for _ in range(2)], ['sent', 'sent'])
        self.assertEqual(len(self.bridge.texts()), count + 1)

    def test_a_bad_start_never_reaches_telegram(self):
        self.channel.stop()
        os.environ['KOFE_WHATSAPP'] = 'on'

        def begin():
            return start_extensions(self.telegram, self.main, self.state, ROOT / 'data/paradnaya.json')
        for change in ({'KOFE_BRIDGE_SECRET': ''}, {'KOFE_BRIDGE_SECRET': 'short'}, {'KOFE_BRIDGE_BOT_PORT': 'x'},
                       {'KOFE_BRIDGE_BOT_PORT': str(self.bridge.port)}):  # the last one is busy
            with self.subTest(change=change), patch.dict(os.environ, change), contextlib.redirect_stdout(io.StringIO()) as log:
                self.assertEqual(begin(), [])
                self.assertIn('"phase": "whatsapp"', log.getvalue())
        os.environ['KOFE_WHATSAPP'] = 'off'
        self.assertEqual(begin(), [])
        os.environ['KOFE_WHATSAPP'] = 'on'
        started = begin()
        self.assertEqual(len(started), 1)
        started[0].stop()


class Pause(Base):
    """The operator's pause is the inherited code of the Telegram adapter."""
    panel = 'on'

    def test_pause_reply_and_return(self):
        self.quote(name='Мария')
        handoff = Handoff(self.state / 'operator-panel.sqlite3')
        self.addCleanup(handoff.close)
        self.assertEqual((handoff.contact(C)['name'], handoff.contact(C)['phone']), ('Мария', GUEST))
        handoff.set_chat(BARISTA, C, False)
        calls = self.model.calls
        self.assertEqual(self.say('Да') + self.say('меню'), '')
        self.assertEqual((self.orders(), self.model.calls), ([], calls))
        sender = registry(self.telegram, [self.channel])['whatsapp']
        self.assertEqual(handoff.send_reply(BARISTA, C, 'Сделаем к семи?', 'm1', sender)['delivery'], 'sent')
        handoff.set_chat(BARISTA, C, True)
        self.say('Да')
        self.assertEqual(self.orders(), [])  # the old summary is no longer confirmable
        self.assertIn('Сделаем к семи?', str(self.session()['history']))
        self.say('оформите заказ', P(checkout('оформите заказ'), workflow=READY, honest='Проверьте заказ.'))
        self.say('Да')
        self.assertEqual(len(self.orders()), 1)


    def test_notice_of_the_cafe_goes_through_the_same_sender(self):
        self.quote()
        handoff = Handoff(self.state / 'operator-panel.sqlite3')
        self.addCleanup(handoff.close)
        sender = registry(self.telegram, [self.channel])['whatsapp']
        self.assertEqual(handoff.send_notice(C, 'Заказ №5 готов.', sender)['status'], 'sent')
        self.assertEqual(self.bridge.texts()[-1], 'Заказ №5 готов.')
        self.bridge.next('/send/text', status='unknown')
        self.assertEqual(handoff.send_notice(C, 'Заказ №6 готов.', sender)['status'], 'unknown')
        self.assertEqual(self.bridge.texts().count('Заказ №6 готов.'), 1)
        self.say('Да')
        self.assertEqual(self.orders(), [])
        history = str(self.session()['history'])
        self.assertIn('Заказ №5 готов.', history)
        self.assertNotIn('Заказ №6 готов.', history)

    def test_pause_for_a_guest_with_a_hidden_number(self):
        customer = 'whatsapp:lid99999999999999999999'
        handoff = Handoff(self.state / 'operator-panel.sqlite3')
        self.addCleanup(handoff.close)

        def write(text):
            fields = {'phone': None, 'name': 'Лиза', 'jid': '99999999999999999999@lid', 'chatKey': customer.split(':')[1]}
            self.assertEqual(self.bridge.deliver({**self.bridge.message(GUEST, text), **fields})[0], 200)
            self.settle()
            return len(self.bridge.texts())
        self.assertEqual(write('меню'), 1)
        self.assertEqual((handoff.contact(customer)['name'], handoff.contact(customer)['phone']), ('Лиза', None))
        handoff.set_chat(BARISTA, customer, False)
        self.assertEqual(write('меню'), 1)
        sender = registry(self.telegram, [self.channel])['whatsapp']
        self.assertEqual(handoff.send_reply(BARISTA, customer, 'Я бариста', 'm2', sender)['delivery'], 'sent')
        self.assertEqual(self.bridge.texts()[-1], 'Я бариста')
        handoff.set_chat(BARISTA, customer, True)
        self.assertEqual(write('меню'), 3)


class TelegramHTTPFake:
    def __init__(self):
        self.number, self.sent = 100, []

    def request(self, method, params, files=None):
        if method == 'getMe':
            return {'id': 777, 'is_bot': True, 'username': 'kofe_test_bot'}
        if method == 'getWebhookInfo':
            return {'url': ''}
        self.number += 1
        self.sent.append(params)
        return {'message_id': self.number, 'date': int(now())}


class Together(Base):
    def test_both_channels_on_one_database(self):
        """Telegram and WhatsApp order at the same time; nothing is lost or mixed."""
        fake = TelegramHTTPFake()
        bot = Adapter(self.main, fake, self.state / 'telegram.sqlite3', ROOT)
        self.addCleanup(bot.journal.close)
        bot.startup()
        self.model.latency = 0.01
        for text, code, name in (('Латте, оформите', 'D05', 'Латте'), ('Капучино, оформите', 'D04', 'Капучино')):
            self.model.arm(text, P(add(code, name), checkout('оформите'), workflow=READY, honest='Проверьте заказ.'))
        phones, chats = ['7999000020%d' % i for i in range(6)], range(1001, 1007)
        errors, results = [], []
        steps = threading.Barrier(2, timeout=60)  # both channels write in the same seconds

        def whatsapp():
            try:
                for text in ('Латте, оформите', 'Да'):
                    steps.wait()
                    for phone in phones:
                        self.bridge.guest(phone, text)
                    self.settle(60)
                    steps.wait()
            except BaseException as error:
                errors.append(error)
                steps.abort()

        thread = threading.Thread(target=whatsapp)
        thread.start()
        number = 0
        for text in ('Капучино, оформите', 'Да'):
            steps.wait()
            for chat in chats:
                number += 1
                results.append(bot.process({'update_id': number, 'message': {
                    'message_id': number, 'date': int(now()), 'text': text, 'chat': {'id': chat, 'type': 'private'},
                    'from': {'id': chat, 'is_bot': False}}}))
            steps.wait()
            advance(5)
        thread.join(60)
        self.assertEqual((errors, set(results), set(self.outcomes())), ([], {'sent'}, {'sent'}))
        for phone in phones:
            self.assertEqual([x[2] for x in self.orders('whatsapp:' + phone)], [310])
        for chat in chats:
            self.assertEqual([x[2] for x in self.orders('telegram:777:%d' % chat)], [280])
        self.assertTrue(any('reply_markup' in x for x in fake.sent))  # Telegram keeps its buttons


if __name__ == '__main__':
    unittest.main()
