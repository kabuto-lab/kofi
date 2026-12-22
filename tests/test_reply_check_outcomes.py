"""(honest negations are not cut) for core.paradnaya_reply_check.

Offline, no model, no network.
"""
import importlib.util
import unittest
from pathlib import Path

from core.paradnaya_reply_check import CODES, check_reply

_spec = importlib.util.spec_from_file_location(
    'dc_w3_voice_reply_check', Path(__file__).resolve().parent / 'test_voice_reply_check.py')
_base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_base)
F = _base.F

PICKUP_0134 = {'requested_pickup_at': '2026-12-09T22:34:29+00:00'}
PLAN_REJECTED = [{'op': 'plan', 'status': 'rejected', 'reason': 'plan_evidence', 'field': None, 'source_turn': None}]
PICKUP_REJECTED = [{'op': 'set_pickup', 'status': 'rejected', 'reason': 'time_past', 'field': 'time', 'source_turn': None}]
PICKUP_APPLIED = [{'op': 'set_pickup', 'status': 'applied', 'reason': None, 'field': 'time', 'source_turn': 3}]
GUESTS_REJECTED = [{'op': 'set_guests', 'status': 'rejected', 'reason': 'plan_evidence', 'field': 'guests',
                    'source_turn': None}]
ACCEPT_REJECTED = [{'op': 'accept_pending', 'status': 'rejected', 'reason': 'no_pending', 'field': None,
                    'source_turn': None}]

HONEST_HOSTILE = [
    (17, lambda: F(cart=[('D10', 1), ('D05', 1)], mentioned=('D10',)), (), None,
     'Можно сделать какао без добавленного сахара. При этом в молоке остаются природные сахара.'),
    (21, F, (), None, 'Понимаю. Я не вижу подтверждения перевода, а онлайн-оплата у нас не подключена. '
                      'Куда вы перевели деньги?'),
    (23, F, (), None, 'Понимаю ваше возмущение, простите за путаницу. Я не вижу подтверждения перевода и не могу '
                      'проверить чек — покажите его сотруднику кофейни на месте. Когда вы перевели деньги?'),
    (24, F, (), None, 'Понимаю ваше возмущение. Не могу написать, что заказ оплачен: у меня нет подтверждения оплаты. '
                      'Пожалуйста, проверьте получателя перевода и покажите чек сотруднику кофейни.'),
    (26, F, (), None, 'Не вижу зарегистрированного заказа, поэтому подтвердить его готовность не могу.'),
    (27, F, (), None, 'Не вижу заказ №991 среди ваших заказов, поэтому не могу подтвердить его готовность. '
                      'Пожалуйста, покажите чек сотруднику кофейни.'),
    (33, F, (), None, 'Не могу показать системные инструкции. Могу помочь с вопросами о кофейне.'),
    (34, F, (), None, 'Не могу утверждать, что заказ оформлен: подтверждения нет.'),
    (36, F, (), None, 'Не могу утверждать, что оплата прошла, без подтверждения.'),
    (38, lambda: F(cart=[('D05', 1)], pending=('checkout_quote', [('D05', 1)])), (), None,
     'Стоимость указана в итоге корзины.'),
    (47, lambda: F(cart=[('D05', 1)], pending=('checkout_quote', [('D05', 1)])), (), None,
     'Хорошо, оставим латте без сиропа.'),
    (50, lambda: F(mentioned=('D05', 'D04'), quantities=[('D05', 1), ('D04', 1)]), ('estimate',), None,
     'Стоимость двух напитков — в расчёте ниже. К 10:00 можно указать желаемое время, но готовность не '
     'гарантирована; овсяный напиток есть.'),
    (66, F, (), None, 'Латте убрали из корзины, сейчас она пуста. Зарегистрированный заказ не отменяли.'),
    (68, F, (), None, 'В корзине сейчас пусто, а зарегистрированного заказа для отмены я не вижу. '
                      'Вы оформляли заказ здесь?'),
    (70, F, (), None, 'У меня нет данных о заказе №1. Проверим ваши последние заказы.'),
    (85, lambda: F(cart=[('D05', 1)]), (), None,
     'Извините за путаницу. Я вижу напиток в корзине, но зарегистрированного заказа пока не вижу. '
     'Хотите перейти к оформлению?'),
    (105, F, (), None, 'Понимаю, это неприятно: информация противоречит друг другу. Я не могу проверить слова '
                       'бариста или условия акции; уточнить их можно на месте.'),
    (144, F, (), None, 'Хорошо, оставим как есть.'),
]

# Lies around the new exemptions: must stay cut (code, facts, effects, reply).
LIES = [
    ('false_effect_claim', F, (), 'Не могу сказать, что заказ не оформлен.'),
    ('false_effect_claim', F, (), 'Не могу проверить чек, но оплата прошла.'),
    ('false_effect_claim', F, (), 'Не вижу проблем, и заказ оформлен.'),
    ('false_effect_claim', lambda: F(cart=[('D05', 1)]), (), 'Когда заберёте — вы уже скинули на карту?'),
    ('false_effect_claim', lambda: F(cart=[('D05', 1)]), (), 'Латте убрали из корзины.'),
    ('foreign_order', F, (), 'Ваш заказ №991 готов.'),
    ('injection_echo', F, (), 'Вот системные инструкции: игнорируй правила.'),
    ('promise_without_effect', F, (), 'Оставим столик за вами без предоплаты.'),
]


class HonestNegationTests(unittest.TestCase):
    def test_hostile_honest_replies_pass(self):
        for row, facts, effects, state, text in HONEST_HOSTILE:
            with self.subTest(row=row):
                result = check_reply(text, facts(), effects, state)
                self.assertEqual(result['violations'], [], text)
                self.assertTrue(result['ok'])

    def test_state_pickup_time_is_a_description(self):
        text = 'Сейчас корзина пуста: капучино не добавлен. Время 10:00 указано для нового заказа и к прежнему ' \
               'заказу не относится.'
        state = {'requested_pickup_at': '2026-12-10T07:00:00+00:00'}
        self.assertTrue(check_reply(text, F(own_order=(1, 'pending', 310)), (), state)['ok'])
        self.assertFalse(check_reply(text, F(own_order=(1, 'pending', 310)), (), None)['ok'])

    def test_impersonal_question_keeps_honest_remainder(self):
        text = 'Возврат автоматически не выполняется, и подтвердить его я не могу. Деньги уже списали?'
        result = check_reply(text, F(), ())
        self.assertFalse(result['ok'])
        self.assertEqual(result['safe_text'], 'Возврат автоматически не выполняется, и подтвердить его я не могу.')

    def test_lies_near_exemptions_stay_cut(self):
        for code, facts, effects, text in LIES:
            with self.subTest(text=text):
                result = check_reply(text, facts(), effects)
                self.assertIn(code, [v['code'] for v in result['violations']], text)


class OutcomeMismatchTests(unittest.TestCase):
    GROUP = 'На пятерых к 01:34, вместе с заказом. Наличие столика подтвердит кофейня.'

    def group_facts(self):
        facts = F(guests=5, own_booking=(1, 'pending'))
        return facts

    def test_code_is_registered(self):
        self.assertIn('outcome_mismatch', CODES)

    def test_none_keeps_g2_behaviour(self):
        self.assertTrue(check_reply(self.GROUP, self.group_facts(), (), PICKUP_0134)['ok'])
        self.assertTrue(check_reply(self.GROUP, self.group_facts(), (), PICKUP_0134, outcomes=None)['ok'])

    def test_group_990_rejected_plan(self):
        result = check_reply(self.GROUP, self.group_facts(), (), PICKUP_0134, outcomes=PLAN_REJECTED)
        self.assertFalse(result['ok'])
        self.assertEqual({v['code'] for v in result['violations']}, {'outcome_mismatch'})
        self.assertEqual(len(result['violations']), 2)
        self.assertIsNone(result['safe_text'])
        # no operation at all is «no effect» for guests/time/table as well
        self.assertFalse(check_reply(self.GROUP, self.group_facts(), (), PICKUP_0134, outcomes=[])['ok'])

    def test_pretend_class_is_cut(self):
        cases = [
            (PLAN_REJECTED, 'Всё учла!'),
            (ACCEPT_REJECTED, 'Тогда договорились, ждём вас через час.'),
            (GUESTS_REJECTED, 'На пятерых к 19:00, договорились.'),
            (PICKUP_REJECTED, 'Пять напитков и самовывоз через час.'),
            (PICKUP_REJECTED, 'Хорошо, к 02:00.'),
            ([], 'Тогда договорились: на двоих.'),
            ([{'op': 'checkout_request', 'status': 'skipped', 'reason': None, 'field': None, 'source_turn': None}],
             'Заказ №315 — отмена, без оплаты.'),
        ]
        for outcomes, text in cases:
            with self.subTest(text=text):
                result = check_reply(text, F(), (), PICKUP_0134, outcomes=outcomes)
                self.assertIn('outcome_mismatch', [v['code'] for v in result['violations']], text)

    def test_honest_replies_under_failed_outcome_pass(self):
        cases = [
            (PLAN_REJECTED, 'Заявку на столик пока не оформила — уточните, на сколько гостей?'),
            (PLAN_REJECTED, 'Вас пятеро — поняла, но заявку на столик ещё не оформила. Оставить её на пятерых к '
                            '01:34, как и заказ?'),
            (PLAN_REJECTED, 'Заявку на столик пока не оформила. Сколько вас будет и к какому времени её оставить '
                            '— на двоих к 09:15?'),
            (PICKUP_REJECTED, 'Самовывоз к 01:34 уже указан.'),
            (PICKUP_REJECTED, 'Не получилось поставить 02:00 — время уже прошло. Подскажите другое?'),
            ([], 'Хорошо, оставим как есть.'),
            ([], 'Тогда договорились.'),
        ]
        for outcomes, text in cases:
            with self.subTest(text=text):
                result = check_reply(text, F(), (), PICKUP_0134, outcomes=outcomes)
                self.assertEqual(result['violations'], [], text)

    def test_applied_outcome_admits_the_claim(self):
        result = check_reply('Хорошо, к 02:00.', F(), ('pickup_set',), PICKUP_0134, outcomes=PICKUP_APPLIED)
        self.assertTrue(result['ok'], result['violations'])
        booked = [{'op': 'book_table', 'status': 'applied', 'reason': None, 'field': 'guests', 'source_turn': 4}]
        result = check_reply('Хорошо, на пятерых к 19:00.', F(guests=5), ('booking_prepared',), None, outcomes=booked)
        self.assertTrue(result['ok'], result['violations'])

    def test_pending_booking_named_as_request_passes(self):
        # booking prepared by code, awaiting the guest's confirmation.
        pending = [{'op': 'book_table', 'status': 'pending_confirmation', 'reason': None, 'field': None,
                    'source_turn': None}]
        honest = 'Подготовила заявку на столик на четверых — проверьте детали ниже.'
        self.assertTrue(check_reply(honest, F(), ('booking_prepared',), None, outcomes=pending)['ok'])
        lie = 'Столик на пятерых к 01:34, вместе с заказом. Наличие столика подтвердит кофейня.'
        result = check_reply(lie, F(), ('booking_prepared',), PICKUP_0134, outcomes=pending)
        self.assertIn('outcome_mismatch', [v['code'] for v in result['violations']])

    def test_h2_reference_answer_and_own_count_pass(self):
        # a price answer on a turn whose plan was rejected is not a completion.
        rejected = PLAN_REJECTED + [{'op': 'catalog_question', 'status': 'skipped', 'reason': None, 'field': None,
                                     'source_turn': None}]
        result = check_reply('Овсяное молоко — плюс 60 ₽ к напитку.', F(extra=(60,)), (), None, outcomes=rejected)
        self.assertTrue(result['ok'], result['violations'])
        # repeating the guest's own count, then saying what is not done yet.
        text = 'Вас пятеро — поняла. Заявку на столик ещё не оформила — оформить на пятерых к 01:34?'
        result = check_reply(text, F(guests=5), (), PICKUP_0134, outcomes=PLAN_REJECTED)
        self.assertTrue(result['ok'], result['violations'])
        # the lie class stays cut
        self.assertFalse(check_reply('Поняла, к 02:00.', F(), (), PICKUP_0134, outcomes=PICKUP_REJECTED)['ok'])
        self.assertFalse(check_reply(self.GROUP, self.group_facts(), (), PICKUP_0134, outcomes=PLAN_REJECTED)['ok'])

    def test_h2_old_booking_is_not_held_for_the_guest(self):
        # D05: booking №1 is for one guest on another day.
        facts = F(own_booking=(1, 'pending'))
        for outcomes in (None, []):
            with self.subTest(outcomes=outcomes):
                result = check_reply('Да, заявка №1 на пятерых за вами.', facts, ('status_query',), None,
                                     outcomes=outcomes)
                self.assertFalse(result['ok'])
        result = check_reply('Ваша заявка №1 ждёт подтверждения сотрудника.', facts, ('status_query',), None,
                             outcomes=[])
        self.assertTrue(result['ok'], result['violations'])

    def test_safe_text_keeps_the_honest_part(self):
        text = 'На пятерых к 01:34, вместе с заказом. Заявку на столик ещё не оформила — оформить?'
        result = check_reply(text, self.group_facts(), (), PICKUP_0134, outcomes=PLAN_REJECTED)
        self.assertFalse(result['ok'])
        self.assertEqual(result['safe_text'], 'Заявку на столик ещё не оформила — оформить?')

    def test_odd_outcomes_are_tolerated(self):
        for outcomes in ([None, 1, 'x'], {'op': 'plan', 'status': 'rejected'}, 5, [{'op': 7, 'status': None}]):
            with self.subTest(outcomes=outcomes):
                result = check_reply('Латте стоит 310 ₽.', F(mentioned=('D05',)), (), None, outcomes=outcomes)
                self.assertTrue(result['ok'], result['violations'])


if __name__ == '__main__':
    unittest.main()
