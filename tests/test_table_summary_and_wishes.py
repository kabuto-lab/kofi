"""what both judges of the real earlier run marked (five_table, good, indecisive).

The table summary is shown once the guests and the time are known, even while the
drinks are still being chosen; «заявки нет» is not repeated in every reply, but is
said in the order summary and under the registered order; a wish before the cart gets
one answer with one question; «нет, лучше вишнёвый» over a cherry tea alone is a
repetition. A registration still needs its own «Да». KOFE_REPLY_MODE=code is unchanged.
"""
import unittest

from core.paradnaya_dialogue import same_choice
from test_consent_timing import CODE_MODE, P, READY, add, checkout
from test_open_change import Base, said

OPEN = {'ready_to_checkout': False, 'open_question': True}
DRINK = [{'kind': 'clarify', 'slot': 'drink'}]
LINE = 'Ещё не оформлено: заявка на столик'
ABSENT = 'Заявка на столик ещё не оформлена'


def book(reply, guests='пятеро', time='через час', **extra):
    value = {'act': 'book_table', 'reply': 'Ок.', 'customer_reply': reply, **extra}
    if guests:value.update(guests=5, guests_evidence=guests)
    if time:value['time'] = {'kind': 'table', 'text': time, 'value': {'kind': 'relative', 'minutes': 60}}
    return value


def wish(text, reply):
    return {'act': 'notes', 'reply': 'Ок.', 'notes': {'text': text, 'target': 'cart', 'evidence': text}, 'customer_reply': reply}


class Pure(unittest.TestCase):
    def test_same_choice(self):
        one = {'order': 'Состав к подтверждению: Вишнёвый чай, 350 мл × 1 — 300 ₽. Итого: 300 ₽.'}
        two = {'order': 'Состав к подтверждению: Вишнёвый чай, 350 мл × 1 — 300 ₽; Латте, 350 мл × 1 — 310 ₽. Итого: 610 ₽.'}
        for text in ('угу, а может... нет, лучше вишнёвый', 'Нет, лучше вишнёвый чай', 'Ладно, пусть вишнёвый'):
            self.assertTrue(same_choice(text, one), text)
            self.assertFalse(same_choice(text, two), text)
            for other in ('Вишнёвый чай, 350 мл × 2 — 600 ₽. Итого: 600 ₽.', 'Вишнёвый чай, 350 мл (теплее) × 1 — 300 ₽. Итого: 300 ₽.'):
                self.assertFalse(same_choice(text, {'order': 'Состав к подтверждению: ' + other}), text)
            self.assertFalse(same_choice(text, {**one, 'table': 'Заявка на столик: 2 гостя'}), text)
        for text in ('нет', 'нет, лучше потом', 'нет, не вишнёвый', 'лучше два вишнёвых', 'нет, вишнёвый не надо', 'лучше вишнёвый и латте', 'лучше чёрный чай',
                     'нет, лучше вишнёвый с сиропом', 'нет, вишнёвый отмените', 'может, ещё вишнёвый', 'лучше вишнёвый к 19:00', 'нет, лучше вишнёвый раф', 'лучше подумаю'):
            self.assertFalse(same_choice(text, one), text)


@unittest.skipIf(CODE_MODE, 'verified mode only')
class Table(Base):
    def test_both_facts_show_the_request_beside_the_drinks(self):
        self.say('Привет! Нас пятеро, хотим зайти через час', 'Привет!')
        text, buttons = self.say('Мы пятеро, хотели бы 5 разных напитков к приходу через час, а ещё столик оставить',
                                 book('Какие пять разных напитков выберете?', answers=DRINK, workflow=OPEN))[:2]
        self.assertIn('Заявка на столик: 5 гостей, 13.12 в 13:00', text);self.assertNotIn('уточним детали', text)
        self.assertEqual(text.count('?') + text.count('«да» или'), 1, text);self.assertTrue(any('bookconfirm:' in b for b in buttons))
        shown = self.say('Да')[0];self.assertIn('5 гостей', shown);self.assertEqual(self.rows(), ([], []))
        self.say('Да');self.assertEqual(self.rows(), ([], [(5, '13.12 13:00')]))

    def test_yes_to_a_drink_question_does_not_send_the_table(self):
        self.say('Нас пятеро, придём через час, столик и напитки', book('Хотите айс-латте?', answers=DRINK, workflow=OPEN))
        self.say('Да');self.assertEqual(self.rows(), ([], []))

    def test_the_facts_of_an_earlier_message(self):
        self.say('Нас пятеро, хотим зайти через час', 'Ждём вас!')
        self.assertIn('Заявка на столик: 5 гостей, 13.12 в 13:00', self.say('И столик оставьте, пожалуйста', book('Покажу заявку.', None, None))[0])
        self.assertEqual(self.rows(), ([], []))

    def test_a_missing_fact_is_asked_not_invented(self):
        for first, ask in (('Нас пятеро', 'время'), ('Зайдём через час', 'На сколько гостей'), ('Добрый день', 'На сколько гостей')):
            with self.subTest(first=first):
                self.doCleanups();self.setUp();self.say(first, 'Хорошо.')
                text = self.say('И столик оставьте, пожалуйста', book('Покажу заявку.', None, None))[0]
                self.assertIn(ask, text);self.assertNotIn('Заявка на столик: ', text)

    def test_a_question_about_the_table_keeps_the_gate(self):
        for slot in ('booking_time', 'booking_guests', 'time', 'target', 'intent'):
            with self.subTest(slot=slot):
                self.doCleanups();self.setUp()
                text, buttons = self.say('Нас пятеро, зайдём через час, столик', book('Уточните, пожалуйста?', answers=[{'kind': 'clarify', 'slot': slot}], workflow=OPEN))[:2]
                self.assertFalse(any('bookconfirm:' in b for b in buttons), text)


@unittest.skipIf(CODE_MODE, 'verified mode only')
class Reminder(Base):
    def talk(self, n):
        return [self.say('А что ещё вкусного, вариант %s?' % 'абвгдежзиклмно'[i], 'Вишнёвый чай.')[0] for i in range(n)]

    def test_not_in_every_reply(self):
        self.say('Нас пятеро, столик нужен', book('Покажу заявку.', time=None))
        seen = [LINE in x for x in self.talk(12)]
        self.assertTrue(any(seen));self.assertLessEqual(sum(seen), 3, seen)
        self.assertFalse(any(a and b for a, b in zip(seen, seen[1:])), seen)
        self.assertIn(LINE, self.say('А столик?', 'Вишнёвый чай.')[0])

    def test_a_request_left_for_the_drinks_is_still_not_registered(self):
        self.say('Мы пятеро, столик через час и напитки', book('Какие напитки?', answers=DRINK, workflow=OPEN))
        rows = [{'slot': 'selection', 'question': 'Что остальным?'}]
        self.assertIn(LINE, self.say('Латте для меня', P(add('D05', 'Латте'), unresolved=rows, honest='Что выберут остальные?', workflow=OPEN))[0])
        self.assertFalse(any(LINE in x for x in self.talk(4)));self.assertIn(LINE, self.say('А столик у окна есть?', 'Не знаю.')[0])

    def test_the_order_says_it(self):
        self.say('Нас пятеро, столик нужен', book('Покажу заявку.', time=None));self.say('Латте', P(add('D05', 'Латте'), honest='Добавила латте.'))
        text = self.say('Оформите', P(checkout('Оформите'), workflow=READY, honest='Проверьте заказ.'))[0]
        self.assertIn(ABSENT, text);self.assertEqual(text.count('?'), 1, text)
        text = self.say('Да')[0];self.assertIn('зарегистрирован', text);self.assertIn(ABSENT, text)

    def test_nothing_is_said_without_a_table(self):
        self.say('Латте', P(add('D05', 'Латте'), honest='Добавила латте.'))
        text = self.say('Оформите', P(checkout('Оформите'), workflow=READY, honest='Проверьте заказ.'))[0] + self.say('Да')[0]
        self.assertIn('зарегистрирован', text);self.assertNotIn('столик', text)

    def test_both_steps_do_not_contradict(self):
        self.open('both');self.assertNotIn(ABSENT, self.say('Оба')[0]);self.assertEqual([len(x) for x in self.rows()], [1, 1])


@unittest.skipIf(CODE_MODE, 'verified mode only')
class Wish(Base):
    def test_one_message_one_question(self):
        item = lambda code, word: {'code': code, 'quantity': 1, 'recipe': [], 'evidence': word}
        self.say('Мне латте и мокка, побольше сахара', P({'op': 'offer_add', 'items': [item('D05', 'латте'), item('D09', 'мокка')]}, honest='Сколько сахара?'))
        text = self.say('Мне больше сахара, пожалуйста.', wish('больше сахара', 'Поняла вас: к латте хочется побольше сахара.'))[0]
        for part in ('Не смогла', 'Поняла вас', 'К какому заказу', 'Напишите, что сделать'):self.assertNotIn(part, text)
        self.assertIn('Пожелание пока не записала', text);self.assertIn('Итого: 670 ₽', text);self.assertEqual(text.count('?'), 1, text)
        self.assertIn('Добавлено', self.say('Да')[0]);self.assertEqual(self.rows(), ([], []))

    def test_without_an_offer(self):
        text = self.say('Побольше сахара', wish('Побольше сахара', 'Поняла вас: хочется побольше сахара. Работаем круглосуточно.'))[0]
        self.assertNotIn('Не смогла', text);self.assertNotIn('Поняла вас', text);self.assertIn('круглосуточно', text);self.assertEqual(text.count('?'), 1, text)


@unittest.skipIf(CODE_MODE, 'verified mode only')
class Repetition(Base):
    def order(self, *drinks):
        self.say('Мне ' + ' и '.join(w for _, w in drinks), P(*(add(c, w) for c, w in drinks), checkout('Мне'), workflow=READY, honest='Проверьте заказ.'))

    def test_indecisive(self):
        self.order(('D15', 'вишнёвый'))
        text = self.say('угу, а может... нет, лучше вишнёвый', 'Вишнёвый чай уже в корзине, менять ничего не нужно.')[0]
        self.assertIn('«да» или кнопкой', text);self.assertEqual(self.rows(), ([], []))
        self.say('Да');self.assertEqual(len(self.rows()[0]), 1)

    def test_a_possible_edit_or_question_still_pauses(self):
        for drinks, text, reply in (((('D15', 'вишнёвый'), ('D05', 'латте')), 'нет, лучше вишнёвый', 'Вишнёвый уже в заказе.'),
                                    ((('D15', 'вишнёвый'),), 'нет, вишнёвый не надо', 'Поняла.'), ((('D15', 'вишнёвый'),), 'нет, лучше потом', 'Хорошо.'),
                                    ((('D15', 'вишнёвый'),), 'нет, лучше вишнёвый', 'Сделать его холодным?')):
            with self.subTest(text=text, reply=reply):
                self.doCleanups();self.setUp();self.order(*drinks);self.say(text, reply);self.say('Да');self.assertEqual(self.rows(), ([], []))


if __name__ == '__main__':
    unittest.main()
