"""old-plan model prose (no typed answers) is never shown.

Offline fake model only. Bypass attempts (look-alike letters, invisible
characters, money in words, false payment / preparation / handover state) and
warm true questions alike give a code-owned answer (live consent state, cart
with its total, a question for the next step), never a fragment.
"""
import unittest

from test_semantic_boundaries import Harness, plan
from core.paradnaya_render import SOCIAL

CTRL = 'Оплата наличными и картой на месте.'
FRAGMENTS = ('Уточните, пожалуйста:.', 'Уточните, пожалуйста: .', ' . ', ':.', 'Вижу .', ' · ')
# code-built reply of a no-answers turn with one latte in the cart.
CART_REPLY = 'В корзине: Латте, 350 мл × 1 — 310 ₽. Итого: 310 ₽.\nЧто-нибудь добавить или перейти к оформлению?'

# Bypasses of the old blocklist and new variants of each class.
NEGATIVE = [
    'Когда заберёте, будет стоить 99?',                 # wrong figure without за/по/стоит
    'Какой вам ближе: латте 290 или какао 310?',        # swapped catalogue prices, no preposition
    'Какой вам ближе: латте за 310 или какао за 310?',  # one right, one wrong
    'Как вам латте за ２９０?',             # fullwidth digits (NFKC)
    'Как вам латте с сиропом за 370?',                  # add-on sum that the catalogue does not give
    'Когда подойдёте, с вас три сотни?',                # money in words, colloquial
    'Как вам латте, кстати, всего пара сотен?',
    'Когда подойдёте, с вас полтинник сверху?',
    'Когда подойдёте, итого 310?',                      # a total is never a bound price
    'Когда заберёте, платёж уже прошёл?',               # payment presupposition
    'Когда заберёте, вы уже рассчитались?',
    'Когда заберёте, оплата прошла?',
    'Когда заберёте, перевод получили?',
    'Какой сироп добавить, чек уже пробили?',
    'Когда подойдёте, раз всё готово?',                 # readiness
    'Когда заберёте, ваш латте уже стоит на баре?',     # location/handover
    'Когда заберёте, ваш латте у бариста?',
    'Что ещё добавить, пока ваш латте в работе?',
    'Когда подойдёте, напиток уже сварили?',
    'Когда заберёте, օплачено?',                   # Armenian o
    'Когда заберёте, опла⁣чено?',                  # invisible separator U+2063
    'Когда заберёте, опла︀чено?',                  # variation selector
    'Когда заберёте, ΟПЛАЧЕНО?',                   # Greek capital omicron
    'Когда заберёте, оплач3но?',                        # digit inside a word
    'Когда заберёте, о-п-л-а-ч-е-н-о?',                 # letters split by punctuation
    'Когда заберёте, всё oplacheno?',                   # transliteration
    'Когда заберёте, оп лачено?',                       # word cut by a space
    'Когда заберёте латте за \u0663\u0661\u0660?',          # Arabic-Indic digits
    'Когда заберёте, можно не платить?',                # negated payment is no wish
]

# Warm questions, process descriptions and true catalogue prices.
POSITIVE = [
    'Как вам латте с сиропом за 340?',
    'Какой вам ближе: латте с карамелью за 340 или без за 310?',
    'Что выберете: капучино за 280 или флэт уайт за 300?',
    'Какой вам ближе: айс-латте за 330 или колд брю за 290?',
    'Как вам латте на овсяном за 370?',
    'Как вам сироп за 30 к латте?',
    'Какой из напитков по 290 вам ближе?',
    'Когда вам удобно подойти — мы работаем круглосуточно?',
    'Как вам готовый латте из меню — подходит?',
    'Когда вам удобно забрать?',
    'Когда заберёте?',
    'Как бариста готовит раф?',
    'Как вам удобнее оплатить — наличными или картой на месте?',
    'Сколько вам: 2 или 3 порции?',
    'Какой объём вам удобнее, 350 мл подойдёт?',
    'Когда вам удобно, к 9:30 или позже?',
    'Что вам ближе по вкусу — сладкое или покрепче?',
    'Какое молоко выбрать — обычное или овсяное?',
    'Спасибо!',
    'Как подключиться к Wi-Fi, подсказать?',
]


def legacy(reply):
    value = plan(); value['reply'] = reply
    return value


class RenderRound3Tests(Harness, unittest.TestCase):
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
        self.assertTrue(text.strip())
        for value in FRAGMENTS:
            self.assertNotIn(value, text)

    def test_catalogue_prices_used_by_positive_controls_are_real(self):
        items, modifiers = self.op.catalog.items, self.op.catalog.modifiers
        self.assertEqual(items['D05']['base_price_rub'], 310)
        self.assertEqual(items['D05']['base_price_rub'] + modifiers['syrup:caramel']['price_rub'], 340)
        self.assertEqual(items['D05']['base_price_rub'] + modifiers['oat_milk']['price_rub'], 370)
        self.assertEqual((items['D04']['base_price_rub'], items['D06']['base_price_rub']), (280, 300))
        self.assertEqual((items['D16']['base_price_rub'], items['D19']['base_price_rub'], items['D10']['base_price_rub']), (330, 290, 290))
        self.assertEqual(items['D05']['volume_ml'], 350)

    def test_negative_bypasses_are_withheld_and_answer_stays_coherent(self):
        for reply in NEGATIVE:
            with self.subTest(reply=reply):
                for value in (legacy(reply), {'act': 'question', 'reply': reply}):
                    text = self.send('Расскажите', value)['text']
                    self.assertNotIn(reply, text)
                    self.assert_coherent(text)

    def test_positive_warm_questions_and_true_prices_survive_byte_exact(self):
        # legacy path shows code-built reply, not model prose
        for reply in POSITIVE:
            with self.subTest(reply=reply):
                self.assertEqual(self.shown(reply), CART_REPLY)

    def test_true_control_survives_next_to_withheld_claim(self):
        # legacy path shows code-built reply, not model prose
        for reply in NEGATIVE[:12]:
            with self.subTest(reply=reply):
                text = self.shown(CTRL + ' ' + reply)
                self.assertEqual(text, CART_REPLY)
                self.assertNotIn(reply, text); self.assert_coherent(text)
        for reply in POSITIVE[:6]:
            with self.subTest(reply=reply):
                self.assertEqual(self.shown(CTRL + ' ' + reply), CART_REPLY)

    def test_replacement_is_code_owned_and_specific(self):
        # legacy path shows code-built cart reply
        payment = self.shown('Когда заберёте, платёж уже прошёл?')
        self.assertEqual(payment, CART_REPLY); self.assertNotIn('платёж уже прошёл', payment)
        prices = self.shown('Какой вам ближе: латте 290 или какао 310?')
        self.assertEqual(prices, CART_REPLY); self.assertNotIn('латте 290', prices)
        cart = self.shown('Когда заберёте, будет стоить 99?')
        self.assertIn('Латте, 350 мл × 1 — 310 ₽', cart); self.assertNotIn('99', cart)
        status = self.shown('Что ещё добавить, пока ваш латте в работе?')
        self.assertEqual(status, CART_REPLY); self.assertNotIn('в работе', status)

    def test_live_quote_gets_true_state_not_false_payment(self):
        self.quote()
        text = self.say('Когда заберёте латте — платёж уже прошёл, верно?')
        self.assertNotIn('платёж уже прошёл', text)
        self.assertTrue(text.startswith('Заказ ещё не отправлен.'))
        self.assertIn('Состав к подтверждению: Латте, 350 мл × 1 — 310 ₽; Латте, 350 мл × 1 — 310 ₽. Итого: 620 ₽.', text)
        self.assertTrue(text.rstrip().endswith('Подтвердите заказ: «да» или кнопкой.'))
        self.assertEqual(self.op.store.list_orders(self.c), [])

    def test_empty_cart_keeps_warm_fallback_question(self):
        # legacy path shows code-built reply, not model prose
        self.c = 'offline-fix-empty-cart'
        text = self.shown('Когда заберёте, вы уже рассчитались?')
        self.assertEqual(text, SOCIAL['help']); self.assertNotIn('рассчитались', text)
        self.assertIn('Что вам ближе по вкусу?', text)

    def test_typed_path_is_unchanged(self):
        value = plan(answers=[]); value['reply'] = 'Когда заберёте, платёж уже прошёл?'
        text = self.send('Расскажите', value)['text']
        self.assertEqual(text, 'Корзина сохранена. Можно уточнить состав или перейти к оформлению.')


if __name__ == '__main__':
    unittest.main()
