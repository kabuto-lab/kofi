"""an explicit new request withdraws a waiting incompatible consent, recipe offers accept only an
affirmative closed consent, no checkout button while the choice is open and the fallback hold
neither outlives a processed turn nor revives an expired quote.

Fake model, temporary SQLite, observe mode; no network and no paid calls.
"""
import copy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.paradnaya import Operator
from core.provider import ProviderError

ROOT = Path(__file__).resolve().parents[1]
READY = {'ready_to_checkout': True, 'open_question': False}


def plan(*ops, answers=None, **extra):
    value = {'plan_version': 1, 'reply': 'Непроверенный текст модели.', 'operations': list(ops)}
    if answers is not None:
        value['answers'] = answers
    value.update(extra)
    return value


def add(code='D05', evidence='латте', mods=(), quantity=1):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': quantity, 'recipe': list(mods), 'evidence': evidence}]}


CHECKOUT = {'op': 'checkout_request', 'evidence': 'оформ'}


class Model:
    def __init__(self):
        self.value = {}
        self.calls = 0
        self.raise_exc = None

    def complete(self, messages):
        self.calls += 1
        if self.raise_exc:
            raise self.raise_exc
        return copy.deepcopy(self.value)


def buttons(result):
    return [b.get('callback_data') for row in (result.get('reply_markup') or {}).get('inline_keyboard', []) for b in row]


class R2CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.model = Model()
        self.op = Operator(ROOT / 'data/paradnaya.json', Path(self.tmp.name) / 's.sqlite', llm=self.model, staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'
        self.c = 'fix09-r2'

    def tearDown(self):
        self.op.close()
        self.tmp.cleanup()

    # helpers
    def send(self, text, value=None, fail=False):
        self.model.raise_exc = ProviderError('down') if fail else None
        if value is not None:
            self.model.value = value
        return self.op.handle(self.c, text)

    def state(self):
        return self.op.store.get_session(self.c)

    def pending(self):
        return copy.deepcopy(self.state()['dialogue_state']['pending_action'])

    def kind(self):
        return (self.pending() or {}).get('kind')

    def orders(self):
        return self.op.store.list_orders(self.c)

    def quote(self):
        return self.send('латте оформите', plan(add(), {'op': 'checkout_request', 'evidence': 'оформите'}, answers=[], workflow=READY))

    def registered_order_with_cancel_prompt(self):
        self.quote()
        self.send('Да', plan(answers=[]))
        order = self.orders()[0]['id']
        self.op._add(self.c, [{'code': 'D10'}])
        self.send('Отмените заказ', plan({'op': 'cancel_request', 'evidence': 'Отмените заказ'}, answers=[]))
        self.assertEqual(self.kind(), 'cancel_quote')
        return order, self.state()['cancel_key']

    def caramel_offer(self):
        self.op._add(self.c, [{'code': 'D05', 'modifiers': ['syrup:caramel']}])
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        self.send('А без карамели?', plan({'op': 'offer_recipe', 'target': line, 'remove': ['syrup:caramel'],
                                           'evidence': 'А без карамели'}, answers=[], speech_act='question'))
        self.assertEqual(self.kind(), 'recipe_offer')
        return line, self.pending()['id']

    def book(self):
        when = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).isoformat()
        return self.send('Столик на двоих завтра', {'act': 'book_table', 'reply': 'Оформлю заявку.', 'guests': 2,
                         'guests_evidence': 'на двоих', 'time': {'kind': 'table', 'value': {'kind': 'absolute', 'at': when},
                         'text': 'завтра'}, 'workflow': READY})

    def test_a01_explicit_checkout_withdraws_cancel_consent(self):
        order, cancel_key = self.registered_order_with_cancel_prompt()
        reply = self.send('Нет, не отменяйте, лучше оформите какао', plan(CHECKOUT, answers=[], workflow=READY))
        self.assertTrue(reply['text'].startswith('Отмену не выполняю.'))
        self.assertNotIn('Подтвердите отмену', reply['text'])
        self.assertEqual(self.kind(), 'checkout_quote')
        self.assertIn('Какао', reply['text'])
        self.assertNotIn('p:cancel:' + cancel_key, buttons(reply))
        self.assertIn('p:confirm:' + self.state()['quote_key'], buttons(reply))
        self.assertNotIn('cancel_key', self.state())
        # The old cancel button is dead; the next "Да" confirms the shown quote only.
        self.op.handle_callback(self.c, 'p:cancel:' + cancel_key)
        self.assertEqual(self.op.store.get_order(self.c, order)['status'], 'pending')
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.op.store.get_order(self.c, order)['status'], 'pending')
        self.assertEqual(sorted(x['total_rub'] for x in self.orders()), [290, 310])

    def test_a01_withdrawal_with_open_question_asks_and_keeps_order(self):
        order, _ = self.registered_order_with_cancel_prompt()
        reply = self.send('Не отменяйте, оформите какао, а молоко какое?',
                          plan(CHECKOUT, answers=[{'kind': 'clarify', 'slot': 'milk'}], workflow=READY))
        self.assertIn('Отмену не выполняю.', reply['text'])
        self.assertIsNone(self.pending())
        self.assertIsNone(self.state()['quote_key'])
        self.assertNotIn('Подтвердите отмену', reply['text'])
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.op.store.get_order(self.c, order)['status'], 'pending')
        self.assertEqual(len(self.orders()), 1)

    def test_control_cancel_yes_on_delivered_prompt_cancels(self):
        order, _ = self.registered_order_with_cancel_prompt()
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.op.store.get_order(self.c, order)['status'], 'cancelled')

    def test_control_refusal_of_cancel_is_never_consent(self):
        order, _ = self.registered_order_with_cancel_prompt()
        self.send('Нет, не отменяйте', plan(answers=[]))
        self.assertIsNone(self.pending())
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.op.store.get_order(self.c, order)['status'], 'pending')

    def test_a02_leave_as_is_and_checkout_declines_offer_and_quotes_current_basket(self):
        _, action = self.caramel_offer()
        reply = self.send('Оставьте как есть и оформляйте', plan(CHECKOUT, answers=[], workflow=READY))
        self.assertTrue(reply['text'].startswith('Изменение рецепта не применено.'))
        self.assertEqual(self.kind(), 'checkout_quote')
        self.assertEqual([x['modifiers'] for x in self.state()['cart']], [['syrup:caramel']])
        self.assertNotIn('p:recipe:' + action, buttons(reply))
        # The stale recipe button cannot change the quoted basket.
        self.op.handle_callback(self.c, 'p:recipe:' + action)
        self.assertEqual([x['modifiers'] for x in self.state()['cart']], [['syrup:caramel']])
        self.send('Да', plan(answers=[]))
        rows = self.orders()
        self.assertEqual([(x['total_rub'], [y['modifiers'] for y in x['lines']]) for x in rows], [(340, [['syrup:caramel']])])

    def test_c02_checkout_wording_without_yes_is_not_recipe_consent(self):
        self.caramel_offer()
        value = plan({'op': 'checkout_request', 'evidence': 'Оформите заказ'}, answers=[], workflow=READY)
        first = self.send('Оформите заказ пожалуйста', value)
        self.assertIn('Изменение рецепта не применено.', first['text'])
        self.assertEqual(self.orders(), [])
        self.send('Оформите заказ пожалуйста', value)
        rows = self.orders()
        self.assertEqual([(x['total_rub'], [y['modifiers'] for y in x['lines']]) for x in rows], [(340, [['syrup:caramel']])])

    def test_r15_affirmative_consent_still_applies_edit_then_separate_yes(self):
        _, action = self.caramel_offer()
        calls = self.model.calls
        reply = self.send('Да, оформляйте', plan(CHECKOUT, answers=[], workflow=READY))
        self.assertEqual(self.model.calls, calls)
        self.assertEqual([x['modifiers'] for x in self.state()['cart']], [[]])
        self.assertEqual(self.kind(), 'checkout_quote')
        self.assertNotEqual(self.pending()['id'], action)
        self.assertIn('p:confirm:' + self.state()['quote_key'], buttons(reply))
        self.assertEqual(self.orders(), [])
        self.send('Да', plan(answers=[]))
        self.assertEqual([x['total_rub'] for x in self.orders()], [310])

    def test_r15_plain_yes_and_button_still_apply(self):
        self.caramel_offer()
        self.send('Да', plan(answers=[]))
        self.assertEqual([x['modifiers'] for x in self.state()['cart']], [[]])
        self.assertEqual(self.kind(), 'checkout_quote')
        self.c = 'fix09-r2-button'
        _, action = self.caramel_offer()
        self.op.handle_callback(self.c, 'p:recipe:' + action)
        self.assertEqual([x['modifiers'] for x in self.state()['cart']], [[]])
        self.assertEqual(self.kind(), 'checkout_quote')
        self.assertEqual(self.orders(), [])

    def test_model_edit_identical_to_offer_does_not_claim_it_was_not_applied(self):
        line, _ = self.caramel_offer()
        reply = self.send('Уберите карамель и оформляйте', plan(
            {'op': 'modify_recipe', 'target': line, 'remove': ['syrup:caramel'], 'evidence': 'Уберите карамель'},
            CHECKOUT, answers=[], workflow=READY))
        self.assertEqual([x['modifiers'] for x in self.state()['cart']], [[]])
        self.assertEqual(reply['trace'].get('pending_withdrawn'), 'recipe_offer')
        self.assertNotIn('Изменение рецепта не применено', reply['text'])
        self.assertEqual(self.orders(), [])

    def test_a03_coffee_checkout_withdraws_table_request(self):
        self.op._add(self.c, [{'code': 'D05'}])
        self.book()
        self.assertEqual(self.kind(), 'booking_quote')
        booking_key = self.state()['booking_key']
        reply = self.send('И латте оформите', plan(CHECKOUT, answers=[], workflow=READY))
        self.assertTrue(reply['text'].startswith('Заявку на столик пока не отправляю.'))
        self.assertEqual(self.kind(), 'checkout_quote')
        self.assertNotIn('p:bookconfirm:' + booking_key, buttons(reply))
        self.op.handle_callback(self.c, 'p:bookconfirm:' + booking_key)
        self.assertEqual(self.op.store.list_bookings(self.c), [])
        self.send('Да', plan(answers=[]))
        self.assertEqual([x['total_rub'] for x in self.orders()], [310])
        self.assertEqual(self.op.store.list_bookings(self.c), [])

    def test_cart_change_withdraws_cancel_without_initiative_quote(self):
        order, cancel_key = self.registered_order_with_cancel_prompt()
        reply = self.send('Ещё латте', plan(add(evidence='латте'), answers=[], workflow=READY))
        self.assertTrue(reply['text'].startswith('Отмену не выполняю.'))
        self.assertIsNone(self.state()['quote_key'])
        self.assertIsNone(self.pending())
        self.op.handle_callback(self.c, 'p:cancel:' + cancel_key)
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.op.store.get_order(self.c, order)['status'], 'pending')
        self.assertEqual(len(self.orders()), 1)

    def test_checkout_wording_with_empty_cart_is_not_a_coffee_request(self):
        # No basket: checkout wording cannot be a new coffee request, so the
        # withdrawal never fires (the empty checkout itself is a plan error).
        self.book()
        reply = self.send('Оформите побыстрее', plan(CHECKOUT, answers=[], workflow=READY))
        self.assertNotIn('pending_withdrawn', reply['trace'])
        self.assertNotIn('Заявку на столик пока не отправляю', reply['text'])
        self.assertEqual(self.orders(), [])

    def test_control_table_request_yes_registers(self):
        self.book()
        self.send('Да', plan(answers=[]))
        self.assertEqual(len(self.op.store.list_bookings(self.c)), 1)
        self.assertEqual(self.orders(), [])

    def test_control_normal_order_registration(self):
        self.quote()
        self.send('Да', plan(answers=[]))
        self.send('Да', plan(answers=[]))
        self.assertEqual([x['total_rub'] for x in self.orders()], [310])

    def test_a04_open_choice_has_no_checkout_button(self):
        self.op._add(self.c, [{'code': 'D05', 'modifiers': ['syrup:caramel']}])
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        self.send('И ещё неизвестный напиток', plan(add('D10', evidence='И ещё'), answers=[{'kind': 'clarify', 'slot': 'replacement'}],
                                                  unresolved=[{'slot': 'replacement', 'question': 'Чем заменить?'}]))
        self.send('А без карамели?', plan({'op': 'offer_recipe', 'target': line, 'remove': ['syrup:caramel'],
                                           'evidence': 'А без карамели'}, answers=[], speech_act='question'))
        reply = self.send('Да', plan(answers=[]))
        self.assertIn('не оформляю', reply['text'])
        self.assertNotIn('p:checkout', buttons(reply))
        self.assertTrue(any(str(b).startswith('p:remove:') for b in buttons(reply)))

    def test_a04_explicit_checkout_with_clarify_has_no_checkout_button(self):
        reply = self.send('Латте оформите, а молоко какое?', plan(add(evidence='Латте'), {'op': 'checkout_request', 'evidence': 'оформите'},
                          answers=[{'kind': 'clarify', 'slot': 'milk'}], workflow=READY))
        self.assertIsNone(self.state()['quote_key'])
        self.assertNotIn('p:checkout', buttons(reply))

    def test_control_closed_cart_keeps_checkout_button(self):
        reply = self.send('Латте', plan(add(evidence='Латте'), answers=[],
                          workflow={'ready_to_checkout': False, 'open_question': False}))
        self.assertIn('p:checkout', buttons(reply))

    def test_b03_hold_cleared_by_processed_turn(self):
        self.quote()
        self.send('и ещё капучино добавьте', fail=True)
        self.assertTrue(self.state().get('consent_hold'))
        self.send('А сколько стоит латте?', plan(answers=[{'kind': 'catalog', 'items': [{'code': 'D05'}], 'details': ['price']}],
                                               speech_act='question'))
        self.assertIsNone(self.state().get('consent_hold'))
        reply = self.send('Да', plan(answers=[]))
        self.assertNotIn('не удалось обработать', reply['text'])
        self.assertEqual([x['total_rub'] for x in self.orders()], [310])

    def test_b01_control_yes_right_after_fallback_redisplays(self):
        self.quote()
        before = self.pending()
        self.send('и ещё капучино добавьте', fail=True)
        reply = self.send('Да', plan(answers=[]))
        self.assertIn('не удалось обработать', reply['text'])
        self.assertEqual(self.orders(), [])
        held = self.pending()
        self.assertEqual((held['id'], held['created_at']), (before['id'], before['created_at']))
        self.send('Да', plan(answers=[]))
        self.assertEqual(len(self.orders()), 1)

    def test_b04_hold_never_revives_expired_quote(self):
        self.quote()
        self.send('и ещё капучино', fail=True)
        state = self.state()
        old = state['dialogue_state']['pending_action']
        old['created_at'] = (datetime.now(timezone.utc) - timedelta(seconds=900)).isoformat()
        self.op.store.save_session(self.c, state, expected_version=state['version'])
        reply = self.send('Да', plan(answers=[]))
        self.assertIn('устарело', reply['text'])
        self.assertFalse(any(str(b).startswith('p:confirm:') for b in buttons(reply)))
        self.assertIsNone(self.pending())
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.orders(), [])


if __name__ == '__main__':
    unittest.main()
