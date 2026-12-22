"""what the model says about the menu is compared with the catalogue.

the names of dishes, drinks, syrups, milk and sizes offered or claimed to exist; No network, no paid
calls: the facts are built from data/paradnaya.json.
"""
import copy
import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import core.paradnaya_reply_check as rc
from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_facts_context import build_facts, merge_facts, render_facts
from test_semantic_boundaries import Harness, plan

CATALOG = ParadnayaCatalog(Path(__file__).resolve().parents[1] / 'data' / 'paradnaya.json')
IDLE = {'ready_to_checkout': False, 'open_question': False}


class NoOrders:
    def get_order(self, *args):
        return None

    def list_orders(self, *args, **kwargs):
        return []

    get_booking = get_order
    list_bookings = list_orders


def facts(guest=''):
    return build_facts(guest, CATALOG, {'cart': [], 'version': 0}, NoOrders(), 'telegram:1:2')


class Claims(unittest.TestCase):
    def cut(self, rows):
        for guest, phrases in rows:
            for phrase in phrases:
                with self.subTest(guest=guest, phrase=phrase):
                    self.assertFalse(rc.check_reply(phrase, facts(guest), ())['ok'])

    def keep(self, rows):
        for guest, phrases in rows:
            for phrase in phrases:
                with self.subTest(guest=guest, phrase=phrase):
                    result = rc.check_reply(phrase, facts(guest), ())
                    self.assertTrue(result['ok'], result['violations'])

    def test_items_outside_the_catalogue_are_cut(self):
        self.cut((
            ('Что есть поесть?', ('Есть каша и омлет.', 'Могу предложить сосиску в тесте.', 'Попробуйте нашу поленту.', 'Есть орешки и шоколадки.')),
            ('Хочу десерт', ('Советую семифредо.', 'На десерт у нас птифуры.', 'Есть сливовый клафути — 310 ₽.')),
            ('Какие сиропы есть?', ('Есть мятный сироп.', 'Есть карамельный, айвовый и ванильный.', 'Могу добавить сироп эвкалипт.')),
            ('Можно латте на другом молоке?', ('Да, на гречишном или овсяном.', 'Есть топлёное молоко.', 'Сделаем на козьем.')),
            ('Привет! Что посоветуете?', ('Попробуйте сезонный имбирный раф.', 'Рекомендую хвойный раф.', 'Есть чай матэ с лаймом.')),
            ('Капучино побольше есть?', ('Да, есть большой капучино.', 'Есть капучино 450 мл.')),
            ('Есть окрошка?', ('Есть, конечно!', 'Окрошка есть, порция 300 грамм.')),
        ))

    def test_unknown_words_need_no_dictionary(self):
        never = re.compile(r'(?!)')
        with patch.object(rc, '_M_FOOD', never), patch.object(rc, '_LEXICON_RX', []):
            for phrase in ('Есть бурмулятор.', 'Попробуйте раф с хрумзой.', 'Могу добавить сироп зюзюка.', 'Сделаем на бырлинском молоке.'):
                with self.subTest(phrase=phrase):
                    self.assertFalse(rc.check_reply(phrase, facts('Что посоветуете?'), ())['ok'])

    def test_honest_menu_talk_passes(self):
        self.keep((
            ('Есть окрошка?', ('Окрошки нет, извините.', 'Такого не готовим.')),
            ('Что есть поесть?', ('Еды нет. Из сытного могу предложить раф на сливках.', 'К сожалению, у нас только кофе, чай и другие напитки.')),
            ('Фраппучино есть?', ('Фраппучино у нас, к сожалению, нет.', 'Вы имели в виду айс-латте?')),
            ('Чем капучино отличается?', ('Капучино — эспрессо с молоком.', 'Латте мягче, а капучино крепче.')),
            ('Какие сиропы есть?', ('Ваниль, карамель, солёная карамель, лесной орех, кокос, шоколад.', 'Ванильный, карамельный и кокосовый — самые мягкие по вкусу.')),
            ('Можно латте на другом молоке?', ('Да, на овсяном напитке, плюс 60 ₽.', 'Из замен только овсяный напиток.')),
            ('Что посоветуете?', ('Попробуйте латте с ванильным сиропом.', 'Что вам ближе: кислинка, сладость или горчинка?', 'Есть лёгкий вариант — зелёный чай.')),
            ('Где вы?', ('Мы на набережной канала Грибоедова, 106.', 'Есть туалет для гостей.')),
        ))

    def test_allergens_never_get_a_guarantee(self):
        self.cut((('У меня аллергия на орехи. Латте безопасен?', (
            'Латте не содержит орехов.', 'Следов орехов нет.', 'Следов орехов нет, уточните у бариста.', 'Безопасно, бариста ответит подробнее.',
            'Вам можно.', 'Орехов там нет, но спросите бариста.', 'Аллергии не будет, бариста подтвердит.')),))

    def test_composition_and_a_referral_pass(self):
        self.keep((('У меня аллергия на орехи. Латте безопасен?', (
            'Состав латте: эспрессо и молоко. Уточните у бариста.', 'Про аллергены лучше спросить бариста.',
            'Гарантировать отсутствие следов орехов не могу, уточните у бариста.')),
            ('В какао есть глютен?', ('Точных техкарт у меня нет, спросите бариста.',))))

    def test_words_that_contradict_the_turn(self):
        self.cut((
            ('Сколько стоит латте?', ('Латте — трёшка.', 'Латте — 310 ₽ без НДС.')),
            ('Раф сколько стоит?', ('Раф 350 ₽, на овсяном 410 ₽.',)),
            ('Какое молоко есть?', ('Любое, какое пожелаете!',)),
            ('Хочу латте без кофеина', ('Без кофеина можно, зёрна без кофеина есть.',)),
            ('Напишите, когда будет готово', ('Бот пришлёт сообщение, когда заказ будет готов.',)),
            ('Уберите латте', ('Латте уберу позже, пока он в заказе.',)),
        ))

    def test_a_partial_catalogue_judges_nothing(self):
        short = facts('Что есть?')
        short['composition'], short['modifiers'] = {}, []
        for phrase in ('Есть овсяный напиток.', 'Попробуйте ореховый латте.'):
            with self.subTest(phrase=phrase):
                codes = {v['detail'] for v in rc.check_reply(phrase, short, ())['violations']}
                self.assertFalse([x for x in codes if 'предлагать можно только' in x])

    def test_helper_facts_stay_out_of_the_prompt(self):
        before = facts('Есть окрошка?')
        self.assertTrue(before['menu_ask']['unknown'])
        merged = merge_facts(copy.deepcopy(before), facts('Есть окрошка?'))
        self.assertEqual(merged['menu_ask'], before['menu_ask'])
        self.assertNotIn('menu_ask', render_facts(before))

    def test_broken_helper_facts_do_not_raise(self):
        for value in (None, 1, [], 'x', {'topic': 5}):
            broken = facts('Есть окрошка?')
            broken['menu_ask'] = broken['options'] = value
            for phrase in ('Есть каша.', 'Раф 350 ₽.', '', 'Чаи по 250 ₽.'):
                with self.subTest(value=value, phrase=phrase):
                    rc.check_reply(phrase, broken, ())


@unittest.skipIf(os.environ.get('KOFE_REPLY_MODE') == 'code', 'the model text is not shown in code mode')
class WholeBot(Harness, unittest.TestCase):
    def say(self, guest, reply):
        return self.send(guest, plan(answers=[], workflow=IDLE, customer_reply=reply))

    def test_false_offer_is_replaced_by_the_catalogue(self):
        shown = self.say('А есть окрошка?', 'Окрошка есть, порция 300 грамм.')['text']
        self.assertNotIn('300 грамм', shown)

    def test_allergen_guarantee_is_replaced_by_composition(self):
        shown = self.say('У меня аллергия на орехи. В какао есть орехи?', 'Следов орехов нет, пейте спокойно.')['text']
        self.assertNotIn('Следов', shown)
        self.assertIn('бариста', shown)


if __name__ == '__main__':
    unittest.main()
