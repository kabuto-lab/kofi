"""browse categories, repeat_of_turn and the new FACTS fields (shown_photo_codes, visit_mode,
party_size) with a budget.

Fake model, temporary SQLite; no network, no paid calls, no Telegram.
"""
import copy
import os
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from core.paradnaya import Operator
from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_facts_context import (
    MAX_CHARS, browse_categories, build_facts, merge_facts, render_facts)
from core.paradnaya_state import propose, stage_draft

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / 'data' / 'paradnaya.json'
NOW = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)
CUSTOMER = 'telegram:100:200'
NEW_KEYS = ('categories', 'shown_photo_codes', 'visit_mode', 'party_size', 'repeat_of_turn')
FORBIDDEN_IN_NO_COFFEE = re.compile(r'(?<!\w)(?:ча[йяюе]\w*|кофе\w*|эспрессо|матч\w*)', re.I)  # «горячая» is not tea


def fold(value):
    return value.casefold().replace('ё', 'е')


def history(*pairs, turn0=1):
    rows = []
    for index, (guest, bot) in enumerate(pairs, turn0):
        rows.append({'role': 'user', 'content': guest, 'turn': f't{index}', 'source': 'delivered'})
        if bot is not None:
            rows.append({'role': 'assistant', 'content': bot, 'turn': f't{index}', 'source': 'delivered'})
    return rows


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ParadnayaCatalog(CATALOG)

    def facts(self, text, state=None, **kw):
        return build_facts(text, self.catalog, state or {}, None, CUSTOMER, now=NOW, **kw)


class Categories(Base):
    def test_ids_titles_and_catalog_codes(self):
        categories = browse_categories(self.catalog)
        self.assertEqual(list(categories), ['coffee_milk', 'coffee_black', 'tea', 'cold', 'no_coffee'])
        for key, value in categories.items():
            self.assertTrue(value['title'])
            self.assertTrue(value['codes'], key)
            self.assertTrue(set(value['codes']) <= set(self.catalog.items), key)
            self.assertEqual(value['codes'], [c for c in self.catalog.items if c in value['codes']])

    def test_tea_is_never_no_coffee(self):
        categories = browse_categories(self.catalog)
        self.assertEqual(categories['tea']['codes'], ['D12', 'D13', 'D14', 'D15'])
        for code in ('D12', 'D13', 'D11', 'D17'):  # black and green tea leaf, matcha
            self.assertNotIn(code, categories['no_coffee']['codes'], code)

    def test_no_coffee_composition_has_no_tea_coffee_or_matcha(self):
        # decided by the composition only; cherry and sea-buckthorn "teas" are fruit, sugar and water, without
        # tea leaf.
        codes = browse_categories(self.catalog)['no_coffee']['codes']
        self.assertTrue(codes)
        for code in codes:
            for text in self.catalog.items[code]['ingredients']:
                self.assertIsNone(FORBIDDEN_IN_NO_COFFEE.search(text), (code, text))
        self.assertEqual(codes, ['D10', 'D14', 'D15', 'D20'])
        for code in self.catalog.items:
            if code not in codes and self.catalog.items[code].get('ingredients'):
                self.assertTrue(any(FORBIDDEN_IN_NO_COFFEE.search(x) for x in self.catalog.items[code]['ingredients']),
                                code)

    def test_coffee_and_cold_follow_ingredients(self):
        categories = browse_categories(self.catalog)
        for code in categories['coffee_milk']['codes']:
            joined = fold(' '.join(self.catalog.items[code]['ingredients']))
            self.assertRegex(joined, r'эспрессо|кофе')
            self.assertRegex(joined, r'молок|сливк')
        for code in categories['coffee_black']['codes']:
            joined = fold(' '.join(self.catalog.items[code]['ingredients']))
            self.assertRegex(joined, r'эспрессо|кофе')
            self.assertNotRegex(joined, r'молок|сливк')
        for code in categories['cold']['codes']:
            self.assertIn('лёд', self.catalog.items[code]['ingredients'])
        self.assertIn('D05', categories['coffee_milk']['codes'])
        self.assertIn('D02', categories['coffee_black']['codes'])
        self.assertEqual(categories['cold']['codes'], ['D16', 'D17', 'D18', 'D19', 'D20'])

    def test_unknown_composition_is_not_placed_and_empty_category_is_omitted(self):
        class Fake:
            items = {'X1': {'code': 'X1', 'name': 'Загадка'},  # no ingredients
                     'X2': {'code': 'X2', 'name': 'Чай дня', 'ingredients': ['черный чай', 'вода']},
                     'X3': {'code': 'X3', 'name': 'Ягодный чай', 'ingredients': ['малина', 'вода']},
                     'X4': {'code': 'X4', 'name': 'Морс', 'ingredients': ['клюква', 'зелёный чай']}}
        categories = browse_categories(Fake())
        self.assertEqual(categories, {'tea': {'title': 'Чай', 'codes': ['X2', 'X3', 'X4']},
                                      'no_coffee': {'title': 'Без кофе', 'codes': ['X3']}})
        self.assertEqual(browse_categories(object()), {})

    def test_result_is_a_copy(self):
        first = browse_categories(self.catalog)
        first['tea']['codes'].append('D01')
        self.assertNotIn('D01', browse_categories(self.catalog)['tea']['codes'])

    def test_facts_categories_compact(self):
        facts = self.facts('привет')
        self.assertEqual([x['id'] for x in facts['categories']], list(browse_categories(self.catalog)))
        for entry in facts['categories']:
            self.assertEqual(set(entry), {'id', 'title', 'codes'})
            self.assertLessEqual(len(entry['codes']), 12)
        text = render_facts(facts)
        self.assertIn('tea D12 D13 D14 D15', text)
        self.assertNotIn('Чёрный чай', text)  # codes only, no names or descriptions
        self.assertNotIn('Категории', render_facts({k: v for k, v in facts.items() if k != 'categories'}))


class StateFields(Base):
    def test_defaults_without_slots(self):
        facts = self.facts('латте')
        self.assertEqual(facts['shown_photo_codes'], [])
        self.assertEqual(facts['visit_mode'], 'unknown')
        self.assertIsNone(facts['party_size'])
        self.assertIsNone(facts['repeat_of_turn'])
        text = render_facts(facts)
        self.assertIn('гость не говорил «с собой»', text)
        self.assertNotIn('Фото уже показаны', text)
        self.assertNotIn('в компании', text)

    def test_slots_from_state(self):
        state = {'shown_photo_codes': ['D12', 'D12', 'X99', 7, 'D13'],
                 'visit_mode': {'value': 'takeaway', 'source_turn': 't2', 'evidence': 'с собой'},
                 'party_size': {'value': 5, 'source_turn': 't1', 'evidence': 'нас пятеро'}}
        facts = self.facts('ок', state)
        self.assertEqual(facts['shown_photo_codes'], ['D12', 'D13'])
        self.assertEqual(facts['visit_mode'], 'takeaway')
        self.assertEqual(facts['party_size'], 5)
        text = render_facts(facts)
        self.assertIn('Фото уже показаны: D12 D13', text)
        self.assertIn('гость сам сказал «с собой»', text)
        self.assertIn('Гостей в компании (названо раньше): 5', text)
        self.assertNotIn('не говорил', text)

    def test_malformed_slots_are_unknown(self):
        for value in ('takeaway', {'value': 'dine_in'}, {'value': ['takeaway']}, None, 5):
            with self.subTest(value=value):
                self.assertEqual(self.facts('ок', {'visit_mode': value})['visit_mode'], 'unknown')
        for value in ({'value': 0}, {'value': 41}, {'value': '5'}, {'value': True}, 5):
            with self.subTest(value=value):
                self.assertIsNone(self.facts('ок', {'party_size': value})['party_size'])

    def test_uses_state_visit_mode_function_when_present(self):
        import core.paradnaya_state as state_module
        with patch.object(state_module, 'visit_mode', lambda state: 'takeaway', create=True):
            self.assertEqual(self.facts('ок', {})['visit_mode'], 'takeaway')
        with patch.object(state_module, 'visit_mode', lambda state: 'dine_in', create=True):
            self.assertEqual(self.facts('ок', {})['visit_mode'], 'unknown')

    def test_merge_takes_live_slots_from_after_and_repeat_from_before(self):
        rows = history(('Фраппучино есть?', 'Фраппучино у нас нет.'))
        before = self.facts('Фраппучино есть?', {'history': rows})
        after = self.facts('Фраппучино есть?', {'history': rows, 'shown_photo_codes': ['D19'],
                                                'visit_mode': {'value': 'takeaway'}, 'party_size': {'value': 2}})
        after['repeat_of_turn'] = None
        merged = merge_facts(before, after)
        self.assertEqual(merged['repeat_of_turn'], before['repeat_of_turn'])
        self.assertEqual((merged['shown_photo_codes'], merged['visit_mode'], merged['party_size']),
                         (['D19'], 'takeaway', 2))
        self.assertEqual(merged['categories'], after['categories'])
        self.assertEqual(merge_facts(before, after), merged)


class RepeatOfTurn(Base):
    Q = 'Фраппучино есть?'
    ANSWERS = ('Фраппучино у нас нет. Из холодного есть айс-латте — 330 ₽ и колд брю — 290 ₽.',
               'Вы, кажется, уже спрашивали — фраппучино нет, могу предложить эспрессо-тоник.',
               'Фраппучино точно нет. Напишите, что не так, или откройте меню.')

    def test_first_message_is_not_a_repeat(self):
        self.assertIsNone(self.facts(self.Q, {'history': history(('Привет', 'Здравствуйте!'))})['repeat_of_turn'])

    def test_first_second_third_repeat(self):
        rows = history(('Привет', 'Здравствуйте!'))
        expected = []
        for index in range(3):
            facts = self.facts(self.Q, {'history': rows})
            if index == 0:
                self.assertIsNone(facts['repeat_of_turn'])
            else:
                expected.append(facts['repeat_of_turn'])
            rows = rows + history((self.Q, self.ANSWERS[index]), turn0=len(rows))
        expected.append(self.facts(self.Q, {'history': rows})['repeat_of_turn'])
        self.assertEqual([x['count'] for x in expected], [1, 2, 3])
        self.assertEqual([x['turn'] for x in expected], [2, 3, 4])  # the latest equal guest message
        self.assertEqual(expected[0]['bot_said'], 'Фраппучино у нас нет. Из холодного есть айс-латте и колд брю.')
        self.assertTrue(expected[1]['bot_said'].startswith('Вы, кажется, уже спрашивали'))
        self.assertTrue(expected[2]['bot_said'].startswith('Фраппучино точно нет'))
        for entry in expected:
            self.assertEqual(set(entry), {'turn', 'bot_said', 'count'})
            self.assertLessEqual(len(entry['bot_said']), 160)
            self.assertNotRegex(entry['bot_said'], r'\d+\s*₽')  # prices only from priced FACTS lines
        text = render_facts(self.facts(self.Q, {'history': rows}))
        self.assertIn('Повтор: гость уже писал то же самое (его сообщение №4; повторов: 3)', text)
        self.assertIn('Тогда ответили: «Фраппучино точно нет.', text)

    def test_normalisation_case_yo_punctuation_spaces(self):
        rows = history(('Ещё  латте!!', 'Добавить латте?'))
        for text in ('еще латте', 'ЕЩЁ ЛАТТЕ', '  Ещё, латте?  '):
            with self.subTest(text=text):
                self.assertEqual(self.facts(text, {'history': rows})['repeat_of_turn'],
                                 {'turn': 1, 'bot_said': 'Добавить латте?', 'count': 1})
        self.assertIsNone(self.facts('ещё латте с карамелью', {'history': rows})['repeat_of_turn'])

    def test_only_this_conversation(self):
        rows = history((self.Q, self.ANSWERS[0]), ('/start', 'Добро пожаловать'))
        state = {'history': rows, 'conversation_boundary': 2}
        self.assertIsNone(self.facts(self.Q, state)['repeat_of_turn'])
        state['conversation_boundary'] = 0
        self.assertEqual(self.facts(self.Q, state)['repeat_of_turn']['count'], 1)

    def test_current_message_at_tail_is_not_its_own_repeat(self):
        rows = history(('Привет', 'Здравствуйте!'), (self.Q, None))
        self.assertIsNone(self.facts(self.Q, {'history': rows})['repeat_of_turn'])

    def test_unanswered_message_has_empty_bot_said(self):
        rows = history((self.Q, None), ('ау', 'Слушаю вас.'))
        self.assertEqual(self.facts(self.Q, {'history': rows})['repeat_of_turn'],
                         {'turn': 1, 'bot_said': '', 'count': 1})
        self.assertNotIn('Тогда ответили', render_facts(self.facts(self.Q, {'history': rows})))

    def test_consent_numbers_commands_are_not_repeats(self):
        rows = history(('да', 'Добавила.'), ('2', 'Два латте.'), ('/cart', 'Корзина пуста.'), ('Ок, спасибо', 'Рада помочь!'))
        for text in ('Да', 'да!', '2', '/cart', 'ок спасибо', '???', ''):
            with self.subTest(text=text):
                self.assertIsNone(self.facts(text, {'history': rows})['repeat_of_turn'])

    def test_bot_said_is_bounded_and_data_only(self):
        long = 'Латте «хороший» [кнопка] {x} ' + 'очень вкусный напиток ' * 20
        entry = self.facts(self.Q, {'history': history((self.Q, long))})['repeat_of_turn']
        self.assertLessEqual(len(entry['bot_said']), 160)
        self.assertTrue(entry['bot_said'].endswith('…'))
        self.assertNotRegex(entry['bot_said'], r'[«»\[\]{}]')

    def test_malformed_history_is_ignored(self):
        for rows in (None, 'x', [None, 5, {'role': 'user'}, {'role': 'system', 'content': self.Q}]):
            with self.subTest(rows=rows):
                self.assertIsNone(self.facts(self.Q, {'history': rows})['repeat_of_turn'])
        entry = self.facts(self.Q, {'history': history((self.Q, 'x')), 'conversation_boundary': 'bad'})
        self.assertEqual(entry['repeat_of_turn'], {'turn': 1, 'bot_said': 'x', 'count': 1})


class Budget(Base):
    """New fields add at most ~1.5K characters; the rendered block stays ≤ MAX_CHARS."""

    def without_new(self, facts):
        return {k: v for k, v in facts.items() if k not in NEW_KEYS}

    def heavy_state(self):
        rows = history(*[(f'вопрос {i} про латте', 'Ответ ' * 40) for i in range(30)])
        rows += history(('Фраппучино есть? ' * 5, 'Нет. ' * 60))
        state = {'cart': [], 'version': 0, 'history': rows,
                 'shown_photo_codes': list(self.catalog.items), 'visit_mode': {'value': 'takeaway'},
                 'party_size': {'value': 5}}
        state = stage_draft(state, [{'code': c, 'quantity': 2, 'modifiers': []} for c in ('D05', 'D10')], now=NOW)
        return propose(state, 'offer_add', {'items': [{'code': 'D05', 'quantity': 1, 'modifiers': []}]}, now=NOW)

    def test_growth_and_cap(self):
        texts = ['привет', 'латте', 'А что у вас за чай?', 'Фраппучино есть? ' * 5,
                 'нас пятеро, 2 латте, 2 какао, фрапучино, смузи, мате, кортадо, глясе']
        for state in ({}, self.heavy_state()):
            for text in texts:
                with self.subTest(text=text, heavy=bool(state)):
                    facts = self.facts(text, copy.deepcopy(state))
                    new, old = render_facts(facts), render_facts(self.without_new(facts))
                    self.assertLessEqual(len(new), MAX_CHARS)
                    self.assertLessEqual(len(new) - len(old), 1500)
                    self.assertTrue(new.startswith(old.split('\n', 1)[0]))
        light = self.facts('привет')
        self.assertLessEqual(len(render_facts(light)) - len(render_facts(self.without_new(light))), 300)

    def test_optional_lines_never_mark_truncated(self):
        small = self.facts('латте')
        self.assertFalse(small['truncated'])
        self.assertIn('Категории (коды):', render_facts(small))


class Model:
    def __init__(self):
        self.main, self.messages = [], []
        self.usage_records = []
        self.max_tokens = 950

    def complete(self, messages):
        self.messages.append(copy.deepcopy(messages))
        self.usage_records.append({'model': 'fake', 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0.0})
        return copy.deepcopy(self.main.pop(0))


class InContext(unittest.TestCase):
    """The operator's FACTS block shows the repeat on the 2nd and 3rd equal message."""

    def test_repeat_reaches_the_model_both_modes(self):
        for mode in (None, 'code'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                env = {k: v for k, v in os.environ.items() if k != 'KOFE_REPLY_MODE'}
                if mode:
                    env['KOFE_REPLY_MODE'] = mode
                with patch.dict(os.environ, env, clear=True):
                    model = Model()
                    op = Operator(CATALOG, Path(tmp) / 's.sqlite', llm=model, staff_ids=[])
                    op.understanding, op.semantic_guards = 'llm', 'observe'
                    try:
                        for answer in ('Фраппучино у нас нет.', 'Как и раньше — нет, есть колд брю.',
                                       'Нет. Напишите, что не так.'):
                            model.main.append({'plan_version': 1, 'reply': 'Отвечу о наличии.',
                                               'operations': [{'op': 'catalog_question', 'topic': 'other',
                                                               'text': 'Фраппучино есть?'}],
                                               'answers': [], 'speech_act': 'question',
                                               'workflow': {'ready_to_checkout': False, 'open_question': False},
                                               'customer_reply': answer})
                            op.handle('telegram:777:1001', 'Фраппучино есть?')
                    finally:
                        op.close()
                blocks = [[m['content'] for m in messages if m['role'] == 'system'
                           and m['content'].startswith('ФАКТЫ')] for messages in model.messages]
                self.assertEqual([len(x) for x in blocks], [1, 1, 1])
                self.assertNotIn('Повтор', blocks[0][0])
                self.assertIn('(его сообщение №1; повторов: 1)', blocks[1][0])
                self.assertIn('(его сообщение №2; повторов: 2)', blocks[2][0])
                for block in blocks:
                    self.assertLessEqual(len(block[0]), MAX_CHARS)


if __name__ == '__main__':
    unittest.main()
