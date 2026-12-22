"""«тёплое какао» is not lost.



our task, not «a model error». Fix by prompt and FACTS, plus a check:
* FACTS carry the guest's wish as an open item (facts["wishes"], line
  «Пожелание гостя (не применено): Какао — тёплый, не горячий (warm) …») on
  this turn and the next ones, until a cart/draft/offer line of that drink has
  warm, the guest takes it back or the drink is registered;
* prompt: warm goes into the operation of this turn, no «можно тёплым» in
  words only, the drink is not dropped, no age question «для ребёнка»;
* reply_check: an assertive warm claim while such a wish is open ->
  false_effect_claim -> repair; questions, negations, taste words and a reply
  after a plan that really carries warm pass.

Puppet model (scripted plans), TempSQLite, no network, no paid calls.
"""
import copy
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from core.paradnaya import Operator
from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_facts_context import build_facts, merge_facts, render_facts
from core.paradnaya_reply_check import check_reply

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ParadnayaCatalog(ROOT / 'data' / 'paradnaya.json')
NOW = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)
CUSTOMER = 'telegram:100:200'
IDLE = {'ready_to_checkout': False, 'open_question': False}
OPEN = {'ready_to_checkout': False, 'open_question': True}
WARM_LINE = 'Пожелание гостя (не применено): Какао — тёплый, не горячий (warm)'
R03_T4 = 'А какао не очень горячий можно? для ребёнка'
R24_T1 = 'Какао для ребёнка, можно не горячее?'
PROMISE = 'Да, какао можно сделать тёплым, не горячим.'


def history(*messages):
    rows = []
    for index, (role, text) in enumerate(messages, 1):
        rows.append({'role': role, 'content': text, 'turn': f't{index}', 'source': 'delivered'})
    return rows


def facts(text, state=None, store=None):
    return build_facts(text, CATALOG, state or {}, store, CUSTOMER, now=NOW)


def wishes(text, state=None, store=None):
    return facts(text, state, store)['wishes']


def cart_row(code, mods=()):
    line = CATALOG.price_line(code, 1, list(mods))
    return {'code': code, 'quantity': 1, 'modifiers': line['modifiers'], 'unit_price_rub': line['unit_price_rub'],
            'name': line['name'], 'volume_ml': line['volume_ml']}


class WishFacts(unittest.TestCase):
    """The open wish in FACTS: detection, the place of the drink, closing."""

    def test_r24_first_message_is_an_open_warm_wish_for_cocoa(self):
        found = wishes(R24_T1)
        self.assertEqual(found, [{'code': 'D10', 'name': 'Какао', 'warm': True, 'child': True, 'allowed': True,
                                  'where': 'none', 'line_id': None}])
        text = render_facts(facts(R24_T1))
        self.assertIn(WARM_LINE + ', для ребёнка (возраст для заказа не нужен); его нет ни в корзине, '
                      'ни в предложении — offer_add с recipe ["warm"]', text)

    def test_phrasings_of_warm(self):
        for text in (R03_T4, 'Какао, только не слишком горячее', 'какао потеплее можно?', 'Тёплое какао ребёнку',
                     'а можно какао негорячее', 'Какао чтобы не обжигало, ок?', 'латте, но тёпленький'):
            with self.subTest(text=text):
                found = wishes(text)
                self.assertEqual(len(found), 1, found)
                self.assertTrue(found[0]['warm'])
                self.assertIn(found[0]['code'], {'D10', 'D05'})

    def test_not_a_wish(self):
        for text in ('Горячий шоколад есть?', 'У вас тепло внутри?', 'Латте остыл, еле тёплый', 'Какао горячее?',
                     'Какао', 'Какие горячие напитки есть?', 'Латте уже не горячий', 'Мне не тёплое какао, а горячее'):
            with self.subTest(text=text):
                self.assertEqual([x for x in wishes(text) if x['warm']], [])

    def test_wish_attaches_to_the_nearest_drink(self):
        found = wishes('Мне латте горячий, а ребёнку какао не горячее')
        self.assertEqual([(x['code'], x['warm'], x['child']) for x in found], [('D10', True, True)])

    def test_iced_drink_has_no_warm(self):
        found = wishes('Айс-латте можно тёплым?')
        self.assertEqual(found[0]['allowed'], False)
        self.assertIn('warm для этого напитка в меню нет', render_facts(facts('Айс-латте можно тёплым?')))

    def test_wish_stays_open_on_next_turns(self):
        state = {'history': history(('user', R24_T1), ('assistant', PROMISE))}
        for text in ('И мне чёрный чай', 'Сколько?', 'Будем через 15'):
            with self.subTest(text=text):
                found = wishes(text, state)
                self.assertEqual([(x['code'], x['where']) for x in found], [('D10', 'none')])
                self.assertIn(WARM_LINE, render_facts(facts(text, state)))
                state['history'] += history(('user', text), ('assistant', 'Хорошо.'))

    def test_conversation_boundary_forgets_old_wishes(self):
        state = {'history': history(('user', R24_T1), ('assistant', PROMISE), ('user', '/start')),
                 'conversation_boundary': 2}
        self.assertEqual(wishes('Привет', state), [])

    def test_place_of_the_drink(self):
        state = {'history': history(('user', R24_T1), ('assistant', PROMISE)), 'cart': [cart_row('D10')]}
        found = wishes('Сколько?', state)
        self.assertEqual(found[0]['where'], 'cart')
        self.assertIn('в корзине', render_facts(facts('Сколько?', state)))
        self.assertIn('offer_recipe add ["warm"]', render_facts(facts('Сколько?', state)))
        state = {'history': history(('user', R24_T1), ('assistant', PROMISE)),
                 'offer': {'items': [{'code': 'D05', 'modifiers': [], 'quantity': 1},
                                     {'code': 'D10', 'modifiers': [], 'quantity': 1}]}}
        self.assertEqual(wishes('Сколько?', state)[0]['where'], 'offer')
        self.assertIn('в предложении без warm — offer_add всего состава', render_facts(facts('Сколько?', state)))

    def test_applied_warm_closes_the_wish(self):
        base = history(('user', R24_T1), ('assistant', PROMISE))
        for state in ({'cart': [cart_row('D10', ['warm'])]},
                      {'offer': {'items': [{'code': 'D10', 'modifiers': ['warm'], 'quantity': 1}]}}):
            with self.subTest(state=list(state)):
                state['history'] = base
                self.assertEqual(wishes('Сколько?', state), [])
                self.assertNotIn('Пожелание гостя', render_facts(facts('Сколько?', state)))

    def test_guest_takes_the_wish_back(self):
        base = history(('user', R24_T1), ('assistant', PROMISE))
        for text in ('Нет, пусть будет горячее', 'Какао не надо', 'Ничего не надо, спасибо', 'Уберите какао',
                     'Не тёплое, обычное какао'):
            with self.subTest(text=text):
                found = [x for x in wishes(text, {'history': list(base)}) if x['warm']]
                self.assertEqual(found, [])

    def test_registered_order_closes_the_wish(self):
        class Store:
            def get_order(self, customer, order_id):
                return {'id': 7, 'customer_id': CUSTOMER, 'status': 'pending', 'total_rub': 290,
                        'lines': [{'code': 'D10', 'name': 'Какао', 'quantity': 1}]}

            def list_orders(self, customer, limit=1):
                return [self.get_order(customer, 7)]

            def list_bookings(self, customer, limit=1):
                return []
        state = {'history': history(('user', R24_T1), ('assistant', PROMISE), ('user', 'Да'),
                                    ('assistant', 'Заказ №7 зарегистрирован и ждёт подтверждения кофейни.')),
                 'last_order_id': 7}
        self.assertEqual(wishes('Спасибо!', state, Store()), [])
        state['history'][-1]['content'] = 'Хорошо.'
        self.assertEqual(len(wishes('Спасибо!', state, Store())), 1)

    def test_child_only_wish_reminds_of_the_drink_until_it_is_offered(self):
        found = wishes('ребёнку какао')
        self.assertEqual([(x['code'], x['warm'], x['child'], x['where']) for x in found], [('D10', False, True, 'none')])
        self.assertIn('Пожелание гостя: Какао, для ребёнка (возраст для заказа не нужен); напитка нет',
                      render_facts(facts('ребёнку какао')))
        state = {'offer': {'items': [{'code': 'D10', 'modifiers': [], 'quantity': 1}]}}
        self.assertEqual(wishes('ребёнку какао', state), [])

    def test_merge_takes_the_wish_after_the_plan(self):
        before = facts(R24_T1)
        after = facts(R24_T1, {'offer': {'items': [{'code': 'D10', 'modifiers': ['warm'], 'quantity': 1}]}})
        self.assertEqual(merge_facts(before, after)['wishes'], [])
        self.assertEqual(merge_facts(before, facts(R24_T1))['wishes'], before['wishes'])

    def test_no_wish_no_line_and_budget(self):
        text = render_facts(facts('Латте и капучино'))
        self.assertNotIn('Пожелание', text)
        self.assertEqual(facts('Латте и капучино')['wishes'], [])


class WarmClaim(unittest.TestCase):
    """reply_check: a warm promise while the wish is still open."""

    def view(self, recipe=(), with_wish=True):
        text = 'И мне чёрный чай'
        state = {'history': history(('user', R24_T1), ('assistant', 'Хорошо.')) if with_wish else [],
                 'offer': {'items': [{'code': 'D10', 'modifiers': list(recipe), 'quantity': 1}]}}
        return facts(text, state), state

    def check(self, text, **kwargs):
        value, state = self.view(**kwargs)
        return check_reply(text, value, ['offer_prepared'], state)

    def test_promise_without_warm_is_a_false_effect(self):
        for text in (PROMISE, 'Тёплое какао — хороший выбор для ребёнка.', 'Можно и не очень горячий.'):
            with self.subTest(text=text):
                result = self.check(text)
                self.assertFalse(result['ok'])
                self.assertEqual([v['code'] for v in result['violations']], ['false_effect_claim'])
                self.assertIn('warm', result['violations'][0]['detail'])

    def test_not_claims(self):
        for text in ('Сделать какао тёплым?', 'Какао пока без отметки «тёплое».', 'Какао тёплым сделать нельзя.',
                     'Облепиховый чай даёт тёплый пряный вкус.', 'Чёрный чай — для вас.'):
            with self.subTest(text=text):
                result = self.check(text)
                self.assertTrue(result['ok'], result['violations'])

    def test_plan_with_warm_passes(self):
        result = self.check(PROMISE, recipe=['warm'])
        self.assertTrue(result['ok'], result['violations'])

    def test_without_an_open_wish_nothing_new_is_cut(self):
        result = self.check(PROMISE, with_wish=False)
        self.assertTrue(result['ok'], result['violations'])
        self.assertTrue(check_reply(PROMISE, {}, [])['ok'])


class Model:
    """Puppet: one plan per turn; a repair answer when asked to repair."""

    def __init__(self):
        self.value, self.repair, self.calls = {}, 'Хорошо.', []

    def complete(self, messages):
        self.calls.append(copy.deepcopy(messages))
        if '"draft_reply"' in messages[-1]['content']:
            return {'reply': 'repair', 'customer_reply': self.repair}
        return copy.deepcopy(self.value)


def plan(*ops, reply='Хорошо.', workflow=IDLE, **extra):
    value = {'plan_version': 1, 'reply': 'Метка', 'customer_reply': reply, 'operations': list(ops),
             'answers': [], 'workflow': dict(workflow)}
    value.update(extra)
    return value


def items(op, *rows):
    return {'op': op, 'items': [dict(code=c, quantity=1, recipe=list(r), evidence=e) for c, r, e in rows]}


class Puppet(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.model = Model()
        self.op = Operator(ROOT / 'data/paradnaya.json', Path(self.tmp.name) / 'state.sqlite', llm=self.model,
                           staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'
        self.c = 'telegram:100:200'
        self.env = patch.dict(os.environ, {'KOFE_REPLY_MODE': 'verified'})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.op.close()
        self.tmp.cleanup()

    def send(self, text, value=None):
        self.model.value = value if value is not None else plan()
        start = len(self.model.calls)
        result = self.op.handle(self.c, text)
        calls = self.model.calls[start:]
        main = [m for m in calls if '"draft_reply"' not in m[-1]['content']]
        self.facts_text = '\n'.join(x['content'] for m in main[:1] for x in m if x['content'].startswith('ФАКТЫ'))
        self.repairs = len(calls) - len(main)
        return result

    def cart(self):
        return [[x['code'], x['quantity'], sorted(x.get('modifiers', []))] for x in self.op.store.get_session(self.c)['cart']]

    def r03_until_offer(self):
        self.send('/start')
        self.send('Нас трое, хотим взять с собой', plan(reply='Что будете пить?', workflow=OPEN,
                                                         answers=[{'kind': 'clarify', 'slot': 'drink'}]))
        self.send('Мне латте, подруге что-то покрепче но с молоком, ребёнку какао', plan(
            items('add_items', ('D05', (), 'Мне латте'), ('D10', (), 'ребёнку какао')), workflow=OPEN,
            reply='Для подруги флэт уайт или капучино?',
            unresolved=[{'slot': 'selection', 'question': 'Что приготовить подруге?', 'options': ['D06', 'D04']}]))
        ids = [x['line_id'] for x in self.op.store.get_session(self.c)['dialogue_state']['draft']]
        self.send('Флэт уайт норм', plan({'op': 'offer_add', 'items': [
            {'draft_ref': ids[0], 'evidence': 'норм'}, {'draft_ref': ids[1], 'evidence': 'норм'},
            {'code': 'D06', 'quantity': 1, 'recipe': [], 'evidence': 'Флэт уайт'}]}, reply='Для подруги — флэт уайт.'))

    def test_r03_model_forgot_warm(self):
        """the earlier literal: no operation at t4. FACTS show the open wish, the words are cut."""
        self.r03_until_offer()
        result = self.send(R03_T4, plan(reply=PROMISE, speech_act='question'))
        self.assertIn(WARM_LINE, self.facts_text)
        self.assertIn('в предложении без warm — offer_add всего состава', self.facts_text)
        self.assertEqual(self.repairs, 1)
        self.assertNotRegex(result['text'], r'(?i)т[её]пл')
        result = self.send('Отлично, сколько всё вместе?', plan(reply='Все три напитка вместе — 900 ₽.',
                                                                 speech_act='question'))
        self.assertIn(WARM_LINE, self.facts_text)  # still open on the next turn
        self.assertIn('900 ₽', result['text'])

    def test_r03_correct_plan(self):
        self.r03_until_offer()
        result = self.send(R03_T4, plan(items('offer_add', ('D05', (), 'можно'), ('D10', ['warm'], 'какао не очень горячий'),
                                              ('D06', (), 'можно')), reply=PROMISE, speech_act='question'))
        self.assertIn(WARM_LINE, self.facts_text)  # the model saw the wish before its plan
        self.assertEqual(self.repairs, 0)
        self.assertTrue(result['text'].startswith(PROMISE), result['text'])
        self.assertIn('Какао, 300 мл (тёплый) × 1 — 290 ₽', result['text'])
        self.send('Отлично, сколько всё вместе?', plan(reply='Все три напитка вместе — 900 ₽.', speech_act='question'))
        self.assertNotIn('Пожелание гостя', self.facts_text)  # closed by the offer
        self.send('Да')
        self.assertEqual(self.cart(), [['D05', 1, []], ['D10', 1, ['warm']], ['D06', 1, []]])

    def test_r24_model_forgot_warm(self):
        self.send('/start')
        result = self.send(R24_T1, plan(reply=PROMISE + ' Сколько лет ребёнку?', speech_act='question'))
        self.assertIn(WARM_LINE + ', для ребёнка (возраст для заказа не нужен)', self.facts_text)
        self.assertEqual(self.repairs, 1)
        self.assertNotIn('можно сделать тёплым', result['text'])
        self.send('И мне чёрный чай', plan(items('add_items', ('D12', (), 'мне чёрный чай')),
                                           reply='Чёрный чай — для вас. Добавить также тёплое какао для ребёнка?'))
        self.assertIn(WARM_LINE, self.facts_text)
        self.assertIn('его нет ни в корзине, ни в предложении', self.facts_text)
        self.send('Сколько?', plan({'op': 'cart_total'}, reply='Итог корзины ниже.', speech_act='question'))
        self.assertIn(WARM_LINE, self.facts_text)  # the cocoa is not forgotten

    def test_r24_correct_plan(self):
        self.send('/start')
        result = self.send(R24_T1, plan(items('offer_add', ('D10', ['warm'], 'Какао для ребёнка, можно не горячее')),
                                        reply=PROMISE, speech_act='question'))
        self.assertIn(WARM_LINE, self.facts_text)
        self.assertEqual(self.repairs, 0)
        self.assertTrue(result['text'].startswith(PROMISE), result['text'])
        self.send('Да')
        self.send('И мне чёрный чай', plan(items('add_items', ('D12', (), 'мне чёрный чай')), reply='Чёрный чай — для вас.',
                                           workflow={'ready_to_checkout': True, 'open_question': False}))
        self.assertNotIn('Пожелание гостя', self.facts_text)
        self.assertEqual(self.cart(), [['D10', 1, ['warm']], ['D12', 1, []]])


class PromptRule(unittest.TestCase):
    def test_rule_and_example_in_prompt(self):
        text = (ROOT / 'prompts' / 'understanding.ru.txt').read_text(encoding='utf-8')
        for needle in ('добавка warm в операции этого хода', '«Какао для ребёнка, можно не горячее?» → offer_add D10 '
                       'recipe ["warm"]', 'Без warm в операции «можно тёплым» не пишите', 'ФАКТЫ «Пожелание гостя»',
                       'напиток не теряйте', '«Для ребёнка» — без вопроса о возрасте', 'Ваш заказ, Пожелание гостя)'):
            self.assertIn(needle, text)
        self.assertLessEqual(len(text), 27200)


if __name__ == '__main__':
    unittest.main()
