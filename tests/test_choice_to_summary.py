"""the guest has chosen -> cart and send summary, no extra step.

The prompt now asks for add_items + ready. These tests check the prompt text and that the CODE leads
such plans to one registered order with one consent. They do not measure the model.
"""
import copy
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.paradnaya import Operator
from core.paradnaya_reply_check import check_reply
from core.paradnaya_understanding import expand_short_plan

ROOT = Path(__file__).resolve().parents[1]
PROMPT = ROOT / 'prompts' / 'understanding.ru.txt'
IDLE = {'ready_to_checkout': False, 'open_question': False}
READY = {'ready_to_checkout': True, 'open_question': False}
OPEN = {'ready_to_checkout': False, 'open_question': True}


class Model:
    def __init__(self):
        self.value, self.calls = {}, 0

    def complete(self, messages):
        self.calls += 1
        if '"draft_reply"' in messages[-1]['content']:
            return {'reply': 'repair', 'customer_reply': 'Хорошо.'}
        return copy.deepcopy(self.value)


def plan(*ops, reply='Хорошо.', workflow=IDLE, **extra):
    return dict({'plan_version': 1, 'reply': 'Метка', 'customer_reply': reply, 'operations': list(ops),
                 'answers': [], 'workflow': dict(workflow)}, **extra)


def items(op, *rows):
    return {'op': op, 'items': [dict(code=c, quantity=q, recipe=list(r), evidence=e) for c, q, r, e in rows]}


def pickup(minutes, evidence):
    return {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': minutes}, 'evidence': evidence}


def example(number):
    lines = PROMPT.read_text(encoding='utf-8').split('\n')
    index = next(i for i, x in enumerate(lines) if x.startswith(f'{number}. '))
    return lines[index], json.loads(lines[index + 1])


class PromptText(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = PROMPT.read_text(encoding='utf-8')

    def test_rules(self):
        for needle in ('Гость выбрал — add_items, ready=true', 'offer_add — только пока не выбрал',
                       'Выбранное не предлагайте снова', 'Молоко, сироп и время необязательны',
                       'Один вопрос дважды не задавайте', 'не согласие и не отказ', 'к заказу не подталкивайте',
                       'последний пробел закрыт — один add_items всего набора, ready=true',
                       'Уже в корзине — без «ещё/и» не добавляйте'):
            self.assertIn(needle, self.text)

    def test_rules_after_the_v29_run(self):
        for needle in ('«Сколько стоит кофе?» — 2–3 напитка с ценой', '«Вот этот вариант» — весь предложенный состав',
                       'напиток со сроком, даже с «успеете?» (пример 23)', 'слово согласия («да», «давайте», «подходит»)',
                       'сами предложите offer_add: один напиток, компании — разные на все недостающие чашки',
                       'следы не проверены, безопасность не обещайте', 'о последнем обсуждавшемся напитке',
                       'только в act notes, при непустой корзине'):
            self.assertIn(needle, self.text)
        self.assertNotIn('прочие напитки из CATALOG — без цены', self.text)

    def test_examples_after_the_v29_run(self):
        head, value = example(23)
        self.assertIn('успеете?', head)
        self.assertEqual([x['op'] for x in value['operations']], ['add_items', 'set_pickup'])
        self.assertEqual(expand_short_plan(value)['workflow'], READY)
        self.assertIn('подтвердит кофейня', value['customer_reply'])
        _, value = example(30)
        self.assertEqual([(x['op'], len(x['items'])) for x in value['operations']], [('offer_add', 1)])
        self.assertFalse(expand_short_plan(value)['workflow']['ready_to_checkout'])
        for number in (23, 30):
            self.assertTrue(check_reply(example(number)[1]['customer_reply'], {}, ())['ok'])

    def test_old_contradicting_lines_are_gone(self):
        for needle in ('один offer_add всего набора', 'сначала становится точным предложением', 'требовалось молоко'):
            self.assertNotIn(needle, self.text)

    def test_consent_and_transactions_stay_with_code(self):
        for needle in ('Регистрацию/отмену/бронь подтверждает ТОЛЬКО КОД', 'Вы не возвращаете confirm/create_order',
                       'без доставленного offer_add, не покупает', 'старый ACK не переносится',
                       'подготовить сводку, не зарегистрировать'):
            self.assertIn(needle, self.text)

    def test_choice_examples(self):
        head, value = example(6)
        self.assertIn('«Обычный»', head)
        self.assertEqual([x['op'] for x in value['operations']], ['add_items'])
        self.assertEqual(expand_short_plan(value)['workflow'], READY)
        head, value = example(16)
        self.assertEqual([x['op'] for x in value['operations']], ['add_items'])
        self.assertEqual(expand_short_plan(value)['workflow'], READY)
        self.assertEqual(sum('draft_ref' in x for x in value['operations'][0]['items']), 3)

    def test_example_replies_are_not_cut(self):
        for text in (example(6)[1]['customer_reply'], example(16)[1]['customer_reply'], 'Хорошо, не торопитесь.'):
            with self.subTest(text=text):
                self.assertTrue(check_reply(text, {}, ())['ok'])


class Dialogs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'KOFE_REPLY_MODE': 'verified'})
        env.start()
        self.addCleanup(env.stop)
        self.model = Model()
        self.op = Operator(ROOT / 'data/paradnaya.json', Path(tmp.name) / 's.sqlite', llm=self.model, staff_ids=[])
        self.addCleanup(self.op.close)
        self.op.understanding, self.op.semantic_guards = 'llm', 'observe'
        self.c = 'telegram:100:200'
        self.op.handle(self.c, '/start')

    def send(self, text, value=None):
        self.model.value = value or plan()
        result = self.op.handle(self.c, text)
        self.effects = list(self.op._trace.get('effects') or [])
        return result

    def orders(self):
        return self.op.store.list_orders(self.c)

    def cart(self):
        return [(x['code'], x['quantity'], sorted(x['modifiers'])) for x in self.op.store.get_session(self.c)['cart']]

    def finish(self, time_text, minutes):
        self.assertEqual(self.orders(), [])
        self.send(time_text, plan(pickup(minutes, time_text)))
        self.assertEqual(self.effects, ['pickup:set', 'quote:prepare'])
        self.assertEqual(self.orders(), [])
        self.send('Да')
        self.assertEqual(len(self.orders()), 1)

    def test_r01_answer_to_the_offer_is_the_choice(self):
        self.send('Привет! Капучино можно?', plan(items('offer_add', ('D04', 1, [], 'Капучино'))))
        self.assertEqual(self.cart(), [])
        self.send('Обычный', plan(items('add_items', ('D04', 1, [], 'Обычный')), workflow=READY))
        self.assertEqual(self.effects, ['cart:add', 'quote:prepare'])
        self.assertEqual(self.cart(), [('D04', 1, [])])
        self.finish('Через 15 минут', 15)

    def test_r08_named_drink_after_the_offer(self):
        self.send('Давайте его', plan(items('add_items', ('D18', 1, [], 'его')), workflow=READY))
        self.assertEqual((self.effects, self.cart()), (['offer:prepare'], []))  # closed lexicon: code keeps the offer
        self.send('А лимонад какой?', plan(reply='С лимоном и апельсином.', speech_act='question'))
        self.send('Нет, всё-таки тоник', plan(items('add_items', ('D18', 1, [], 'тоник')), workflow=READY))
        self.assertEqual(self.cart(), [('D18', 1, [])])
        self.finish('Через 10 минут', 10)

    def test_r14_the_rest_of_a_draft_named_again(self):
        self.send('Латте и круассан', plan(items('add_items', ('D05', 1, [], 'Латте')), workflow=OPEN,
                                           unresolved=[{'slot': 'replacement', 'question': 'Чем заменить круассан?'}]))
        self.send('Круассанов нет? Тогда просто латте',
                  plan(items('add_items', ('D05', 1, [], 'просто латте')), workflow=READY))
        self.assertEqual((self.effects, self.cart()), (['cart:add', 'quote:prepare'], [('D05', 1, [])]))
        self.finish('Да, через 40 минут', 40)

    def test_r24_second_drink_keeps_the_warm_cocoa(self):
        self.send('Какао для ребёнка, можно не горячее?', plan(items('offer_add', ('D10', 1, ['warm'], 'Какао'))))
        self.send('И мне чёрный чай', plan(items('add_items', ('D10', 1, ['warm'], 'И'), ('D12', 1, [], 'чёрный чай')),
                                           workflow=READY))
        self.assertEqual(self.cart(), [('D10', 1, ['warm']), ('D12', 1, [])])
        self.finish('через 15', 15)

    def test_s07_milk_question_already_asked(self):
        for answer, value in (('Обычное', plan(workflow=READY)), ('Да', plan(workflow=READY)),
                              ('Через 10', plan(pickup(10, 'Через 10'), workflow=READY))):
            with self.subTest(answer=answer):
                self.op.handle_callback(self.c, 'p:clear')
                self.assertEqual(self.cart(), [])
                self.send('Латте', plan(items('add_items', ('D05', 1, [], 'Латте')), workflow=OPEN,
                                        answers=[{'kind': 'clarify', 'slot': 'milk'}], reply='Обычное или овсяное?'))
                self.assertNotIn('quote:prepare', self.effects)
                self.send(answer, value)
                self.assertIn('quote:prepare', self.effects)
                self.assertEqual(self.orders(), [])

    def test_rush_drink_and_deadline_in_one_message(self):
        result = self.send('эспрессо с собой успеете через 15', plan(
            items('add_items', ('D01', 1, [], 'эспрессо')), pickup(15, 'через 15'), workflow=READY,
            reply='Эспрессо к этому времени постараемся, точный срок подтвердит кофейня.'))
        self.assertEqual(self.effects, ['cart:add', 'pickup:set', 'quote:prepare'])
        self.assertEqual((self.cart(), self.orders()), ([('D01', 1, [])], []))
        self.assertTrue(result['text'].startswith('Эспрессо к этому времени постараемся'))
        self.send('да')
        self.assertEqual(len(self.orders()), 1)

    def test_this_is_the_option_goes_to_the_cart_not_to_an_order(self):
        self.send('Какао без сахара и латте', plan(items('offer_add', ('D10', 1, ['warm', 'no_added_sugar'], 'Какао без сахара'),
                                                         ('D05', 1, [], 'латте'))))
        self.assertEqual((self.effects, self.cart()), (['offer:prepare'], []))
        said = 'Вот это вариант'
        self.send(said, plan(items('add_items', ('D10', 1, ['warm', 'no_added_sugar'], said), ('D05', 1, [], said)),
                             workflow=READY))
        self.assertEqual(self.effects, ['cart:add', 'quote:prepare'])
        self.assertEqual(self.cart(), [('D10', 1, ['no_added_sugar', 'warm']), ('D05', 1, [])])
        self.assertEqual(self.orders(), [])
        self.send('Да')
        self.assertEqual(len(self.orders()), 1)

    def test_coffee_price_is_answered_and_a_wrong_one_is_not(self):
        good = 'Американо — 220 ₽, капучино — 280 ₽, латте — 310 ₽. Какой приготовить?'
        result = self.send('СКОЛЬКО СТОИТ КОФЕ?', plan(reply=good, speech_act='question'))
        self.assertEqual(result['text'].split('\n')[0], good)
        result = self.send('А сколько стоит кофе?', plan(reply=good.replace('220', '250'), speech_act='question'))
        self.assertNotIn('250', result['text'])
        self.assertEqual((self.cart(), self.orders()), ([], []))

    def test_set_for_the_company_is_only_an_offer(self):
        self.send('Мне лимонад, остальные думают', plan(items('add_items', ('D20', 1, [], 'лимонад')), workflow=OPEN,
                                                        unresolved=[{'slot': 'selection', 'question': 'Что остальным?'}]))
        ref = self.op.store.get_session(self.c)['dialogue_state']['draft'][0]['line_id']
        value = plan(items('offer_add', *[(x, 1, [], 'остальные напитки') for x in ('D16', 'D17', 'D18', 'D19')]))
        value['operations'][0]['items'].insert(0, {'draft_ref': ref, 'evidence': 'напитки'})
        self.send('А остальные напитки?', value)
        self.assertEqual((self.effects, self.cart()), (['offer:prepare'], []))
        self.send('Да')
        self.assertEqual([x[0] for x in self.cart()], ['D20', 'D16', 'D17', 'D18', 'D19'])
        self.assertEqual(self.orders(), [])

    def test_more_sugar_before_the_cart_keeps_the_offer(self):
        self.send('Мне мокка', plan(items('offer_add', ('D09', 1, [], 'мокка'))))
        result = self.send('Мне больше сахара, пожалуйста.', plan(reply='Сахар к мокке можно попросить на месте.',
                                                                  speech_act='question'))
        self.assertTrue(result['text'].startswith('Сахар к мокке можно попросить на месте.'))
        self.send('Да')
        self.assertEqual(self.cart(), [('D09', 1, [])])

    def test_just_looking_is_not_a_consent(self):
        self.send('Латте', plan(items('add_items', ('D05', 1, [], 'Латте')), workflow=READY))
        result = self.send('Я пока просто узнаю', plan(reply='Хорошо, не торопитесь.', speech_act='smalltalk'))
        self.assertEqual((self.effects, self.orders()), ([], []))
        self.assertTrue(result['text'].startswith('Хорошо, не торопитесь.'))
        self.assertNotIn('Подтвердите заказ', result['text'])


if __name__ == '__main__':
    unittest.main()
