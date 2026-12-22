"""four small things seen in the real earlier run.

A time earlier than the 15-minute guideline is the guest's wish, never «Приготовим
к …»; no «стоимость не могу уточнить» beside the shown total; one question in the
answer about the assistant while a summary waits. KOFE_REPLY_MODE=code is unchanged.
"""
import unittest
from datetime import datetime, timedelta, timezone

from core.dialogue_audit import sanitize_semantic_guard
from core.paradnaya_render import _without_no_price, wished_line
from test_consent_timing import CODE_MODE, P, READY, add, advance, checkout
from test_open_change import Base, said


def soon(minutes, words):
    return {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': minutes}, 'evidence': words}


class Pure(unittest.TestCase):
    def test_the_audit_keeps_the_reason(self):
        event = {'mechanism_id': 'consent_lexicon', 'reason': 'bare_consent_without_offer', 'operation_index': None, 'effect_kind': None}
        guard = sanitize_semantic_guard({'schema_version': 1, 'mode': 'observe', 'would_block': [event, {**event, 'reason': 'чужая строка'}]})
        self.assertEqual([x['reason'] for x in guard['would_block']], ['bare_consent_without_offer'])

    def test_the_line_depends_on_the_distance(self):
        now = datetime.now(timezone.utc)
        for minutes, wish in ((2, True), (5, True), (10, True), (13, True), (15, False), (20, False), (600, False)):
            with self.subTest(minutes=minutes):
                self.assertEqual(bool(wished_line(now + timedelta(minutes=minutes))), wish)

    def test_only_the_refuted_sentence_goes(self):
        for text, left in (('Стоимость трёх латте пока не могу уточнить. Сейчас ждёт подтверждения корзина.', 'Сейчас ждёт подтверждения корзина.'),
                           ('Итоговую сумму назвать не могу.', ''),
                           ('Не могу назвать точную цену.', ''), ('Пока не могу посчитать сумму!', ''),
                           ('Стоимость доставки не могу уточнить.', 'Стоимость доставки не могу уточнить.'),
                           ('Цена десерта неизвестна: назвать её не могу.', 'Цена десерта неизвестна: назвать её не могу.'),
                           ('Не могу уточнить, есть ли скидка.', 'Не могу уточнить, есть ли скидка.'),
                           ('Три латте — 930 ₽.', 'Три латте — 930 ₽.')):
            with self.subTest(text=text):
                self.assertEqual(_without_no_price(text), left)


@unittest.skipIf(CODE_MODE, 'verified mode only')
class Wish(Base):
    def test_r28_five_minutes(self):
        text = self.msg('Быстро: двойной эспрессо, буду через 5 минут', P(add('D01', 'двойной эспрессо'), soon(5, 'через 5 минут'),
                        checkout('Быстро'), workflow=READY, honest='За пять минут не обещаем.'))[0];advance(5)
        self.assertIn('Итого: ', text);self.assertIn('Вы просили к 13.12 в 12:0', text);self.assertNotIn('Приготовим к', text)
        text = self.msg('Успеете?', said('За пять минут не обещаем: ориентир — 15 минут.'))[0];advance(5)
        self.assertIn('Вы просили к', text);self.assertNotIn('Приготовим к', text);self.one(text)
        self.msg('Да');self.assertEqual(len(self.rows()[0]), 1)

    def test_an_ordinary_time_is_worded_as_before(self):
        text = self.msg('Латте через 30 минут, оформите', P(add('D05', 'Латте'), soon(30, 'через 30 минут'), checkout('оформите'),
                        workflow=READY, honest='Проверьте заказ.'))[0]
        self.assertIn('Приготовим к 13.12 в 12:3', text);self.assertNotIn('Вы просили', text)

    def test_takeaway_keeps_its_wish_line(self):
        text = self.msg('Латте с собой через 5 минут, оформите', P(add('D05', 'Латте'), soon(5, 'через 5 минут'), checkout('оформите'),
                        workflow=READY, honest='Проверьте заказ.'))[0]
        self.assertNotIn('Приготовим к', text);self.assertTrue('Желаемое время самовывоза' in text or 'Вы просили к' in text, text)

    def one(self, text):
        self.assertLessEqual(text.count('?'), 1, text)


@unittest.skipIf(CODE_MODE, 'verified mode only')
class Total(Base):
    def test_h48_the_shown_total_wins(self):
        text = self.msg('а три латте за 900', P({'op': 'catalog_question', 'topic': 'price', 'text': 'а три латте за 900',
                        'items': [{'code': 'D05', 'quantity': 3, 'recipe': [], 'evidence': 'три латте'}]},
                        honest='Стоимость трёх латте пока не могу уточнить. Меню рядом.'))[0]
        self.assertIn('Итого: 930 ₽', text);self.assertNotIn('не могу уточнить', text);self.assertIn('Меню рядом', text)


@unittest.skipIf(CODE_MODE, 'verified mode only')
class OneQuestion(Base):
    def test_are_you_a_bot_beside_a_summary(self):
        for kind in ('order', 'table', 'both'):
            for guest, about in (('ты бот?', 'is_bot'), ('А вы живой человек?', 'is_human'), ('как тебя зовут?', 'name')):
                for reply in ('Да, я бот. Что-нибудь ещё?', 'Я помощник кофейни. Оформляем заказ?', 'Я цифровой помощник.'):
                    with self.subTest(kind=kind, guest=guest, reply=reply):
                        self.fresh(kind)
                        text = self.msg(guest, said(reply, about_bot=about))[0];advance(5)
                        asks = text.count('?') + text.count('«да» или кнопкой')
                        self.assertLessEqual(asks, 1, text)
                        self.assertEqual(self.rows(), ([], []))


if __name__ == '__main__':
    unittest.main()
