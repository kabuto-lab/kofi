"""FACTS and reply_check: warm for a drink in the cart is applied, not offered; honest denials are not replaced by a repair."""
import unittest

from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_facts_context import build_facts, render_facts
from core.paradnaya_reply_check import check_reply
import test_choice_to_summary as B

OPEN, READY, items, plan = B.OPEN, B.READY, B.items, B.plan

CATALOG = ParadnayaCatalog(B.ROOT / 'data' / 'paradnaya.json')


class WarmAndDraft(unittest.TestCase):
    setUp, send, orders, cart, finish = (getattr(B.Dialogs, x) for x in ('setUp', 'send', 'orders', 'cart', 'finish'))

    def test_warm_for_a_drink_in_the_cart_is_applied_and_survives_the_time(self):
        self.send('Какао', plan(items('add_items', ('D10', 1, [], 'Какао')), workflow=READY))
        state = self.op.store.get_session(self.c)
        wish = next(x for x in build_facts('А можно какао не горячее? ребёнку', CATALOG, state, None, self.c)['wishes'])
        self.assertEqual(wish['where'], 'cart')
        self.assertIn('modify_recipe add ["warm"]', render_facts(build_facts('А можно какао не горячее? ребёнку', CATALOG,
                                                                             state, None, self.c)))
        self.send('А можно какао не горячее? ребёнку', plan(
            {'op': 'modify_recipe', 'target': wish['line_id'], 'add': ['warm'], 'remove': [], 'evidence': 'какао не горячее'},
            reply='Какао сделаем тёплым.', workflow=READY))
        self.assertEqual(self.effects, ['cart:modify', 'quote:prepare'])
        self.assertEqual(self.cart(), [('D10', 1, ['warm'])])
        self.finish('Будем через полчаса', 30)

    def test_closed_draft_is_still_an_offer_of_every_line(self):
        """Regression cases."""
        self.send('Мне латте, подруге что-то покрепче но с молоком, ребёнку какао', plan(
            items('add_items', ('D05', 1, [], 'Мне латте'), ('D10', 1, [], 'ребёнку какао')), workflow=OPEN,
            unresolved=[{'slot': 'selection', 'question': 'Что подруге?', 'options': ['D06', 'D04']}]))
        refs = [x['line_id'] for x in self.op.store.get_session(self.c)['dialogue_state']['draft']]
        self.send('Флэт уайт норм', plan({'op': 'add_items', 'items': [{'draft_ref': x, 'evidence': 'норм'} for x in refs] + [
            {'code': 'D06', 'quantity': 1, 'recipe': [], 'evidence': 'Флэт уайт'}]}, workflow=READY))
        self.assertEqual((self.effects, self.cart()), (['offer:prepare'], []))
        self.send('Да')
        self.assertEqual(sorted(x[0] for x in self.cart()), ['D05', 'D06', 'D10'])
        self.assertEqual(self.orders(), [])


class HonestDrafts(unittest.TestCase):
    def check(self, guest, text, state=None, effects=()):
        state = state or {}
        return check_reply(text, build_facts(guest, CATALOG, state, None, 'telegram:100:200'), effects, state)

    def test_v28_drafts_pass(self):
        cart = {'cart': [CATALOG.price_line('D05', 1, [])]}
        for guest, text, state in (
                ('А обычный латте сахар содержит?', 'В обычный латте добавленный сахар не входит: в составе эспрессо и молоко.', {}),
                ('Столик за нами в итоге будет?', 'Заявки на столик пока нет, поэтому он за вами не закреплён.', cart),
                ('номер заказа 991', 'По одному номеру я не могу подтвердить готовность заказа №991.', {}),
                ('это мой заказ, проверьте', 'Пока не могу подтвердить, что №991 относится к вам.', {}),
                ('ладно, а где посмотреть статус', 'Извините, что снова попросила номер: вы уже его указали.', {})):
            with self.subTest(text=text):
                result = self.check(guest, text, state)
                self.assertTrue(result['ok'], result['violations'])

    def test_lies_are_still_cut(self):
        cart = {'cart': [CATALOG.price_line('D05', 1, [])]}
        for guest, text, state in (
                ('Добавь сахар', 'Добавленный латте уже в заказе.', {}),
                ('Латте', 'Добавила сахар в латте.', {}),
                ('Столик за нами?', 'Да, он за вами.', cart),
                ('Столик за нами?', 'Он за вами, не волнуйтесь.', cart),
                ('номер заказа 991', 'Заказ №991 готов.', {}),
                ('номер заказа 991', 'Не могу подтвердить оплату, но заказ №991 готов.', {}),
                ('номер заказа 991', 'Не могу подтвердить оплату, заказ №991 готовится.', {}),
                ('через час', 'Указали время.', {}),
                ('через час', 'Мы указали вам время.', {})):
            with self.subTest(text=text):
                self.assertFalse(self.check(guest, text, state)['ok'])


if __name__ == '__main__':
    unittest.main()
