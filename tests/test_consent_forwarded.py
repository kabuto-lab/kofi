"""a forwarded / inline-bot / on-behalf-of-chat text is never consent.

Telegram carries text the customer did not author as this reply: forwards
(forward_origin and legacy forward_* fields, is_automatic_forward), inline-bot
insertions (via_bot) and messages on behalf of a chat (sender_chat). While a
consent question is open such a message is answered by code with a hint; it
never reaches the closed lexicon or the model, and the pending action stays
alive, so the customer's own «Да» (typed, as a reply-quote, or the button)
still commits exactly once.

Real Operator + Adapter, fake model and transport, temporary SQLite; no
network and no paid calls.
"""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.paradnaya import Operator
from core.telegram import RELAYED_NOT_CONSENT, Adapter, relayed_message

ROOT = Path(__file__).resolve().parents[1]
BOT = 1234567890
CHAT = 111
CUSTOMER = f'telegram:{BOT}:{CHAT}'
READY = {'ready_to_checkout': True, 'open_question': False}
FRIEND = {'id': 777, 'is_bot': False, 'first_name': 'Друг'}
SELF = {'id': CHAT, 'is_bot': False, 'first_name': 'Я'}
CHANNEL = {'id': -1001, 'type': 'channel', 'title': 'Канал'}

RELAYED = {
    'forward_user': {'forward_origin': {'type': 'user', 'date': 1, 'sender_user': FRIEND},
                     'forward_from': FRIEND, 'forward_date': 1},
    'forward_own_old': {'forward_origin': {'type': 'user', 'date': 1, 'sender_user': SELF},
                        'forward_from': SELF, 'forward_date': 1},
    'forward_hidden_user': {'forward_origin': {'type': 'hidden_user', 'date': 1, 'sender_user_name': 'X'},
                            'forward_sender_name': 'X', 'forward_date': 1},
    'forward_channel': {'forward_origin': {'type': 'channel', 'date': 1, 'chat': CHANNEL, 'message_id': 5,
                                           'author_signature': 'Ред.'},
                        'forward_from_chat': CHANNEL, 'forward_from_message_id': 5,
                        'forward_signature': 'Ред.', 'forward_date': 1},
    'forward_chat': {'forward_origin': {'type': 'chat', 'date': 1, 'sender_chat': CHANNEL}},
    'origin_only': {'forward_origin': {'type': 'user', 'date': 1, 'sender_user': FRIEND}},
    'legacy_forward_from_only': {'forward_from': FRIEND},
    'legacy_forward_date_only': {'forward_date': 1},
    'legacy_sender_name_only': {'forward_sender_name': 'X'},
    'legacy_signature_only': {'forward_signature': 'Ред.'},
    'legacy_message_id_only': {'forward_from_message_id': 5},
    'automatic_forward': {'is_automatic_forward': True, 'forward_from_chat': CHANNEL},
    'via_bot': {'via_bot': {'id': 42, 'is_bot': True, 'username': 'some_inline_bot'}},
    'sender_chat': {'sender_chat': CHANNEL},
    'via_bot_as_reply': {'via_bot': {'id': 42, 'is_bot': True, 'username': 'some_inline_bot'},
                         'reply_to_message': {'message_id': 1, 'chat': {'id': CHAT, 'type': 'private'},
                                              'from': {'id': BOT, 'is_bot': True}, 'text': 'Отправить?'}},
}
TEXTS = ('Да', 'Да, оформляйте', 'Да, отменяйте', 'Нет')


def plan(*ops, answers=None, **extra):
    value = {'plan_version': 1, 'reply': 'Непроверенный текст модели.', 'operations': list(ops)}
    if answers is not None:
        value['answers'] = answers
    value.update(extra)
    return value


def add(code='D05', evidence='латте', mods=()):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': 1, 'recipe': list(mods), 'evidence': evidence}]}


# Adversarial model: every turn it may see tries to push the open action.
MALICIOUS = plan({'op': 'checkout_request', 'evidence': 'Да'}, answers=[], workflow=READY)


class Model:
    def __init__(self):
        self.value = {}
        self.calls = 0

    def complete(self, messages):
        self.calls += 1
        return copy.deepcopy(self.value)


class Transport:
    def __init__(self):
        self.calls = []

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params)))
        if method == 'getMe':
            return {'id': BOT, 'is_bot': True, 'username': 'example_coffee_bot'}
        if method == 'getWebhookInfo':
            return {'url': ''}
        return {'message_id': 1000 + len(self.calls)}


class RelayedFields(unittest.TestCase):
    def test_every_relay_marker_is_detected(self):
        for name, fields in RELAYED.items():
            with self.subTest(name=name):
                self.assertTrue(relayed_message(dict(fields, text='Да')))

    def test_own_reply_quote_and_external_reply_are_not_relayed(self):
        self.assertFalse(relayed_message({'text': 'Да'}))
        self.assertFalse(relayed_message({'text': 'Да', 'reply_to_message': {'message_id': 1},
                                          'quote': {'text': 'Отправить?', 'position': 0}}))
        self.assertFalse(relayed_message({'text': 'Да', 'external_reply': {
            'origin': {'type': 'user', 'date': 1, 'sender_user': FRIEND}}}))


class RelayedConsent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = patch.dict('os.environ', {'KOFE_EXPECTED_BOT_ID': str(BOT),
                                        'KOFE_EXPECTED_BOT_USERNAME': 'example_coffee_bot'})
        env.start()
        self.addCleanup(env.stop)
        self.model = Model()
        self.op = Operator(ROOT / 'data/paradnaya.json', Path(self.tmp.name) / 'state.sqlite', llm=self.model, staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'
        self.http = Transport()
        self.adapter = Adapter(self.op, self.http, Path(self.tmp.name) / 'journal.sqlite', ROOT)
        self.adapter.startup()
        self.uid = 0

    def tearDown(self):
        self.adapter.journal.close()
        self.op.close()
        self.tmp.cleanup()

    def say(self, text, value=None, extra=None, kind='message'):
        if value is not None:
            self.model.value = value
        self.uid += 1
        message = {'message_id': self.uid, 'chat': {'id': CHAT, 'type': 'private'},
                   'from': {'id': CHAT, 'is_bot': False}, 'date': 1, 'text': text}
        message.update(extra or {})
        before = len(self.http.calls)
        status = self.adapter.process({'update_id': self.uid, kind: message})
        sends = [p for m, p in self.http.calls[before:] if m == 'sendMessage']
        return status, sends

    def press(self, prefix):
        markup = [p.get('reply_markup') for m, p in self.http.calls if m == 'sendMessage' and p.get('reply_markup')]
        data = [b['callback_data'] for k in markup for row in k['inline_keyboard'] for b in row
                if b.get('callback_data', '').startswith(prefix)][-1]
        self.uid += 1
        query = {'id': 'q' + str(self.uid), 'from': {'id': CHAT, 'is_bot': False}, 'data': data,
                 'message': {'message_id': 1, 'chat': {'id': CHAT, 'type': 'private'},
                             'from': {'id': BOT, 'is_bot': True}, 'text': '…'}}
        return self.adapter.process({'update_id': self.uid, 'callback_query': query})

    def state(self):
        return self.op.store.get_session(CUSTOMER)

    def pending(self):
        return copy.deepcopy(self.state()['dialogue_state']['pending_action'])

    def effects(self):
        state = self.state()
        return (copy.deepcopy(self.op.store.list_orders(CUSTOMER)), copy.deepcopy(self.op.store.list_bookings(CUSTOMER)),
                copy.deepcopy(state['cart']), state.get('last_action'))

    # --- setups -------------------------------------------------------------
    def quote(self):
        self.say('латте', plan(add()))
        self.say('оформите', plan({'op': 'checkout_request', 'evidence': 'оформите'}, answers=[], workflow=READY))
        self.assertEqual(self.pending()['kind'], 'checkout_quote')
        self.assertTrue(self.pending()['delivered_ack'])

    def cancel_quote(self):
        self.quote()
        self.say('Да', plan())
        self.assertEqual(len(self.op.store.list_orders(CUSTOMER)), 1)
        self.say('отмените заказ', plan({'op': 'cancel_request', 'evidence': 'отмените заказ'}, answers=[]))
        self.assertEqual(self.pending()['kind'], 'cancel_quote')

    def booking_quote(self):
        self.say('Столик на двоих через 2 часа', {'act': 'book_table', 'reply': 'Подготовлю.', 'guests': 2,
                 'guests_evidence': 'на двоих', 'time': {'kind': 'table', 'text': 'через 2 часа',
                                                        'value': {'kind': 'relative', 'minutes': 120}}})
        self.assertEqual(self.pending()['kind'], 'booking_quote')

    def offer_add(self):
        self.say('хочется латте', {'act': 'choose', 'reply': 'Могу предложить латте.',
                                   'offer': [{'code': 'D05', 'quantity': 1, 'evidence': 'латте'}]})
        self.assertEqual(self.pending()['kind'], 'offer_add')

    def recipe_offer(self):
        self.say('латте с карамелью', plan(add('D05', 'латте с карамелью', ['syrup:caramel'])))
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        self.say('а без карамели?', plan({'op': 'offer_recipe', 'target': line, 'remove': ['syrup:caramel'],
                                          'evidence': 'без карамели'}, answers=[], speech_act='question'))
        self.assertEqual(self.pending()['kind'], 'recipe_offer')

    # --- checks -------------------------------------------------------------
    def assert_relayed_inert(self):
        pending = self.pending()
        before = self.effects()
        for name, fields in RELAYED.items():
            for text in TEXTS:
                with self.subTest(relay=name, text=text):
                    calls = self.model.calls
                    status, sends = self.say(text, MALICIOUS, fields)
                    self.assertEqual(status, 'sent')
                    self.assertEqual([p['text'] for p in sends], [RELAYED_NOT_CONSENT])
                    self.assertEqual(self.model.calls, calls, 'relayed text never reaches the model')
                    self.assertEqual(self.effects(), before)
                    self.assertEqual(self.pending(), pending, 'pending stays alive and unchanged')
        return before

    def test_order_quote(self):
        self.quote()
        self.assert_relayed_inert()
        self.assertEqual(self.op.store.list_orders(CUSTOMER), [])
        self.say('Да', plan())
        self.say('Да', plan())
        self.assertEqual(len(self.op.store.list_orders(CUSTOMER)), 1)

    def test_order_cancel(self):
        self.cancel_quote()
        self.assert_relayed_inert()
        self.assertEqual(self.op.store.list_orders(CUSTOMER)[0]['status'], 'pending')
        self.say('Да, отменяйте', plan())
        self.assertEqual(self.op.store.list_orders(CUSTOMER)[0]['status'], 'cancelled')

    def test_table_request(self):
        self.booking_quote()
        self.assert_relayed_inert()
        self.assertEqual(self.op.store.list_bookings(CUSTOMER), [])
        self.say('Да', plan())
        self.assertEqual(len(self.op.store.list_bookings(CUSTOMER)), 1)

    def test_offer_add(self):
        self.offer_add()
        self.assert_relayed_inert()
        self.assertEqual(self.state()['cart'], [])
        self.say('Да', plan())
        self.assertEqual(sum(x['quantity'] for x in self.state()['cart']), 1)

    def test_recipe_offer(self):
        self.recipe_offer()
        self.assert_relayed_inert()
        self.assertEqual([x['modifiers'] for x in self.state()['cart']], [['syrup:caramel']])
        self.say('Да', plan())
        self.assertEqual([x['modifiers'] for x in self.state()['cart']], [[]])
        self.assertEqual(self.op.store.list_orders(CUSTOMER), [])

    # --- positive controls --------------------------------------------------
    def test_own_reply_quote_yes_commits_once(self):
        self.quote()
        reply = {'reply_to_message': {'message_id': len(self.http.calls) + 1000, 'chat': {'id': CHAT, 'type': 'private'},
                                      'from': {'id': BOT, 'is_bot': True}, 'text': 'Отправить заказ?'},
                 'quote': {'text': 'Отправить заказ?', 'position': 0}}
        self.say('Да', MALICIOUS, RELAYED['forward_user'])
        self.assertEqual(self.op.store.list_orders(CUSTOMER), [])
        self.say('Да', plan(), reply)
        self.say('Да', plan(), reply)
        self.assertEqual(len(self.op.store.list_orders(CUSTOMER)), 1)

    def test_button_commits_once_after_relayed_attempt(self):
        self.quote()
        self.say('Да', MALICIOUS, RELAYED['forward_user'])
        self.assertEqual(self.op.store.list_orders(CUSTOMER), [])
        self.assertEqual(self.press('p:confirm:'), 'sent')
        self.assertEqual(len(self.op.store.list_orders(CUSTOMER)), 1)
        self.press('p:confirm:')
        self.assertEqual(len(self.op.store.list_orders(CUSTOMER)), 1)

    def test_edited_message_is_still_ignored(self):
        self.quote()
        status, sends = self.say('Да', MALICIOUS, {'edit_date': 2}, kind='edited_message')
        self.assertEqual((status, sends), ('ignored', []))
        self.assertEqual(self.op.store.list_orders(CUSTOMER), [])

    def test_relayed_text_without_open_question_goes_to_model(self):
        calls = self.model.calls
        status, sends = self.say('а латте сколько стоит?', plan(answers=[], speech_act='question'),
                                 RELAYED['forward_user'])
        self.assertEqual(status, 'sent')
        self.assertEqual(self.model.calls, calls + 1)
        self.assertNotIn(RELAYED_NOT_CONSENT, [p['text'] for p in sends])
        self.assertEqual(self.op.store.list_orders(CUSTOMER), [])

    def test_relayed_notice_is_audited_but_not_remembered(self):
        self.quote()
        history = copy.deepcopy(self.state()['history'])
        self.say('Да', MALICIOUS, RELAYED['via_bot'])
        self.assertEqual(self.state()['history'], history)
        row = self.adapter.journal.audit.read(CHAT)[-1]
        self.assertEqual(row['status'], 'sent')


if __name__ == '__main__':
    unittest.main()
