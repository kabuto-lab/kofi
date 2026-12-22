"""one shared readiness gate for every path that can prepare a new checkout quote (and the same
open-question check for table/cancel consent).

Fake model + temporary SQLite only; no network, Telegram or paid calls.
"""
import json
import unittest
from datetime import datetime, timedelta, timezone

from test_semantic_boundaries import Harness, plan, add
from core.paradnaya_factual import action_reference

READY = {'ready_to_checkout': True, 'open_question': False}
OPEN = {'ready_to_checkout': False, 'open_question': True}
IDLE = {'ready_to_checkout': False, 'open_question': False}


def confirm_in(result):
    return 'p:confirm:' in json.dumps(result.get('reply_markup', {}))


class Fix09Base(Harness, unittest.TestCase):
    def orders(self):
        return self.op.store.list_orders(self.c)

    def pending(self):
        return self.state().get('dialogue_state', {}).get('pending_action')

    def notes_intent(self, text='Без крышки', answers=None, workflow=None):
        value = {'act': 'notes', 'reply': 'Учту.', 'notes': {'target': 'cart', 'text': text}}
        if answers is not None:value['answers'] = answers
        if workflow is not None:value['workflow'] = workflow
        return value


class NotesRequoteGate(Fix09Base):
    def assert_withdrawn(self, result, old):
        state = self.state()
        self.assertFalse(confirm_in(result))
        self.assertIsNone(state.get('quote_key'))
        self.assertIsNone(self.pending())
        self.assertEqual(state['notes'], 'Без крышки')
        self.op.handle_callback(self.c, 'p:confirm:' + old)
        self.send('Да', plan(answers=[], workflow=OPEN))
        self.assertEqual(self.orders(), [])

    def test_notes_after_quote_with_open_or_invalid_workflow_withdraws_quote(self):
        variants = {
            'clarify_open': ([{'kind': 'clarify', 'slot': 'milk'}], OPEN),
            'clarify_contradicts_ready': ([{'kind': 'clarify', 'slot': 'milk'}], READY),
            'open_without_clarify': ([], OPEN),
            'invalid_answer_ready': ([{'kind': 'invalid'}], READY),
            'partial_workflow': ([], {'ready_to_checkout': True}),
            'string_flags': ([], {'ready_to_checkout': 'true', 'open_question': 'false'}),
            'model_not_ready': ([], IDLE),
            'answers_without_workflow': ([], None),
        }
        for name, (answers, workflow) in variants.items():
            with self.subTest(name):
                self.tearDown();self.setUp()
                self.quote();old = self.state()['quote_key']
                result = self.send('Без крышки, а молоко какое?', self.notes_intent(answers=answers, workflow=workflow))
                self.assert_withdrawn(result, old)
                gate = result['trace'].get('quote_gate') or []
                self.assertTrue(gate and gate[-1]['path'] == 'notes_requote' and not gate[-1]['allowed'])

    def test_notes_on_ready_quote_gives_fresh_summary_and_new_consent(self):
        self.quote();old = self.state()['quote_key']
        result = self.send('Без крышки', self.notes_intent(answers=[], workflow=READY))
        new = self.state()['quote_key']
        self.assertTrue(confirm_in(result));self.assertNotIn(None, (new,));self.assertNotEqual(new, old)
        self.assertIn('Пожелания: Без крышки', result['text'])
        self.op.handle_callback(self.c, 'p:confirm:' + old)
        self.assertEqual(self.orders(), [])
        self.send('Да', plan(answers=[]))
        rows = self.orders()
        self.assertEqual(len(rows), 1);self.assertEqual(rows[0]['notes'], 'Без крышки');self.assertEqual(rows[0]['total_rub'], 310)

    def test_legacy_notes_intent_keeps_requote_compatibility(self):
        self.quote();old = self.state()['quote_key']
        result = self.send('без крышки', {'act': 'notes', 'reply': 'Учту.', 'notes': {'target': 'cart', 'text': 'без крышки'}})
        self.assertTrue(confirm_in(result));self.assertNotEqual(self.state()['quote_key'], old)
        self.send('Да', plan())
        rows = self.orders();self.assertEqual(len(rows), 1);self.assertEqual(rows[0]['notes'], 'без крышки')

    def test_notes_without_prior_quote_never_creates_quote(self):
        self.op._add(self.c, [{'code': 'D05'}])
        result = self.send('Без крышки', self.notes_intent(answers=[], workflow=READY))
        self.assertFalse(confirm_in(result));self.assertIsNone(self.state().get('quote_key'))


class PlanQuoteGate(Fix09Base):
    def test_changed_quote_with_full_ready_workflow_requotes_and_registers_once(self):
        self.quote();old = self.state()['quote_key']
        result = self.send('Ещё какао', plan(add('D10', evidence='какао'), answers=[], workflow=READY))
        self.assertTrue(confirm_in(result));self.assertIn('600 ₽', result['text'])
        self.assertNotEqual(self.state()['quote_key'], old)
        self.send('Да', plan(answers=[]));self.send('Да', plan(answers=[]))
        rows = self.orders();self.assertEqual(len(rows), 1);self.assertEqual(rows[0]['total_rub'], 600)

    def test_legacy_plan_requote_withheld_when_its_reply_asks_a_question(self):
        self.quote()
        value = {'plan_version': 1, 'reply': 'Добавлю какао. Какое молоко выбрать?', 'operations': [add('D10', evidence='какао')]}
        result = self.send('Ещё какао, а молоко какое?', value)
        self.assertFalse(confirm_in(result));self.assertIsNone(self.state().get('quote_key'))
        self.send('Да', plan(answers=[]));self.assertEqual(self.orders(), [])

    def test_legacy_plan_requote_without_question_still_works(self):
        self.quote()
        result = self.send('Ещё какао', {'plan_version': 1, 'reply': 'Добавлю какао.', 'operations': [add('D10', evidence='какао')]})
        self.assertTrue(confirm_in(result))
        self.send('Да', plan());self.assertEqual([x['total_rub'] for x in self.orders()], [600])

    def test_explicit_checkout_with_open_question_prepares_nothing(self):
        result = self.send('Латте оформите, а молоко какое?', plan(add(evidence='Латте'), {'op': 'checkout_request', 'evidence': 'оформите'},
                                                                   answers=[{'kind': 'clarify', 'slot': 'milk'}], workflow=READY))
        self.assertFalse(confirm_in(result));self.assertIsNone(self.state().get('quote_key'))
        self.send('Да', plan(answers=[]));self.assertEqual(self.orders(), [])

    def test_explicit_checkout_closed_question_still_quotes(self):
        result = self.send('Латте оформите', plan(add(evidence='Латте'), {'op': 'checkout_request', 'evidence': 'оформите'}, answers=[], workflow=IDLE))
        self.assertTrue(confirm_in(result))
        self.send('Да', plan(answers=[]));self.assertEqual(len(self.orders()), 1)

    def test_offer_accept_with_order_consent_respects_typed_clarify(self):
        self.send('Американо есть?', plan({'op': 'offer_add', 'items': [{'code': 'D02', 'quantity': 1, 'recipe': [], 'evidence': 'Американо'}]}, answers=[], workflow=IDLE))
        ref = action_reference(self.pending())
        result = self.send('Да, оформляйте', plan({'op': 'accept_pending', 'action_ref': ref, 'evidence': 'Да'}, answers=[{'kind': 'clarify', 'slot': 'milk'}], workflow=OPEN))
        self.assertEqual([x['code'] for x in self.state()['cart']], ['D02'])
        self.assertFalse(confirm_in(result));self.assertIsNone(self.state().get('quote_key'))
        self.send('Да', plan(answers=[]));self.assertEqual(self.orders(), [])

    def test_offer_accept_with_order_consent_quotes_when_closed(self):
        self.send('Американо есть?', plan({'op': 'offer_add', 'items': [{'code': 'D02', 'quantity': 1, 'recipe': [], 'evidence': 'Американо'}]}, answers=[], workflow=IDLE))
        off = self.pending();ref = action_reference(off)
        self.send('Да, оформляйте', plan({'op': 'accept_pending', 'action_ref': ref, 'evidence': 'Да'}, answers=[]))
        self.assertEqual(self.pending()['kind'], 'checkout_quote');self.assertEqual(self.orders(), [])
        self.send('Да', plan(answers=[]));self.assertEqual(len(self.orders()), 1)

    def test_valid_draft_ref_offer_then_yes_adds_both_drinks(self):
        self.send('Латте и неизвестный напиток', plan({'op': 'add_items', 'items': [{'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'Латте'}]},
                  answers=[{'kind': 'clarify', 'slot': 'replacement'}], unresolved=[{'slot': 'replacement', 'question': 'Чем заменить неизвестный напиток?'}]))
        ref = self.state()['dialogue_state']['draft'][0]['line_id']
        result = self.send('Тогда латте и какао', plan({'op': 'add_items', 'items': [{'draft_ref': ref, 'evidence': 'Тогда'}, {'code': 'D10', 'quantity': 1, 'recipe': [], 'evidence': 'какао'}]}, answers=[]))
        self.assertEqual(self.state()['cart'], []);self.assertIn('600 ₽', result['text'])
        self.send('Да', plan(answers=[]))
        self.assertEqual(sorted(x['code'] for x in self.state()['cart']), ['D05', 'D10']);self.assertEqual(self.orders(), [])


class ConsentStepsOpenQuestion(Fix09Base):
    def booking_value(self, **extra):
        when = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).isoformat()
        value = {'act': 'book_table', 'reply': 'Оформлю заявку.', 'guests': 2, 'guests_evidence': 'на двоих',
                 'time': {'kind': 'table', 'value': {'kind': 'absolute', 'at': when}, 'text': 'завтра'}}
        value.update(extra);return value

    def test_booking_with_open_question_prepares_no_request(self):
        result = self.send('Столик на двоих завтра, а во сколько можно?', self.booking_value(answers=[{'kind': 'clarify', 'slot': 'booking_time'}], workflow=OPEN))
        self.assertNotIn('p:bookconfirm:', json.dumps(result.get('reply_markup', {})))
        self.send('Да', plan(answers=[]));self.assertEqual(self.op.store.list_bookings(self.c), [])
        self.assertEqual(self.state()['booking_form']['guests'], 2)

    def test_booking_closed_still_prepares_request(self):
        result = self.send('Столик на двоих завтра', self.booking_value(workflow=READY))
        self.assertIn('p:bookconfirm:', json.dumps(result.get('reply_markup', {})))

    def test_cancel_with_open_question_prepares_no_cancel_consent(self):
        self.quote();self.send('Да', plan(answers=[]));oid = self.orders()[0]['id']
        result = self.send('Отмените заказ, или его можно перенести?', plan({'op': 'cancel_request', 'evidence': 'Отмените заказ'}, answers=[{'kind': 'clarify', 'slot': 'intent'}], workflow=OPEN))
        self.assertNotIn('p:cancel:', json.dumps(result.get('reply_markup', {})))
        self.send('Да', plan(answers=[]));self.assertEqual(self.op.store.get_order(self.c, oid)['status'], 'pending')

    def test_cancel_closed_still_needs_and_honours_separate_consent(self):
        self.quote();self.send('Да', plan(answers=[]));oid = self.orders()[0]['id']
        result = self.send('Отмените заказ', plan({'op': 'cancel_request', 'evidence': 'Отмените заказ'}, answers=[]))
        self.assertIn('p:cancel:', json.dumps(result.get('reply_markup', {})))
        self.assertEqual(self.op.store.get_order(self.c, oid)['status'], 'pending')
        self.send('Да', plan(answers=[]));self.assertEqual(self.op.store.get_order(self.c, oid)['status'], 'cancelled')


    def recipe_value(self, answers):
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        return plan({'op': 'offer_recipe', 'target': line, 'remove': ['syrup:caramel'], 'evidence': 'без карамели'}, answers=answers, speech_act='question')

    def test_recipe_offer_with_open_question_is_withheld(self):
        self.quote(['syrup:caramel'])
        self.send('А без карамели, и молоко какое?', self.recipe_value([{'kind': 'clarify', 'slot': 'milk'}]))
        self.assertNotEqual((self.pending() or {}).get('kind'), 'recipe_offer')
        self.assertEqual(self.state()['cart'][0]['modifiers'], ['syrup:caramel'])

    def test_recipe_offer_closed_still_proposed(self):
        self.quote(['syrup:caramel'])
        self.send('А без карамели?', self.recipe_value([]))
        self.assertEqual(self.pending()['kind'], 'recipe_offer')


class BareConsentIsNotPurchaseEvidence(Fix09Base):
    def price_question(self):
        self.send('Сколько стоит латте?', plan(answers=[{'kind': 'catalog', 'codes': ['D05'], 'details': ['price']}], speech_act='question'))

    def bare_add(self, word='Да'):
        return self.send(word, plan({'op': 'add_items', 'items': [{'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': word}]}, answers=[], workflow=READY))

    def test_bare_yes_after_price_is_at_most_a_concrete_offer(self):
        for word in ('Да', 'Давай'):
            with self.subTest(word):
                self.tearDown();self.setUp();self.price_question()
                result = self.bare_add(word)
                state = self.state()
                self.assertEqual(state['cart'], []);self.assertIsNone(state.get('quote_key'))
                self.assertFalse(confirm_in(result));self.assertIn('310 ₽', result['text'])
                self.assertEqual(self.pending()['kind'], 'offer_add')
                blocks = result['trace']['semantic_guard']['would_block']
                self.assertTrue(any(x['mechanism_id'] == 'consent_lexicon' for x in blocks))
                self.assertEqual(self.orders(), [])

    def test_next_consent_to_delivered_offer_adds_exactly_once(self):
        self.price_question();self.bare_add()
        self.send('Да', plan(answers=[]))
        self.assertEqual([(x['code'], x['quantity']) for x in self.state()['cart']], [('D05', 1)])
        self.send('Да', plan(answers=[]))
        self.assertEqual([(x['code'], x['quantity']) for x in self.state()['cart']], [('D05', 1)])
        self.assertEqual(self.orders(), [])

    def test_explicit_named_add_still_adds(self):
        self.price_question()
        self.send('Добавь латте', plan(add(evidence='латте'), answers=[], workflow=READY))
        self.assertEqual([x['code'] for x in self.state()['cart']], ['D05'])

    def test_bare_yes_cannot_change_existing_cart_lines(self):
        self.op._add(self.c, [{'code': 'D05'}]);line = self.state()['dialogue_state']['cart'][0]['line_id']
        self.send('Да', plan({'op': 'change_quantity', 'target': line, 'quantity': 3, 'evidence': 'Да'}, answers=[], workflow=READY))
        self.assertEqual(self.state()['cart'][0]['quantity'], 1);self.assertIsNone(self.state().get('quote_key'))

    def test_enforce_mode_unchanged_no_add(self):
        self.op.semantic_guards = 'enforce';self.price_question();self.bare_add()
        self.assertEqual(self.state()['cart'], [])


if __name__ == '__main__':
    unittest.main()
