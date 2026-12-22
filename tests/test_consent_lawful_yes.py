"""a lawful «Да» must act.

«Да» means the one question of the last reply: one named step, the table after «А столик?», or both
   after the one closed question about both. A repetition of what is shown («К 19:00 же», «Тоже
   капучино») and «Через 5 минут успеете?» do not pause the step; a possible edit still does. «Да» with
   no live step and the model's question repeated: the summary is shown. Fake Telegram HTTP, puppet
   model, SQLite, virtual clock; no network.
"""
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_consent_timing as timing
from core import paradnaya_dialogue as dialogue
from test_consent_details import MSK
from test_consent_bare_yes import Base as R9Base, said
from test_consent_timing import CLOSED, CODE_MODE, P, READY, advance

BOTH = 'Отправить и заказ, и заявку на столик?'
TABLE_Q = 'Передать заявку на столик в кофейню?'
ORDER_P = 'Подтвердите заказ: «да» или кнопкой.'
OPEN = {'ready_to_checkout': False, 'open_question': True}


def items(*rows):
    return {'op': 'add_items', 'items': [{'code': c, 'quantity': q, 'recipe': [], 'evidence': e} for c, q, e in rows]}


def pickup(evidence, minutes):
    return {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': minutes}, 'evidence': evidence}


def book(guests, gev, tev, value, honest):
    return {'act': 'book_table', 'reply': 'Оформлю заявку.', **({'guests': guests, 'guests_evidence': gev} if guests else {}),
            'time': {'kind': 'table', 'text': tev, 'value': value}, 'customer_reply': honest}


class Base(R9Base):
    def evening(self, hour=19):
        day = timing.CLOCK['base'].astimezone(MSK).date() + timedelta(days=1)
        return timing._REAL(day.year, day.month, day.day, hour, 0, tzinfo=MSK).isoformat()

    def say(self, text, value=None, calls=None):
        """One real turn; -> the reply. calls: how many times the model must be asked."""
        advance(2)
        text_, buttons = self.msg(text, value, latency=1.0 if value else 0.0)[:2]
        if calls is not None:self.assertEqual(self.model.calls, calls, text_)
        self.buttons = buttons
        self.replies = getattr(self, 'replies', []) + [text_]
        return text_

    def one_call(self, text):
        """Exactly one question or call for «да» in a reply about waiting steps."""
        calls = text.count('?') + text.count('«да» или кнопкой')
        self.assertEqual(calls, 1, text)


@unittest.skipIf(CODE_MODE, 'r11 changes verified mode only')
class RealDialogues(Base):
    def test_s05(self):
        self.say('Мы вдвоём хотим зайти посидеть через час', book(2, 'Мы вдвоём', 'через час', {'kind': 'relative', 'minutes': 60},
                 'Можно оставить заявку на столик для двоих через час. Пока она не оформлена, наличие мест не подтверждено.'))
        self.say('Закажем заранее два капучино', P(items(('D04', 2, 'два капучино')), workflow=READY,
                 honest='Капучино можно заказать заранее. Заказ пока не оформлен — сначала проверьте сводку.'))
        text = self.say('Да', calls=0)
        for part in (BOTH, 'Капучино, 300 мл × 2 — 560 ₽', '2 гостя'):self.assertIn(part, text)
        self.one_call(text);self.assertEqual(self.live_counts(), (0, 0))
        text = self.say('А где мы их получим?', said('Подскажут на месте, когда придёте.'))
        self.one_call(text);self.assertTrue(text.endswith(ORDER_P), text);self.assertIn('Капучино, 300 мл × 2 — 560 ₽', text)
        text = self.say('Ок', calls=0)
        self.assertEqual(self.live_counts(), (1, 0), text)
        self.assertIn('Заявка на столик: 2 гостя', text);self.assertTrue(text.endswith(TABLE_Q), text)
        self.say('Да', calls=0);self.assertEqual(self.live_counts(), (1, 1))

    def test_s12(self):
        self.say('Нас пятеро', said('Вас пятеро, поняла! Чем могу помочь?'))
        self.say('Хотим посидеть через час', book(None, '', 'через час', {'kind': 'relative', 'minutes': 60},
                 'Можно подготовить заявку на столик для пятерых через час. Наличие мест пока не подтверждено.'))
        self.say('И заказать заранее: два латте, три какао', P(items(('D05', 2, 'два латте'), ('D10', 3, 'три какао')), workflow=READY,
                 honest='Заявка на столик пока ждёт вашего подтверждения. Заказ напитков ещё не оформлен — проверьте сводку.'))
        self.one_call(self.say('Да', calls=0));self.assertEqual(self.live_counts(), (0, 0))
        text = self.say('А столик?', {'act': 'book_table', 'reply': 'x',
                 'customer_reply': 'Заявка на столик ещё не отправлена. Её можно отправить отдельно от заказа; наличие места подтвердит кофейня.'})
        self.one_call(text);self.assertTrue(text.endswith(TABLE_Q), text);self.assertIn('5 гостей', text)
        self.assertTrue(any('bookside:' in b for b in self.buttons) and any(':confirm:' in b for b in self.buttons), self.buttons)
        text = self.say('Да', calls=0)
        self.assertEqual(self.live_counts(), (0, 1), text);self.assertIn('Итого: 1490 ₽', text)
        self.say('Да', calls=0);self.assertEqual(self.live_counts(), (1, 1))

    def test_s07(self):
        milk = 'Латте — мягкий вариант с молоком. Какое молоко предпочитаете: обычное или овсяное?'
        self.say('Латте', P(items(('D05', 1, 'Латте')), workflow=OPEN, honest=milk))
        self.say('Латте', calls=0);self.say('Латте', calls=0)
        self.say('Сколько в корзине?', P({'op': 'cart_total', 'evidence': 'Сколько в корзине'}, workflow=OPEN, honest='Сейчас покажу итог корзины.'))
        self.say('Через 10', P(pickup('Через 10', 10), workflow=OPEN, honest='К вашему приходу через 10 минут. Какое молоко для латте предпочитаете: '
                 'обычное или овсяное? Заказ пока не оформлен; после выбора подготовим сводку.'))
        self.assertNotEqual(self.state().get('last_action'), 'quote')
        text = self.say('Да', P(workflow=OPEN, honest='Какое молоко выбрать для латте: обычное или овсяное?'))
        self.assertIn('Латте, 350 мл × 1 — 310 ₽', text);self.assertIn('Вы просили к', text);self.assertNotIn('овсяное', text)
        self.one_call(text);self.assertEqual(self.live_counts(), (0, 0))
        self.assertTrue(any(':confirm:' in b for b in self.buttons), self.buttons)
        self.say('Да', calls=0);self.assertEqual(self.live_counts(), (1, 0))

    def test_r05(self):
        for guest, reply in (('Что у вас есть совсем без кофеина?', 'В вишнёвом и облепиховом чае нет чайного листа. Но полностью гарантировать отсутствие кофеина не могу.'),
                             ('А в зелёном чае есть кофеин?', 'Да, в зелёном чае есть кофеин.'),
                             ('Тогда какао или вишнёвый чай?', 'Лучше вишнёвый чай: в какао есть кофеин, а чайного листа в вишнёвом чае нет.'),
                             ('Вишнёвый, он сладкий?', 'Да, в вишнёвом чае есть сахар. Можно сделать без добавленного сахара.')):
            self.say(guest, said(reply))
        self.say('Ок, один вишнёвый', P(items(('D15', 1, 'один вишнёвый')), workflow=READY, honest='Хороший выбор! Заказ пока не оформлен — дальше появится сводка.'))
        text = self.say('Через 5 минут успеете?', said('За 5 минут обещать не могу: ориентир — 15 минут после принятия заказа сотрудником.'))
        self.assertIn('Вишнёвый чай', text);self.assertTrue(text.endswith(ORDER_P), text)
        text = self.say('Да, оформляйте', calls=0);self.assertEqual(self.live_counts(), (1, 0), text)

    def test_r10(self):
        self.say('Можно у вас посидеть?', said('Можно оставить заявку на столик, но наличие свободных мест пока не подтверждено.'))
        self.say('Мы вчетвером хотим прийти к 19:00', book(4, 'вчетвером', 'к 19:00', {'kind': 'absolute', 'at': self.evening()},
                 'Заявка на столик для четверых к 19:00 завтра ещё не оформлена. Следующий шаг — проверить её детали; наличие мест подтвердит кофейня.'))
        self.say('А напитки заранее можно заказать?', said('Да, напитки можно заказать заранее к вашему приходу. После оформления заказ будет ждать подтверждения кофейни.'))
        self.say('Два капучино и два чая чёрных', P(items(('D04', 2, 'Два капучино'), ('D12', 2, 'два чая чёрных')), workflow=READY,
                 honest='Напитки ещё не оформлены — дальше можно проверить детали заказа.'))
        text = self.say('К 19:00 же', said('Да, указано к 19:00 завтра, по петербургскому времени. Время подтвердит кофейня.'))
        self.one_call(text);self.assertTrue(text.endswith(ORDER_P), text)
        text = self.say('Да', calls=0)
        self.assertEqual(self.live_counts(), (1, 0), text);self.assertTrue(text.endswith(TABLE_Q), text)
        text = self.say('А столик подтвердите?', said('Наличие столика пока подтвердить не могу. Сначала нужно оформить заявку, а решение о месте будет за кофейней.'))
        self.one_call(text);self.assertIn('4 гостя', text)
        self.say('Да', calls=0);self.assertEqual(self.live_counts(), (1, 1))

    def test_r17(self):
        self.say('Капучино', P(items(('D04', 1, 'Капучино')), workflow=READY, honest='Капучино — хороший выбор! Заказ пока не оформлен, дальше появится сводка.'))
        self.say('Через 10', P(pickup('Через 10', 10), workflow=READY, honest='К вашему приходу через 10 минут. Заказ ещё не оформлен — дальше появится обновлённая сводка.'))
        self.say('Да', calls=0);self.assertEqual(self.live_counts(), (1, 0))
        self.say('Ой, и ещё один для друга', P(items(('D04', 1, 'ещё один')), workflow=READY, honest='Для друга нужен отдельный заказ: он ещё не оформлен, дальше появится сводка.'))
        text = self.say('Тоже капучино', said('Для друга тоже капучино — одна чашка уже в корзине.'));self.assertTrue(text.endswith(ORDER_P), text)
        text = self.say('Да', calls=0);self.assertEqual(self.live_counts(), (2, 0), text)


@unittest.skipIf(CODE_MODE, 'r11 changes verified mode only')
class OneQuestionTwoSteps(Base):
    def asked_both(self):
        self.restart_clean();self.step('both');return self.msg('Да')[0]

    def test_answers_to_the_one_question_about_both(self):
        for answer, want in (('Да', (1, 1)), ('Ок', (1, 1)), ('Оба', (1, 1)), ('Отправляйте', (1, 1)), ('Да, заказ и столик', (1, 1)),
                             ('Только заказ', (1, 0)), ('Нет, только заказ', (1, 0)), ('Да, только заказ', (1, 0)), ('Только столик', (0, 1)),
                             ('Нет, только столик.', (0, 1)), ('Да, заказ', (1, 0)), ('Да, столик', (0, 1)), ('Нет', (0, 0)), ('Не надо', (0, 0)),
                             ('Да?', (0, 0)), ('Не только заказ', (0, 0)), ('Спасибо', (0, 0)), ('Хорошо, спасибо', (0, 0)), ('Ну да', (0, 0))):
            with self.subTest(answer=answer):
                text = self.asked_both();self.assertIn(BOTH, text);self.one_call(text);self.assertEqual(self.live_counts(), (0, 0))
                advance(3);self.msg(answer, said('Хорошо.'));self.assertEqual(self.live_counts(), want)

    def test_only_one_withdraws_the_other(self):
        for answer, want, text_ in (('Только заказ', (1, 0), 'Заявку на столик не отправляю'), ('Только столик', (0, 1), 'Заказ напитков не отправляю')):
            with self.subTest(answer=answer):
                self.asked_both();advance(3);text = self.msg(answer)[0]
                self.assertIn(text_, text);self.assertNotIn('?', text)
                advance(3);self.msg('Да', said('Хорошо.'));self.assertEqual(self.live_counts(), want)

    def test_buttons_of_the_question(self):
        for prefix, want in (('confirm:', (1, 0)), ('bookside:', (0, 1))):
            with self.subTest(prefix=prefix):
                self.restart_clean();self.step('both');buttons = self.msg('Да')[1];advance(3)
                self.button(next(b for b in buttons if prefix in b));self.assertEqual(self.live_counts(), want)

    def test_yes_written_before_the_question_is_not_an_answer(self):
        self.asked_both();self.msg('Да');self.assertEqual(self.live_counts(), (0, 0))
        advance(3);self.msg('Да');self.assertEqual(self.live_counts(), (1, 1))

    def test_reply_to_an_older_message_is_not_an_answer(self):
        self.restart_clean();self.step('both');old = self.ack('booking_quote')[1];self.msg('Да');advance(3)
        self.msg('Да', reply_to=old);self.assertEqual(self.live_counts(), (0, 0))

    def test_the_same_message_is_never_shown_twice_in_a_row(self):
        turns = (('Есть Wi-Fi?', said('Да, есть.')), ('Да', None), ('А столик?', said('Столик пока не подтверждён.')), ('На троих', said('На какое время?')), ('Беру', said('Хорошо.')))
        for first in turns:
            for second in turns:
                self.restart_clean();self.step('both');last = ''
                for text, value in (first, second, ('Да', said('Хорошо.')), ('Да', said('Хорошо.'))):
                    reply = self.msg(text, value)[0];advance(4)
                    with self.subTest(turns=(first[0], second[0]), text=text):
                        self.assertNotEqual(reply, last)
                        if not sum(self.live_counts()) and 'Wi-Fi' not in text:self.assertLessEqual(reply.count('?') + reply.count('«да» или кнопкой'), 2, reply)
                    last = reply

    def test_table_question_then_yes_is_the_table(self):
        for guest in ('А столик?', 'Столик подтвердите?', 'А что со столиком, заявка ушла?'):
            for model in ('Заявка пока не отправлена.', 'Заявка пока не отправлена. Отправить заказ?', 'Отправить заявку на столик?'):
                with self.subTest(guest=guest, model=model):
                    self.restart_clean();self.step('both')
                    text = self.msg(guest, said(model))[0];advance(3)
                    self.one_call(text);self.assertTrue(text.endswith(TABLE_Q), text)
                    text = self.msg('Да')[0];advance(3);self.assertEqual(self.live_counts(), (0, 1));self.assertIn('Итого: 310 ₽', text)
                    self.msg('Да');self.assertEqual(self.live_counts(), (1, 1))

    def test_an_edit_in_the_table_question_pauses(self):
        for guest in ('А столик на троих?', 'А столик лучше на 19:00', 'Столик не надо'):
            with self.subTest(guest=guest):
                self.restart_clean();self.step('both');text = self.msg(guest, said('Хорошо.'))[0];advance(3)
                self.assertNotIn(TABLE_Q, text);self.msg('Да');self.assertEqual(self.live_counts(), (0, 0))

    def test_an_information_question_asks_about_the_order_only(self):
        for model in ('Да, картой или наличными.', 'Да, картой. Отправить заявку на столик?'):
            with self.subTest(model=model):
                self.restart_clean();self.step('both')
                text = self.msg('Можно картой?', said(model))[0];advance(3)
                self.one_call(text);self.assertTrue(text.endswith(ORDER_P), text);self.assertIn('Латте, 350 мл × 1 — 310 ₽', text)
                text = self.msg('Да')[0];advance(3)
                self.assertEqual(self.live_counts(), (1, 0));self.assertTrue(text.endswith(TABLE_Q), text)
                self.msg('Да');self.assertEqual(self.live_counts(), (1, 1))


@unittest.skipIf(CODE_MODE, 'r11 changes verified mode only')
class Repetition(Base):
    def test_a_repetition_or_a_waiting_question_keeps_the_step(self):
        for kind, want, texts in (('order', (1, 0), ('Латте же', 'Тоже латте', 'Да, тоже латте', 'Через 5 минут успеете?', 'За 10 минут успеете?', 'Долго ждать?', 'Сколько ждать?')),
                                  ('table', (0, 1), ('К 18:00 же', 'Нас двое же', 'На двоих же', 'Завтра же', 'К 18:00 же, на двоих', 'Нас будет двое'))):
            for guest in texts:
                with self.subTest(kind=kind, guest=guest):
                    self.restart_clean();self.step(kind);self.msg(guest, said('Хорошо.'));advance(3)
                    text = self.msg('Да')[0];self.assertEqual(self.live_counts(), want, text)

    def test_a_possible_edit_still_pauses(self):
        for kind, texts in (('order', ('Лучше на 19:00', 'А можно на овсяном?', 'Ещё латте', 'Ещё один', 'Латте на овсяном', 'Капучино', 'К 19:00', 'Успеете к 17:00?',
                                       'Через 10 минут', 'Без сахара', 'Успеете сделать на овсяном?', 'Два латте', 'Тоже капучино')),
                            ('table', ('На троих', 'Нас трое же', 'К 19:00 же', 'К 12:00 же', 'Сегодня же', 'Лучше на 19:00', 'Через 5 минут успеете?', 'Нас двое и ребёнок'))):
            for guest in texts:
                with self.subTest(kind=kind, guest=guest):
                    self.restart_clean();self.step(kind);self.msg(guest, said('Хорошо.'));advance(3)
                    text = self.msg('Да')[0];self.assertEqual(self.live_counts(), (0, 0), text)


@unittest.skipIf(CODE_MODE, 'r11 changes verified mode only')
class RepeatedQuestion(Base):
    MILK = 'Какое молоко предпочитаете: обычное или овсяное?'

    def cart(self):
        self.restart_clean();self.msg('Латте', P(items(('D05', 1, 'Латте')), workflow=OPEN, honest=self.MILK));advance(4)

    def test_only_a_repeated_question_is_replaced(self):
        for guest, value, shown in (('Да', P(workflow=OPEN, honest='Какое молоко выбрать: обычное или овсяное?'), True),
                                    ('Да', P(workflow=OPEN, honest='Добавить корицу?'), False),
                                    ('Да', P(workflow=OPEN, honest='Хорошо.'), False),
                                    ('Да?', P(workflow=OPEN, honest=self.MILK), False),
                                    ('Нет', P(workflow=OPEN, honest=self.MILK), False),
                                    ('Не знаю', P(workflow=OPEN, honest=self.MILK), False)):
            with self.subTest(guest=guest, model=value['customer_reply']):
                self.cart();text = self.msg(guest, value)[0]
                self.assertEqual(self.state().get('last_action') == 'quote', shown, text);self.assertEqual(self.live_counts(), (0, 0))

    def test_yes_at_once_is_not_consent_to_the_summary(self):
        self.cart();again = P(workflow=OPEN, honest=self.MILK)
        self.msg('Да', again, latency=1.0);self.msg('Да', at=timing.second());self.assertEqual(self.live_counts(), (0, 0))
        advance(3);self.msg('Да');self.assertEqual(self.live_counts(), (1, 0))

    def test_empty_cart_or_table_form(self):
        self.restart_clean();self.msg('Здравствуйте', P(workflow=OPEN, honest='Что вам приготовить?'));advance(3)
        self.msg('Да', P(workflow=OPEN, honest='Что вам приготовить?'));self.assertNotEqual(self.state().get('last_action'), 'quote')


class Words(unittest.TestCase):
    ORDER = 'Состав к подтверждению: Капучино, 300 мл × 1 — 280 ₽. Итого: 280 ₽.\nПриготовим к 16.12 в 19:00 по Петербургу; время подтверждает кофейня.'
    TABLE = 'Заявка на столик: 4 гостя, 16.12 в 20:00, по Петербургу. Наличие места подтвердит кофейня.'

    def test_same_as_shown(self):
        one, two = {'order': self.ORDER}, {'order': self.ORDER, 'table': self.TABLE}
        for parts, yes, no in (
                (one, ('К 19:00 же', 'Тоже капучино', 'К 19.00', '16.12 в 19:00', 'Капучино на 19:00', 'В 7 вечера', 'На Грибоедова же'),
                 ('К 20:00 же', 'К 16:00', 'В 12', 'Ещё капучино', 'И ещё одно капучино', 'Два капучино', 'Капучино на овсяном', 'Без капучино', 'Латте', '17.12 в 19:00',
                  'На двоих', 'Да', 'Тоже', '', 'Капучино 🙂', 'Не к 19:00', 'Тоже капучино для друга')),
                (two, ('Столик к 20:00 же', 'Заказ к 19:00', 'Нас четверо', 'Капучино же', '16.12 же'), ('К 19:00', 'К 20:00', 'Столик к 19:00', 'Заказ к 20:00', 'Нас трое'))):
            for text in yes:self.assertTrue(dialogue.same_as_shown(text, parts), text)
            for text in no:self.assertFalse(dialogue.same_as_shown(text, parts), text)

    def test_wait_question(self):
        timed, plain = {'order': self.ORDER}, {'order': self.ORDER.split('\n')[0]}
        for text in ('Через 5 минут успеете?', 'За полчаса успеете?', 'Через 10 успеете?', 'Успеете за пять минут?', 'Долго ждать?'):
            self.assertTrue(dialogue.wait_question(text, plain), text)
        for text in ('Через 5 минут успеете?', 'За полчаса успеете?'):self.assertFalse(dialogue.wait_question(text, timed), text)
        for text in ('Успеете к 17:00?', 'Успеете к семи?', 'Успеете ещё латте?', 'Успеете на овсяном?', 'Через 5 минут', 'Лучше через 5 минут, успеете?'):
            self.assertFalse(dialogue.wait_question(text, plain), text)

    def test_only_step(self):
        for text, want in (('Только заказ', 'order'), ('Нет, только столик', 'table'), ('Да, только заявку', 'table'), ('Только', None), ('Только заказ и столик', None),
                           ('Не только заказ', None), ('Только заказ?', None), ('Только столик на троих', None), ('Заказ', None)):
            self.assertEqual(dialogue.only_step(text), want, text)


if __name__ == '__main__':
    unittest.main()
