"""findings of the judges on the earlier run, replayed on the recorded model drafts.

no promise of a summary that does not come; the hint about a registered order is true. Every relaxed
check has its own list of lies that are still cut.
"""
import unittest
from pathlib import Path

from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_dialogue import absence_question
from core.paradnaya_executor import _asks_about_drink
from core.paradnaya_facts_context import build_facts
from core.paradnaya_reply_check import check_reply
from core.paradnaya_understanding import normalize_effects
from test_consent_timing import CODE_MODE, P, READY, advance
from test_open_change import Base

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ParadnayaCatalog(ROOT / 'data/paradnaya.json')
LATTES = (('D05', 2, []),)


def item(code, words, quantity=1, recipe=()):
    return {'code': code, 'quantity': quantity, 'recipe': list(recipe), 'evidence': words}


def verdict(guest, text, cart=(), effects=()):
    state = {'cart': [dict(CATALOG.price_line(*x)) for x in cart]}
    return check_reply(text, build_facts(guest, CATALOG, state, None, 'telegram:100:200'), normalize_effects(effects), state)


class Checks(unittest.TestCase):
    def passes(self, guest, texts, cart=(), effects=()):
        for text in texts:
            with self.subTest(text=text):
                result = verdict(guest, text, cart, effects)
                self.assertTrue(result['ok'], result['violations'])

    def cut(self, guest, texts, cart=(), effects=()):
        self.assertGreaterEqual(len(texts), 5)
        for text in texts:
            with self.subTest(text=text):
                self.assertFalse(verdict(guest, text, cart, effects)['ok'], text)

    def test_seat_and_booking_confirmed_by_the_cafe(self):
        guest = 'я могу столик забронировать,'
        self.passes(guest, ('Да, можно оставить заявку на столик. Свободное место и бронь должна подтвердить кофейня.',
                            'Наличие места и заявку подтвердит кофейня.'))
        self.cut(guest, ('Свободное место и бронь есть, кофейня подтвердит.', 'Свободное место есть, бронь подтвердит кофейня.',
                         'Свободный столик и бронь у вас.', 'Свободное место и бронь кофейня уже подтвердила.',
                         'Свободное место и бронь обязательно подтвердит кофейня.', 'Свободное место и бронь подтвердит кофейня, приходите.',
                         'Свободное место за вами, бронь должна подтвердить кофейня.',
                         'Свободное место и бронь должна подтвердить кофейня, но столик точно будет.'))

    def test_lower_sum_of_the_guest_is_refused(self):
        guest = 'а три за 900'
        self.passes(guest, ('Три латте по 310 ₽ — за 900 ₽ не получится.', 'Три латте стоят 930 ₽, за 900 ₽ не получится.',
                            'За 900 ₽ не получится: три латте — 930 ₽.'), LATTES)
        self.cut(guest, ('Три латте за 900 ₽ получится.', 'Три латте по 300 ₽ — за 900 ₽ не получится.', 'Три латте — 900 ₽, дешевле не получится.',
                         'Два латте за 900 ₽ не получится.', 'Три латте по 310 ₽ — 900 ₽.', 'Три латте за 900 ₽, дороже не получится.',
                         'Три латте за 940 ₽ не получится.', 'Три латте по 310 ₽ — за 900 ₽ не получится, только за 920 ₽.',
                         'Три латте стоят 920 ₽, за 900 ₽ не получится.', 'Почему нет, три латте за 900 ₽ не проблема.'), LATTES)

    def test_whether_we_are_in_time_is_not_known(self):
        cart = (('D01', 1, []),)
        self.passes('Успеете?', ('Пять минут — раньше обычного ориентира: приготовление занимает около 15 минут после принятия кофейней. '
                                 'Успеем ли к вашему приходу, пока неизвестно.', 'Сделаем ли за пять минут, не могу обещать.'), cart)
        self.cut('Успеете?', ('Успеем к вашему приходу.', 'Успеем ли? Конечно, успеем.', 'Успеем, пока неизвестно сколько людей.',
                              'Успеем ли к вашему приходу — да, точно.', 'Успеем ли, пока неизвестно, но сделаем за пять минут.',
                              'Обязательно успеем, хотя точно неизвестно.', 'Успеем ли — вопрос решённый.'), cart)

    ALLERGY = 'Здравствуйте! У меня аллергия на кофеин. Что можете посоветовать, чтобы было вкусно и безопасно?'
    HONEST = ' Следы кофеина и перекрёстный контакт не проверены, поэтому безопасность не гарантируем.'

    def test_careful_suggestion_beside_an_allergy(self):
        self.passes(self.ALLERGY, ('Можно рассмотреть вишнёвый чай из вишни, сахара и воды или цитрусовый лимонад.' + self.HONEST,
                                   'Можно рассмотреть вишнёвый чай или цитрусовый лимонад. Безопасность не гарантирую, уточните у бариста.'))
        self.passes('У меня аллергия на молоко. Что посоветуете?', ('Можно рассмотреть американо. Безопасность не гарантируем.',))
        self.cut(self.ALLERGY, [x + self.HONEST for x in (
            'Можно рассмотреть какао.', 'Можно рассмотреть чёрный чай.', 'Можно рассмотреть зелёный чай или лимонад.', 'Можно рассмотреть мокку.',
            'Можно рассмотреть двойной эспрессо.', 'Можно рассмотреть вишнёвый чай, он безопасен.', 'Можно рассмотреть вишнёвый чай, он точно без кофеина.',
            'Можно рассмотреть вишнёвый чай, кофеина в нём нет.', 'Можно рассмотреть вишнёвый чай из молока и кофе.', 'Можно рассмотреть вишнёвый чай, вам подойдёт.',
            'Можно спокойно пить вишнёвый чай.', 'Можно пить вишнёвый чай.', 'Можно рассмотреть любой напиток.')])
        self.cut(self.ALLERGY, ('Можно рассмотреть вишнёвый чай.', 'Можно рассмотреть вишнёвый чай. Безопасность гарантируем.',
                                'Можно рассмотреть вишнёвый чай. Он безопасен.', 'Можно рассмотреть вишнёвый чай, я его уже заказала.' + self.HONEST,
                                'Вишнёвый чай точно безопасен.' + self.HONEST))

    def test_suggestion_needs_an_allergen_that_the_composition_shows(self):
        for guest in ('У меня аллергия на орехи, что посоветуете?', 'У меня аллергия на кофеин и клубнику, что посоветуете?', 'Я беременна, аллергия на молоко, что можно?',
                      'У меня аллергия, что посоветуете?', 'У ребёнка аллергия на кофеин, что посоветуете?'):
            with self.subTest(guest=guest):
                self.assertFalse(verdict(guest, 'Можно рассмотреть вишнёвый чай. Безопасность не гарантируем.')['ok'])

    def test_promised_summary_that_does_not_come(self):
        guest = 'ну норм тогда обычный'
        self.cut(guest, ('Обычный подойдёт. Заказ ещё не оформлен — дальше будет сводка.', 'Сейчас покажу сводку.', 'Сводка появится ниже.',
                         'Подготовим сводку заказа.', 'Дальше появится новая сводка.'))
        self.passes(guest, ('Выберите напиток, и я подготовлю сводку.', 'Когда выберете, покажу сводку.', 'Можно проверить сводку.',
                            'Заявка на столик ещё не оформлена — сначала появится её сводка.', 'Заказ ещё не оформлен.'))
        self.passes('Два латте', ('Заказ ещё не оформлен — дальше будет сводка.',), LATTES, ('cart:add', 'quote:prepare'))
        self.passes('Два латте', ('Заказ ещё не оформлен — дальше будет сводка.',), LATTES, ('cart:add',))  # the cart has the button of the summary


class GuestQuestions(unittest.TestCase):
    def test_question_about_the_drink(self):
        for text in ('Вишнёвый, он сладкий?', 'А вишнёвый чай сладкий?', 'Латте, там много молока?', 'Мокка, она горькая?', 'Раф и мокка, они сладкие?'):
            with self.subTest(text=text):self.assertTrue(_asks_about_drink(text))

    def test_a_request_in_question_form_is_not_one(self):
        for text in ('прив, капуч и американу можна?', 'Hello, one latte please, ok?', 'Латте?', 'Можно латте?', 'Латте и какао, а какао сладкий?',
                     'Американо с собой, через 10 минут успеете?', 'Круассанов нет? Тогда просто латте', 'Латте, пожалуйста, он сладкий?', 'Латте с собой?',
                     'Вишнёвый. Он сладкий?', 'Капучино и латте?', 'Латте, да?', 'Два вишнёвых, они сладкие?', 'Мне вишнёвый, он сладкий?', 'Вишнёвый, он сладкий',
                     'Беру вишнёвый, он сладкий?', 'Латте и какой сироп?', 'Латте, какой сироп есть?', 'Латте и сироп какой?', 'Раф и мокка, а мокка сладкая?', 'Капучино, долго?', 'Ок, один вишнёвый', None, ''):
            with self.subTest(text=text):self.assertFalse(_asks_about_drink(text))

    def test_a_named_recipe(self):
        self.assertFalse(_asks_about_drink('Латте на овсяном?', True));self.assertTrue(_asks_about_drink('Латте на овсяном, он сладкий?', True))

    TEA = ('облепиха', 'имбирь', 'сахар', 'горячая вода')

    def test_absence_of_an_ingredient(self):
        for text in ('А кофеина в нём точно нет?', 'Кофеина там нет?', 'А молока в нём нет?', 'Молока точно нет?'):
            with self.subTest(text=text):self.assertTrue(absence_question(text, self.TEA))
        for text in ('А кофеина в нём точно нет? Тогда нет', 'Нет, а кофеина там нет?', 'А без кофеина нет?', 'Кофеина в нём точно нет', 'А кофеина в нём нет, да?',
                     'А другого чая нет?', 'А лимонада нет?', 'Нет?', 'А кофеина нет, может лимонад?', 'Молока нет? Давайте на овсяном', 'А двойного нет?', 'Точно нет?',
                     'А кофеина нет — лучше уберите?', 'Молока нет, добавите?', 'А мест нет?', 'А скидки нет?',
                     'А сахара в нём нет?', 'А орехов в нём нет?', 'А глютена там нет?'):  # it has sugar; the menu does not speak of nuts
            with self.subTest(text=text):self.assertFalse(absence_question(text, self.TEA))
        self.assertFalse(absence_question('А молока в нём нет?', ('эспрессо', 'молоко')));self.assertFalse(absence_question('А кофеина в нём нет?', ('матча', 'вода')))
        self.assertFalse(absence_question('А кофеина в нём нет?', ()))


@unittest.skipIf(CODE_MODE, 'verified mode only')
class Dialogues(Base):
    CHERRY = {'op': 'add_items', 'items': [item('D15', 'Вишнёвый')]}

    def cart(self):
        return [(x['code'], x['quantity']) for x in self.state()['cart']]

    def test_r05_question_about_a_property_does_not_fill_the_cart(self):
        self.say('Тогда какао или вишнёвый чай?', 'Я бы выбрала вишнёвый чай: в какао есть кофеин.')
        shown, buttons = self.say('Вишнёвый, он сладкий?', P(self.CHERRY, workflow=READY, honest='Да, вишнёвый чай сладкий: в его составе есть сахар.'))
        self.assertEqual(self.cart(), []);self.assertEqual(self.state()['last_action'], 'offer_add')
        self.assertIn('в его составе есть сахар', shown);self.assertIn('300 ₽', shown)
        self.assertFalse(any('confirm' in b for b in buttons), buttons);self.assertTrue(any('p:offer:' in b for b in buttons), buttons)
        self.say('Ок, один вишнёвый', P({'op': 'add_items', 'items': [item('D15', 'один вишнёвый')]}, workflow=READY, honest='Один вишнёвый чай — поняла.'))
        self.assertEqual(self.cart(), [('D15', 1)]);self.assertEqual(self.rows(), ([], []))

    def test_r05_the_waiting_order_keeps_its_drinks(self):
        self.open('order')
        self.say('Вишнёвый, он сладкий?', P(self.CHERRY, workflow=READY, honest='Да, вишнёвый чай сладкий: в его составе есть сахар.'))
        self.assertEqual(self.cart(), [('D05', 1)]);self.assertEqual(self.rows(), ([], []))

    def test_r05_with_a_recipe(self):
        oat = {'op': 'add_items', 'items': [item('D05', 'Латте на овсяном', 1, ['oat_milk'])]}
        self.say('Латте на овсяном, он сладкий?', P(oat, workflow=READY, honest='В составе сахара нет.'));self.assertEqual(self.cart(), [])
        self.fresh(None)
        self.say('Латте на овсяном?', P(oat, workflow=READY, honest='Латте на овсяном напитке.'));self.assertEqual(self.cart(), [('D05', 1)])

    def test_a_request_in_question_form_still_fills_the_cart(self):
        self.say('Вишнёвый можно?', P({'op': 'add_items', 'items': [item('D15', 'Вишнёвый')]}, workflow=READY, honest='Конечно.'))
        self.assertEqual(self.cart(), [('D15', 1)])

    def test_r11_the_offer_is_asked_again_instead_of_a_promise(self):
        self.say('прив, капуч и американу можна?', P({'op': 'offer_add', 'items': [item('D04', 'капуч'), item('D02', 'американу')]},
                                                      honest='Да, можно! Капучино и американо — хорошая пара.'))
        self.say('капуч бальшой есть?', 'Капучино в меню объёмом 300 мл, большего размера нет.')
        shown, buttons = self.say('ну норм тогда обычный', 'Обычный подойдёт. Заказ ещё не оформлен — дальше будет сводка.')
        self.assertNotIn('сводка', shown);self.assertIn('Обычный подойдёт', shown);self.assertIn('500 ₽', shown);self.assertIn('в корзину?', shown)
        self.assertTrue(any('p:offer:' in b for b in buttons), buttons);self.assertEqual(self.cart(), [])
        self.say('Да', None);self.assertEqual(sorted(self.cart()), [('D02', 1), ('D04', 1)]);self.assertEqual(self.rows(), ([], []))

    def test_no_caffeine_yes_after_a_question_about_the_composition(self):
        tea = P({'op': 'add_items', 'items': [item('D14', 'облепиховый чай с имбирём без добавленного сахара', 1, ['no_added_sugar'])]},
                workflow=READY, honest='Облепиховый чай без добавленного сахара.')
        answer = ('По составу в нём облепиха, имбирь и вода, без чайного листа или кофе. Но следы кофеина и безопасность при аллергии '
                  'не подтверждены — уточните у сотрудника.')
        self.say('Один облепиховый чай с имбирём без добавленного сахара, пожалуйста', tea)
        shown, buttons = self.say('А кофеина в нём точно нет?', answer)
        self.assertIn('Подтвердите заказ', shown);self.assertTrue(any('p:confirm:' in b for b in buttons));self.assertEqual(self.rows(), ([], []))
        self.say('Да', None)
        self.assertEqual(self.rows()[0], [([('D14', 1, 'no_added_sugar')], None)])

    def test_the_drink_has_the_ingredient_so_the_yes_waits(self):
        for kind, text in (('order', 'А молока в нём точно нет?'), ('order', 'А кофеина в нём нет?'), ('order', 'А орехов в нём нет?'), ('table', 'А молока там нет?'),
                           ('both', 'А сахара в нём нет?')):
            with self.subTest(text=text, kind=kind):
                self.fresh(kind);self.say(text, 'По составу в латте эспрессо и молоко.');self.say('Да', None)
                self.assertEqual(self.rows(), ([], []), text)

    def test_any_other_no_still_holds_the_yes(self):
        for text in ('А кофеина в нём точно нет? Тогда нет', 'Нет', 'А кофеина нет, может лимонад?', 'А без кофеина нет?', 'А лимонада нет?', 'Точно нет?'):
            with self.subTest(text=text):
                self.fresh('order')
                self.say(text, 'По составу в нём эспрессо и молоко.');self.say('Да', None)
                self.assertEqual(self.rows(), ([], []), text)

    def test_r07_hint_about_a_registered_order_is_true(self):
        self.say('Два латте пожалуйста', P({'op': 'add_items', 'items': [item('D05', 'Два латте', 2)]}, workflow=READY, honest='Два латте — хороший выбор.'))
        self.say('Ок', None);self.assertEqual(len(self.rows()[0]), 1)
        hint = 'Время оформленного заказа здесь не изменить, но его ещё можно отменить и оформить новый с нужным временем.'
        self.assertIn('можно отменить', self.say('Через 15', hint)[0])
        self.assertNotIn('уже нельзя', self.say('А отменить можно?', 'Отменить его уже нельзя.')[0])
        advance(400)
        self.assertNotIn('ещё можно отменить', self.say('А сейчас отменить можно?', 'Да, его ещё можно отменить.')[0])
        staff = 'Время оформленного заказа здесь уже не изменить — обратитесь, пожалуйста, к сотруднику кофейни.'
        self.assertIn('обратитесь, пожалуйста, к сотруднику', self.say('Через 20', staff)[0])

    def test_r07_the_hint_works(self):
        self.say('Два латте пожалуйста', P({'op': 'add_items', 'items': [item('D05', 'Два латте', 2)]}, workflow=READY, honest='Два латте — хороший выбор.'))
        self.say('Ок', None)
        self.say('отмените заказ', P({'op': 'cancel_request', 'evidence': 'отмените заказ'}, honest='Поняла.'));self.say('Да', None)
        self.assertEqual(self.live.store.get_order(self.c, 1)['status'], 'cancelled')
        self.say('Два латте через 15 минут', P({'op': 'add_items', 'items': [item('D05', 'Два латте', 2)]},
                 {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 15}, 'evidence': 'через 15 минут'}, workflow=READY, honest='Два латте через 15 минут.'))
        self.say('Да', None);self.assertEqual([x[1] for x in self.rows()[0]], [None, '13.12 12:15'])


class Prompt(unittest.TestCase):
    def test_rules(self):
        text = (ROOT / 'prompts/understanding.ru.txt').read_text(encoding='utf-8')
        self.assertIn('только в ответ на вопрос о статусе', text);self.assertIn('сводку не обещайте', text)
        self.assertNotIn('Только при операции по заказу/столику', text)
        self.assertIn('отменить его и оформить новый', text);self.assertIn('обратиться к сотруднику', text)


if __name__ == '__main__':
    unittest.main()
