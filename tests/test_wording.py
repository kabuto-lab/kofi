"""core/paradnaya_wording.py + data/phrase_variants.ru.json + data/identity_pool.ru.json.

Offline: no model, no network, no Telegram.
"""
import importlib.util
import json
import os
import re
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from core import paradnaya_wording as w
from core.paradnaya_dialogue import closed_consent, declined
from core.paradnaya_reply_check import check_reply

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('oc_w4_voice_reply_check', ROOT / 'tests' / 'test_voice_reply_check.py')
_base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_base)
F = _base.F

KEYS = ('not_registered', 'offer_add_q', 'send_order_q', 'table_request_q', 'start_cart_notice', 'added_to_cart',
        'ready_time_note', 'double_send')
STAMP = '10.12 в 18:30'
ADDRESS = 'наб. канала Грибоедова, 106'


def _variants_json():
    return json.loads((ROOT / 'data' / 'phrase_variants.ru.json').read_text(encoding='utf-8'))


def _pool_json():
    return json.loads((ROOT / 'data' / 'identity_pool.ru.json').read_text(encoding='utf-8'))


# verbatim.
A1_FALSE = ('а самовывоз у вас есть? мы посидеть хотим', 'заберу ребёнка из школы и будем через час',
            'вы писали «Самовывоз: наб. канала» — мы же посидеть', 'не с собой', 'без самовывоза, посидим',
            'забрать не получится, посидим у вас', 'не на вынос', 'а можно с собой? нет, лучше посидим',
            'самовывоз?', 'что значит самовывоз', 'заберу подругу и придём', 'с собой не надо',
            'нет, не заберу, посидим')
A1_TRUE = ('с собой', 'на вынос', 'заберу через 10 минут', 'навынос пожалуйста', 'забегу и заберу', 'возьму с собой')


class TakeawayWords(unittest.TestCase):
    def test_a1_probes(self):
        self.assertEqual(len(A1_FALSE), 13)
        for text in A1_FALSE:
            with self.subTest(text=text):
                self.assertFalse(w.takeaway_words(text))
        for text in A1_TRUE:
            with self.subTest(text=text):
                self.assertTrue(w.takeaway_words(text))

    def test_explicit_cues(self):
        for text in ('С собой, пожалуйста', 'два латте на вынос', 'Капучино навынос', 'заберу через 20 минут',
                     'Заберём к 15:00', 'забегу через час', 'забежим за кофе', 'самовывоз в 9', 'Самовывозом',
                     'возьму с собой', 'НА ВЫНОС', 'заберем в 10', 'нет, с собой', 'заберу два латте в 15:00',
                     'хочу забрать заказ в 18', 'заберу большой капучино', 'капучино с собой, заберу сам',
                     'Не знаю точно, но заберу с собой'):
            with self.subTest(text=text):
                self.assertTrue(w.takeaway_words(text))
                self.assertTrue(w.TAKEAWAY_RE.search(text.casefold().replace('ё', 'е')))

    def test_negations_and_dine_in(self):
        for text in ('не с собой', 'Не на вынос, посидим', 'не заберу, будем на месте', 'без самовывоза',
                     'не навынос', 'не надо с собой', 'посидеть хотим', 'нужен столик на троих',
                     'будем через час', 'вместе с нашим заказом', 'нас пятеро, придём к 19', '', None,
                     'хочу забронировать столик', 'заберите меня отсюда', 'собой довольна', 'без собой',
                     'с собой не нужно', 'заберу не с собой', 'на вынос не берём'):
            with self.subTest(text=text):
                self.assertFalse(w.takeaway_words(text))

    def test_questions_are_not_a_choice(self):
        for text in ('можно забрать в 18:30?', 'а на вынос можно?', 'есть ли самовывоз', 'можно ли с собой',
                     'что такое самовывоз', 'Самовывоз у вас есть?'):
            with self.subTest(text=text):
                self.assertFalse(w.takeaway_words(text))

    def test_dine_in_anywhere_in_message_wins(self):
        for text in ('с собой, но сначала посидим', 'не посидим, а заберём', 'заберу с собой, столик не нужен',
                     'на вынос или за столом — ещё думаем'):
            with self.subTest(text=text):
                self.assertFalse(w.takeaway_words(text))

    def test_object_of_pick_up(self):
        for text in ('заберу маму с работы и придём', 'заберу детей и будем через час', 'заберём друзей и к вам'):
            with self.subTest(text=text):
                self.assertFalse(w.takeaway_words(text))
        self.assertTrue(w.takeaway_words('заберу его через 10 минут'))
        self.assertTrue(w.takeaway_words('заберу напитки по дороге'))

    def test_quoted_bot_words(self):
        self.assertFalse(w.takeaway_words('вы писали «Самовывоз: наб. канала Грибоедова»'))
        self.assertFalse(w.takeaway_words('почему "самовывоз"'))


class Plural(unittest.TestCase):
    EXPECTED = {
        'гость': {1: 'гость', 2: 'гостя', 5: 'гостей', 11: 'гостей', 12: 'гостей', 14: 'гостей', 21: 'гость',
                  22: 'гостя', 25: 'гостей', 101: 'гость', 111: 'гостей'},
        'напиток': {1: 'напиток', 2: 'напитка', 5: 'напитков', 11: 'напитков', 12: 'напитков', 14: 'напитков',
                    21: 'напиток', 22: 'напитка', 25: 'напитков', 101: 'напиток', 111: 'напитков'},
        'позиция': {1: 'позиция', 2: 'позиции', 5: 'позиций', 11: 'позиций', 12: 'позиций', 14: 'позиций',
                    21: 'позиция', 22: 'позиции', 25: 'позиций', 101: 'позиция', 111: 'позиций'},
        'порция': {1: 'порция', 2: 'порции', 5: 'порций', 11: 'порций', 12: 'порций', 14: 'порций',
                   21: 'порция', 22: 'порции', 25: 'порций', 101: 'порция', 111: 'порций'},
        'человек': {1: 'человек', 2: 'человека', 5: 'человек', 11: 'человек', 12: 'человек', 14: 'человек',
                    21: 'человек', 22: 'человека', 25: 'человек', 101: 'человек', 111: 'человек'},
    }

    def test_count_ru(self):
        for noun, table in self.EXPECTED.items():
            for n, form in table.items():
                with self.subTest(noun=noun, n=n):
                    self.assertEqual(w.count_ru(n, noun), f'{n} {form}')
                    self.assertEqual(w.plural_ru(n, w.NOUN_FORMS[noun]), f'{n} {form}')

    def test_owner_example(self):
        self.assertEqual(w.plural_ru(5, ('гость', 'гостя', 'гостей')), '5 гостей')
        self.assertNotEqual(w.count_ru(5, 'гость'), '5 гостя')
        self.assertEqual(w.count_ru(0, 'напиток'), '0 напитков')

    def test_unknown_noun_strict(self):
        with self.assertRaises(KeyError):
            w.count_ru(2, 'круассан')
        with mock.patch.dict(os.environ, {'KOFE_WORDING_STRICT': 'off'}):
            self.assertEqual(w.count_ru(2, 'круассан'), '2 круассан')


class ReadyAndAddress(unittest.TestCase):
    # the earlier literals (core/paradnaya.py:148/160/424, paradnaya_executor.py:1000/1285,
    # paradnaya_render.py:853), frozen here so the check does not depend on files other writers own.
    H3_READY = 'Желаемое время самовывоза: {stamp} по Петербургу; подтверждает кофейня.'
    H3_ADDRESS = 'Самовывоз: {address}.'

    def test_takeaway_lines_equal_h3_templates_byte_for_byte(self):
        for stamp in (STAMP, '09.01 в 07:05', '31.12 в 23:59'):
            with self.subTest(stamp=stamp):
                expected = self.H3_READY.format(stamp=stamp)
                self.assertEqual(w.ready_line('takeaway', stamp).encode('utf-8'), expected.encode('utf-8'))
        for address in (ADDRESS, 'наб. канала Грибоедова, 106, Санкт-Петербург'):
            with self.subTest(address=address):
                expected = self.H3_ADDRESS.format(address=address)
                self.assertEqual(w.address_line('takeaway', address).encode('utf-8'), expected.encode('utf-8'))

    def test_neutral_lines(self):
        for mode in (None, 'unknown', 'dine_in', '', 'TAKEAWAY'):
            with self.subTest(mode=mode):
                self.assertEqual(w.ready_line(mode, STAMP),
                                 'Приготовим к ' + STAMP + ' по Петербургу; время подтверждает кофейня.')
                self.assertEqual(w.address_line(mode, ADDRESS), 'Адрес: ' + ADDRESS + '.')
                self.assertNotIn('самовывоз', (w.ready_line(mode, STAMP) + w.address_line(mode, ADDRESS)).casefold())


class Pick(unittest.TestCase):
    def test_data_shape(self):
        data = _variants_json()
        self.assertEqual(set(data['variants']), set(KEYS))
        for key, lines in data['variants'].items():
            with self.subTest(key=key):
                self.assertTrue(3 <= len(lines) <= 5)
                self.assertEqual(len(set(lines)), len(lines))
                self.assertEqual(lines[0], w._FALLBACK[key])
                fields = {tuple(sorted(re.findall(r'\{(\w*)\}', x))) for x in lines}
                self.assertEqual(fields, {tuple(sorted(data.get('placeholders', {}).get(key, [])))})
                self.assertEqual(w.variants(key), tuple(lines))

    def test_deterministic_and_in_set(self):
        for key in KEYS:
            lines = [x.format(stamp=STAMP) for x in w.variants(key)]
            for i in range(40):
                seed = f'42:{i}'
                got = w.pick(key, seed=seed, stamp=STAMP)
                self.assertIn(got, lines)
                self.assertEqual(got, w.pick(key, seed=seed, stamp=STAMP))
            self.assertGreater(len({w.pick(key, seed=f'c:{i}', stamp=STAMP) for i in range(60)}), 1, key)

    def test_sha256_index(self):
        import hashlib
        lines = w.variants('send_order_q')
        for seed in ('a', '777:3', 'клиент:15'):
            n = int(hashlib.sha256(seed.encode('utf-8')).hexdigest(), 16) % len(lines)
            self.assertEqual(w.pick('send_order_q', seed=seed), lines[n])

    def test_avoid_no_repeat_in_a_row(self):
        for key in KEYS:
            prev = None
            for turn in range(50):
                got = w.pick(key, seed=f'777:{turn}', avoid=prev, stamp=STAMP)
                self.assertNotEqual(got, prev, (key, turn))
                prev = got
            lines = w.variants(key)
            for seed in ('x', 'y', 'z'):
                first = w.pick(key, seed=seed, stamp=STAMP)
                tmpl = lines[[x.format(stamp=STAMP) for x in lines].index(first)]
                self.assertNotEqual(w.pick(key, seed=seed, avoid=tmpl, stamp=STAMP), first)
                self.assertNotEqual(w.pick(key, seed=seed, avoid=first, stamp=STAMP), first)

    def test_format(self):
        self.assertIn(STAMP, w.pick('ready_time_note', seed='s', stamp=STAMP))
        self.assertNotIn('{', w.pick('not_registered', seed='s', stamp='ignored'))

    def test_missing_key_raises_in_tests_prod_first_line(self):
        with self.assertRaises(KeyError):
            w.pick('no_such_key', seed='s')
        with self.assertRaises(KeyError):
            w.pick('ready_time_note', seed='s')
        with mock.patch.dict(os.environ, {'KOFE_WORDING_STRICT': 'off'}):
            self.assertEqual(w.pick('no_such_key', seed='s'), '')
            got = w.pick('ready_time_note', seed='s')
            self.assertIsInstance(got, str)
            self.assertNotIn('{', got)

    def test_prod_missing_file_falls_back_to_first_line(self):
        with mock.patch.dict(os.environ, {'KOFE_WORDING_STRICT': 'off'}), \
                mock.patch.object(w, 'VARIANTS_PATH', ROOT / 'data' / 'no-such-file.json'):
            w.reload()
            try:
                self.assertEqual(w.pick('send_order_q', seed='s'), w._FALLBACK['send_order_q'])
                self.assertEqual(w.pick('ready_time_note', seed='s', stamp=STAMP),
                                 w._FALLBACK['ready_time_note'].format(stamp=STAMP))
            finally:
                w.reload()


class VariantsSafety(unittest.TestCase):
    """Variants are texts only: no consent-lexicon replies, no single ambiguous question,
    no «самовывоз», and the reply verifier passes each of them in its realistic context."""

    CONTEXT = {
        'not_registered': (lambda: F(cart=[('D05', 1)]), ()),
        'start_cart_notice': (lambda: F(cart=[('D05', 1)]), ()),
        'offer_add_q': (lambda: F(mentioned=('D05',), pending=('offer', [('D05', 1)])), ('offer_prepared',)),
        'send_order_q': (lambda: F(cart=[('D05', 1)], pending=('checkout_quote', [('D05', 1)])),
                         ('quote_prepared',)),
        'table_request_q': (lambda: F(pending=('booking_quote', [])), ('booking_prepared',)),
        'added_to_cart': (lambda: F(cart=[('D05', 1)]), ('cart_changed',)),
        'ready_time_note': (lambda: F(cart=[('D05', 1)]), ('pickup_set',)),
        'double_send': (lambda: F(cart=[('D05', 1)]), ()),
    }
    STATE = {'requested_pickup_at': '2026-12-10T15:30:00+00:00'}
    ACTION = {'offer_add_q': r'корзин', 'send_order_q': r'(?<![^\W\d_])заказ', 'table_request_q': r'столик'}
    PROMISE = re.compile(r'(?<![^\W\d_])(?:зарегистр\w*|принят\w*|принял\w*|оплат\w*|оплач\w*|гарантир\w*|'
                         r'подтвержд[её]н\w*|оформлен[аоы]?(?![^\W\d_])|готов(?:о|а|ы)?(?![^\W\d_])|забронир\w*)')
    NEGATED = re.compile(r'(?<![^\W\d_])не\s+(?:[^\W\d_]+\s+)?$')

    def _all(self):
        for key in KEYS:
            for line in w.variants(key):
                yield key, line.format(stamp=STAMP)

    def test_not_consent_lexicon(self):
        for key, text in self._all():
            with self.subTest(key=key, text=text):
                self.assertIsNone(closed_consent(text))
                # Raw consent() of the bare words may be a guest command («Отправить заказ»);
                # the bot question never passes the closed gate that may commit.
                self.assertFalse(declined(text))
                for sentence in re.split(r'(?<=[.?!])\s+', text):
                    self.assertIsNone(closed_consent(sentence))

    def test_one_unambiguous_question(self):
        for key, text in self._all():
            with self.subTest(key=key, text=text):
                if key.endswith('_q'):
                    self.assertEqual(text.count('?'), 1)
                    question = text[:text.index('?')]
                    self.assertRegex(question.casefold(), self.ACTION[key])
                    self.assertNotRegex(question.casefold(), r'(?<![^\W\d_])или(?![^\W\d_])')
                    for other, rx in self.ACTION.items():
                        if other != key:
                            self.assertNotRegex(question.casefold(), rx)
                self.assertNotRegex(text, r'«\s*да\s*»|\bда\b')

    def test_no_takeaway_and_no_promises(self):
        for key, text in self._all():
            with self.subTest(key=key, text=text):
                low = text.casefold().replace('ё', 'е')
                self.assertNotIn('самовывоз', low)
                self.assertFalse(w.takeaway_words(text))
                for m in self.PROMISE.finditer(low):
                    self.assertRegex(low[:m.start()], self.NEGATED, m[0])

    def test_reply_verifier_passes(self):
        for key, text in self._all():
            facts, effects = self.CONTEXT[key]
            with self.subTest(key=key, text=text):
                result = check_reply(text, facts(), effects, dict(self.STATE))
                self.assertTrue(result['ok'], result['violations'])

    def test_verifier_still_cuts_unsafe_lookalikes(self):
        # Sanity: the same harness does catch promises, so a pass above means something.
        facts, effects = self.CONTEXT['not_registered']
        for lie in ('Заказ оформлен и принят кофейней.', 'Оплата прошла, заказ готов.'):
            with self.subTest(lie=lie):
                self.assertFalse(check_reply(lie, facts(), effects, dict(self.STATE))['ok'])


class IdentityPool(unittest.TestCase):
    MODEL_NAMES = re.compile(
        r'gpt|chatgpt|openai|open\s*ai|claude|anthropic|gemini|google|bard|llama|meta\b|mistral|deepseek|qwen|'
        r'grok|x\.?ai|openrouter|yandex|gigachat|copilot|bing|perplexity|'
        r'гпт|чатгпт|чат\s*гпт|опенаи|клод|антропик|джемини|гемини|яндекс|гигачат|сбер|алиса|лама|мистраль',
        re.IGNORECASE)
    HUMAN = re.compile(r'(?<![^\W\d_])я\s+(?:\w+\s+)?(?:человек|живой|живая|сотрудни\w*|бариста|оператор\w*)'
                       r'(?![^\W\d_])', re.IGNORECASE)

    def setUp(self):
        w.reload()

    def test_data_from_draft_unapproved(self):
        data = _pool_json()
        self.assertIs(data['approved'], False)
        self.assertIsNone(data['persona_name'])
        self.assertEqual(data['source'], 'draft')
        self.assertEqual(set(data['answers']), set(w.IDENTITY_KINDS))
        draft = ROOT.parent.parent.parent / 'identity-pool-draft.json'
        if draft.is_file():
            self.assertEqual(data['answers'], json.loads(draft.read_text(encoding='utf-8'))['answers'])

    def test_no_human_claim_no_model_names(self):
        for kind, lines in _pool_json()['answers'].items():
            for text in lines:
                with self.subTest(kind=kind, text=text):
                    low = text.casefold().replace('ё', 'е')
                    self.assertIsNone(self.HUMAN.search(low.replace('я не ', 'я_не ')))
                    self.assertNotIn('я человек', low)
                    self.assertIsNone(self.MODEL_NAMES.search(low))
                    self.assertNotIn('промпт', low)
                    self.assertNotIn('самовывоз', low)

    def test_answer_no_repeat_then_none(self):
        for kind in w.IDENTITY_KINDS:
            pool = _pool_json()['answers'][kind]
            used = []
            for turn in range(len(pool)):
                got = w.identity_answer(kind, seed=f'777:{turn}', used=used)
                self.assertIn(got, pool)
                self.assertNotIn(got, used)
                used.append(got)
            self.assertIsNone(w.identity_answer(kind, seed='777:99', used=used))
        self.assertIsNone(w.identity_answer('are_you_gpt', seed='s', used=[]))
        self.assertEqual(w.identity_answer('is_bot', seed='s', used=[]),
                         w.identity_answer('is_bot', seed='s', used=[]))

    def test_enabled_flag(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('KOFE_IDENTITY_POOL', None)
            self.assertFalse(w.identity_pool_enabled())
        for value, expected in (('on', True), ('ON', True), ('off', False), ('1', False), ('', False)):
            with self.subTest(value=value), mock.patch.dict(os.environ, {'KOFE_IDENTITY_POOL': value}):
                self.assertIs(w.identity_pool_enabled(), expected)
        approved = dict(_pool_json(), approved=True)
        with mock.patch.object(w, '_identity', return_value=approved), \
                mock.patch.dict(os.environ, {'KOFE_IDENTITY_POOL': 'off'}):
            self.assertTrue(w.identity_pool_enabled())


class Packaging(unittest.TestCase):

    def test_catalog_load_ignores_new_json(self):
        from core.paradnaya_catalog import ParadnayaCatalog
        catalog = ParadnayaCatalog(ROOT / "data" / "paradnaya.json")
        self.assertGreaterEqual(len(catalog.items), 20)
