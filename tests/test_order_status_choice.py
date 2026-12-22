"""a status question about a specific order starts with that order.

Two registered orders (№1, №2) of one guest; questions «Какой статус первого заказа?», «а №1?», «а
второй?», «а последний?». Verified render: the code status block of the requested order goes first;
a model sentence naming another order number is not shown. Code mode is unchanged. Temporary SQLite,
no network.
"""
import copy
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.paradnaya import Operator  # noqa: E402

SECRETS = ('KOFE_TELEGRAM_TOKEN', 'KOFE_LLM_API_KEY', 'OPENROUTER_API_KEY', 'OPENROUTER_KEY', 'TELEGRAM_BOT_TOKEN')
V25_REPLY = 'Ваш заказ №2 зарегистрирован и ждёт подтверждения сотрудника. Капучино — 280 ₽.'


class Model:
    def __init__(self):
        self.value = {}

    def complete(self, messages, *args, **kwargs):
        return copy.deepcopy(self.value)


def status_plan(order_id=None, reply=None, typed=False):
    operation = {'op': 'order_status'}
    if order_id is not None:
        operation['order_id'] = order_id
    value = {'plan_version': 1, 'reply': 'Статус', 'operations': [] if typed else [operation],
             'answers': [{'kind': 'order_status', **({'order_id': order_id} if order_id is not None else {})}] if typed else [],
             'workflow': {'ready_to_checkout': False, 'open_question': False}}
    if reply is not None:
        value['customer_reply'] = reply
    return value


class Base(unittest.TestCase):
    mode = 'verified'
    customer = 'telegram:777:3001'

    def setUp(self):
        self.env = mock.patch.dict(os.environ, {'KOFE_REPLY_MODE': self.mode, 'KOFE_UNDERSTANDING': 'llm',
                                                'KOFE_SEMANTIC_GUARDS': 'observe', 'KOFE_TYPING': 'off'})
        self.env.start()
        for name in SECRETS:
            os.environ.pop(name, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.model = Model()
        self.op = Operator(ROOT / 'data' / 'paradnaya.json', Path(self.tmp.name) / 'state.sqlite', llm=self.model, staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'
        self.first = self.order('D04')
        self.second = self.order('D04')

    def tearDown(self):
        self.op.close()
        self.tmp.cleanup()
        self.env.stop()

    def order(self, code):
        store = self.op.store
        state = store.get_session(self.customer)
        state['cart'] = [self.op.catalog.price_line(code)]
        store.save_session(self.customer, state, expected_version=state['version'])
        state = store.get_session(self.customer)
        key = store.prepare_confirmation(self.customer, state['version'], state['cart'], self.op.total(state['cart']))
        order = store.create_order(self.customer, key, state['version'], state['cart'], self.op.total(state['cart']))
        state = store.get_session(self.customer)
        state['cart'] = []
        state['last_order_id'] = order['id']
        store.save_session(self.customer, state, expected_version=state['version'])
        return order['id']

    def ask(self, text, value):
        self.model.value = value
        return self.op.handle(self.customer, text)


class VerifiedStatus(Base):
    def test_orders_are_one_and_two(self):
        self.assertEqual((self.first, self.second), (1, 2))

    def test_r17_first_order_starts_with_no1_and_drops_no2_sentence(self):
        result = self.ask('Какой статус первого заказа?', status_plan(1, V25_REPLY))
        text = result['text']
        self.assertTrue(text.startswith('Заказ №1 '), text)
        self.assertNotIn('№2', text)
        render = result['trace']['render']
        self.assertTrue(render.get('status_first'))
        self.assertEqual(render.get('other_order_sentences'), 1)
        self.assertNotIn('Ваш заказ', repr(render))

    def test_explicit_number_one(self):
        text = self.ask('а №1?', status_plan(1, 'Заказ №1 ждёт подтверждения сотрудника.'))['text']
        self.assertTrue(text.startswith('Заказ №1 '), text)
        self.assertNotIn('№2', text)

    def test_second_order(self):
        text = self.ask('а второй?', status_plan(2, 'Заказ №1 ждёт подтверждения. Заказ №2 тоже.'))['text']
        self.assertTrue(text.startswith('Заказ №2 '), text)
        self.assertNotIn('№1', text)

    def test_last_order_with_number(self):
        text = self.ask('а последний?', status_plan(2, 'Последний — заказ №2.'))['text']
        self.assertTrue(text.startswith('Заказ №2 '), text)
        self.assertNotIn('№1', text)

    def test_typed_answer_first_order(self):
        text = self.ask('Какой статус первого заказа?', status_plan(1, V25_REPLY, typed=True))['text']
        self.assertTrue(text.startswith('Заказ №1 '), text)
        self.assertNotIn('№2', text)

    def test_unrelated_sentence_kept_after_status(self):
        text = self.ask('Какой статус первого заказа?',
                        status_plan(1, 'Время выдачи появится после подтверждения сотрудником.'))['text']
        self.assertTrue(text.startswith('Заказ №1 '), text)
        self.assertIn('Время выдачи появится после подтверждения сотрудником.', text)

    def test_status_without_number_lists_own_orders_newest_first(self):
        """No order_id: code lists the guest's own orders (newest first), the model text stays first."""
        result = self.ask('Какие у меня заказы?', status_plan(None, 'Вот ваши заказы.'))
        text = result['text']
        self.assertLess(text.index('Заказ №2'), text.index('Заказ №1'))
        self.assertNotIn('status_first', result['trace']['render'])


class CodeModeUnchanged(Base):
    mode = 'code'

    def test_code_mode_has_no_voice_reordering(self):
        result = self.ask('Какой статус первого заказа?', status_plan(1, V25_REPLY))
        self.assertNotIn('Ваш заказ №2', result['text'])
        self.assertIn('Заказ №1 ', result['text'])
        self.assertNotIn('status_first', result['trace'].get('render', {}))


if __name__ == '__main__':
    unittest.main()
