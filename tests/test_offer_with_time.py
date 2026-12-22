"""a compatible message keeps a delivered add-offer; «Да, с X» accepts exactly the shown recipe offer.
Fake model, temporary SQLite only.

a time after a delivered offer_add went through the executor's 'changed' path, which cleared
pending_action and 'offer' -> «Корзина пуста», and the following «Да» had nothing to accept. «Да, с
карамелью» after «Применить этот рецепт?» was not a closed consent and went to the model, which
asked again.
"""
import json
import unittest
from datetime import datetime, timedelta, timezone

from test_semantic_boundaries import Harness, plan
from core.paradnaya_factual import action_reference

IDLE = {'ready_to_checkout': False, 'open_question': False}


def at(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def buttons(result):
    return [b.get('callback_data', '') for row in result.get('reply_markup', {}).get('inline_keyboard', []) for b in row]


class OfferBase(Harness, unittest.TestCase):
    def pending(self):
        return self.state()['dialogue_state'].get('pending_action')

    def orders(self):
        return self.op.store.list_orders(self.c)

    def offer(self, text, items):
        result = self.send(text, plan({'op': 'offer_add', 'items': items}, answers=[], workflow=IDLE))
        self.assertEqual(self.pending()['kind'], 'offer_add');self.assertTrue(self.pending().get('delivered_ack'))
        self.assertEqual(self.state()['cart'], [])
        return result

    def time(self, text, minutes, evidence):
        return self.send(text, plan({'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': minutes}, 'evidence': evidence},
                                    answers=[], workflow=IDLE))


class CompatibleTimeKeepsOffer(OfferBase):
    def test_r01_time_after_offer_keeps_it_and_yes_adds(self):
        self.offer('Обычный', [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}])
        old = self.pending()['id']
        result = self.time('Через 15 минут заберу', 15, 'Через 15 минут')
        state = self.state()
        self.assertEqual(state['cart'], []);self.assertEqual(self.orders(), [])
        self.assertNotIn('Корзина пуста', result['text'])
        self.assertIn('Добавить этот напиток на 280 ₽?', result['text'])
        pending = self.pending()
        self.assertEqual(pending['kind'], 'offer_add');self.assertNotEqual(pending['id'], old)
        self.assertTrue(pending.get('delivered_ack'))
        self.assertEqual(at(pending['payload']['requested_pickup_at']), at(state['requested_pickup_at']))
        self.assertIn('p:offer:' + pending['id'], buttons(result))
        statuses = {x['op']: x['status'] for x in self.op._turn_outcomes}
        self.assertEqual(statuses, {'set_pickup': 'applied'})
        pickup = state['requested_pickup_at']
        self.send('Да', plan(answers=[]))
        state = self.state()
        self.assertEqual([(x['code'], x['quantity']) for x in state['cart']], [('D04', 1)])
        self.assertEqual(state['requested_pickup_at'], pickup)
        self.assertEqual(self.orders(), [])

    def test_r03_group_offer_time_then_button_adds_900(self):
        self.offer('Флэт уайт норм', [{'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'Флэт уайт норм'},
                                       {'code': 'D06', 'quantity': 1, 'recipe': [], 'evidence': 'Флэт уайт'},
                                       {'code': 'D10', 'quantity': 1, 'recipe': [], 'evidence': 'норм'}])
        # Questions on the way keep the same live offer.
        first = self.pending()['id']
        self.send('Отлично, сколько всё вместе?', plan(answers=[], workflow=IDLE, speech_act='question'))
        self.assertEqual(self.pending()['id'], first)
        result = self.time('Будем через полчаса', 30, 'Будем через полчаса')
        self.assertIn('Добавить эти 3 напитка на 900 ₽?', result['text'])
        self.assertEqual(self.state()['cart'], [])
        key = self.pending()['id']
        added = self.op.handle_callback(self.c, 'p:offer:' + key)
        state = self.state()
        self.assertEqual(sorted(x['code'] for x in state['cart']), ['D05', 'D06', 'D10'])
        self.assertEqual(sum(x['quantity'] * x['unit_price_rub'] for x in state['cart']), 900)
        self.assertIsNotNone(state['requested_pickup_at']);self.assertEqual(self.orders(), [])
        self.assertIn('900 ₽', added['text'])
        # The consumed button is stale; it never adds twice.
        again = self.op.handle_callback(self.c, 'p:offer:' + key)
        self.assertIn('устарела', again['text']);self.assertEqual(len(self.state()['cart']), 3)

    def test_without_yes_nothing_is_added(self):
        self.offer('Обычный', [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}])
        self.time('Через 15 минут заберу', 15, 'Через 15 минут')
        self.send('Спасибо!', plan(answers=[{'kind': 'social', 'style': 'thanks'}], workflow=IDLE, speech_act='smalltalk'))
        self.assertEqual(self.state()['cart'], []);self.assertEqual(self.orders(), [])

    def test_takeaway_and_question_keep_offer(self):
        self.offer('Обычный', [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}])
        live = self.pending()['id']
        self.send('А на вынос можно?', plan(answers=[{'kind': 'policy', 'topics': ['takeaway']}], workflow=IDLE, speech_act='question'))
        self.send('А сахар есть?', plan(answers=[{'kind': 'policy', 'topics': ['packing']}], workflow=IDLE, speech_act='question'))
        self.assertEqual(self.pending()['id'], live);self.assertEqual(self.state()['cart'], [])
        self.send('Да', plan(answers=[]))
        self.assertEqual([x['code'] for x in self.state()['cart']], ['D04'])

    def test_stale_button_after_replaced_offer(self):
        self.offer('Обычный', [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}])
        result = self.time('Через 15 минут заберу', 15, 'Через 15 минут')
        stale = [x for x in buttons(result) if x.startswith('p:offer:')][0]
        self.time('Нет, через 40 минут', 40, 'через 40 минут')
        out = self.op.handle_callback(self.c, stale)
        self.assertIn('устарела', out['text']);self.assertEqual(self.state()['cart'], [])

    def test_incompatible_change_withdraws_offer(self):
        self.offer('Обычный', [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}])
        self.send('Лучше какао', plan({'op': 'add_items', 'items': [{'code': 'D10', 'quantity': 1, 'recipe': [], 'evidence': 'какао'}]},
                                      answers=[], workflow=IDLE))
        self.send('Да', plan(answers=[]))
        self.assertNotIn('D04', [x['code'] for x in self.state()['cart']]);self.assertEqual(self.orders(), [])

    def test_time_plus_change_is_not_a_kept_offer(self):
        self.offer('Обычный', [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}])
        result = self.send('Какао через час', plan(
            {'op': 'add_items', 'items': [{'code': 'D10', 'quantity': 1, 'recipe': [], 'evidence': 'Какао'}]},
            {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 60}, 'evidence': 'через час'}, answers=[], workflow=IDLE))
        self.assertNotIn('offer_kept', result['trace'])
        self.send('Да', plan(answers=[]))
        self.assertNotIn('D04', [x['code'] for x in self.state()['cart']])

    def test_start_withdraws_offer(self):
        self.offer('Обычный', [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}])
        self.time('Через 15 минут заберу', 15, 'Через 15 минут')
        key = self.pending()['id']
        self.op.handle(self.c, '/start')
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.state()['cart'], [])
        self.assertIn('устарела', self.op.handle_callback(self.c, 'p:offer:' + key)['text'])
        self.assertEqual(self.state()['cart'], [])

    def test_refusal_withdraws_offer(self):
        self.offer('Обычный', [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}])
        self.send('Нет, не надо', plan(answers=[], speech_act='decline'))
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.state()['cart'], [])


class FullRunRepros(OfferBase):
    def test_r19_question_between_offer_and_time_keeps_offer(self):
        text = 'Кате давайте облепиховый'
        self.offer(text, [{'code': c, 'quantity': 1, 'recipe': r, 'evidence': text} for c, r in
                          (('D02', []), ('D05', ['oat_milk']), ('D01', []), ('D16', []), ('D10', []))])
        total = sum(self.op.catalog.price_line(x['code'], x['quantity'], x['modifiers'])['unit_price_rub'] * x['quantity']
                    for x in self.pending()['payload']['items'])
        self.assertEqual(total, 220 + 370 + 170 + 330 + 290)
        self.send('Итого сколько?', plan({'op': 'cart_total'}, answers=[], workflow=IDLE, speech_act='question'))
        self.assertEqual(self.pending()['kind'], 'offer_add')
        result = self.time('Будем через 40 минут', 40, 'Будем через 40 минут')
        self.assertIn(f'Добавить эти 5 напитков на {total} ₽?', result['text'])
        self.assertNotIn('Корзина пуста', result['text'])
        self.send('Да', plan(answers=[]))
        self.assertEqual(len(self.state()['cart']), 5);self.assertIsNotNone(self.state()['requested_pickup_at'])
        self.assertEqual(self.orders(), [])

    def test_r24_time_with_open_draft_keeps_draft_and_question(self):
        self.send('И мне чёрный чай', plan({'op': 'add_items', 'items': [{'code': 'D12', 'quantity': 1, 'recipe': [], 'evidence': 'чёрный чай'}]},
                                           answers=[{'kind': 'clarify', 'slot': 'drink'}],
                                           unresolved=[{'slot': 'drink', 'question': 'Для ребёнка тёплое какао или другой напиток?'}],
                                           workflow={'ready_to_checkout': False, 'open_question': True}))
        draft = self.state()['dialogue_state']['draft']
        self.assertEqual([x['code'] for x in draft], ['D12'])
        result = self.time('Будем через 15', 15, 'Будем через 15')
        state = self.state()
        self.assertIsNotNone(state['requested_pickup_at'])
        self.assertEqual([x['code'] for x in state['dialogue_state']['draft']], ['D12'])
        self.assertTrue(state['dialogue_state']['unresolved'])
        self.assertNotIn('Корзина пуста', result['text']);self.assertIn('Чёрный чай', result['text'])
        self.assertEqual(state['cart'], []);self.assertEqual(self.orders(), [])


class RecipeEchoConsent(OfferBase):
    def recipe_offer(self):
        self.op._add(self.c, [{'code': 'D05'}])
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        result = self.send('А с карамелью можно?', plan({'op': 'offer_recipe', 'target': line, 'add': ['syrup:caramel'], 'remove': [],
                                                         'evidence': 'с карамелью'}, answers=[], workflow={'ready_to_checkout': False, 'open_question': True},
                                                        speech_act='question'))
        self.assertEqual(self.pending()['kind'], 'recipe_offer')
        return result

    def test_r06_yes_with_the_same_modifier_applies_recipe(self):
        self.recipe_offer()
        calls = self.model.calls
        result = self.send('Да, с карамелью', plan(answers=[]))
        self.assertEqual(self.model.calls, calls)
        self.assertEqual(self.state()['cart'][0]['modifiers'], ['syrup:caramel'])
        self.assertEqual(self.state()['cart'][0]['unit_price_rub'], 340)
        self.assertIn('Рецепт изменён', result['text']);self.assertEqual(self.orders(), [])

    def test_yes_but_another_modifier_is_a_new_change_not_consent(self):
        for text in ('Да, но с ванилью', 'Да, с ванилью', 'Да, с карамелью и капучино', 'Да, с карамелью?'):
            with self.subTest(text):
                self.tearDown();self.setUp()
                self.recipe_offer()
                self.send(text, plan(answers=[]))
                self.assertEqual(self.state()['cart'][0]['modifiers'], [])
                self.assertEqual(self.orders(), [])


if __name__ == '__main__':
    unittest.main()
