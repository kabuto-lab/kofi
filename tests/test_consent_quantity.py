"""Fake model, temporary SQLite, no network.

(a) «Через 15 минут заберу» after «Добавить в корзину?» is a time, not a consent: a model accept_pending
    without the guest's acceptance word keeps the offer instead of adding it. A closed «Да» without a
    pending step, right after a reply that showed the current cart, gets the send summary from code
    (quote + scoped p:confirm), never «напишите «оформить заказ»». Registration still needs the next
    «Да» or the button.
(b) «Оформляйте через 20 минут» sets the time and shows the send summary.
(c) one line up to 40 cups (= the whole-order limit); above 40 an honest limit, no cart change.
"""
import json
import os
import unittest
from datetime import datetime, timedelta, timezone

from test_semantic_boundaries import Harness, plan, add
from core.paradnaya_factual import action_reference, validate_plan_factual
from core.paradnaya_state import begin_turn

IDLE = {'ready_to_checkout': False, 'open_question': False}
READY = {'ready_to_checkout': True, 'open_question': False}
# KOFE_REPLY_MODE=code is the baseline rollback: no verified outcome lines there.
CODE_MODE = os.environ.get('KOFE_REPLY_MODE', '').strip().lower() == 'code'
CHECKOUT_STEP = 'Для следующего шага напишите «оформить заказ».'
ASK_AGAIN = 'Вы хотите оформить заказ сейчас к приходу через 20 минут или вернуться к оформлению через 20 минут?'


def at(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def buttons(result):
    return [b.get('callback_data', '') for row in (result.get('reply_markup') or {}).get('inline_keyboard', []) for b in row]


def said(text, **extra):
    """A model turn that only talks, no operations."""
    value = plan(answers=[], workflow=IDLE, **extra)
    value['reply'] = text
    return value


class Base(Harness):
    def pending(self):
        return self.state()['dialogue_state'].get('pending_action')

    def orders(self):
        return self.op.store.list_orders(self.c)

    def offer_cappuccino(self):
        self.send('Обычный', plan({'op': 'offer_add', 'items': [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}]},
                                  answers=[], workflow=IDLE))
        self.assertEqual(self.pending()['kind'], 'offer_add')
        self.assertEqual(self.state()['cart'], [])

    def accept_with_time(self, text, evidence, time_evidence, minutes=15):
        ref = action_reference(self.pending())
        return self.send(text, plan({'op': 'accept_pending', 'action_ref': ref, 'evidence': evidence},
                                    {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': minutes}, 'evidence': time_evidence},
                                    answers=[], workflow=IDLE))

    def assert_send_summary(self, result, total):
        self.assertNotIn('оформить заказ»', result['text'])
        self.assertIn(f'Итого: {total} ₽.', result['text'])
        state = self.state()
        self.assertEqual(state['last_action'], 'quote')
        self.assertEqual(self.pending()['kind'], 'checkout_quote')
        self.assertIn('p:confirm:' + state['quote_key'], buttons(result))
        self.assertEqual(self.orders(), [])


class R01ConsentAfterShownCart(Base, unittest.TestCase):
    def test_v27_r01_time_words_do_not_accept_offer(self):
        # the model returned accept_pending(evidence «заберу») + set_pickup.
        self.offer_cappuccino()
        old = self.pending()['id']
        result = self.accept_with_time('Через 15 минут заберу', 'заберу', 'Через 15 минут')
        state = self.state()
        self.assertEqual(state['cart'], []);self.assertEqual(self.orders(), [])
        self.assertIsNotNone(state['requested_pickup_at'])
        pending = self.pending()
        self.assertEqual(pending['kind'], 'offer_add');self.assertNotEqual(pending['id'], old)
        self.assertIn('Добавить этот напиток на 280 ₽?', result['text'])
        self.assertIn('p:offer:' + pending['id'], buttons(result))
        self.assertIn('accept_without_consent', [x.get('kind') for x in result['trace'].get('plan_field_events', [])])

    def test_v27_r01_full_dialogue_reaches_summary_without_checkout_words(self):
        self.offer_cappuccino()
        self.accept_with_time('Через 15 минут заберу', 'заберу', 'Через 15 минут')
        pickup = self.state()['requested_pickup_at']
        calls = self.model.calls
        # «Да» on an offer shown with the guest's time adds AND shows the send summary; quote, not a commit.
        summary = self.send('Да', said(CHECKOUT_STEP))
        self.assertEqual(self.model.calls, calls)  # code, not model prose
        self.assertEqual([(x['code'], x['quantity']) for x in self.state()['cart']], [('D04', 1)])
        self.assertIn('Добавлено. Проверьте заказ:', summary['text'])
        self.assert_send_summary(summary, 280);self.assertEqual(self.orders(), [])
        self.assertEqual(self.state()['requested_pickup_at'], pickup)
        self.send('Да', said(CHECKOUT_STEP))
        self.assertEqual(self.model.calls, calls)
        orders = self.orders()
        self.assertEqual(len(orders), 1);self.assertEqual(orders[0]['total_rub'], 280)

    def test_order_words_on_code_summary_show_it_again_then_yes_commits(self):
        # shape: offer+time «Да» -> summary, «Оформите» -> the same summary, «Да» -> order (no model).
        self.offer_cappuccino()
        self.accept_with_time('Через 15 минут заберу', 'заберу', 'Через 15 минут')
        calls = self.model.calls
        self.send('Да', said(CHECKOUT_STEP))
        key = self.state()['quote_key'];pending = self.pending()
        again = self.send('Оформите', plan({'op': 'checkout_request', 'evidence': 'Оформите'}, answers=[], workflow=READY))
        self.assertEqual(self.model.calls, calls)
        self.assertEqual(self.orders(), [])
        self.assertEqual((self.state()['quote_key'], self.pending()['id']), (key, pending['id']))
        self.assertIn('p:confirm:' + key, buttons(again));self.assert_send_summary(again, 280)
        self.send('Да', said(CHECKOUT_STEP))
        self.assertEqual(self.model.calls, calls)
        self.assertEqual(len(self.orders()), 1)

    def test_order_words_on_model_summary_stay_consent(self):
        # Only a summary that code showed on its own is shown again; the earlier consent otherwise.
        self.op._add(self.c, [{'code': 'D05'}])
        self.send('Оформите', plan({'op': 'checkout_request', 'evidence': 'Оформите'}, answers=[], workflow=READY))
        self.assertEqual(self.pending()['kind'], 'checkout_quote')
        self.send('Оформляйте', said(CHECKOUT_STEP))
        self.assertEqual(len(self.orders()), 1)

    def test_yes_after_accept_with_time_cart_gets_summary_and_button_registers(self):
        # The earlier turn-3 reply (cart + time shown) followed by «Да».
        self.offer_cappuccino()
        shown = self.accept_with_time('Да, через 15 минут заберу', 'Да', 'через 15 минут')
        self.assertIn('Текущая корзина:', shown['text']);self.assertEqual(len(self.state()['cart']), 1)
        self.assertIsNone(self.pending())
        result = self.send('Да', said(CHECKOUT_STEP))
        self.assert_send_summary(result, 280)
        # «заберу» is the guest's takeaway word: the takeaway time line.
        self.assertIn('Желаемое время самовывоза:', result['text'])
        key = self.state()['quote_key']
        self.op.handle_callback(self.c, 'p:confirm:' + key)
        self.assertEqual(len(self.orders()), 1)

    def test_offer_without_time_yes_only_adds(self):
        self.offer_cappuccino()
        result = self.send('Да', said(CHECKOUT_STEP))
        self.assertIn('Добавлено. Текущая корзина:', result['text'])
        self.assertIsNone(self.state().get('quote_key'));self.assertNotIn('p:confirm:', str(buttons(result)))

    def test_offer_with_time_button_adds_then_yes_shows_summary(self):
        self.offer_cappuccino()
        self.accept_with_time('Через 15 минут заберу', 'заберу', 'Через 15 минут')
        added = self.op.handle_callback(self.c, 'p:offer:' + self.pending()['id'])
        self.assertEqual([x['code'] for x in self.state()['cart']], ['D04'])
        self.assertIn('Добавлено. Проверьте заказ:', added['text']);self.assert_send_summary(added, 280)
        key = self.state()['quote_key'];self.assertIn('p:confirm:' + key, buttons(added))
        self.assertEqual(self.orders(), [])
        self.op.handle_callback(self.c, 'p:confirm:' + key)
        self.assertEqual(len(self.orders()), 1)

    def test_acceptance_word_still_accepts_offer_with_time(self):
        for text, evidence in (('Беру, через 15 минут заберу', 'Беру'), ('Давайте, будем через 15 минут', 'Давайте'),
                               ('Ок, через 15 минут', 'Ок')):
            with self.subTest(text=text):
                self.op.handle(self.c, '/start');self.op._clear(self.c)
                self.offer_cappuccino()
                self.accept_with_time(text, evidence, 'через 15 минут')
                self.assertEqual([x['code'] for x in self.state()['cart']], ['D04'])
                self.assertEqual(self.orders(), [])

    def test_negated_acceptance_does_not_accept(self):
        self.offer_cappuccino()
        self.accept_with_time('Не добавляйте, через 15 минут заберу', 'добавляйте', 'через 15 минут')
        self.assertEqual(self.state()['cart'], [])

    def test_lone_accept_without_acceptance_word_adds_nothing(self):
        self.offer_cappuccino()
        ref = action_reference(self.pending())
        self.send('Заберу сам', plan({'op': 'accept_pending', 'action_ref': ref, 'evidence': 'Заберу'}, answers=[], workflow=IDLE))
        self.assertEqual(self.state()['cart'], []);self.assertEqual(self.orders(), [])

    def test_checkout_words_stay_the_models_checkout_request(self):
        # «Оформите» keeps its model voice and timing.
        self.op._add(self.c, [{'code': 'D05'}])
        self.op.handle(self.c, '/cart')
        calls = self.model.calls
        result = self.send('Да, оформляйте', plan({'op': 'checkout_request', 'evidence': 'оформляйте'}, answers=[], workflow=READY))
        self.assertEqual(self.model.calls, calls + 1)
        self.assert_send_summary(result, 310)

    def test_question_yes_is_not_consent(self):
        self.op._add(self.c, [{'code': 'D05'}])
        self.op.handle(self.c, '/cart')
        calls = self.model.calls
        result = self.send('Да?', said('Что подсказать?', speech_act='question'))
        self.assertEqual(self.model.calls, calls + 1)
        self.assertIsNone(self.state().get('quote_key'));self.assertNotIn('p:confirm:', str(buttons(result)))

    def test_yes_without_shown_cart_goes_to_model(self):
        self.op._add(self.c, [{'code': 'D05'}])
        self.op.handle(self.c, '/cart')
        self.send('А сахар есть?', plan(answers=[{'kind': 'policy', 'topics': ['packing']}], workflow=IDLE, speech_act='question'))
        calls = self.model.calls
        self.send('Да', said('Хорошо.'))
        self.assertEqual(self.model.calls, calls + 1)
        self.assertIsNone(self.state().get('quote_key'));self.assertEqual(self.orders(), [])

    def test_yes_with_empty_cart_or_add_word_goes_to_model(self):
        self.op.handle(self.c, '/cart')
        calls = self.model.calls
        self.send('Да', said('Что приготовить?'))
        self.assertEqual(self.model.calls, calls + 1);self.assertIsNone(self.state().get('quote_key'))
        self.op._add(self.c, [{'code': 'D05'}]);self.op.handle(self.c, '/cart')
        calls = self.model.calls
        self.send('Добавьте', said('Что добавить?'))
        self.assertEqual(self.model.calls, calls + 1);self.assertIsNone(self.state().get('quote_key'))

    def test_open_choice_blocks_code_summary(self):
        self.send('Латте и какой сироп?', plan(add(evidence='Латте'), answers=[{'kind': 'clarify', 'slot': 'syrup'}], workflow=READY))
        self.assertEqual(len(self.state()['cart']), 1)
        calls = self.model.calls
        self.send('Да', said('Какой сироп?'))
        self.assertEqual(self.model.calls, calls + 1);self.assertIsNone(self.state().get('quote_key'))

    def test_summary_of_other_composition_is_not_the_cart(self):
        # A shown offer (not in the cart) with a different total is no cart summary.
        self.op._add(self.c, [{'code': 'D05'}])
        self.send('А капучино?', plan({'op': 'offer_add', 'items': [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'капучино'}]},
                                     answers=[], workflow=IDLE))
        self.op._revoke_pending(self.c)
        calls = self.model.calls
        self.send('Да', said('Хорошо.'))
        self.assertEqual(self.model.calls, calls + 1);self.assertIsNone(self.state().get('quote_key'))


class R30OrderWithTime(Base, unittest.TestCase):
    def setup_cart(self):
        self.send('Латте и какао', plan({'op': 'add_items', 'items': [
            {'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'Латте'},
            {'code': 'D10', 'quantity': 1, 'recipe': [], 'evidence': 'какао'}]}, answers=[], workflow=READY))
        self.op.handle(self.c, '/start')
        self.send('А что у меня в корзине?', plan({'op': 'cart_total'}, answers=[{'kind': 'cart_total'}], workflow=IDLE, speech_act='question'))
        self.assertIsNone(self.state().get('quote_key'))

    def test_v27_r30_order_with_time_sets_time_and_shows_summary(self):
        self.setup_cart()
        calls = self.model.calls
        before = datetime.now(timezone.utc)
        result = self.send('Оформляйте через 20 минут', said(ASK_AGAIN))
        self.assertEqual(self.model.calls, calls)
        self.assertNotIn('позже', result['text'])
        when = at(self.state()['requested_pickup_at'])
        self.assertTrue(before + timedelta(minutes=19) <= when <= datetime.now(timezone.utc) + timedelta(minutes=21))
        self.assert_send_summary(result, 600)
        stamp = when.astimezone(timezone(timedelta(hours=3))).strftime('%d.%m в %H:%M')
        self.assertIn(stamp, result['text'])
        self.assertIn('pickup:set', result['trace']['effects']);self.assertIn('quote:prepare', result['trace']['effects'])
        self.send('Да', said(ASK_AGAIN))
        orders = self.orders()
        self.assertEqual(len(orders), 1);self.assertEqual(orders[0]['total_rub'], 600)
        self.assertEqual(at(orders[0]['requested_pickup_at']), when)

    def test_new_time_over_live_quote_replaces_it(self):
        self.setup_cart()
        first = self.send('Оформляйте', plan({'op': 'checkout_request', 'evidence': 'Оформляйте'}, answers=[], workflow=READY))
        old = self.state()['quote_key'];self.assertIn('p:confirm:' + old, buttons(first))
        result = self.send('Оформляйте через 30 минут', said(ASK_AGAIN))
        self.assert_send_summary(result, 600)
        self.assertNotEqual(self.state()['quote_key'], old)
        stale = self.op.handle_callback(self.c, 'p:confirm:' + old)
        self.assertEqual(self.orders(), []);self.assertIn('устарела', stale['text'])

    def test_invalid_or_question_time_goes_to_model(self):
        self.setup_cart()
        for text in ('Оформляйте через 5 минут', 'Оформляйте через 20 минут?', 'Оформляйте через 20 минут латте'):
            with self.subTest(text=text):
                calls = self.model.calls
                self.send(text, said('Уточню.'))
                self.assertEqual(self.model.calls, calls + 1)
                self.assertIsNone(self.state().get('quote_key'));self.assertIsNone(self.state().get('requested_pickup_at'))


class S13QuantityLimit(Base, unittest.TestCase):
    def test_v27_s13_21_then_22_latte(self):
        result = self.send('Нас 21 человек, хотим 21 латте', plan(add('D05', '21 латте', quantity=21), answers=[], workflow=READY))
        self.assertEqual([(x['code'], x['quantity']) for x in self.state()['cart']], [('D05', 21)])
        self.assertIn('6510 ₽', result['text']);self.assertNotIn('Не смогла', result['text'])
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        result = self.send('Ой, 22', plan({'op': 'change_quantity', 'target': line, 'quantity': 22, 'evidence': '22'}, answers=[], workflow=READY))
        self.assertEqual(self.state()['cart'][0]['quantity'], 22);self.assertIn('6820 ₽', result['text'])
        self.send('Да', said('Хорошо.'))
        orders = self.orders()
        self.assertEqual(len(orders), 1);self.assertEqual(orders[0]['total_rub'], 6820)

    def test_forty_in_one_line_is_allowed_everywhere(self):
        line = self.op.catalog.price_line('D05', 40)
        self.assertEqual(line['quantity'], 40)
        with self.assertRaises(ValueError):self.op.catalog.price_line('D05', 41)
        self.op._add(self.c, [{'code': 'D05', 'quantity': 40}])
        self.assertEqual(self.state()['cart'][0]['quantity'], 40)
        result = self.op.handle_callback(self.c, 'p:checkout')
        self.op.handle_callback(self.c, 'p:confirm:' + self.state()['quote_key'])
        self.assertEqual(self.orders()[0]['total_rub'], 12400)
        self.assertIn('12400 ₽', result['text'])

    def test_above_forty_is_an_honest_limit_without_change(self):
        for text, ops in (('Хотим 41 латте', [add('D05', '41 латте', quantity=41)]),
                          ('25 латте и 16 какао', [{'op': 'add_items', 'items': [
                              {'code': 'D05', 'quantity': 25, 'recipe': [], 'evidence': '25 латте'},
                              {'code': 'D10', 'quantity': 16, 'recipe': [], 'evidence': '16 какао'}]}])):
            with self.subTest(text=text):
                value = plan(*ops, answers=[], workflow=READY)
                value['reply'] = 'Поняла, исправим количество.'
                result = self.send(text, value)
                self.assertEqual(self.state()['cart'], []);self.assertEqual(self.orders(), [])
                self.assertIn('plan_cups_limit', result['trace']['understanding']['errors'])
                self.assertIn('до 40', result['text'])
                self.assertNotIn('Не смогла точно понять', result['text'])
                self.assertNotIn('исправим', result['text'])

    def test_limit_line_survives_not_done_prose(self):
        self.op._add(self.c, [{'code': 'D05', 'quantity': 21}])
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        value = plan({'op': 'change_quantity', 'target': line, 'quantity': 45, 'evidence': '45'}, answers=[], workflow=READY)
        value['customer_reply'] = 'Хорошо. Заказ ещё не оформлен — дальше будет сводка.'
        result = self.send('Ой, 45', value)
        self.assertEqual(self.state()['cart'][0]['quantity'], 21)
        self.assertIn('до 40', result['text'])

    def test_factual_limit_reason(self):
        state, _ = begin_turn({'cart': []})
        ok = validate_plan_factual(plan(add('D05', '40 латте', quantity=40), answers=[]), '40 латте', state, self.op.catalog)
        self.assertEqual(ok.errors, []);self.assertEqual(ok.proposed_state['cart'][0]['quantity'], 40)
        over = validate_plan_factual(plan(add('D05', '41 латте', quantity=41), answers=[]), '41 латте', state, self.op.catalog)
        self.assertEqual(over.errors, ['plan_cups_limit']);self.assertIsNone(over.proposed_state)

    def test_store_and_prompts_agree_on_forty(self):
        from core.orders import OrderStore
        line = self.op.catalog.price_line('D05', 40)
        self.assertEqual(OrderStore._validate_lines([line], 12400), 12400)
        with self.assertRaises(ValueError):OrderStore._validate_lines([dict(line, quantity=41)], 12710)
        from core import paradnaya, paradnaya_understanding
        from pathlib import Path
        prompt = (Path(__file__).resolve().parents[1] / 'prompts' / 'understanding.ru.txt').read_text(encoding='utf-8')
        self.assertIn('Количество1..40', paradnaya.POLICY);self.assertNotIn('1..20', paradnaya.POLICY)


class ConsentTimingOnCodePaths(Base, unittest.TestCase):
    """on the model-free paths: the summary arrives in the request's own second; «Да» written in that
    second or the next one has not seen it."""

    def setUp(self):
        super().setUp()
        from unittest.mock import patch
        env = patch.dict(os.environ, {'KOFE_DOUBLE_SEND': 'on'})
        env.start();self.addCleanup(env.stop)
        # Message dates around the real clock: the delivery ACK uses it.
        self.base = int(datetime.now(timezone.utc).timestamp()) - 30

    def at(self, text, second, value):
        self.op.current_turn_sent_at = self.base + second
        return self.send(text, value)

    def cart_shown(self):
        self.at('Латте и какао', 0, plan({'op': 'add_items', 'items': [
            {'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'Латте'},
            {'code': 'D10', 'quantity': 1, 'recipe': [], 'evidence': 'какао'}]}, answers=[], workflow=IDLE))
        self.assertIsNone(self.state().get('quote_key'))

    def test_order_with_time_then_yes_within_a_second_is_not_consent(self):
        self.cart_shown()
        self.at('Оформляйте через 20 минут', 30, said(ASK_AGAIN))
        pending = self.pending();self.assertEqual(pending['kind'], 'checkout_quote')
        early = self.at('Да', 31, said('Хорошо.'))
        # the code-summary rule answers with a neutral re-ask (path code_quote_recheck); the real-clock second
        # boundary may make it the general delivery rule instead.
        self.assertIn(early['trace']['path'], {'code_quote_recheck', 'consent_before_delivery'})
        self.assertEqual(self.orders(), []);self.assertEqual(self.pending(), pending)
        done = self.at('Да', 40, said('Хорошо.'))
        self.assertEqual(len(self.orders()), 1, done['text'])

    def test_yes_summary_then_yes_in_same_second_is_not_consent(self):
        self.cart_shown()
        self.at('Да', 30, said(CHECKOUT_STEP))
        self.assertEqual(self.pending()['kind'], 'checkout_quote')
        early = self.at('Да', 31, said('Хорошо.'))
        self.assertIn(early['trace']['path'], {'code_quote_recheck', 'consent_before_delivery'})
        self.assertEqual(self.orders(), [])
        self.at('Да', 40, said('Хорошо.'))
        self.assertEqual(len(self.orders()), 1)

    # The offer-with-time summary timing: test_consent_timing.CodeSummaryTiming (virtual clock).

if __name__ == '__main__':
    unittest.main()
