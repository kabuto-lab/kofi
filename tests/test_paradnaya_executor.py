"""Executor tests use temporary SQLite and no network or model calls."""
import copy
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from core.paradnaya import Operator
from core.paradnaya_executor import execute
from core.paradnaya_time import ZONE


ROOT = Path(__file__).resolve().parents[1]
CUSTOMER = 'telegram:1234567890:991'


def intent(act='question', **kw):
    value = dict(act=act, reply='Подскажу.', items=[], time=None, notes=None,
                 photo_codes=[], estimate=[], offer=[], needs_clarification=False,
                 errors=[], veto=None, view=None, replace_index=None, guests=None)
    value.update(kw)
    return SimpleNamespace(**value)


def item(code='D05', quantity=1, modifiers=None, line_index=None):
    return dict(code=code, quantity=quantity, modifiers=modifiers or [], line_index=line_index,
                evidence='латте')


class ExecutorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.op = Operator(ROOT/'data/paradnaya.json', Path(self.tmp.name)/'state.sqlite', llm=False, staff_ids=[])

    def tearDown(self):
        self.op.close()
        self.tmp.cleanup()

    def run_intent(self, value, text='Латте'):
        return execute(self.op, CUSTOMER, text, value)

    def state(self):
        return self.op.store.get_session(CUSTOMER)

    def test_choose_uses_catalog_price_and_shows_total(self):
        result = self.run_intent(intent('choose', items=[item()], reply='Латте за 1 ₽, добавила.'))
        self.assertEqual(self.state()['cart'][0]['unit_price_rub'], 310)
        self.assertIn('310 ₽', result['text'])
        self.assertNotIn('1 ₽', result['text'])
        self.assertEqual(self.op._trace['effects'], ['cart:add'])

    def test_invalid_second_item_does_not_apply_first(self):
        before = self.state()
        self.run_intent(intent('choose', items=[item(), item('D99')]))
        self.assertEqual(before, self.state())
        self.assertEqual(self.op._trace['effects'], [])

    def test_invalid_pickup_is_atomic_with_cart(self):
        before = self.state()
        result = self.run_intent(intent('choose', items=[item()], time={'kind': 'pickup', 'text': 'через 2 минуты'}))
        self.assertEqual(before, self.state())
        self.assertIn('15 минут', result['text'])

    def test_choose_modifiers_time_and_notes_one_version(self):
        result = self.run_intent(intent('choose', items=[item(modifiers=['syrup:coconut', 'syrup:caramel'])],
                                        time={'kind': 'pickup', 'text': 'через час'},
                                        notes={'target': 'cart', 'text': 'положите трубочку'}))
        state = self.state()
        self.assertEqual(state['version'], 1)
        self.assertEqual(state['cart'][0]['unit_price_rub'], 370)
        self.assertEqual(state['notes'], 'положите трубочку')
        self.assertTrue(state['requested_pickup_at'])
        self.assertIn('370 ₽', result['text'])

    def test_read_only_act_ignores_all_purchase_fields(self):
        for act in ['question', 'smalltalk', 'challenge', 'complaint', 'decline', 'unclear', 'invented']:
            with self.subTest(act=act):
                before = self.state()
                self.run_intent(intent(act, items=[item()], time={'kind': 'pickup', 'text': 'через час'},
                                       notes={'target': 'cart', 'text': 'сахар'}, reply='Добавила латте.'))
                self.assertEqual(before, self.state())
                self.assertEqual([], self.op._trace['effects'])

    def test_veto_and_validation_error_do_not_apply(self):
        for value in [intent('choose', items=[item()], veto='challenge'),
                      intent('choose', items=[item()], errors=['bad_evidence']),
                      intent('choose', items=[item()], needs_clarification=True)]:
            with self.subTest(value=value):
                self.run_intent(value)
                self.assertEqual([], self.state()['cart'])

    def test_estimate_reprices_without_buying(self):
        result = self.run_intent(intent(estimate=[item(quantity=5)], reply='Пять латте — 999 ₽.'), 'Сколько пять латте?')
        self.assertIn('1550 ₽', result['text'])
        self.assertNotIn('999', result['text'])
        self.assertEqual([], self.state()['cart'])

    def test_offer_is_concrete_and_acceptance_existing_pending(self):
        result = self.run_intent(intent(offer=[item(quantity=5)], reply='Могу предложить латте.'), 'Сколько на пятерых латте?')
        self.assertEqual('offer_add', self.state()['last_action'])
        self.assertEqual([], self.state()['cart'])
        self.assertIn('1550 ₽', result['text'])
        self.op.dialogue.pending(CUSTOMER, 'Да, добавьте')
        self.assertEqual(5, self.state()['cart'][0]['quantity'])

    def test_photo_has_price_and_no_purchase(self):
        result = self.run_intent(intent(photo_codes=['D06'], reply='Конечно, вот флэт уайт.'), 'Фото флэт уайта')
        self.assertEqual(['D06'], result['photo_ids'])
        self.assertIn('300 ₽', result['text'])
        self.assertEqual([], self.state()['cart'])
        self.assertEqual(['D06'], self.state()['presented_codes'])

    def test_false_success_and_status_are_not_sent(self):
        result = self.run_intent(intent(reply='Добавила латте. Заказ принят и уже готов. Давайте выберем вкус.'), 'Латте вкусный?')
        self.assertNotIn('Добавила', result['text'])
        self.assertNotIn('уже готов', result['text'])
        self.assertIn('Давайте выберем вкус', result['text'])

    def test_model_confirm_cannot_create_order(self):
        self.run_intent(intent('choose', items=[item()]))
        self.run_intent(intent('checkout'), 'Оформите заказ')
        self.run_intent(intent('confirm', reply='Заказ №999 принят.'), 'пожалуй')
        self.assertEqual([], self.op.store.list_orders(CUSTOMER))
        self.assertNotIn('999', self.run_intent(intent('confirm', reply='Заказ №999 принят.'))['text'])
        self.op.dialogue.pending(CUSTOMER, 'Да')
        self.assertEqual(1, len(self.op.store.list_orders(CUSTOMER)))

    def test_cancel_only_prepares_until_explicit_consent(self):
        self.run_intent(intent('choose', items=[item()]))
        self.run_intent(intent('checkout'), 'Оформите заказ')
        self.op.dialogue.pending(CUSTOMER, 'Да')
        self.run_intent(intent('cancel_order', reply='Заказ отменён.'), 'Отмените заказ')
        self.assertEqual('pending', self.op.store.list_orders(CUSTOMER)[0]['status'])
        self.assertEqual('cancel_quote', self.state()['last_action'])
        self.op.dialogue.pending(CUSTOMER, 'Да, отмените')
        self.assertEqual('cancelled', self.op.store.list_orders(CUSTOMER)[0]['status'])

    def test_modify_and_quantity_reprice_existing_line(self):
        self.run_intent(intent('choose', items=[item(quantity=2, modifiers=['syrup:coconut'])]))
        self.run_intent(intent('modify', items=[item(modifiers=['syrup:coconut', 'syrup:caramel'], line_index=1)]))
        self.assertEqual(2, self.state()['cart'][0]['quantity'])
        self.run_intent(intent('set_quantity', items=[item(quantity=3, line_index=1)]))
        state = self.state()
        self.assertEqual(['syrup:caramel', 'syrup:coconut'], state['cart'][0]['modifiers'])
        self.assertEqual(1110, self.op.total(state['cart']))

    def test_remove_multiple_lines_and_invalid_index_are_atomic(self):
        self.run_intent(intent('choose', items=[item(), item('D04')]))
        before = self.state()
        self.run_intent(intent('remove', items=[item(line_index=1), item('D04', line_index=9)]))
        self.assertEqual(before, self.state())
        self.run_intent(intent('remove', items=[item(line_index=1), item('D04', line_index=2)]))
        self.assertEqual([], self.state()['cart'])

    def test_replace_cart_and_limit_hold(self):
        self.run_intent(intent('choose', items=[item(quantity=20), item('D04', quantity=20)]))
        before = self.state()
        self.run_intent(intent('choose', items=[item('D06')]))
        self.assertEqual(before, self.state())
        self.run_intent(intent('choose', items=[item('D06', quantity=2)], replace_index=1))
        self.assertEqual(['D04', 'D06'], [line['code'] for line in self.state()['cart']])

    def test_note_to_registered_order_never_leaks_to_next_cart(self):
        self.run_intent(intent('choose', items=[item()]))
        self.run_intent(intent('checkout'), 'Оформите заказ')
        self.op.dialogue.pending(CUSTOMER, 'Да')
        result = self.run_intent(intent('notes', notes={'target': 'order:1', 'text': 'положите трубочку'}), 'Положите трубочку')
        self.assertEqual('', self.state()['notes'])
        self.assertIn('нельзя изменить', result['text'])
        self.run_intent(intent('choose', items=[item('D04')]))
        self.assertEqual('', self.state()['notes'])

    def test_booking_is_request_not_registered_without_consent(self):
        result = self.run_intent(intent('book_table', guests=2, time={'kind': 'table', 'text': 'завтра в 18:30'}, reply='Место забронировала.'), 'Столик завтра в 18:30 на двоих')
        self.assertEqual([], self.op.store.list_bookings(CUSTOMER))
        self.assertIn('Наличие места подтвердит кофейня', result['text'])
        self.assertNotIn('забронировала', result['text'])
        self.op.dialogue.pending(CUSTOMER, 'Да')
        self.assertEqual('pending', self.op.store.list_bookings(CUSTOMER)[0]['status'])

    def test_identity_is_honest_and_payment_is_code_fact(self):
        result = self.run_intent(intent(reply='Я хозяйка кафе, человек.'), 'Вы бот?')
        self.assertIn('автоматический помощник', result['text'])
        result = self.run_intent(intent(reply='Можно оплатить криптовалютой.'), 'Как оплатить?')
        self.assertIn('наличными', result['text'])
        self.assertNotIn('криптовалют', result['text'])

    def test_booking_keeps_day_across_clarification(self):
        self.run_intent(intent('book_table', guests=2, time={'kind': 'table', 'text': 'завтра'}), 'Столик завтра на двоих')
        self.run_intent(intent('book_table', time={'kind': 'table', 'text': '18:30'}), '18:30')
        form = self.state()['booking_form']
        self.assertEqual(datetime.now(ZONE).date() + timedelta(days=1), datetime.fromisoformat(form['starts_at']).date())
        self.assertEqual('booking_quote', self.state()['last_action'])

    def test_medical_claim_is_replaced_with_known_ingredients(self):
        result = self.run_intent(intent(reply='Ребёнку латте полностью безопасен.'), 'Можно латте ребёнку?')
        self.assertNotIn('полностью безопасен', result['text'])
        self.assertIn('эспрессо', result['text'])
        self.assertIn('медицинскую безопасность', result['text'])

    def test_invalid_notes_cannot_leave_purchase_applied(self):
        self.run_intent(intent('choose', items=[item()], notes={'target': 'order:1', 'text': 'сахар'}))
        self.assertEqual([], self.state()['cart'])

    def test_unbacked_offer_question_is_not_pending(self):
        result = self.run_intent(intent(reply='Конечно. Добавить в корзину?'))
        self.assertNotIn('Добавить в корзину?', result['text'])
        self.assertIsNone(self.state().get('offer'))


if __name__ == '__main__':
    unittest.main()
