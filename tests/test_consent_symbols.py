"""closed consent is judged on the raw text before norm().

norm() silently drops every non-word character, so "Да❓", "Да‽", "Да🤔" used to
read as a clean "Да" and registered/cancelled an order or sent a table request.
Contract: a financial commit happens only on a closed-lexicon reply or a scoped
button. Besides closed-lexicon words a closed reply may contain only whitespace
and the whitelist `. , ! …`. Everything else (any other question mark, `;`, `:`,
`-`, brackets, emoji/symbols, zero-width/format characters, combining marks) is
not a closed reply: the turn goes the ordinary model path, which never commits.

Fake model, temporary SQLite; no network and no paid calls.
"""
import copy
import tempfile
import unittest
from pathlib import Path

from core.paradnaya import Operator
from core.paradnaya_dialogue import affirmative, closed_consent, closed_form, consent

ROOT = Path(__file__).resolve().parents[1]
READY = {'ready_to_checkout': True, 'open_question': False}

# Rejected by the whitelist (decision per character class is documented above).
REJECTED = [
    'Да?', 'Да ?', 'Да❓', 'Да❔', 'Да‽', 'Да¿', 'Да ؟', 'Да؟', 'Да⸮', 'Да︖',
    'Да🤔', 'Да 👍', 'Да✅', 'Да⁣', 'Да​', 'Да﻿', 'Да;', 'Да:',
    'Да;', 'Да)', 'Да(', 'Да-да', 'Да́', 'Да!❓', 'Да…🤔',
    'Да, оформляйте❓', 'Да, отменяйте‽', 'Здравствуйте, да❓',
]
# in verified mode a trailing «)» or «👍» and the repeated «Да-да» do not change the closed form, so these
# replies commit like «Да» (Operator normalises them; closed_form/closed_consent themselves are unchanged).
DECORATED = ['Да 👍', 'Да)', 'Да-да']


def still_rejected():
    from core.paradnaya_understanding import reply_mode
    return [t for t in REJECTED if not (reply_mode()[0] == 'verified' and t in DECORATED)]


# Closed replies that stay valid consent.
ACCEPTED = ['Да', 'да.', 'Да!', 'да…', 'Да, оформляйте', 'Да, отменяйте', '  Да !  ', 'Да !', 'Да!!!']


def plan(*ops, answers=None, **extra):
    value = {'plan_version': 1, 'reply': 'Непроверенный текст модели.', 'operations': list(ops)}
    if answers is not None:
        value['answers'] = answers
    value.update(extra)
    return value


def add(code='D05', evidence='латте', mods=()):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': 1, 'recipe': list(mods), 'evidence': evidence}]}


NOOP = plan(reply='Возможность подтверждается отдельно.', answers=[], speech_act='question')


class Model:
    def __init__(self):
        self.value = {}
        self.calls = 0

    def complete(self, messages):
        self.calls += 1
        return copy.deepcopy(self.value)


class ClosedFormGate(unittest.TestCase):
    def test_rejected_variants_are_not_closed_consent(self):
        self.assertGreaterEqual(len(REJECTED), 15)
        for text in REJECTED:
            with self.subTest(text=text):
                self.assertFalse(closed_form(text))
                self.assertIsNone(closed_consent(text))

    def test_whitelisted_variants_stay_closed_consent(self):
        for text in ACCEPTED:
            with self.subTest(text=text):
                self.assertTrue(closed_form(text))
                self.assertEqual(closed_consent(text), consent(text))
                self.assertIsNotNone(closed_consent(text))
        self.assertEqual(closed_consent('Да, оформляйте'), (True, 'order'))
        self.assertEqual(closed_consent('Да, отменяйте'), (True, 'cancel'))

    def test_word_level_reading_is_kept_for_restrictive_guards(self):
        # consent()/affirmative() keep the word-level reading: they only feed
        # restrictive guards (bare-consent cart guard, stale-quote notice).
        self.assertTrue(affirmative('Да❓'))
        self.assertIsNone(closed_consent('Да❓'))
        self.assertIsNone(closed_consent(None))


class CommitBoundary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.model = Model()
        self.op = Operator(ROOT / 'data/paradnaya.json', Path(self.tmp.name) / 'state.sqlite', llm=self.model, staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'
        self.n = 0

    def tearDown(self):
        self.op.close()
        self.tmp.cleanup()

    def send(self, c, text, value):
        self.model.value = value
        return self.op.handle(c, text)

    def customer(self):
        self.n += 1
        return 'f5-consent-' + str(self.n)

    def prepare(self, c, kind):
        self.send(c, 'латте', plan(add()))
        if kind in {'checkout_quote', 'cancel_quote'}:
            self.send(c, 'оформите', plan({'op': 'checkout_request', 'evidence': 'оформите'}))
            if kind == 'cancel_quote':
                self.send(c, 'Да', plan())
                self.send(c, '/cancel ' + str(self.op.store.list_orders(c)[0]['id']), plan())
        else:
            self.send(c, 'Столик на троих через час', {'act': 'book_table', 'reply': 'Подготовлю заявку.', 'guests': 3,
                'guests_evidence': 'троих', 'time': {'kind': 'table', 'text': 'через час', 'value': {'kind': 'relative', 'minutes': 60}}})
            if kind == 'cancel_booking_quote':
                self.send(c, 'Да', plan())
                self.send(c, '/cancel_booking ' + str(self.op.store.list_bookings(c)[0]['id']), plan())
        state = self.op.store.get_session(c)
        self.assertEqual(state['last_action'], {'checkout_quote': 'quote'}.get(kind, kind))
        pending = state['dialogue_state']['pending_action']
        if self.op.semantic_guards == 'observe':
            self.assertEqual(pending['kind'], kind)
        return copy.deepcopy(pending)

    def snapshot(self, c):
        return (copy.deepcopy(self.op.store.list_orders(c)), copy.deepcopy(self.op.store.list_bookings(c)))

    def committed(self, c, kind):
        orders, bookings = self.snapshot(c)
        if kind == 'checkout_quote':
            return len(orders) == 1
        if kind == 'booking_quote':
            return len(bookings) == 1
        if kind == 'cancel_quote':
            return orders[0]['status'] == 'cancelled'
        return bookings[0]['status'] == 'cancelled'

    def assert_rejected_then_plain_yes(self, kind, plain='Да'):
        c = self.customer()
        pending = self.prepare(c, kind)
        before = self.snapshot(c)
        for text in still_rejected():
            with self.subTest(kind=kind, text=text):
                calls = self.model.calls
                self.send(c, text, NOOP)
                self.assertEqual(self.model.calls, calls + 1, 'non-closed reply goes the model path')
                self.assertEqual(self.snapshot(c), before)
                self.assertFalse(self.committed(c, kind))
                current = self.op.store.get_session(c)['dialogue_state']['pending_action']
                self.assertEqual(current['id'], pending['id'])
        self.send(c, plain, plan())
        self.assertTrue(self.committed(c, kind))

    def test_decorated_closed_yes_commits_in_verified_only(self):
        from core.paradnaya_understanding import reply_mode
        for kind in ('checkout_quote', 'booking_quote', 'cancel_quote', 'cancel_booking_quote'):
            for text in DECORATED:
                with self.subTest(kind=kind, text=text):
                    c = self.customer()
                    self.prepare(c, kind)
                    self.send(c, text, NOOP)
                    self.assertEqual(self.committed(c, kind), reply_mode()[0] == 'verified')

    def test_order_quote_not_registered_by_non_closed_yes(self):
        self.assert_rejected_then_plain_yes('checkout_quote')

    def test_order_cancel_not_applied_by_non_closed_yes(self):
        self.assert_rejected_then_plain_yes('cancel_quote', 'Да, отменяйте')

    def test_table_request_not_sent_by_non_closed_yes(self):
        self.assert_rejected_then_plain_yes('booking_quote')

    def test_table_cancel_not_applied_by_non_closed_yes(self):
        self.assert_rejected_then_plain_yes('cancel_booking_quote')

    def test_positive_controls_commit(self):
        cases = [('checkout_quote', t) for t in ['Да', 'да.', 'Да!', 'да…', 'Да, оформляйте', '  Да !  ', 'Да !']]
        cases += [('cancel_quote', t) for t in ['Да', 'да.', 'Да, отменяйте']]
        cases += [('booking_quote', t) for t in ['Да', 'Да!']]
        cases += [('cancel_booking_quote', t) for t in ['Да', 'Да, отменяйте']]
        for kind, text in cases:
            with self.subTest(kind=kind, text=text):
                c = self.customer()
                self.prepare(c, kind)
                calls = self.model.calls
                self.send(c, text, plan())
                self.assertEqual(self.model.calls, calls, 'closed consent is decided by code')
                self.assertTrue(self.committed(c, kind))

    def test_enforce_mode_non_closed_yes_never_commits(self):
        self.op.semantic_guards = 'enforce'
        for kind in ('checkout_quote', 'cancel_quote'):
            for text in ('Да❓', 'Да‽', 'Да 👍', 'Да?'):
                with self.subTest(kind=kind, text=text):
                    c = self.customer()
                    self.prepare(c, kind)
                    self.send(c, text, NOOP)
                    self.assertFalse(self.committed(c, kind))

    def test_legacy_mode_non_closed_yes_never_registers(self):
        # Legacy routing has its own lexical "да" branch; it uses the same gate.
        self.op.understanding = 'legacy'
        self.op.semantic_guards = 'enforce'
        for text in ('Да❓', 'Да‽', 'Да 👍', 'Да⁣'):
            with self.subTest(text=text):
                c = self.customer()
                self.op._add(c, [{'code': 'D05'}])
                self.op.handle(c, '/checkout')
                self.assertEqual(self.op.store.get_session(c)['last_action'], 'quote')
                self.op.handle(c, text)
                self.assertEqual(self.op.store.list_orders(c), [])
                self.op.handle(c, '/checkout')
                self.op.handle(c, 'Да')
                self.assertEqual(len(self.op.store.list_orders(c)), 1)

    def test_recipe_offer_not_applied_by_non_closed_yes(self):
        c = self.customer()
        self.op._add(c, [{'code': 'D05', 'modifiers': ['syrup:caramel']}])
        line = self.op.store.get_session(c)['dialogue_state']['cart'][0]['line_id']
        self.send(c, 'А без карамели?', plan({'op': 'offer_recipe', 'target': line, 'remove': ['syrup:caramel'],
                                               'evidence': 'А без карамели'}, answers=[], speech_act='question'))
        self.assertEqual(self.op.store.get_session(c)['dialogue_state']['pending_action']['kind'], 'recipe_offer')
        for text in ('Да❓', 'Да‽', 'Да🤔', 'Да​', 'Да, оформляйте❓'):
            with self.subTest(text=text):
                self.send(c, text, NOOP)
                self.assertEqual([x['modifiers'] for x in self.op.store.get_session(c)['cart']], [['syrup:caramel']])
                self.assertEqual(self.op.store.list_orders(c), [])
        calls = self.model.calls
        self.send(c, 'Да', plan())
        self.assertEqual(self.model.calls, calls)
        self.assertEqual([x['modifiers'] for x in self.op.store.get_session(c)['cart']], [[]])
        self.assertEqual(self.op.store.list_orders(c), [])

    def test_offer_add_not_accepted_by_non_closed_yes(self):
        c = self.customer()
        self.send(c, 'хочется латте', {'act': 'choose', 'reply': 'Могу предложить латте.',
                                       'offer': [{'code': 'D05', 'quantity': 1, 'evidence': 'латте'}]})
        self.assertEqual(self.op.store.get_session(c)['dialogue_state']['pending_action']['kind'], 'offer_add')
        for text in [t for t in ('Да❓', 'Да‽', 'Да 👍') if t in still_rejected()]:
            with self.subTest(text=text):
                self.send(c, text, NOOP)
                self.assertEqual(self.op.store.get_session(c)['cart'], [])
        calls = self.model.calls
        self.send(c, 'Да', plan())
        self.assertEqual(self.model.calls, calls)
        self.assertEqual(sum(x['quantity'] for x in self.op.store.get_session(c)['cart']), 1)
        self.assertEqual(self.op.store.list_orders(c), [])


if __name__ == '__main__':
    unittest.main()
