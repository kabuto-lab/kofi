"""factual quotation matches typography, not foreign or invented text.

Pure validator calls; no provider, network, persistence or transport.
"""
import copy
from pathlib import Path
import unittest

from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_factual import literal, validate_plan_factual, validate_intent_factual
from core.paradnaya_plan import PlanError

ROOT = Path(__file__).resolve().parents[1]


def plan(*ops, reply='Поняла.', **kw):
    return dict(plan_version=1, reply=reply, operations=list(ops), **kw)


def add(evidence, code='D05'):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': 1, 'recipe': [], 'evidence': evidence}]}


class FactualQuoteNormalization(unittest.TestCase):
    def setUp(self):
        self.catalog = ParadnayaCatalog(ROOT / 'data/paradnaya.json')
        self.state = {'cart': [], 'history': [], 'notes': '', 'version': 0,
                      'quote_key': None, 'requested_pickup_at': None}

    def validate(self, text, payload, state=None):
        state = self.state if state is None else state
        before = copy.deepcopy(state); raw = copy.deepcopy(payload)
        result = validate_plan_factual(payload, text, state, self.catalog)
        self.assertEqual(state, before); self.assertEqual(payload, raw)
        return result

    def assert_rejected(self, text, evidence):
        with self.assertRaises(PlanError) as caught:
            literal(text, evidence)
        self.assertEqual(caught.exception.reason, 'plan_evidence')

    # --- accepted: typography differs, words and order are the customer's ---

    def test_case_yo_whitespace_quotes_dashes_accepted(self):
        cases = [
            ('Латте, пожалуйста', 'латте'),                 # finding: model lowers case
            ('ЛАТТЕ', 'латте'),
            ('ЛАТТЕ', 'Латте'),
            ('хочу латте', 'Латте'),                        # capitalised start of quotation
            ('Ещё латте', 'еще латте'),
            ('Еще латте', 'ещё латте'),
            ('хочу   латте с собой', 'хочу латте с собой'),
            ('хочу латте с собой', 'хочу  латте  с\tсобой'),
            ('латте с\nсобой', 'латте с собой'),
            ('латте «Парадный»', 'латте "Парадный"'),
            ('латте "Парадный"', 'латте «Парадный»'),
            ('латте „Парадный“', 'латте “Парадный”'),
            ('кофе на вынос — два', 'кофе на вынос - два'),
            ('кофе-брейк', 'кофе–брейк'),
            ('кофе‑брейк', 'кофе-брейк'),
            ('мне ‘особый’ латте', "мне 'особый' латте"),
            ('латте', ' латте '),
            ('Латте', 'л'),                                  # one letter: allowed as before, now case-folded
        ]
        for text, evidence in cases:
            with self.subTest(text=text, evidence=evidence):
                self.assertEqual(literal(text, evidence), evidence)
                result = self.validate(text, plan(add(evidence)))
                self.assertEqual(result.errors, []); self.assertTrue(result.ok)
                self.assertEqual(result.proposed_state['cart'][0]['code'], 'D05')

    def test_exact_quotation_unchanged(self):
        for text, evidence in [('латте', 'латте'), ('Латте', 'Латте'), ('ЛАТТЕ', 'ЛАТТЕ'), ('латте', 'атт')]:
            with self.subTest(evidence=evidence):
                self.assertEqual(literal(text, evidence), evidence)

    def test_other_quoted_fields_use_the_same_rule(self):
        result = self.validate('Оформите ПОЖАЛУЙСТА', plan(add('оформите'), {'op': 'checkout_request', 'evidence': 'Оформите пожалуйста'}))
        self.assertEqual(result.errors, [])
        result = self.validate('Латте Через Час', plan(add('латте'), {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 60}, 'evidence': 'через час'}))
        self.assertEqual(result.errors, [])
        raw = {'act': 'book_table', 'reply': 'Проверим заявку.', 'guests': 3, 'guests_evidence': 'трое',
               'time': {'kind': 'table', 'text': 'через час', 'value': {'kind': 'relative', 'minutes': 60}}}
        result = validate_intent_factual(raw, 'Нас Трое, Через час', self.state, self.catalog)
        self.assertEqual(result.errors, []); self.assertEqual(result.guests, 3)
        result = validate_intent_factual(dict(raw, guests_evidence='четверо'), 'Нас Трое, Через час', self.state, self.catalog)
        self.assertIn('plan_evidence', result.errors)

    # --- rejected: content is not a contiguous span of the current message ---

    def test_invented_partial_or_fuzzy_quotation_rejected(self):
        for evidence in ['капучино', 'латте с карамелью', 'латтэ', 'лат те', 'лат-те', 'латте.', 'хочу с собой',
                         'с собой хочу', 'латте собой', 'ЛАТТЕ', 'лАТТЕ', 'ЛАТТЕ С СОБОЙ', 'лат...те', 'лат…те']:
            with self.subTest(evidence=evidence):
                self.assert_rejected('хочу латте с собой', evidence)
                result = self.validate('хочу латте с собой', plan(add(evidence)))
                self.assertIn('plan_evidence', result.errors); self.assertIsNone(result.proposed_state)

    def test_empty_blank_nonstring_and_oversized_rejected(self):
        for evidence in ['', ' ', ' ', ' \t\n', None, 7, ['латте'], {'text': 'латте'}, 'л' * 6001]:
            with self.subTest(evidence=repr(evidence)[:20]):
                self.assert_rejected('латте ' + 'л' * 6000, evidence)
        self.assert_rejected('латте', 'ж')
        self.assert_rejected(None, 'латте')

    def test_quote_from_assistant_reply_rejected(self):
        reply = 'Добавила латте с карамелью. Оформить?'
        for evidence in ['латте с карамелью', 'Оформить', 'добавила латте']:
            with self.subTest(evidence=evidence):
                result = self.validate('да', plan(add(evidence), reply=reply))
                self.assertIn('plan_evidence', result.errors); self.assertIsNone(result.proposed_state)
                result = self.validate('да', plan({'op': 'checkout_request', 'evidence': evidence}, reply=reply))
                self.assertIn('plan_evidence', result.errors); self.assertIsNone(result.proposed_state)

    def test_quote_from_old_or_foreign_message_rejected(self):
        state = dict(copy.deepcopy(self.state), history=[
            {'role': 'user', 'content': 'Хочу Раф с карамелью'},
            {'role': 'assistant', 'content': 'Раф с карамелью — 350 ₽. Добавить?'},
            {'role': 'user', 'content': 'и ЛАТТЕ ещё'}])
        for evidence in ['хочу раф с карамелью', 'раф с карамелью', 'латте еще', 'Добавить']:
            with self.subTest(evidence=evidence):
                result = self.validate('да, давайте', plan(add(evidence)), state)
                self.assertIn('plan_evidence', result.errors); self.assertIsNone(result.proposed_state)
        # Another customer's message is just another text argument: no match.
        self.assert_rejected('Мне капучино', 'латте')
        result = self.validate('да, давайте', plan(add('Да, давайте')), state)
        self.assertEqual(result.errors, [])

    def test_normalization_cannot_join_or_split_words(self):
        for text, evidence in [('латте', 'лат те'), ('лат те', 'латте'), ('кофе брейк', 'кофе-брейк'),
                               ('кофе-брейк', 'кофе брейк'), ('"латте"', 'латте"с'), ('е', 'ё ё')]:
            with self.subTest(text=text, evidence=evidence):
                self.assert_rejected(text, evidence)


if __name__ == '__main__':
    unittest.main()
