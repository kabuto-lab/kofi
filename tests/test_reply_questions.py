"""Finite status-question preservation and factual assertion controls, offline."""
import copy
from pathlib import Path
from types import SimpleNamespace
import unittest

import core.paradnaya_executor as executor
from core.paradnaya import Operator
from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_render import SOCIAL

# code-built reply of a no-answers turn after an own order.
AFTER_ORDER = 'Чем ещё помочь? Могу подсказать с выбором напитка.'


class MemoryFacts:
    def __init__(self, status=None):
        self.orders = [] if status is None else [{'id': 1, 'status': status}]
        if status == 'preparing':
            self.orders[0].update(accepted_at='2026-12-08T18:30:00+03:00',
                                  pickup_at='2026-12-08T18:45:00+03:00')

    def get_session(self, customer):
        return {'cart': [], 'dialogue_state': {}}

    def list_orders(self, customer, limit=2):
        return copy.deepcopy(self.orders[:limit])

    def list_bookings(self, customer, limit=2):
        return []

    def get_order(self, customer, number):
        return next((copy.deepcopy(row) for row in self.orders if row['id'] == number), None)

    def get_booking(self, customer, number):
        return None


class ReplyQuestionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ParadnayaCatalog(Path(executor.__file__).resolve().parents[1] / 'data' / 'paradnaya.json')

    def compose(self, reply, status=None):
        store = MemoryFacts(status)
        before = copy.deepcopy(store.orders)
        op = SimpleNamespace(store=store, catalog=self.catalog, _trace={},
                             result=lambda text: {'text': text, 'photo_ids': [], 'mode': 'paradnaya'})
        op.total = lambda lines: Operator.total(op, lines)
        op.line_text = lambda line: Operator.line_text(op, line)
        intent = SimpleNamespace(reply=reply, operations=[], photo_codes=[])
        result = executor._compose_observe(op, 'offline-test', 'Uninterpreted technical input.', intent)
        self.render = op._trace.get('render') or {}
        self.assertEqual(store.orders, before)
        self.assertEqual(result['photo_ids'], [])
        return result['text']

    def assert_code_path(self):
        """the last compose had no typed answers, its reply is built by code."""
        self.assertEqual(self.render['render_path'], 'legacy_no_answers')

    def code_reply(self, status):
        """what the guest sees on a no-answers turn without an executed result."""
        return SOCIAL['help'] if status is None else AFTER_ORDER

    def assert_no_unsupported_success(self, reply):
        for claim in ('оформила', 'оформил', 'зарегистрирован', 'зарегистрировала',
                      'оплачен', 'забронирован', 'подтверждена', 'отмена выполнена', '№91'):
            self.assertNotIn(claim, reply.casefold())

    def test_wh_questions_preserve_original_time_and_punctuation(self):
        # legacy path shows code-built reply, not model prose
        replies = ['Когда заказ будет готов?', 'Когда заказ будет готов в 18:30?']
        replies += ['Хотите узнать, когда заказ будет готов' + mark for mark in '?？﹖⁇⁈⁉']
        for status in (None, 'pending', 'preparing'):
            for reply in replies:
                with self.subTest(status=status, reply=reply):
                    self.assertEqual(self.compose(reply, status), self.code_reply(status)); self.assert_code_path()

    def test_entity_status_questions_do_not_assert_a_transaction(self):
        # legacy path shows code-built reply, not model prose
        for status in (None, 'pending', 'preparing'):
            for reply in ('Заказ готов?', 'Ваш заказ будет готов?', 'Отмена выполнена?', 'Заказ ещё не принят?'):
                with self.subTest(status=status, reply=reply):
                    self.assertEqual(self.compose(reply, status), self.code_reply(status)); self.assert_code_path()

    def test_li_questions_preserve_the_requested_identifier(self):
        # legacy path shows code-built reply, not model prose
        for status in (None, 'pending', 'preparing'):
            for reply in ('Зарегистрирован ли заказ?', 'Готов ли заказ №91?'):
                with self.subTest(status=status, reply=reply):
                    self.assertEqual(self.compose(reply, status), self.code_reply(status)); self.assert_code_path()

    def test_false_first_person_is_not_licensed_by_question_punctuation(self):
        # legacy path shows code-built reply, not model prose
        for status in (None, 'pending', 'preparing'):
            with self.subTest(status=status):
                reply = self.compose('Я оформила заказ?', status); self.assert_code_path()
                self.assert_no_unsupported_success(reply); self.assertEqual(reply, self.code_reply(status))
                self.assert_no_unsupported_success(self.compose('Когда я оформила заказ?', status))

    def test_factive_frame_keeps_unexecuted_registration_guarded(self):
        # legacy path shows code-built reply, not model prose
        for status in (None, 'pending', 'preparing'):
            with self.subTest(status=status):
                reply = self.compose('Хотите узнать, что заказ зарегистрирован?', status); self.assert_code_path()
                self.assert_no_unsupported_success(reply); self.assertEqual(reply, self.code_reply(status))

    def test_independent_question_does_not_license_false_declaration(self):
        replies = (
            'Заказ готов. Хотите узнать адрес?',
            'Заказ зарегистрирован, а хотите узнать адрес?',
            'Ваш заказ зарегистрирован — хотите узнать адрес?',
            'Заказ готов и хотите узнать адрес?',
            'Отмена выполнена; нужна помощь?',
            'Заказ №91 зарегистрирован: хотите подробности?',
            'Заказ оплачен. Хотите узнать адрес?',
            'Столик забронирован. Хотите узнать адрес?',
            'Бронь подтверждена. Хотите узнать адрес?',
        )
        for raw in replies:
            for status in (None, 'preparing'):
                with self.subTest(status=status, reply=raw):
                    reply = self.compose(raw, status)
                    self.assert_no_unsupported_success(reply)
                    self.assertNotIn('заказ готов.', reply.casefold())
                    if status is None:
                        self.assertNotIn('№1', reply)

    def test_nonquestion_timestamps_retain_existing_factual_rendering(self):
        # legacy path shows code-built reply, not model prose
        replies = (
            'Время принятия: 18:30. Заказ №1 готовится. Есть Wi-Fi и розетки.',
            'Заказ №1 готовится. Ориентир выдачи — 18:45. Есть Wi-Fi и розетки.',
            'Время принятия: 18:30. Ориентир выдачи — 18:45. Заказ №1 готовится.',
        )
        for raw in replies:
            with self.subTest(reply=raw):
                self.assertEqual(self.compose(raw, 'preparing'), AFTER_ORDER); self.assert_code_path()

    def test_conditional_and_declarative_status_facts_remain_distinct(self):
        # legacy path shows code-built reply, not model prose
        unchanged = (
            'Есть Wi-Fi, розетки и уборная.',
            'Если заказ принят сотрудником, ориентир выдачи — через 15 минут.',
            'А если заказ готов, его можно забрать.',
            'Отмена не выполнена.',
            'Оплатить можно наличными и картой на месте.',
        )
        for status in (None, 'pending', 'preparing'):
            for raw in unchanged:
                with self.subTest(status=status, reply=raw):
                    self.assertEqual(self.compose(raw, status), self.code_reply(status)); self.assert_code_path()
        self.assertEqual(self.compose('Заказ №1 готовится.', 'preparing'), AFTER_ORDER); self.assert_code_path()
        text = self.compose('Ваш заказ уже зарегистрирован.', 'preparing')
        self.assertEqual(text, AFTER_ORDER); self.assert_no_unsupported_success(text); self.assert_code_path()
        self.assert_no_unsupported_success(self.compose('Отмена выполнена.'))


if __name__ == '__main__':
    unittest.main()
