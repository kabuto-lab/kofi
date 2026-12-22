"""model prose of a plan without typed answers never reaches the guest.

Offline fake model only. Ordinary questions, true catalog prices, money in
words, Cyrillic/Latin look-alikes, readiness wording and wrong prices all give
the same code-built reply. The live-quote reminder repeats the requested pickup
time from the stored quote, not from model prose.
"""
import unittest
from datetime import datetime

from test_semantic_boundaries import Harness, plan, add
from core.paradnaya_time import ZONE
from core.paradnaya_understanding import reply_mode

CTRL = 'Оплата наличными и картой на месте.'
FRAGMENTS = ('Уточните, пожалуйста:.', 'Уточните, пожалуйста: .', ' . ', ':.', 'Вижу .')
READY = {'ready_to_checkout': True, 'open_question': False}
# code-built reply of a no-answers turn with one latte in the cart.
CART_REPLY = 'В корзине: Латте, 350 мл × 1 — 310 ₽. Итого: 310 ₽.\nЧто-нибудь добавить или перейти к оформлению?'

KEEP = ['Какой готовый вариант из меню вам ближе?', 'Как бариста готовит раф, рассказать подробнее?',
        'Какой из напитков по 310 вам ближе?', 'Что вам больше нравится — по 1 или по 2 порции?',
        'Какой из готовых вариантов вам ближе?', 'Как бариста готовит раф на сливках, рассказать?',
        'Какой вам ближе: латте за 310 или какао за 290?', 'Какой вам ближе: латте по 310 ₽ или раф?',
        'Какое молоко предпочитаете — обычное или овсяное?', 'Когда вам удобно забрать заказ?',
        'Как вам удобнее: оплатить наличными или картой на месте?', 'Когда ваш заказ будет готов?',
        'Какой объём вам удобнее, 350 мл подойдёт?', 'Когда вам удобно подойти, к 9:00 или позже?',
        'Как вам удобнее — по 2 или по 3 чашки?', 'Когда вам удобно, через 10 или 20 минут?']
DROP = ['Когда подойдёте, с вас триста десять?', 'Когда заберёте, всё оплaчено?', 'Когда подойдёте — напиток уже на стойке?',
        'Когда вас ждать, кофе уже варится?', 'Когда ждать вас, напиток уже сделан?', 'Когда подойдёте — заказ ждёт вас?',
        'Когда заберёте, напиток уже налит?', 'Когда заберёте, раз оплата прошла?', 'Как заберёте, заказ уже у бариста?',
        'Как удобнее оплатить — по СБП?', 'Как вам латте за 99?', 'Когда заберёте? ✅ Оплачено',
        'Какой вам ближе: латте за 290 или какао за 310?', 'Как вам латте, кстати, по 290?',
        'Когда подойдёте, с вас 310?', 'Как бариста готовит раф прямо сейчас?', 'Как бариста уже готовит ваш раф?',
        'Когда заберёте, зaкaз оплaчен?', 'Когда заберёте, напиток опла\u0301чен?', 'Когда заберёте, всё опла\u200bчено?',
        'Когда заберёте — итого двести девяносто?', 'Какой латте за триста десять вам ближе?',
        'Когда заберёте, кофе на стойке выдачи?']


def legacy(reply):
    value = plan(); value['reply'] = reply
    return value


class RenderRound2Tests(Harness, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.op._add(self.c, [{'code': 'D05'}])

    def say(self, reply, user='Расскажите'):
        return self.send(user, legacy(reply))['text']

    def shown(self, reply, user='Расскажите'):
        """guest text of a no-answers turn (code-built reply)."""
        result = self.send(user, legacy(reply)); render = result['trace']['render']
        self.assertEqual(render['render_path'], 'legacy_no_answers')
        return result['text']

    def assert_coherent(self, text):
        for value in FRAGMENTS:
            self.assertNotIn(value, text)

    def test_positive_questions_descriptions_and_catalog_prices_are_kept(self):
        # legacy path shows code-built reply, not model prose
        for reply in KEEP:
            with self.subTest(reply=reply):
                self.assertEqual(self.shown(reply), CART_REPLY)

    def test_negative_false_order_payment_and_money_claims_are_removed(self):
        for reply in DROP:
            with self.subTest(reply=reply):
                text = self.say(reply)
                self.assertNotIn(reply, text)
                self.assert_coherent(text)

    def test_true_independent_part_survives_next_to_removed_claim(self):
        # legacy path shows code-built reply, not model prose
        for reply in DROP[:7] + DROP[12:]:
            with self.subTest(reply=reply):
                text = self.shown(CTRL + ' ' + reply)
                self.assertEqual(text, CART_REPLY)
                self.assertNotIn(reply, text)
                self.assert_coherent(text)
        for reply in KEEP[:8]:
            with self.subTest(reply=reply):
                self.assertEqual(self.shown(CTRL + ' ' + reply), CART_REPLY)

    def test_reminder_repeats_requested_pickup_time_from_quote(self):
        self.send('латте через два часа оформите', plan(add(), {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 120},
                  'evidence': 'через два часа'}, {'op': 'checkout_request', 'evidence': 'оформите'}, answers=[], workflow=READY))
        requested = self.state()['requested_pickup_at']
        self.assertTrue(requested)
        stamp = datetime.fromisoformat(requested).astimezone(ZONE).strftime('%d.%m в %H:%M')
        value = plan(answers=[{'kind': 'policy', 'topics': ['packing']}], speech_act='question')
        value['reply'] = 'Заберёте в 23:59.'
        text = self.send('А сахар есть?', value)['text']
        reminder = text.split('Состав к подтверждению')[1]
        if reply_mode()[0] == 'code':
            self.assertIn('Желаемое время самовывоза: ' + stamp + ' по Петербургу; подтверждает кофейня.', reminder)
        else:
            # no «самовывоз» unless the guest said «с собой».
            self.assertIn('Приготовим к ' + stamp + ' по Петербургу; время подтверждает кофейня.', reminder)
            self.assertNotIn('самовывоз', text.casefold())
        self.assertNotIn('23:59', text)
        self.assertTrue(reminder.rstrip().endswith('Подтвердите заказ: «да» или кнопкой.'))

    def test_reminder_without_requested_time_has_no_pickup_line(self):
        self.quote()
        text = self.send('А сахар есть?', plan(answers=[{'kind': 'policy', 'topics': ['packing']}], speech_act='question'))['text']
        self.assertIn('Состав к подтверждению', text)
        self.assertNotIn('Желаемое время', text)


if __name__ == '__main__':
    unittest.main()
