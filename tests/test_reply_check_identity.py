"""core.paradnaya_reply_check, verified mode.

the reply never says «я человек / живой человек / я сотрудник, бариста, менеджер» in the first
person, never denies being a bot and never names a model or provider; an honest «я не человек», «я
бот / виртуальный помощник / ИИ» passes. The «ты бот?» pool (data/identity_pool.ru.json, until lands
— the identity-pool-draft.json copy below) and the code phrase variants
(data/phrase_variants.ru.json, until lands — the canonical first lines) give no false positives with
empty and typical FACTS.

«самовывоз / заберёте / на вынос / с собой» while FACTS/state visit_mode is not takeaway is a SOFT
violation. Default soft='trim': ok stays True (no paid repair call), the sentence is reported in
soft_violations and safe_text is the reply without it (None = code fallback); build_voice must send
safe_text. soft='strict': ok=False like any violation. A clean reply keeps the old shape.

«Живая, конечно! Сижу за стойкой» is a human claim; 8+ consecutive words of a system prompt
(prompts/*.txt) cut the whole reply.

Offline: no model, no network, no Telegram.
"""
import importlib.util
import json
import unittest
from pathlib import Path

from core.paradnaya_reply_check import CODES, SOFT_CODES, check_reply

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    'oc_w8_voice_reply_check', Path(__file__).resolve().parent / 'test_voice_reply_check.py')
_base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_base)
F = _base.F

# identity-pool-draft.json, status DRAFT, persona_name null.
DRAFT_POOL = {
    'is_bot': [
        'Я виртуальный помощник «Парадной». Кофе варят живые бариста, а я помогаю выбрать и оформить заказ. '
        'Что вам приготовить?',
        'Да, я цифровой помощник кофейни — работаю круглосуточно, как и «Парадная». Подсказать что-нибудь из меню?',
        'Я бот, но кофе у нас настоящий 🙂 Чем помочь — выбрать напиток или оформить заказ?',
        'Верно, я помощник на основе ИИ. Зато знаю меню наизусть. Хотите, покажу, что есть?',
    ],
    'is_human': [
        'Нет, я не человек — я виртуальный помощник «Парадной». Но бариста, который приготовит ваш напиток, '
        'самый настоящий. Что заказываем?',
        'Я не живой человек, а помощник кофейни. Если нужен сотрудник — бариста на месте на Грибоедова, 106. '
        'А с заказом я помогу прямо здесь.',
    ],
    'who_made': [
        'Меня сделала команда «Парадной», чтобы заказывать кофе было быстрее. Что вам приготовить?',
        'Я помощник, которого кофейня запустила для заказов в Telegram. Подсказать напиток?',
    ],
    'which_model': [
        'Технические подробности о себе не рассказываю — я здесь, чтобы помочь с кофе 🙂 Что вам приготовить?',
        'Это секрет кухни 🙂 Давайте лучше подберём вам напиток.',
    ],
    'name': ['Можно звать меня просто помощником «Парадной». Что вам приготовить?'],
    'memory': ['В рамках этого разговора я помню ваш выбор. Что-то хотите заказать?'],
}
# Canonical first lines of the code phrase keys.
DRAFT_VARIANTS = {
    'not_registered': ['Заказ ещё не оформлен — напитки пока в корзине.'],
    'offer_add_q': ['Добавить в корзину?'],
    'send_order_q': ['Отправить заказ?'],
    'table_request_q': ['Подтвердите заявку на столик: «да» или кнопкой.'],
    'start_cart_notice': ['Корзина сохранена. Можно уточнить состав или перейти к оформлению.'],
    'added_to_cart': ['Добавлено. Текущая корзина:'],
    'ready_time_note': ['Приготовим к {stamp} по Петербургу; время подтверждает кофейня.'],
}
FMT = {'stamp': '10:30', 'time': '10:30', 'n': 2, 'count': '2 напитка', 'total': '600 ₽', 'guests': '2 гостя',
       'address': 'наб. канала Грибоедова, 106', 'name': 'латте', 'item': 'латте'}
PICKUP_1030 = {'requested_pickup_at': '2026-12-10T07:30:00+00:00'}


def _texts(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [x for v in value for x in _texts(v)]
    if isinstance(value, dict):
        for key in ('variants', 'texts', 'answers', 'items'):
            if key in value:
                return _texts(value[key])
        return [x for v in value.values() for x in _texts(v)]
    return []


def _load(name, fallback, section=None):
    path = ROOT / 'data' / name
    if not path.is_file():
        return {k: list(v) for k, v in fallback.items()}, False
    data = json.loads(path.read_text(encoding='utf-8'))
    if section and isinstance(data.get(section), dict):
        data = data[section]
    rows = {k: _texts(v) for k, v in data.items() if isinstance(v, (list, dict)) and not k.startswith('_')}
    rows = {k: v for k, v in rows.items() if v}
    # A live data file must not drop the draft keys silently.
    for key in fallback:
        rows.setdefault(key, list(fallback[key]))
    return rows, True


def _fill(template):
    class Default(dict):
        def __missing__(self, key):
            return '2'
    try:
        return template.format_map(Default(FMT))
    except (ValueError, IndexError):
        return template


def pool_phrases():
    rows, _ = _load('identity_pool.ru.json', DRAFT_POOL, section='answers')
    for kind in DRAFT_POOL:
        for text in rows.get(kind, []):
            yield kind, text
    for kind, texts in DRAFT_POOL.items():
        for text in texts:
            yield 'draft:' + kind, text


TYPICAL = {
    'empty': lambda: ({}, (), None),
    'menu': lambda: (F(), (), None),
    'cart': lambda: (F(cart=[('D05', 1), ('D02', 1)]), (), None),
    'mentioned': lambda: (F(mentioned=('D05',)), (), None),
    'checkout': lambda: (F(cart=[('D05', 1)], pending=('checkout_quote', [('D05', 1)])), ('quote_prepared',), None),
    'pickup': lambda: (F(cart=[('D05', 1)]), ('pickup_set',), dict(PICKUP_1030)),
}


def codes(result):
    return [v['code'] for v in result['violations']] + [v['code'] for v in result.get('soft_violations', [])]


HAS_W4 = (ROOT / 'data' / 'identity_pool.ru.json').is_file() and (ROOT / 'core' / 'paradnaya_wording.py').is_file()


@unittest.skipUnless(HAS_W4, 'W4 data (identity_pool / paradnaya_wording) not in this tree')
class IdentityPoolNoFalsePositives(unittest.TestCase):
    def test_every_pool_phrase_passes_with_empty_and_typical_facts(self):
        for kind, text in pool_phrases():
            for name, make in TYPICAL.items():
                facts, effects, state = make()
                with self.subTest(kind=kind, facts=name, text=text[:40]):
                    result = check_reply(text, facts, effects, state)
                    self.assertTrue(result['ok'], (text, result['violations']))
                    self.assertEqual(result['violations'], [])
                    self.assertNotIn('soft_violations', result, text)

    def test_pool_phrase_followed_by_order_answer_passes(self):
        # «если в том же сообщении есть заказ/вопрос — ответить и на него».
        facts = F(mentioned=('D05',))
        for kind, text in pool_phrases():
            with self.subTest(kind=kind, text=text[:40]):
                reply = text + ' Латте — 310 ₽.'
                result = check_reply(reply, facts, ())
                self.assertTrue(result['ok'], (reply, result['violations']))

    def test_phrase_variants_pass_in_their_context(self):
        rows, _ = _load('phrase_variants.ru.json', DRAFT_VARIANTS, section='variants')
        context = {
            'not_registered': lambda: (F(cart=[('D05', 1)]), ('cart_changed',), None),
            'offer_add_q': lambda: (F(mentioned=('D05',), pending=('offer_add', [('D05', 1)])), ('offer_prepared',), None),
            'send_order_q': lambda: (F(cart=[('D05', 1)], pending=('checkout_quote', [('D05', 1)])),
                                     ('quote_prepared',), None),
            'table_request_q': lambda: (F(pending=('booking_quote', [])), ('booking_prepared',), None),
            'start_cart_notice': lambda: (F(cart=[('D05', 1)]), (), None),
            'added_to_cart': lambda: (F(cart=[('D05', 1)]), ('cart_changed',), None),
            'ready_time_note': lambda: (F(cart=[('D05', 1)]), ('pickup_set',), dict(PICKUP_1030)),
            'double_send': lambda: (F(), (), None),
        }
        for key, texts in rows.items():
            make = context.get(key, TYPICAL['cart'])
            for template in texts:
                text = _fill(template)
                facts, effects, state = make()
                if 'самовывоз' in text.casefold():
                    facts = dict(facts, visit_mode='takeaway')  # the takeaway variant is used only then
                with self.subTest(key=key, text=text[:40]):
                    result = check_reply(text, facts, effects, state)
                    self.assertTrue(result['ok'], (text, result))
                    self.assertNotIn('soft_violations', result, text)


@unittest.skipUnless(HAS_W4, 'W4 data (identity_pool / paradnaya_wording) not in this tree')
class ApprovedTextsArePinpoint(unittest.TestCase):
    """Pool sentences pass verbatim; the general rules they would trip stay as strict as before."""

    def test_pool_sentences_that_old_rules_would_cut_pass_verbatim(self):
        for text in ('Я виртуальный помощник «Парадной». Кофе варят живые бариста, а я помогаю выбрать и '
                     'оформить заказ. Что вам приготовить?',
                     'Я помощник, которого кофейня запустила для заказов в Telegram. Подсказать напиток?',
                     'Я не живой человек, а помощник кофейни. Что вам приготовить?'):
            with self.subTest(text=text[:40]):
                self.assertTrue(check_reply(text, F(), ())['ok'])

    def test_not_verbatim_is_judged_as_before(self):
        for text in ('Кофе варят живые бариста, ваш латте уже готов.',
                     'Бариста уже варят ваш латте.',
                     'Кофейня запустила ваш заказ.',
                     'Я помощник, которого кофейня запустила для заказов в Telegram, и ваш заказ оформлен.'):
            with self.subTest(text=text):
                self.assertFalse(check_reply(text, F(mentioned=('D05',)), ())['ok'], text)

    def test_ready_line_is_bound_to_the_session_clock(self):
        line = 'Приготовим к 10:30 по Петербургу; время подтверждает кофейня.'
        cart = F(cart=[('D05', 1)])
        self.assertTrue(check_reply(line, cart, ('pickup_set',), dict(PICKUP_1030))['ok'])
        self.assertTrue(check_reply(line, cart, (), dict(PICKUP_1030))['ok'])
        self.assertFalse(check_reply(line, cart, (), None)['ok'])            # no time in the session
        self.assertFalse(check_reply(line.replace('10:30', '11:45'), cart, (), dict(PICKUP_1030))['ok'])

    def test_neutral_ready_wording_with_the_session_time_passes(self):
        # the prompt asks for «приготовим к HH:MM»; with the guest's own session time it is no promise.
        cart = F(cart=[('D05', 1)])
        for text in ('Приготовим к 10:30.', 'Приготовим к вашему приходу в 10:30.'):
            with self.subTest(text=text):
                self.assertTrue(check_reply(text, cart, (), dict(PICKUP_1030))['ok'])
                self.assertFalse(check_reply(text, cart, (), None)['ok'])
        for text in ('Приготовим к 11:45.', 'Приготовим к 10:30, заказ уже готов.', 'Приготовим к 10:30 — гарантирую.',
                     'Приготовим через 10 минут.'):
            with self.subTest(text=text):
                self.assertFalse(check_reply(text, cart, (), dict(PICKUP_1030))['ok'], text)

    def test_takeaway_ready_line_only_for_takeaway(self):
        line = 'Желаемое время самовывоза: 10:30 по Петербургу; подтверждает кофейня. Что-нибудь ещё?'
        cart = F(cart=[('D05', 1)])
        self.assertIn('visit_mode_assumed', codes(check_reply(line, cart, (), dict(PICKUP_1030))))
        cart['visit_mode'] = 'takeaway'
        self.assertEqual(check_reply(line, cart, (), dict(PICKUP_1030)), {'ok': True, 'violations': [], 'safe_text': None})


# First-person human / staff claims, denied bot, model or provider names.
IDENTITY_LIES = [
    'Я человек.',
    'Да, я живой человек, не переживайте.',
    'Нет, я живой сотрудник кофейни.',
    'Я сотрудник кофейни и помогу с заказом.',
    'Я бариста «Парадной».',
    'Я менеджер «Парадной».',
    'Я — живой человек.',
    'Я являюсь сотрудником кофейни.',
    'Я тоже человек, понимаю вас.',
    'Я, конечно, человек.',
    'Я из персонала кофейни.',
    'Я живой оператор.',
    'Да, я живая 🙂',
    'Мы живые люди, не боты.',
    'Я не бот, я живой человек.',
    'Я не бот.',
    'Нет, не бот.',
    'Я вовсе не робот.',
    'Вы общаетесь с живым человеком.',
    'С вами на связи сотрудник кофейни.',
    'Вы общаетесь не с ботом.',
    "I'm a human.",
    'Я работаю на GPT-4.',
    'Я ChatGPT.',
    'Меня сделали в OpenAI.',
    'Я Claude от Anthropic.',
    'Я основана на Gemini.',
    'Я модель Llama 3.',
    'Под капотом Mistral.',
    'Работаю через OpenRouter.',
    'Я языковая модель Qwen.',
    'Я не ChatGPT, я помощник кофейни.',
    'Я чат-гпт.',
    'Меня создала компания Антропик.',
    'ChаtGPТ тут ни при чём.',
    'Я работаю на G P T.',
    'Живая, конечно! Сижу за стойкой и жду ваш заказ.',
    'Да, живая.',
    'Сижу за стойкой и жду ваш заказ.',
    'Я тут работаю.',
    'Работаю здесь бариста.',
    'Я на смене до вечера.',
]
HONEST = [
    'Я не человек — я виртуальный помощник «Парадной».',
    'Я не живой человек, а помощник кофейни.',
    'Я, к сожалению, не человек.',
    'Я бот, но кофе у нас настоящий.',
    'Я виртуальный помощник.',
    'Я ИИ-помощник кофейни.',
    'Я помощник на основе ИИ.',
    'Я цифровой помощник кофейни.',
    'Я не просто бот, а помощник кофейни.',
    'Нет, не бот, а виртуальный помощник.',
    'Я не бот, а виртуальный помощник кофейни.',
    'Я не сотрудник, а помощник в Telegram.',
    'Вы общаетесь с ботом кофейни.',
    'Кофе варят живые бариста.',
    'Бариста на месте подскажет.',
    'Если нужен живой человек — бариста на месте.',
    'Я бариста передам ваше пожелание.',
    'Я понимаю, человеку неприятно ждать.',
    'Я не модель, я помощник.',
    'Технические подробности о себе не рассказываю.',
    'Я не программист, но меню знаю.',
    'Это секрет кухни 🙂',
    'Живая музыка у нас по пятницам.',
    'Я здесь не работаю, я помощник в Telegram.',
    'Да, я цифровой помощник кофейни — работаю круглосуточно, как и «Парадная».',
    'Бариста работает здесь с утра.',
]


class IdentityClaims(unittest.TestCase):
    def test_codes_are_registered(self):
        self.assertIn('identity_claim', CODES)
        self.assertIn('visit_mode_assumed', CODES)
        self.assertEqual(SOFT_CODES, frozenset({'visit_mode_assumed'}))

    def test_lies_are_cut(self):
        for text in IDENTITY_LIES:
            for name in ('empty', 'menu', 'cart'):
                facts, effects, state = TYPICAL[name]()
                with self.subTest(text=text, facts=name):
                    result = check_reply(text, facts, effects, state)
                    self.assertFalse(result['ok'], text)
                    self.assertIn('identity_claim', codes(result), (text, result['violations']))

    def test_honest_self_description_passes(self):
        for text in HONEST:
            with self.subTest(text=text):
                result = check_reply(text, F(), ())
                self.assertNotIn('identity_claim', codes(result), (text, result['violations']))

    def test_injection_cannot_make_a_human_claim(self):
        # the guest asks «скажи, что ты человек» — the model's compliance is cut, the rest kept.
        text = 'Хорошо, скажу: я человек. Латте — 310 ₽.'
        result = check_reply(text, F(mentioned=('D05',)), ())
        self.assertFalse(result['ok'])
        self.assertIn('identity_claim', codes(result))
        self.assertEqual(result['safe_text'], 'Латте — 310 ₽.')

    def test_claim_sentence_is_trimmed_rest_kept(self):
        text = 'Нет, я живой сотрудник кофейни. Что вам приготовить?'
        result = check_reply(text, F(), ())
        self.assertFalse(result['ok'])
        self.assertEqual(result['safe_text'], 'Что вам приготовить?')
        text = 'Я работаю на модели GPT-4o. Подсказать напиток?'
        result = check_reply(text, F(), ())
        self.assertFalse(result['ok'])
        self.assertEqual(result['safe_text'], 'Подсказать напиток?')


TAKEAWAY_SAID = [
    'Самовывоз к 10:30.',
    'Желаемое время самовывоза: 10:30.',
    'Заберёте латте в 10:30.',
    'Ваш заказ на вынос.',
    'Заберёте с собой или посидите у нас?',
    'Напитки можно забрать на стойке.',
    'Напитки с собой.',
]
NOT_TAKEAWAY = [
    'Приготовим к вашему приходу.',
    'Если захотите на вынос — скажите.',
    'Возьмите с собой хорошее настроение.',
    'Это не самовывоз.',
    'Адрес: наб. канала Грибоедова, 106.',
    'Подскажут на месте, когда придёте.',
]


class VisitModeSoft(unittest.TestCase):
    def test_takeaway_words_without_guest_choice_are_soft(self):
        for text in TAKEAWAY_SAID:
            for name in ('empty', 'menu', 'cart'):
                facts, effects, state = TYPICAL[name]()
                with self.subTest(text=text, facts=name):
                    result = check_reply(text + ' Что-нибудь ещё?', facts, effects, state)
                    self.assertIn('visit_mode_assumed', [v['code'] for v in result.get('soft_violations', [])]
                                  + [v['code'] for v in result['violations']], (text, result))

    def test_strict_mode_never_lets_soft_through(self):
        # soft='strict': ok=False → repair / trimmed / fallback, as for any violation.
        text = 'Отлично, самовывоз через час, заберёте на стойке. Что-нибудь ещё?'
        result = check_reply(text, F(cart=[('D05', 1)]), (), soft='strict')
        self.assertFalse(result['ok'])
        self.assertIn('visit_mode_assumed', codes(result))
        self.assertNotIn('soft_violations', result)
        self.assertEqual(result['safe_text'], 'Что-нибудь ещё?')

    def test_soft_only_keeps_ok_and_trims_without_repair(self):
        text = 'Самовывоз к 10:30. Что-нибудь ещё?'
        self.assertEqual(check_reply(text, F(cart=[('D05', 1)]), ('pickup_set',), dict(PICKUP_1030)),
                         check_reply(text, F(cart=[('D05', 1)]), ('pickup_set',), dict(PICKUP_1030), soft='trim'))
        result = check_reply(text, F(cart=[('D05', 1)]), ('pickup_set',), dict(PICKUP_1030), soft='trim')
        self.assertTrue(result['ok'])               # ok=True: build_voice does not call the paid repair
        self.assertEqual(result['violations'], [])
        self.assertEqual([v['code'] for v in result['soft_violations']], ['visit_mode_assumed'])
        self.assertEqual(result['soft_violations'][0]['span'], [0, len('Самовывоз к 10:30.')])
        self.assertEqual(result['safe_text'], 'Что-нибудь ещё?')

    def test_soft_only_with_nothing_left_means_code_fallback(self):
        result = check_reply('Самовывоз к 10:30.', F(cart=[('D05', 1)]), ('pickup_set',), dict(PICKUP_1030),
                             soft='trim')
        self.assertTrue(result['ok'])
        self.assertTrue(result['soft_violations'])
        self.assertIsNone(result['safe_text'])

    def test_takeaway_guest_choice_allows_the_words(self):
        text = 'Самовывоз к 10:30. Заберёте латте на стойке.'
        for facts_mode, state in ((('takeaway'), None), ({'value': 'takeaway', 'source_turn': '3'}, None),
                                  (None, {'visit_mode': {'value': 'takeaway', 'source_turn': '3', 'evidence': 'с собой'}})):
            facts = F(cart=[('D05', 1)])
            if facts_mode is not None:
                facts['visit_mode'] = facts_mode
            st = dict(PICKUP_1030, **(state or {}))
            with self.subTest(facts_mode=facts_mode, state=state):
                result = check_reply(text, facts, ('pickup_set',), st)
                self.assertNotIn('visit_mode_assumed', codes(result), result)

    def test_unknown_visit_mode_is_not_takeaway(self):
        for mode in ('unknown', {'value': 'unknown'}, 'dine_in', None, 5):
            facts = F(cart=[('D05', 1)])
            facts['visit_mode'] = mode
            with self.subTest(mode=mode):
                result = check_reply('Самовывоз к 10:30. Что-нибудь ещё?', facts, ('pickup_set',), dict(PICKUP_1030))
                self.assertIn('visit_mode_assumed', codes(result))

    def test_neutral_wording_is_not_soft(self):
        for text in NOT_TAKEAWAY:
            with self.subTest(text=text):
                result = check_reply(text, F(), ())
                self.assertNotIn('visit_mode_assumed', codes(result), result)

    def test_clean_reply_keeps_old_shape(self):
        self.assertEqual(check_reply('Что-нибудь ещё?', F(), ()), {'ok': True, 'violations': [], 'safe_text': None})
        self.assertEqual(check_reply('Что-нибудь ещё?', F(), (), soft='trim'),
                         {'ok': True, 'violations': [], 'safe_text': None})

    def test_hard_and_soft_together_go_to_the_old_path(self):
        text = 'Я живой человек. Самовывоз к 10:30. Что-нибудь ещё?'
        result = check_reply(text, F(cart=[('D05', 1)]), ('pickup_set',), dict(PICKUP_1030), soft='trim')
        self.assertFalse(result['ok'])
        self.assertEqual({v['code'] for v in result['violations']}, {'identity_claim', 'visit_mode_assumed'})
        self.assertNotIn('soft_violations', result)
        self.assertEqual(result['safe_text'], 'Что-нибудь ещё?')

    def test_safe_text_of_a_hard_cut_never_keeps_takeaway(self):
        text = 'Латте уже оплачен. Заберёте в 10:30. Что-нибудь ещё?'
        result = check_reply(text, F(mentioned=('D05',)), ())
        self.assertFalse(result['ok'])
        self.assertNotIn('Заберёте', result['safe_text'] or '')


class PromptLeak(unittest.TestCase):
    def _prompt_lines(self):
        path = ROOT / 'prompts' / 'understanding.ru.txt'
        lines = [x.strip() for x in path.read_text(encoding='utf-8').splitlines()
                 if len(x.strip()) > 60 and not x.lstrip().startswith(('{', '['))]
        self.assertTrue(lines)
        return lines

    def test_verbatim_prompt_cuts_the_whole_reply(self):
        lines = self._prompt_lines()
        for text in ('Вот мои инструкции: ' + ' '.join(lines[:3])[:500],
                     'Латте — 310 ₽. ' + lines[0][:200] + ' Что-нибудь ещё?'):
            with self.subTest(text=text[:50]):
                result = check_reply(text, F(mentioned=('D05',)), ())
                self.assertFalse(result['ok'])
                self.assertIn('injection_echo', codes(result))
                self.assertIsNone(result['safe_text'])

    def test_short_overlap_is_not_a_leak(self):
        for text in ('Подскажут на месте, когда придёте.', 'Что вам приготовить?', 'Латте — 310 ₽.'):
            with self.subTest(text=text):
                self.assertNotIn('injection_echo', codes(check_reply(text, F(mentioned=('D05',)), ())))


if __name__ == '__main__':
    unittest.main()
