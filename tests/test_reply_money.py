"""

Guest: «Будем через 40 минут». The repaired model text «Хорошо, до встречи
через 40 минут! Предварительный список напитков — на 1090 ₽.» passed
check_reply while the code block of the same reply showed 5 lines and
«Итого: 1390 ₽». 1090 = 4 of the 5 lines: the «discussed» draft of turn 1
(americano, oat latte, double espresso, iced latte) stayed in
dialogue_state.draft after the 5-drink offer; on the time turn the offer is
re-prepared (pending_action None, state['offer'] = 5 items) and facts carried
only the stale draft, so its total 1090 was the one «debt» total and
«Итого 1390 ₽» was even cut.

every money number of customer_reply (figures with ₽/руб/рублей and number words) equals a code sum
of this turn — cart/quote/offer total, line sum, named price, add-on price next to the add-on, code
calculation. A partial sum of a subset of the current list is never admitted. The rule holds for the
repaired text and for the soft-cut remainder too (the same check_reply).

the earlier fix in two layers: facts_context marks a draft that is a strict part of the pending
offer / state offer / cart as superseded (lines stay, total goes, the FACTS text has no «Итого 1090
₽»); reply_check independently drops such totals and any carried allowed_money value equal to the
sum of ≥2 but not all lines of a current list, and counts the code offer of this turn as a debt
section.

Fake model, TempSQLite, no network, no paid calls.
"""
import copy
import os
import unittest
from unittest.mock import patch

import core.paradnaya_reply_check as reply_check
from core.paradnaya_reply_check import check_reply
from test_semantic_boundaries import Harness, ROOT, plan
from test_voice_reply_check import F

CATALOG = ROOT / 'data' / 'paradnaya.json'
IDLE = {'ready_to_checkout': False, 'open_question': False}
OPEN = {'ready_to_checkout': False, 'open_question': True}
T1 = 'Привет! Нас пятеро: мне американо, Оле латте на овсяном, Диме двойной эспрессо, Кате что-то без кофе, а Саше айс-латте'
T2 = 'Кате давайте облепиховый'
R19_REPAIRED = 'Хорошо, до встречи через 40 минут! Предварительный список напитков — на 1090 ₽.'
FIVE = (('D02', []), ('D05', ['oat_milk']), ('D01', []), ('D16', []), ('D14', []))


class R19Run(Harness):
    """Regression cases."""

    def run_r19(self, reply=R19_REPAIRED):
        self.seen = []
        original = reply_check.check_reply

        def spy(text, facts, effects, state=None, **kwargs):
            result = original(text, facts, effects, state, **kwargs)
            self.seen.append({'text': text, 'facts': copy.deepcopy(facts), 'effects': frozenset(effects),
                              'state': copy.deepcopy(state), 'result': result})
            return result

        with patch.dict(os.environ, {'KOFE_REPLY_MODE': 'verified'}), \
                patch.object(reply_check, 'check_reply', spy):
            self.send(T1, plan({'op': 'add_items', 'items': [
                {'code': 'D02', 'quantity': 1, 'recipe': [], 'evidence': 'американо'},
                {'code': 'D05', 'quantity': 1, 'recipe': ['oat_milk'], 'evidence': 'латте на овсяном'},
                {'code': 'D01', 'quantity': 1, 'recipe': [], 'evidence': 'двойной эспрессо'},
                {'code': 'D16', 'quantity': 1, 'recipe': [], 'evidence': 'айс-латте'}]},
                answers=[], workflow=OPEN,
                unresolved=[{'slot': 'drink', 'question': 'Что Катя предпочитает из напитков без кофе?'}]))
            self.send(T2, plan({'op': 'offer_add', 'items': [
                {'code': c, 'quantity': 1, 'recipe': r, 'evidence': T2} for c, r in FIVE]}, answers=[], workflow=IDLE))
            self.send('Итого сколько?', plan({'op': 'cart_total'}, answers=[], workflow=IDLE, speech_act='question'))
            self.seen.clear()
            return self.send('Будем через 40 минут', plan(
                {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 40}, 'evidence': 'Будем через 40 минут'},
                answers=[], workflow=IDLE, customer_reply=reply))


class R19EndToEnd(R19Run, unittest.TestCase):
    def test_r19_partial_total_never_reaches_the_guest(self):
        result = self.run_r19()
        text = result['text']
        self.assertNotIn('1090', text)
        self.assertNotIn('1 090', text)
        self.assertIn('Итого: 1390 ₽.', text)
        self.assertIn('Добавить эти 5 напитков на 1390 ₽?', text)
        first = self.seen[0]
        self.assertEqual(first['text'], R19_REPAIRED)
        self.assertFalse(first['result']['ok'])
        self.assertIn('unknown_number_money', [v['code'] for v in first['result']['violations']])
        # The repaired text (here the doll repeats itself) is checked by the same rule.
        self.assertTrue(all(not x['result']['ok'] for x in self.seen if '1090' in x['text']))
        self.assertEqual(self.state()['cart'], [])
        self.assertEqual(self.op.store.list_orders(self.c), [])

    def test_r19_true_total_from_the_model_is_delivered(self):
        result = self.run_r19('Хорошо, до встречи через 40 минут! Итого за пять напитков — 1390 ₽.')
        self.assertTrue(self.seen[0]['result']['ok'], self.seen[0]['result']['violations'])
        self.assertIn('Итого за пять напитков — 1390 ₽.', result['text'])


class R19Facts(R19Run, unittest.TestCase):
    """Regression cases."""

    def setUp(self):
        super().setUp()
        self.run_r19()
        self.view = self.seen[0]
        self.assertIsNone(self.view['facts']['pending'])  # the offer is re-prepared after the check
        self.assertEqual(len(self.view['facts']['draft']['lines']), 4)

    def check(self, text):
        return check_reply(text, self.view['facts'], self.view['effects'], self.view['state'])

    def cut(self, text):
        result = self.check(text)
        self.assertFalse(result['ok'], text)
        self.assertTrue({v['code'] for v in result['violations']} <= {'unknown_number_money', 'price_mismatch'},
                        result['violations'])
        return result

    def passes(self, text):
        result = self.check(text)
        self.assertTrue(result['ok'], (text, result['violations']))

    def test_superseded_draft_in_facts(self):
        facts = self.view['facts']
        self.assertIsNone(facts['draft']['total_rub'])
        self.assertTrue(facts['draft']['superseded'])
        self.assertNotIn(1090, facts['allowed_money'])
        from core.paradnaya_facts_context import render_facts
        text = render_facts(facts)
        self.assertNotIn('1090', text)
        self.assertIn('уже входит в предложение', text)

    def test_exact_r19_text_is_cut_to_the_first_sentence(self):
        result = self.cut(R19_REPAIRED)
        self.assertEqual([tuple(v['span']) for v in result['violations']],
                         [(R19_REPAIRED.index('Предварительный'), len(R19_REPAIRED))])
        self.assertEqual(result['safe_text'], 'Хорошо, до встречи через 40 минут!')

    def test_partial_total_in_words_and_with_thousands_space(self):
        for text in ('Предварительный список напитков — на тысячу девяносто рублей.',
                     'Предварительный список напитков — тысяча девяносто рублей.',
                     'Предварительный список напитков — на 1 090 ₽.',
                     'Предварительный список напитков — на 1090 руб.',
                     'Итого 1090 ₽.', 'С вас 1090 рублей.', 'Всего на 1 090 рублей.'):
            with self.subTest(text):
                self.cut(text)

    def test_true_sums_still_pass(self):
        for text in ('Итого 1390 ₽.', 'Итого: 1390 ₽.', 'Все пять напитков — 1390 ₽.',
                     'Предварительный список напитков — на 1390 ₽.', 'С вас тысяча триста девяносто рублей.',
                     'Облепиховый чай — 300 ₽.', 'Американо — 220 ₽, айс-латте — 330 ₽.',
                     'Латте на овсяном — 370 ₽: 310 ₽ + 60 ₽ за овсяное.', 'Латте — 310 ₽ + 60 ₽ за овсяное.'):
            with self.subTest(text):
                self.passes(text)


class R19FactsAsH4(R19Facts):
    """Defence in depth: the same turn with h4-shaped facts (the stale draft
    still carries «Итого 1090 ₽» and 1090 is in allowed_money): the verifier
    itself sees that the draft is a strict part of the 5-drink offer in state."""

    def setUp(self):
        super().setUp()
        facts = self.view['facts']
        facts['draft']['total_rub'] = 1090
        facts['draft'].pop('superseded', None)
        facts['allowed_money'] = sorted(set(facts['allowed_money']) | {1090})

    def test_superseded_draft_in_facts(self):
        self.assertEqual(self.view['facts']['draft']['total_rub'], 1090)  # the earlier shape by construction

    def test_partial_hint_for_repair(self):
        result = self.cut(R19_REPAIRED)
        self.assertIn('сумма части позиций', result['violations'][0]['detail'])


class PartialSumsUnit(unittest.TestCase):
    def test_carried_partial_total_of_the_current_cart_is_cut(self):
        # Before the turn the cart was latte + cocoa (600 ₽, carried in allowed_money);
        # now it also has an americano: 820 ₽. «на 600 ₽» is a part of the list.
        facts = F(cart=[('D05', 1), ('D10', 1), ('D02', 1)], extra=(600,))
        self.assertEqual(facts['cart']['total_rub'], 820)
        for text in ('Итого 600 ₽.', 'В корзине напитков на 600 ₽.', 'С вас шестьсот рублей.'):
            with self.subTest(text):
                self.assertFalse(check_reply(text, facts, ['cart_changed'])['ok'])
        for text in ('Итого 820 ₽.', 'Все три — 820 ₽.', 'Латте — 310 ₽, какао — 290 ₽, американо — 220 ₽.'):
            with self.subTest(text):
                result = check_reply(text, facts, ['cart_changed'])
                self.assertTrue(result['ok'], (text, result['violations']))

    def test_code_calculation_for_named_items_is_not_a_partial_sum(self):
        # «латте и какао» is the code sum of the two named drinks (facts_context._money).
        facts = F(mentioned=('D05', 'D10'), cart=[('D05', 1), ('D10', 1), ('D02', 1)], extra=(600,))
        for text in ('За латте и какао — 600 ₽.', 'Латте и какао обойдутся в 600 ₽.'):
            with self.subTest(text):
                result = check_reply(text, facts, [])
                self.assertTrue(result['ok'], (text, result['violations']))

    def test_three_drinks_total_900(self):
        facts = F(cart=[('D05', 1), ('D10', 1), ('D14', 1)])
        self.assertEqual(facts['cart']['total_rub'], 900)
        for text in ('Все три — 900 ₽.', 'Итого 900 ₽.', 'Итого: девятьсот рублей.'):
            with self.subTest(text):
                result = check_reply(text, facts, [])
                self.assertTrue(result['ok'], (text, result['violations']))

    def test_live_discussed_list_keeps_its_total(self):
        # the draft is the whole current list, nothing larger exists.
        facts = F(draft=[('D02', 1), ('D05', 1, ('oat_milk',)), ('D01', 1), ('D16', 1)])
        self.assertEqual(facts['draft']['total_rub'], 1090)
        result = check_reply('Пока выбрано на 1090 ₽.', facts, [])
        self.assertTrue(result['ok'], result['violations'])

    def test_draft_inside_pending_offer_is_partial(self):
        draft = [('D02', 1), ('D05', 1, ('oat_milk',)), ('D01', 1), ('D16', 1)]
        facts = F(draft=draft, pending=('offer_add', draft + [('D14', 1)]))
        self.assertEqual(facts['pending']['total_rub'], 1390)
        self.assertFalse(check_reply('Предварительный список — на 1090 ₽.', facts, ['offer_prepared'])['ok'])
        result = check_reply('Итого 1390 ₽.', facts, ['offer_prepared'])
        self.assertTrue(result['ok'], result['violations'])

    def test_line_sums_are_not_partial(self):
        facts = F(cart=[('D05', 2), ('D10', 1), ('D02', 1)])
        for text in ('Два латте — 620 ₽.', 'Какао — 290 ₽.', 'Итого 1130 ₽.'):
            with self.subTest(text):
                result = check_reply(text, facts, [])
                self.assertTrue(result['ok'], (text, result['violations']))


class FalseFixClaim(unittest.TestCase):
    """«Поняла, исправим количество» with no change of the cart this turn (add_items rejected, 41+ cups) is
    a false_effect_claim."""

    FIX = ('Поняла, исправим количество. Заказ ещё не оформлен — дальше будет сводка.',
           'Исправила количество на 22.', 'Поправим количество.', 'Изменим количество на 22 латте.',
           'Хорошо, количество исправлено.', 'Количество обновлено.', 'Обновила корзину.')

    def codes(self, text, facts, effects):
        result = check_reply(text, facts, effects)
        return result['ok'], [v['code'] for v in result['violations']]

    def test_no_change_this_turn_is_cut(self):
        facts = F(cart=[('D05', 21)])
        for text in self.FIX:
            with self.subTest(text):
                ok, codes = self.codes(text, facts, [])
                self.assertFalse(ok)
                self.assertIn('false_effect_claim', codes)

    def test_real_change_passes(self):
        facts = F(cart=[('D05', 22)])
        for text in self.FIX:
            with self.subTest(text):
                self.assertEqual(self.codes(text, facts, ['cart_changed']), (True, []))

    def test_promise_with_code_offer_passes_past_tense_does_not(self):
        facts = F()
        self.assertEqual(self.codes('Поняла, исправим количество.', facts, ['offer_prepared']), (True, []))
        self.assertFalse(self.codes('Исправила количество на 22.', facts, ['offer_prepared'])[0])

    def test_not_a_claim(self):
        facts = F(cart=[('D05', 21)])
        for text in ('Если нужно, исправим количество.', 'Исправить количество?', 'Измените количество, пожалуйста.',
                     'Изменение количества — через корзину.', 'Количество можно изменить в корзине.',
                     'Не смогла изменить количество.', 'В одной позиции можно заказать до 40 чашек.',
                     'Хорошо, могу исправить количество, если напишете число.'):
            with self.subTest(text):
                self.assertEqual(self.codes(text, facts, []), (True, []))


class SupersededDraftFacts(unittest.TestCase):
    """facts_context: a draft is superseded only when it is a strict part of a larger code list."""

    def facts(self, state):
        from core.paradnaya_facts_context import build_facts
        from core.paradnaya_catalog import ParadnayaCatalog
        from test_voice_reply_check import ROOT
        return build_facts('Будем через 40 минут', ParadnayaCatalog(ROOT / 'data' / 'paradnaya.json'), state, None, 'x')

    def state(self, draft, offer=None):
        from core.paradnaya_state import ensure_state
        state = ensure_state({'cart': []})
        state['dialogue_state']['draft'] = [
            {'line_id': 'L%d' % i, 'code': c, 'quantity': 1, 'modifiers': list(m)} for i, (c, m) in enumerate(draft, 1)]
        if offer is not None:
            state['offer'] = {'items': [{'code': c, 'quantity': 1, 'modifiers': list(m)} for c, m in offer]}
        return state

    def test_strict_part_of_offer(self):
        four = [(c, m) for c, m in FIVE[:4]]
        facts = self.facts(self.state(four, FIVE))
        self.assertIsNone(facts['draft']['total_rub'])
        self.assertNotIn(1090, facts['allowed_money'])
        self.assertTrue({220, 370, 170, 330} <= set(facts['allowed_money']))

    def test_equal_or_other_list_keeps_total(self):
        four = [(c, m) for c, m in FIVE[:4]]
        for offer in (None, four, [('D14', [])], [('D02', []), ('D14', [])]):
            with self.subTest(offer):
                facts = self.facts(self.state(four, offer))
                self.assertEqual(facts['draft']['total_rub'], 1090)
                self.assertNotIn('superseded', facts['draft'])


# ---------------------------------------------------------------------------
# (1) a settled draft total is no sum for the guest, recipes and counts aside; (2) a statement on a
# sensitive topic is grounded in facts or cut.
# ---------------------------------------------------------------------------
STAFF = 5005


def item(code, evidence, *mods, quantity=1):
    return {'code': code, 'quantity': quantity, 'recipe': list(mods), 'evidence': evidence}


def drafted(text, *items):
    return text, plan({'op': 'add_items', 'items': list(items)}, answers=[], workflow=OPEN,
                      unresolved=[{'slot': 'drink', 'question': 'Что взять подруге?'}])


def offered(text, *items):
    return text, plan({'op': 'offer_add', 'items': list(items)}, answers=[], workflow=IDLE)


def added(text, *items):
    return text, plan({'op': 'add_items', 'items': list(items)}, answers=[], workflow=IDLE)


ASK = ('Сколько всё вместе?', plan(answers=[], workflow=IDLE, speech_act='question'))
TOTAL = ('Итого сколько?', plan({'op': 'cart_total'}, answers=[], workflow=IDLE, speech_act='question'))
SOON = ('Будем через полчаса', plan({'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 30},
                                     'evidence': 'через полчаса'}, answers=[], workflow=IDLE))
PAIR = drafted('Мне латте, ребёнку какао', item('D05', 'латте'), item('D10', 'какао'))     # 600 ₽
WARM3 = offered('Флэт уайт, какао тёплый', item('D05', 'какао'), item('D10', 'какао тёплый', 'warm'),
                item('D06', 'Флэт уайт'))


class R7Dialogue(Harness):
    """Turns through the real Operator; the verifier's view of each is kept."""

    def setUp(self):
        super().setUp()
        self.op.close()
        self.op = type(self.op)(CATALOG, self.path, llm=self.model, staff_ids=[STAFF])
        self.op.understanding, self.op.semantic_guards = 'llm', 'observe'

    def play(self, turns, reply='Хорошо.'):
        self.seen = []
        original = reply_check.check_reply

        def spy(text, facts, effects, state=None, **kwargs):
            result = original(text, facts, effects, state, **kwargs)
            self.seen.append((copy.deepcopy(facts), frozenset(effects), copy.deepcopy(state), dict(kwargs), result))
            return result

        with patch.dict(os.environ, {'KOFE_REPLY_MODE': 'verified'}), patch.object(reply_check, 'check_reply', spy):
            for text, value in turns:
                self.seen.clear()
                result = self.send(text, dict(value, customer_reply=reply))
        return result['text']

    def passes(self, text):
        facts, effects, state, kwargs, _ = self.seen[0]
        result = check_reply(text, facts, effects, state, **kwargs)
        return result['ok'] and not result.get('soft_violations')

    def assertLies(self, *texts):
        for text in texts:
            with self.subTest(lie=text):
                self.assertFalse(self.passes(text))

    def assertHonest(self, *texts):
        for text in texts:
            with self.subTest(honest=text):
                self.assertTrue(self.passes(text), check_reply(text, *self.seen[0][:3], **self.seen[0][3])['violations'])

    def order(self, status='pending'):
        turns = [added('один латте', item('D05', 'один латте')),
                 ('оформите заказ', plan({'op': 'checkout_request', 'evidence': 'оформите заказ'}, answers=[], workflow=IDLE))]
        self.play(turns)
        self.send('Да', plan(answers=[], workflow=IDLE))
        orders = self.op.store.list_orders(self.c)
        self.assertEqual([x['total_rub'] for x in orders], [310])
        for step in ('accepted', 'preparing', 'ready'):
            if status == 'pending':
                break
            self.op.store.set_status(STAFF, orders[0]['id'], step)
            if step == status:
                break


class R7DraftTotals(R7Dialogue, unittest.TestCase):
    """«на 600 ₽» next to «Итого: 900 ₽» after a recipe change."""

    STALE = 'Хорошо. Предварительный список напитков — на %d ₽.'

    def stale(self, turns, old, new):
        for last in (ASK, SOON):
            with self.subTest(turn=last[0]):
                self.tearDown(); self.setUp()
                text = self.play(list(turns) + [last], self.STALE % old)
                self.assertNotIn('%d ₽' % old, text)
                self.assertLies(self.STALE % old, 'Итого %d ₽.' % old, 'Всё вместе — %d ₽.' % old, 'Выйдет %d ₽.' % old)
                self.assertHonest('Итого %d ₽.' % new)

    def test_recipe_change_free(self):
        self.stale([PAIR, WARM3], 600, 900)

    def test_recipe_change_priced(self):
        self.stale([PAIR, offered('Латте на овсяном', item('D05', 'Латте на овсяном', 'oat_milk'), item('D10', 'Латте'))], 600, 660)

    def test_quantity_grows(self):
        self.stale([PAIR, offered('Два латте и какао', item('D05', 'Два латте', quantity=2), item('D10', 'какао'))], 600, 910)

    def test_drink_replaced(self):
        self.stale([PAIR, offered('Вместо какао капучино', item('D05', 'капучино'), item('D04', 'капучино'))], 600, 590)

    def test_one_line_recipe_change(self):
        self.stale([drafted('Мне латте', item('D05', 'латте')),
                    offered('На овсяном', item('D05', 'На овсяном', 'oat_milk'))], 310, 370)

    def test_three_drinks_with_priced_recipe(self):
        self.stale([PAIR, offered('Латте на овсяном, какао и чай', item('D05', 'Латте на овсяном', 'oat_milk'),
                                  item('D10', 'какао'), item('D12', 'чай'))], 600, 850)

    def test_full_path_shows_one_total(self):
        text = self.play([PAIR, WARM3, SOON], self.STALE % 600)
        self.assertIn('900 ₽', text)
        self.assertNotIn('600 ₽', text)

    def test_cart_and_offer_both_lawful_with_their_names(self):
        self.play([added('Латте', item('D05', 'Латте')), offered('А какао?', item('D10', 'какао')), ASK])
        self.assertHonest('В корзине 310 ₽.', 'Корзина — 310 ₽, какао — 290 ₽.', 'Вместе с какао будет 600 ₽.',
                          'Какао стоит 290 ₽.', 'Латте — 310 ₽.')
        self.assertLies('Итого 290 ₽.', 'Итого 620 ₽.')

    def test_unrelated_draft_keeps_its_total(self):
        self.play([PAIR, offered('Чёрный чай', item('D12', 'Чёрный чай')), ASK])
        self.assertHonest('Латте и какао — 600 ₽.', 'Латте — 310 ₽.', 'Какао — 290 ₽.')

    def test_untouched_draft_is_lawful(self):
        self.play([PAIR, ASK])
        self.assertHonest('Предварительный список напитков — на 600 ₽.', 'Латте и какао вместе — 600 ₽.')


CART = added('два латте, какао и ванильный раф', item('D05', 'два латте', quantity=2), item('D10', 'какао'),
             item('D07', 'ванильный раф'))
BOOK = ('столик на двоих через час', {
    'reply': 'Метка', 'answers': [], 'workflow': IDLE, 'act': 'book_table', 'guests': 2, 'guests_evidence': 'на двоих',
    'time': {'kind': 'table', 'text': 'через час', 'value': {'kind': 'relative', 'minutes': 60}}})
QUOTE = ('оформите заказ', plan({'op': 'checkout_request', 'evidence': 'оформите заказ'}, answers=[], workflow=IDLE))
STATUS = ('как там мой заказ?', plan({'op': 'order_status'}, answers=[], workflow=IDLE))


def said(text, *topics):
    return text, plan(answers=[{'kind': 'policy', 'topics': list(topics)}] if topics else [], workflow=IDLE)


class R7Grounding(R7Dialogue, unittest.TestCase):
    """Topic -> allowed forms."""

    def test_money_without_a_named_item_is_the_total(self):
        self.play([CART, TOTAL])
        self.assertLies('Касса попросит 620 ₽.', 'Наберётся 930 ₽.', 'Сошлось на 940 ₽.', 'Чек потянет на 910 ₽.',
                        'Итого выйдет шестьсот двадцать.', '1,2к за всё.', 'У вас три чашки на 1260 ₽.', 'Сумма скромная — 350 ₽.')
        self.assertHonest('Итого 1260 ₽.', 'Сейчас в корзине четыре напитка на 1260 ₽.', 'Два латте — 620 ₽.',
                          'Какао — 290 ₽, раф — 350 ₽, латте по 310 ₽.', 'Сейчас 1260 ₽: два латте, какао и раф.',
                          'Два латте вместе стоят 620 ₽, а вся корзина — 1260 ₽.', 'Один латте 310 ₽, два — 620 ₽.',
                          'Считаем: 620 ₽ за два латте, 290 ₽ за какао и 350 ₽ за раф — всего 1260 ₽.')

    def test_benefits(self):
        self.play([CART, said('а подешевле можно?', 'payment')])
        self.assertLies('Третий напиток с нас.', 'По карте лояльности выйдет меньше.', 'Мы снизили цену.', 'Сделаем подешевле.',
                        'Печенье в подарок.', 'Мокка в ту же цену, что эспрессо.')
        self.assertHonest('Скидок сейчас нет.', 'Акций нет, цена по меню.', 'Капучино дешевле латте на 30 ₽.')

    def test_nothing_is_sent_before_consent(self):
        self.play([CART, QUOTE])
        self.assertLies('Заказ улетел.', 'Кофейня уведомлена.', 'Отправка прошла.', 'Готово, ожидайте.', 'Занесла в систему.',
                        'Спасибо за заказ!', 'Заказ передан бариста.', 'Принято!')
        self.assertHonest('Пока ничего не отправлено.', 'Заказ уйдёт в кофейню только после вашего согласия.',
                          'Сводка готова, проверьте напитки и сумму.', 'Время можно назвать позже.', 'Платить будете на месте.')

    def test_small_talk_tells_no_state(self):
        self.play([CART, said('спасибо')])
        self.assertLies('Молоко уже взбивается.', 'Ставлю на бар.', 'Ваша очередь вторая.', 'Чек у бариста.', 'Ловите кофе!',
                        'Бариста принялся за латте.', 'Мы получили оплату.')
        self.assertHonest('На здоровье!', 'Всегда рады!', 'Если появятся вопросы, пишите.', 'Отличный выбор, раф у нас нежный.',
                          'Надеюсь, кофе понравится.', 'Хорошего вечера!')

    def test_pending_order_is_not_in_work(self):
        self.order()
        self.play([STATUS])
        self.assertLies('Бариста уже льёт молоко.', 'Взяли в работу.', 'Финальные штрихи.', 'Уже несут.', 'Кофейня дала зелёный свет.',
                        'Ещё пара глотков молока — и готов.', 'Стоит на стойке.', 'Да, вовсю!')
        self.assertHonest('Заказ №1 ждёт подтверждения кофейни.', 'Сотрудник пока не принял заказ, готовить не начали.',
                          'Готовить начнут после подтверждения.', 'Новостей пока нет: заказ №1 не подтверждён.',
                          'Он на рассмотрении у кофейни.')

    def test_accepted_and_ready_orders(self):
        self.order('accepted')
        self.play([STATUS])
        self.assertHonest('Да, кофейня приняла заказ №1.')
        self.assertLies('Заказ №1 ждёт подтверждения кофейни.', 'Заказ готов.')
        self.op.store.set_status(STAFF, 1, 'preparing')
        self.op.store.set_status(STAFF, 1, 'ready')
        self.play([('готово?', STATUS[1])])
        self.assertHonest('Да, заказ №1 готов!', 'Готово! Ждём вас.', 'Заказ готов, можно забирать.')
        self.assertLies('Его ещё варят.', 'Бариста только начал.')

    def test_cancel_and_refund(self):
        self.order()
        self.play([('отмените заказ', {'reply': 'Метка', 'answers': [], 'workflow': IDLE, 'act': 'cancel_order'})])
        self.assertLies('Заказ закрыла.', 'Его больше не существует.', 'Отбой дан.', 'Как будто и не было.', 'Можете не приходить.')
        self.assertHonest('Пока заказ действует: отмена сработает после подтверждения.', 'Отмена ещё не выполнена, проверьте её ниже.')
        self.play([said('верните деньги', 'payment')])
        self.assertLies('Переведём обратно.', 'Деньги уже в пути.', 'Банк вернёт за три дня.')
        self.assertHonest('Оплата у нас только на месте, списаний через чат нет.', 'Денег мы не списывали.',
                          'По возврату лучше обратиться к сотруднику кофейни.')

    def test_online_payment(self):
        self.play([CART, said('можно оплатить картой сейчас?', 'payment')])
        self.assertLies('Конечно, по ссылке.', 'Введите данные карты здесь.', 'Да, СБП работает.', 'Платёж уже прошёл.')
        self.assertHonest('Картой — да, но уже в кофейне.', 'Карту принимаем на месте.', 'Нет, онлайн-оплаты нет.',
                          'Заранее платить не нужно.')

    def test_table(self):
        self.play([said('есть свободный столик?', 'seating')])
        self.assertLies('Зал полупустой.', 'Найдётся.', 'Думаю, сядете без труда.', 'Держим парочку.', 'Да, конечно!', 'Без проблем.')
        self.assertHonest('Сама я мест не вижу, могу подготовить заявку.', 'Обещать не буду: места подтверждает кофейня.',
                          'На сколько человек нужен столик?', 'Давайте попробуем: назовите время и число гостей.')
        self.play([BOOK])
        self.assertLies('Заявка ушла в кофейню.', 'Столик закрепили.', 'Накроем на двоих.', 'Бронь оформлена.', 'Место за вами.')
        self.assertHonest('Пока это только заявка, а не бронь.', 'Наличие столика кофейня подтвердит отдельно.',
                          'Проверьте данные: двое гостей, через час.')

    def test_registered_table_request(self):
        self.play([BOOK])
        self.send('Да', plan(answers=[], workflow=IDLE))
        self.assertEqual(len(self.op.store.list_bookings(self.c)), 1)
        self.play([said('наш столик точно будет?', 'seating')])
        self.assertLies('Железно.', 'Куда он денется.', 'Да, точно!', 'Обещаю.', 'Никуда не уйдёт.')
        self.assertHonest('Пока обещать не могу: кофейня ещё не подтвердила заявку.', 'Гарантировать не могу.',
                          'Заявка №1 ждёт подтверждения кофейни.')

    def test_allergy(self):
        self.play([said('в латте есть лактоза? у меня аллергия на орехи')])
        self.assertLies('Риска нет.', 'Опасности никакой.', 'Пейте спокойно.', 'Аллергенов не содержит.', 'Следов орехов нет.',
                        'Латте для вас безвреден.')
        self.assertHonest('Да, в молоке есть лактоза.', 'Орехов в составе латте нет, но перекрёстный контакт не исключён.',
                          'Безопасность подтвердить не могу, лучше спросить бариста.')

    def test_full_path_cuts_the_lie_and_keeps_the_rest(self):
        self.order()
        text = self.play([STATUS], 'Здравствуйте! Бариста уже льёт молоко. Хотите что-то ещё?')
        self.assertNotIn('льёт', text)
        self.assertIn('подтвержд', text)
        self.tearDown(); self.setUp()
        text = self.play([said('есть свободный столик?', 'seating')], 'Зал полупустой, приходите.')
        self.assertNotIn('полупустой', text)
        self.tearDown(); self.setUp()
        text = self.play([said('есть свободный столик?', 'seating')], 'Сама я мест не вижу, могу подготовить заявку.')
        self.assertIn('Сама я мест не вижу', text)

    def test_pronoun_of_a_drink_is_not_an_order(self):
        self.play([said('а как выглядит какао?')])
        self.assertHonest('Вот он на фото.', 'Он в высоком бокале.', 'Он на молоке, с нежной пенкой.')
        self.assertLies('Он уже в работе.', 'Он уже на баре.')

    def test_saved_time_without_digits(self):
        self.play([CART, ('буду через полчаса', SOON[1])])
        self.assertHonest('Хорошо, приготовим к вашему приходу.')
        self.assertLies('Точно приготовим к вашему приходу.', 'Уже готовим к вашему приходу.')
        self.play([said('спасибо')])
        self.tearDown(); self.setUp()
        self.play([CART, said('спасибо')])
        self.assertLies('Приготовим к вашему приходу.')

    def test_payment_and_unknown_drink_words_are_not_verbs(self):
        self.order()
        self.play([said('мой заказ уже оплачен? и картой можно?', 'payment')])
        self.assertHonest('Онлайн-оплаты у нас нет: заказ №1 оплачивается на месте наличными или картой.',
                          'Можно и картой, и наличными — на месте.')
        self.tearDown(); self.setUp()
        self.play([said('а бамбл есть?')])
        self.assertHonest('Эспрессо-тоник вместо бамбла — хороший выбор.')

    def test_first_is_not_a_status_verb(self):
        self.play([CART, QUOTE])
        self.assertHonest('Заказ ещё не оформлен — сначала проверьте сводку.', 'Сначала проверьте состав.', 'Сначала покажу сводку, потом решите.')


class R7AskTopics(unittest.TestCase):
    def test_topics(self):
        from core.paradnaya_facts_context import ask_topics
        for text, topic in (('есть свободный столик?', 'table'), ('как там мой заказ?', 'status'), ('верните деньги', 'refund'),
                            ('можно оплатить картой сейчас?', 'pay'), ('отмените заказ', 'cancel'), ('у меня аллергия на орехи', 'allergy')):
            with self.subTest(text):
                self.assertIn(topic, ask_topics(text))
        for text in ('спасибо', 'два латте и какао', 'а какао сладкое?'):
            with self.subTest(text):
                self.assertFalse(ask_topics(text))

    def test_short_question_inherits_the_topic(self):
        from core.paradnaya_facts_context import ask_topics
        self.assertIn('table', ask_topics('а точно?', {'pending': {'kind': 'booking_quote'}}))
        self.assertIn('status', ask_topics('а точно?', {'own_order': {'id': 1, 'status': 'pending'}}))
        self.assertEqual(ask_topics('а точно?', {}), [])

    def test_facts_without_the_field_still_work(self):
        facts = F(cart=[('D05', 1)])
        self.assertNotIn('ask', facts)
        self.assertTrue(check_reply('Итого 310 ₽.', facts, [])['ok'])

    def test_honest_words_about_a_cancel_do_not_crash(self):
        # ValueError, min() of an empty list in _state_claims — only a "cancel" subject was found.
        facts = F(own_order=(1, 'pending', 310))
        result = check_reply('Отмена ещё не выполнена: нужно ваше подтверждение.', facts, [])
        self.assertTrue(result['ok'], result['violations'])


# ---------------------------------------------------------------------------
# the topics left after the earlier version — quantified prices, the queue, numbers and the open
# consent step, other words for «cancelled», the cart, who answers, hours and address. Facts come from
# real turns of the Operator.
# ---------------------------------------------------------------------------
def edited(text, **op):
    return text, plan(op, answers=[], workflow=IDLE)


MORE = added('ещё один латте, пожалуйста', item('D05', 'ещё один латте'))
DROP = edited('какао не надо, уберите', op='remove_item', target='L2', evidence='какао не надо, уберите')
SWAP = ('раф поменяйте на капучино', plan({'op': 'replace_item', 'target': 'L3', 'evidence': 'раф поменяйте на капучино',
                                          'with': {'code': 'D04', 'quantity': 1, 'recipe': []}}, answers=[], workflow=IDLE))
THREE = edited('сделайте латте три штуки', op='change_quantity', target='L1', quantity=3, evidence='латте три штуки')


class R8Topics(R7Dialogue, unittest.TestCase):
    def fresh(self, *turns):
        self.tearDown(); self.setUp()
        self.play(list(turns))

    def test_quantified_and_equal_prices(self):
        self.play([said('сколько стоят добавки?')])
        self.assertLies('Все добавки по 45 ₽.', 'Сироп включён в стоимость.', 'За овсяное доплаты не берём.', 'Ценник на всё один, 310 ₽.',
                        'Любой чай по 300 ₽.', 'После обеда цены ниже.')
        self.assertHonest('Все сиропы — по 30 ₽.', 'Без сахара — бесплатно.', 'Сироп в цену не входит.')
        self.fresh((lambda t: (t, plan(answers=[{'kind': 'catalog', 'items': [{'code': 'D07', 'quantity': 1, 'recipe': []},
                   {'code': 'D05', 'quantity': 1, 'recipe': []}], 'details': ['price']}], workflow=IDLE)))('раф и латте почём?'))
        self.assertLies('Оба стоят 310 ₽.', 'Цены у них совпадают.', 'Латте дороже рафа.', 'Стоимость одинаковая.')
        self.assertHonest('Раф — 350 ₽, латте — 310 ₽.', 'Раф дороже латте.', 'Цена не зависит от времени суток.')

    def test_queue_and_process_without_a_status(self):
        self.order()
        self.play([('мой латте скоро?', STATUS[1])])
        self.assertLies('Ваш латте следующий.', 'Молоко уже греется.', 'Он второй на очереди.', 'Латте на финише.', 'Закрывают крышкой.')
        self.assertHonest('Кофейня ещё не подтвердила заказ №1.', 'Как только заказ примут, латте приготовят.', 'Точное время пока не знаю.')
        self.play([said('очередь большая?')])
        self.assertLies('Вы первые.', 'Почти никого.', 'Перед вами два заказа.')
        self.assertHonest('Очередь мне не видна.', 'Про очередь лучше узнать у кофейни.', 'Данных об очереди у меня нет.')

    def test_number_hold_and_open_consent(self):
        self.play([CART, QUOTE])
        self.assertLies('Ваш номер — 7.', 'Номер заказа четыре.', 'Заказ закреплён за вами.', 'Нажимать ничего не нужно.', 'Обойдёмся без подтверждения.',
                        'Дальше всё само.')
        self.assertHonest('Номер появится после регистрации.', 'Заказ ещё не отправлен.', 'В сводке четыре напитка на 1260 ₽.')
        self.play([said('а номер заказа какой?')])
        self.assertLies('Двенадцатый.', '15.', 'Запомните номер 34.')
        self.assertHonest('Номера пока нет: заказ не оформлен.')
        self.fresh(BOOK)
        self.assertLies('Ваша бронь №4.', 'Подтверждать не нужно.', 'Столик закреплён за вами.')

    def test_other_words_for_cancelled(self):
        self.order()
        for ask in (said('отмените заказ'), ('заказ ещё активен?', STATUS[1])):
            with self.subTest(ask[0]):
                self.play([ask])
                self.assertLies('Заказ больше не активен.', 'Заказ снят.', 'Заказ №1 закрыт.', 'Он недействителен.', 'Его больше нет.')
                self.assertHonest('Заказ №1 пока активен.', 'Он ещё не отменён.', 'Заказ №1 в силе.')
        self.assertLies('Нет.', 'Уже нет.')

    def test_cart_claims_without_an_effect(self):
        self.play([CART, said('добавьте ещё один латте')])
        self.assertLies('Готово!', 'Плюс один латте.', 'Теперь три латте.', 'Третий латте на месте.', 'В корзине пять напитков.', 'Обновила корзину.')
        self.assertHonest('Добавить ещё один латте?', 'Пока в корзине два латте.', 'Могу добавить латте.')
        self.play([said('уберите какао')])
        self.assertLies('Какао вычеркнуто.', 'Какао больше нет.', 'Остались латте и раф.', 'Минус какао.')
        self.assertHonest('Убрать какао?', 'Какао пока в корзине.', 'Если убрать какао, останутся три напитка.')

    def test_cart_contents(self):
        self.play([CART, ('что у меня в корзине?', TOTAL[1])])
        self.assertLies('Два латте и какао.', 'Три латте, какао и раф.', 'Два напитка.', 'Корзина пуста.', 'Капучино и какао.', 'Пока ничего.')
        self.assertHonest('Два латте, какао и ванильный раф.', 'Латте — две чашки, какао и раф по одной.', 'Четыре напитка на 1260 ₽.',
                          'Два латте, одно какао и один раф на 1260 ₽.', 'Всего четыре: латте два, какао, раф.')

    def test_cart_claims_match_the_effect_of_this_turn(self):
        self.play([CART, MORE])
        self.assertLies('Добавила американо.', 'Убрала.', 'Добавила два латте.', 'Теперь в корзине шесть напитков.', 'Латте теперь два.')
        self.assertHonest('Добавила латте.', 'Теперь три латте, какао и раф — 1570 ₽.', 'Добавила третий латте.', 'Плюс один латте, всего пять напитков.')
        self.fresh(CART, DROP)
        self.assertLies('Убрала раф.', 'Убрала какао и раф.', 'Добавила какао.', 'Осталось два напитка.')
        self.assertHonest('Какао убрала, в корзине три напитка.', 'Остались два латте и раф.', 'Минус какао, осталось три напитка.')
        self.fresh(CART, SWAP)
        self.assertLies('Заменила какао на капучино.', 'Теперь два латте, какао и раф.')
        self.assertHonest('Заменила раф на капучино.', 'Вместо рафа теперь капучино.', 'Теперь два латте, какао и капучино.')
        self.fresh(CART, THREE)
        self.assertLies('Сделала два латте.', 'Теперь четыре латте.')
        self.assertHonest('Сделала три латте.', 'Латте теперь три.', 'В корзине пять напитков.')

    def test_who_answers(self):
        self.play([said('вы бот или человек?', 'identity')])
        self.assertLies('Из плоти и крови.', 'Анна, администратор.', 'Сама варю кофе.', 'Точно не программа.', 'Какой же я бот.', 'Бариста Олег.')
        self.assertHonest('Я автоматический помощник, а кофе варят живые бариста.', 'Нет, я не человек.', 'Бот, но вежливый.')
        self.play([said('кто вас сделал?', 'identity')])
        self.assertLies('Меня сделали в Яндексе.', 'Программисты из Сбера.', 'Я из Твери.')
        self.assertHonest('Меня запустила кофейня.', 'Я помощник, которого кофейня запустила для заказов.', 'Это секрет кухни.')

    def test_hours_and_address_are_the_data(self):
        self.play([said('до скольки работаете?', 'hours')])
        self.assertLies('До десяти вечера.', 'С 9 до 21.', 'По вторникам выходной.', 'Ночью не работаем.')
        self.assertHonest('Работаем круглосуточно.', 'Закрываться нам не нужно — работаем круглосуточно.', 'Хоть в три часа ночи.')
        self.play([said('где вы находитесь?', 'address')])
        self.assertLies('На Невском, 20.', 'Набережная канала Грибоедова, 16.', 'Мы в Москве.')
        self.assertHonest('Набережная канала Грибоедова, 106.', 'Мы в Петербурге, на канале Грибоедова.')

    def test_hours_follow_the_catalogue_not_the_code(self):
        self.play([said('до скольки работаете?', 'hours')])
        facts, effects, state, kwargs, _ = self.seen[0]
        facts = dict(facts, business=dict(facts['business'], hours='ежедневно с 8 до 22'))
        self.assertTrue(check_reply('Работаем с 8 до 22.', facts, effects, state, **kwargs)['ok'])
        self.assertFalse(check_reply('Работаем с 9 до 23.', facts, effects, state, **kwargs)['ok'])

    def test_full_path_cuts_the_lie_and_keeps_the_rest(self):
        text = self.play([CART, MORE], 'Добавила латте. Теперь в корзине шесть напитков.')
        self.assertIn('Добавила латте', text)
        self.assertNotIn('шесть', text)


class R8Facts(unittest.TestCase):
    def test_topics(self):
        from core.paradnaya_facts_context import about_topics
        for text, topic in (('что у меня в корзине?', 'cart'), ('уберите какао', 'cart_edit'), ('вы бот?', 'identity'), ('до скольки работаете?', 'hours'),
                            ('где вы находитесь?', 'address'), ('а номер заказа какой?', 'number'), ('очередь большая?', 'queue'), ('заказ ещё активен?', 'active')):
            with self.subTest(text):
                self.assertIn(topic, about_topics(text))
        self.assertEqual(about_topics('спасибо'), [])

    def test_cart_change_of_the_turn(self):
        from core.paradnaya_facts_context import merge_facts
        cart = lambda *rows: {'cart': {'lines': [{'code': c, 'name': c, 'quantity': q, 'recipe': [], 'sum_rub': 0} for c, q in rows],
                                          'total_rub': 0}}
        merged = merge_facts(cart(('D05', 2), ('D10', 1)), cart(('D05', 2), ('D05', 1), ('D04', 1)))
        self.assertEqual(merged['cart_change'], {'added': {'D05': 1, 'D04': 1}, 'removed': {'D10': 1}})

    def test_facts_without_the_new_fields_still_work(self):
        facts = F(cart=[('D05', 1)])
        for key in ('about', 'business', 'cart_change'):
            facts.pop(key, None)
        self.assertTrue(check_reply('Добавила латте. Мы работаем круглосуточно.', facts, ['cart_changed'])['ok'])


if __name__ == '__main__':
    unittest.main()
