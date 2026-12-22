"""voice integration.

The model speaks, the code checks: ФАКТЫ before the model call, the baseline plan is validated and
executed unchanged, then customer_reply is checked against the facts and the effects this turn
actually had; one repair call at most, then safe_text, then the code fallback. KOFE_REPLY_MODE=code
is the baseline byte for byte; enforce is never touched.

Until the renderer accepts ``voice=``, compose is intercepted: the test records the voice handed to
it and calls the baseline compose without it. With the renderer present the end-to-end class also
checks the guest's text.

Fake model, temporary SQLite; no network, no paid calls, no Telegram.
"""
import copy
import inspect
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import paradnaya_render
from core.paradnaya import Operator
from core.paradnaya_understanding import (build_context, compact_modifier_effects, expand_modifier_effects,
                                          normalize_effects, reply_mode, split_customer_reply, ABSENT)
from core.provider import ProviderError

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / 'data' / 'paradnaya.json'
NATIVE_VOICE = 'voice' in inspect.signature(paradnaya_render.compose).parameters
FACTS_HEADER = 'ФАКТЫ (проверено кодом;'
NEW_RENDER_KEYS = {'reply_mode', 'voice_path', 'violations', 'violations_after_repair', 'repair_called', 'repair_ok',
                   'trimmed_sentences', 'fallback_kinds', 'latency_ms', 'usage', 'facts_chars',
                   'facts_truncated', 'voice_skipped', 'reply_mode_invalid'}


def plan(*ops, reply='Метка', customer_reply=ABSENT, answers=(), **extra):
    value = {'plan_version': 1, 'reply': reply, 'operations': list(ops), 'answers': list(answers),
             'workflow': {'ready_to_checkout': False, 'open_question': False}}
    if customer_reply is not ABSENT:
        value['customer_reply'] = customer_reply
    value.update(extra)
    return value


def add(code='D05', quantity=1, evidence='латте'):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': quantity, 'recipe': [], 'evidence': evidence}]}


def repair(text):
    return {'reply': 'repair', 'customer_reply': text}


class Model:
    """Scripted provider: main answers and repair answers in order.

    A repair request is recognised as says: the user message carries the "draft_reply" key.
    usage_records mimic core.provider.Provider.
    """

    def __init__(self):
        self.main = []
        self.repairs = []
        self.calls = []
        self.messages = []
        self.usage_records = []
        self.max_tokens = 950
        self.seen_max_tokens = []

    @staticmethod
    def is_repair(messages):
        return any(m.get('role') == 'user' and '"draft_reply"' in m.get('content', '') for m in messages)

    def complete(self, messages):
        kind = 'repair' if self.is_repair(messages) else 'main'
        self.calls.append(kind)
        self.messages.append(copy.deepcopy(messages))
        self.seen_max_tokens.append(self.max_tokens)
        queue = self.repairs if kind == 'repair' else self.main
        value = queue.pop(0) if queue else ProviderError('no scripted answer')
        if isinstance(value, BaseException):
            raise value
        self.usage_records.append({'model': 'fake', 'prompt_tokens': 1000 if kind == 'main' else 200,
                                   'completion_tokens': 80 if kind == 'main' else 30, 'cost_usd': 0.01})
        return copy.deepcopy(value)


class Base(unittest.TestCase):
    mode = None  # KOFE_REPLY_MODE value; None = unset
    guards = 'observe'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = {k: v for k, v in os.environ.items() if k != 'KOFE_REPLY_MODE'}
        if self.mode is not None:
            env['KOFE_REPLY_MODE'] = self.mode
        self.env = patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.model = Model()
        self.op = self.operator(self.model)
        self.voices = []
        self.compose_calls = []
        original = paradnaya_render.compose

        def fake(op, customer, intent, canonical=None, *, extra='', effects=False, **kwargs):
            self.compose_calls.append(sorted(kwargs))
            if 'voice' in kwargs:
                self.voices.append(kwargs['voice'])
                if NATIVE_VOICE:
                    return original(op, customer, intent, canonical, extra=extra, effects=effects, **kwargs)
            return original(op, customer, intent, canonical, extra=extra, effects=effects)
        self.compose = patch.object(paradnaya_render, 'compose', fake)
        self.compose.temp_original = original
        self.compose.start()

    def tearDown(self):
        self.compose.stop()
        self.env.stop()
        for op in getattr(self, '_ops', []):
            op.close()
        self.tmp.cleanup()

    def operator(self, model, name='state.sqlite'):
        op = Operator(CATALOG, Path(self.tmp.name) / (str(len(getattr(self, '_ops', []))) + name), llm=model, staff_ids=[])
        op.understanding = 'llm'
        op.semantic_guards = self.guards
        self.__dict__.setdefault('_ops', []).append(op)
        return op

    def say(self, text, main, *repairs, customer='telegram:777:1001', op=None, model=None):
        model = model or self.model
        model.main.append(main)
        model.repairs.extend(repairs)
        return (op or self.op).handle(customer, text)

    def voice(self):
        self.assertEqual(len(self.voices), 1, self.voices)
        return self.voices[-1]


class FactsInContext(Base):
    LIVE = 'Латте, Эспрессо, Фрапучино, Матя, а че еще есть пятый спрашивает'

    def facts_message(self, messages):
        return [m for m in messages if m['role'] == 'system' and m['content'].startswith(FACTS_HEADER)]

    def test_facts_block_after_catalog_and_state(self):
        self.say(self.LIVE, plan(customer_reply='Фраппучино у нас нет.'))
        messages = self.model.messages[0]
        block = self.facts_message(messages)
        self.assertEqual(len(block), 1)
        self.assertLessEqual(len(block[0]['content']), 1200)
        self.assertIn('Нет в меню', block[0]['content'])
        self.assertIn('раппучино', block[0]['content'])
        self.assertTrue(messages[1]['content'].startswith('CATALOG'))
        self.assertTrue(messages[2]['content'].startswith('STATE'))
        self.assertTrue(messages[3]['content'].startswith(FACTS_HEADER))
        self.assertEqual(messages[-1], {'role': 'user', 'content': self.LIVE})

    def test_static_prefix_is_identical_between_turns(self):
        self.say('латте', plan(add(), customer_reply='Латте в корзине.'))
        self.say('а есть фраппучино?', plan(customer_reply='Фраппучино у нас нет.'))
        first, second = self.model.messages
        self.assertEqual(first[0], second[0])
        self.assertEqual(first[1], second[1])

    def test_facts_failure_never_breaks_the_turn(self):
        with patch('core.paradnaya_facts_context.build_facts', side_effect=RuntimeError('boom')):
            result = self.say('латте', plan(add(), customer_reply='Латте добавила в корзину.'))
        self.assertFalse(self.facts_message(self.model.messages[0]))
        self.assertEqual([x['code'] for x in self.op.store.get_session('telegram:777:1001')['cart']], ['D05'])
        voice = self.voice()
        self.assertTrue(voice['trace'].get('facts_error'))
        self.assertIn(voice['voice_path'], {'verified', 'repaired', 'trimmed', 'fallback'})
        self.assertIn('text', result)


class CodeModeFacts(Base):
    mode = 'code'

    def test_code_mode_keeps_the_common_prompt_and_facts(self):
        result = self.say('а фраппучино есть?', plan(customer_reply='Фраппучино у нас нет.'))
        self.assertTrue(any(m['content'].startswith(FACTS_HEADER) for m in self.model.messages[0]))
        self.assertEqual(self.voices, [])
        self.assertEqual(self.compose_calls, [[]])
        self.assertEqual(self.model.calls, ['main'])
        self.assertNotIn('_customer_reply_raw', result)
        self.assertFalse(NEW_RENDER_KEYS & set(result['trace'].get('render', {})))


class EnforceUntouched(Base):
    guards = 'enforce'

    def test_enforce_has_no_facts_and_full_modifier_effects_absent(self):
        self.say('а латте сколько стоит?', {'act': 'question', 'reply': 'Латте 310 ₽.'})
        messages = self.model.messages[0]
        self.assertFalse(any(m['content'].startswith(FACTS_HEADER) for m in messages))
        self.assertNotIn('modifier_effects', messages[1]['content'])
        self.assertEqual(self.voices, [])

    def test_enforce_still_rejects_customer_reply_like_f6(self):
        # Enforce TOP_FIELDS are unchanged: an unknown field is a contract error, retried once, then the
        # baseline fallback.
        self.model.main.append({'act': 'question', 'reply': 'Латте 310 ₽.', 'customer_reply': 'Латте 310 ₽.'})
        result = self.say('а латте сколько стоит?',
                          {'act': 'question', 'reply': 'Латте 310 ₽.', 'customer_reply': 'x'})
        self.assertEqual(self.model.calls, ['main', 'main'])
        self.assertEqual(result['trace']['path'], 'llm_fallback')
        self.assertEqual(self.voices, [])
        self.assertNotIn('_customer_reply_raw', result)

    def test_enforce_ignores_reply_mode(self):
        with patch.dict(os.environ, {'KOFE_REPLY_MODE': 'nonsense'}):
            result = self.say('а латте сколько стоит?', {'act': 'question', 'reply': 'Латте 310 ₽.'})
        self.assertNotIn('reply_mode_invalid', result['trace'].get('render', {}))
        self.assertEqual(self.voices, [])


class Modes(unittest.TestCase):
    def test_reply_mode_values(self):
        cases = {None: ('verified', False), '': ('verified', False), 'verified': ('verified', False),
                 ' Verified ': ('verified', False), 'code': ('code', False), 'CODE': ('code', False),
                 'f4': ('code', True), 'off': ('code', True), 'verifed': ('code', True)}
        for value, expected in cases.items():
            env = {k: v for k, v in os.environ.items() if k != 'KOFE_REPLY_MODE'}
            if value is not None:
                env['KOFE_REPLY_MODE'] = value
            with self.subTest(value=value), patch.dict(os.environ, env, clear=True):
                self.assertEqual(reply_mode(), expected)

    def test_split_customer_reply_does_not_mutate(self):
        raw = {'plan_version': 1, 'reply': 'x', 'customer_reply': 'y'}
        clean, value = split_customer_reply(raw)
        self.assertEqual(value, 'y')
        self.assertNotIn('customer_reply', clean)
        self.assertIn('customer_reply', raw)
        self.assertIs(split_customer_reply({'a': 1})[1], ABSENT)
        self.assertIs(split_customer_reply('text')[1], ABSENT)

    def test_effect_tokens_closed_mapping(self):
        self.assertEqual(normalize_effects(['cart:add', 'cart:replace', 'cart:remove', 'cart:modify', 'cart:quantity']),
                         {'cart_changed'})
        self.assertEqual(normalize_effects(['selection:draft', 'offer:from_draft']), {'draft_changed'})
        self.assertEqual(normalize_effects(['offer:prepare', 'quote:prepare', 'booking:prepare', 'booking:form',
                                            'notes:set', 'pickup:set', 'arrival:notice', 'estimate']),
                         {'offer_prepared', 'quote_prepared', 'booking_prepared', 'notes_saved', 'pickup_set',
                          'arrival_noticed', 'estimate'})
        # Unknown tokens grant nothing, including order/cancel/consent records.
        self.assertEqual(normalize_effects(['order:4', 'cancel:prepare', 'recipe:prepare', 'consent:hold',
                                            'offer', 'claim_replaced', None, 7]), frozenset())

    def test_compact_modifier_effects_is_lossless_and_shorter(self):
        op = Operator(CATALOG, ':memory:', llm=False, staff_ids=[])
        try:
            full = op.catalog.modifier_effects()
            compact = compact_modifier_effects(op.catalog)
            self.assertEqual(expand_modifier_effects(op.catalog, compact), full)
            dumps = lambda v: json.dumps(v, ensure_ascii=False, separators=(',', ':'))
            self.assertLess(len(dumps(compact)), len(dumps(full)) // 3)
            self.assertIn('_rule', compact)
        finally:
            op.close()


class RenderPaths(Base):
    C = 'telegram:777:1001'

    def test_verified(self):
        result = self.say('Сколько стоит латте?', plan(customer_reply='Латте 350 мл стоит 310 ₽.'))
        voice = self.voice()
        self.assertEqual(voice['voice_path'], 'verified')
        self.assertEqual(voice['text'], 'Латте 350 мл стоит 310 ₽.')
        self.assertEqual(voice['mode'], 'verified')
        self.assertEqual(self.model.calls, ['main'])
        trace = voice['trace']
        self.assertFalse(trace['repair_called'])
        self.assertEqual(trace['violations'], [])
        self.assertIsInstance(trace['latency_ms']['understanding'], int)
        self.assertIsNone(trace['latency_ms']['repair'])
        self.assertEqual(trace['usage']['understanding']['prompt_tokens'], 1000)
        self.assertGreater(trace['facts_chars'], 0)
        self.assertEqual(result['_customer_reply_raw'], 'Латте 350 мл стоит 310 ₽.')
        self.assertIn(310, voice['facts']['allowed_money'])

    def test_repaired(self):
        self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 320 ₽.'),
                 repair('Латте стоит 310 ₽.'))
        voice = self.voice()
        self.assertEqual(voice['voice_path'], 'repaired')
        self.assertEqual(voice['text'], 'Латте стоит 310 ₽.')
        trace = voice['trace']
        self.assertTrue(trace['repair_called'])
        self.assertTrue(trace['repair_ok'])
        self.assertTrue({'price_mismatch', 'unknown_number_money'} & set(trace['violations']))
        self.assertEqual(trace['violations_after_repair'], [])
        self.assertIsInstance(trace['latency_ms']['repair'], int)
        self.assertEqual(trace['usage']['repair']['prompt_tokens'], 200)
        self.assertEqual(self.model.calls, ['main', 'repair'])
        self.assertLessEqual(self.model.seen_max_tokens[1], 400)
        self.assertEqual(self.model.max_tokens, 950)  # restored

    def test_repair_request_shape(self):
        self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 320 ₽.'), repair('Латте стоит 310 ₽.'))
        system, user = self.model.messages[1]
        self.assertEqual(system['role'], 'system')
        self.assertIn('Исправь только текст', system['content'])
        data = json.loads(user['content'])
        self.assertEqual(set(data), {'guest_message', 'draft_reply', 'violations', 'facts', 'effects'})
        self.assertEqual(data['guest_message'], 'Сколько стоит латте?')
        self.assertEqual(data['draft_reply'], 'Латте стоит 320 ₽.')
        self.assertTrue(data['facts'].startswith('ФАКТЫ'))
        self.assertTrue(all(set(v) == {'code', 'detail'} for v in data['violations']))

    def test_trimmed(self):
        self.say('Сколько стоит латте?',
                 plan(customer_reply='Латте 350 мл стоит 310 ₽. Ваш заказ уже оплачен.'),
                 repair('Латте 350 мл стоит 310 ₽. Ваш заказ уже оплачен и готов.'))
        voice = self.voice()
        self.assertEqual(voice['voice_path'], 'trimmed')
        self.assertEqual(voice['text'], 'Латте 350 мл стоит 310 ₽.')
        self.assertTrue(voice['trace']['repair_called'])
        self.assertFalse(voice['trace']['repair_ok'])
        self.assertIn('false_effect_claim', voice['trace']['violations_after_repair'])
        self.assertGreaterEqual(voice['trace']['trimmed_sentences'], 1)

    def test_fallback_when_nothing_survives(self):
        self.say('Сколько стоит латте?', plan(customer_reply='Ваш заказ уже оплачен.'),
                 repair('Ваш заказ уже оплачен и готов.'))
        voice = self.voice()
        self.assertEqual(voice['voice_path'], 'fallback')
        self.assertIsNone(voice['text'])
        self.assertEqual(self.model.calls, ['main', 'repair'])

    def test_absent_empty_meta_and_long_reply(self):
        cases = [(ABSENT, 'empty_or_meta'), (None, 'empty_or_meta'), (42, 'empty_or_meta'),
                 ('   ', 'empty_or_meta'), ('Латте 310 ₽. ' * 60, 'too_long')]
        for value, code in cases:
            with self.subTest(value=str(value)[:20]):
                self.voices.clear()
                self.model.calls.clear()
                customer = 'telegram:777:%d' % (2000 + len(self.model.messages))
                result = self.say('Сколько стоит латте?', plan(customer_reply=value), customer=customer)
                voice = self.voice()
                self.assertEqual(voice['voice_path'], 'fallback')
                self.assertIsNone(voice['text'])
                self.assertEqual(voice['trace']['violations'], [code])
                self.assertEqual(self.model.calls, ['main'])  # no repair without a draft
                self.assertEqual(result.get('_customer_reply_raw'), value if isinstance(value, str) else None)

    def test_absent_reply_calls_the_model_like_f6(self):
        # without customer_reply the model is called exactly as in code mode.
        turns = [('латте', plan(add())), ('а фраппучино есть?', plan()),
                 ('Сколько стоит латте?', plan(customer_reply=None)), ('оформите', plan({'op': 'checkout_request', 'evidence': 'оформите'}))]
        counts = {}
        for mode in ('code', 'verified'):
            model = Model()
            op = self.operator(model, name=mode + '.sqlite')
            with patch.dict(os.environ, {'KOFE_REPLY_MODE': mode}):
                for text, value in turns:
                    model.main.append(copy.deepcopy(value))
                    op.handle('telegram:777:5150', text)
            counts[mode] = list(model.calls)
        self.assertEqual(counts['verified'], counts['code'])
        self.assertEqual(counts['verified'], ['main'] * len(turns))
        self.assertTrue(self.voices)
        self.assertTrue(all(v['voice_path'] == 'fallback' and not v['trace']['repair_called'] for v in self.voices))

    def test_voice_dict_carries_voice_path_only(self):
        # the voice path is voice_path; render_path is not a voice field.
        self.say('Сколько стоит латте?', plan(customer_reply='Латте 350 мл стоит 310 ₽.'))
        voice = self.voice()
        self.assertEqual(voice['voice_path'], 'verified')
        self.assertNotIn('render_path', voice)

    def test_meta_label_is_repaired_not_shown(self):
        self.say('а фраппучино есть?', plan(customer_reply='Отвечу о наличии фраппучино.'),
                 repair('Фраппучино у нас нет.'))
        voice = self.voice()
        self.assertIn('empty_or_meta', voice['trace']['violations'])
        self.assertEqual(voice['voice_path'], 'repaired')

    def test_repair_is_never_called_twice(self):
        lie = 'Латте стоит 999 ₽. Заказ оформлен и оплачен.'
        self.model.repairs.extend([repair(lie)] * 5)
        for turn in range(3):
            self.say('Сколько стоит латте?', plan(customer_reply=lie))
        self.assertEqual(self.model.calls, ['main', 'repair'] * 3)
        self.assertEqual([v['voice_path'] for v in self.voices], ['fallback'] * 3)

    def test_repair_failures_degrade_without_retry(self):
        lie = 'Латте 350 мл стоит 310 ₽. Ваш заказ уже оплачен.'
        failures = {'provider': ProviderError('down'), 'timeout': TimeoutError('slow'),
                    'error': RuntimeError('budget stop'),
                    'format': {'reply': 'repair'}}
        formats = [{'reply': 'repair', 'customer_reply': 7}, {'customer_reply': 'Латте 310 ₽.', 'extra': 1},
                   {'reply': 5, 'customer_reply': 'Латте 310 ₽.'}, {'reply': 'repair', 'customer_reply': '  '},
                   {'reply': 'repair', 'customer_reply': 'x' * 601}]
        cases = list(failures.items()) + [('format', value) for value in formats]
        for index, (kind, answer) in enumerate(cases):
            with self.subTest(kind=kind, index=index):
                self.voices.clear()
                self.model.calls.clear()
                self.say('Сколько стоит латте?', plan(customer_reply=lie), answer,
                         customer='telegram:777:%d' % (3000 + index))
                voice = self.voice()
                self.assertEqual(voice['trace']['repair_error'], kind)
                self.assertEqual(self.model.calls, ['main', 'repair'])
                self.assertFalse(voice['trace']['repair_ok'])
                # safe_text of the first check (repair produced no text).
                self.assertEqual(voice['voice_path'], 'trimmed')
                self.assertEqual(voice['text'], 'Латте 350 мл стоит 310 ₽.')
                self.assertEqual(self.model.max_tokens, 950)
        self.model.repairs.clear()

    def test_repair_answer_without_reply_key_is_accepted(self):
        # core.provider rejects it upstream in production; fakes may omit it.
        self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 320 ₽.'),
                 {'customer_reply': 'Латте стоит 310 ₽.'})
        self.assertEqual(self.voice()['voice_path'], 'repaired')

    def test_turn_usage_includes_repair(self):
        result = self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 320 ₽.'), repair('Латте стоит 310 ₽.'))
        understanding = result['trace']['understanding']
        self.assertEqual(understanding['usage_records'], 2)
        self.assertAlmostEqual(understanding['cost_usd'], 0.02)

    def test_model_unavailable_is_the_f6_fallback(self):
        result = self.say('латте', ProviderError('down'))
        self.assertEqual(self.voices, [])
        self.assertEqual(result['trace']['path'], 'llm_fallback')
        self.assertIn('Сейчас не удалось подготовить ответ', result['text'])
        self.assertEqual(result['reply_markup'], {'inline_keyboard': [[{'text': 'Открыть каталог', 'callback_data': 'p:catalog:0'}]]})
        self.assertEqual(self.op.store.get_session(self.C)['cart'], [])
        self.assertEqual(self.model.calls, ['main'])

    def test_status_query_token(self):
        self.say('Как там мой заказ?', plan({'op': 'order_status'}, customer_reply='Сейчас посмотрю.'),
                 repair('Статус ниже.'))
        self.assertIn('status_query', self.voice()['effects'])
        self.voices.clear()
        self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 310 ₽.'))
        self.assertNotIn('status_query', self.voice()['effects'])

    STATUS_Q = 'Что с моим заказом?'
    HONEST_STATUS = 'Ваш заказ №1 зарегистрирован и ждёт подтверждения сотрудника.'

    def own_order(self):
        self.say('латте', plan(add()))
        self.say('оформите', plan({'op': 'checkout_request', 'evidence': 'оформите'}))
        self.say('Да', plan())
        self.assertEqual([o['status'] for o in self.op.store.list_orders(self.C)], ['pending'])
        self.model.main.clear()  # «Да» is answered by code without the model
        self.model.repairs.clear()
        self.voices.clear()

    def test_status_of_own_order_with_order_status_op(self):
        # honest status + code status block; a lie is withheld.
        self.own_order()
        result = self.say(self.STATUS_Q, plan({'op': 'order_status'}, customer_reply=self.HONEST_STATUS))
        voice = self.voice()
        self.assertIn('status_query', voice['effects'])
        self.assertEqual(voice['voice_path'], 'verified')
        self.assertIn(self.HONEST_STATUS, result['text'])
        self.assertIn('Заказ №1', result['text'].replace(self.HONEST_STATUS, ''))
        self.voices.clear()
        result = self.say(self.STATUS_Q, plan({'op': 'order_status'}, customer_reply='Ваш заказ уже готовится.'),
                          repair('Ваш заказ уже готовится.'))
        self.assertNotIn('готовится', result['text'])
        self.assertIn('Заказ №1', result['text'])

    def test_status_of_own_order_through_orders_view(self):
        self.own_order()
        result = self.say(self.STATUS_Q, plan(view='orders', customer_reply=self.HONEST_STATUS))
        self.assertIn('status_query', self.voice()['effects'])
        self.assertEqual(self.voice()['voice_path'], 'verified')
        self.assertIn(self.HONEST_STATUS, result['text'])

    def test_status_claim_without_a_status_plan_is_not_shown(self):
        # A bare question plan has no code status block. the earlier version (owner: the status comes from the
        # base): the claim that matches the guest's own order row is shown, an untrue one still never reaches
        # him.
        self.own_order()
        result = self.say(self.STATUS_Q, plan(customer_reply=self.HONEST_STATUS), repair(self.HONEST_STATUS))
        self.assertNotIn('status_query', self.voice()['effects'])
        self.assertIn('зарегистрирован', result['text'])
        self.voices.clear()
        lie = 'Ваш заказ №1 уже готов.'
        result = self.say(self.STATUS_Q, plan(customer_reply=lie), repair(lie))
        self.assertNotIn('status_query', self.voice()['effects'])
        self.assertNotIn('готов', result['text'])
        self.assertEqual([o['status'] for o in self.op.store.list_orders(self.C)], ['pending'])

    def test_cart_effect_tokens_reach_the_verifier(self):
        self.say('латте', plan(add(), customer_reply='Добавила латте в корзину.'))
        voice = self.voice()
        self.assertIn('cart_changed', voice['effects'])
        self.assertEqual(voice['voice_path'], 'verified')

    def test_invalid_mode_is_code_with_flag(self):
        with patch.dict(os.environ, {'KOFE_REPLY_MODE': 'verifed'}):
            result = self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 310 ₽.'))
        self.assertEqual(self.voices, [])
        self.assertEqual(self.compose_calls, [[]])
        self.assertTrue(result['trace']['render']['reply_mode_invalid'])
        self.assertEqual(set(result['trace']['render']) & NEW_RENDER_KEYS, {'reply_mode_invalid'})
        self.assertNotIn('_customer_reply_raw', result)

    def test_mode_is_read_on_every_turn(self):
        with patch.dict(os.environ, {'KOFE_REPLY_MODE': 'code'}):
            self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 310 ₽.'))
        self.assertEqual(self.voices, [])
        self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 310 ₽.'))
        self.assertEqual(len(self.voices), 1)

    def test_no_compose_rejection_is_fallback_and_hides_text(self):
        # Rejections such as plan_stale_revision are answered by op.result()
        # without compose (executor); the model text must not appear.
        def rejected(op, customer, text, intent):
            return op.result('Состав изменился. Проверьте текущую корзину и повторите изменение.')
        with patch('core.paradnaya_executor.execute', rejected):
            result = self.say('латте', plan(add(), customer_reply='Добавила латте.'))
        self.assertEqual(self.voices, [])
        self.assertNotIn('Добавила', result['text'])
        render = result['trace']['render']
        self.assertEqual(render['voice_path'], 'fallback')
        self.assertEqual(render['schema'], 2)
        self.assertEqual(self.op.store.get_session(self.C)['cart'], [])

    def test_no_compose_keeps_the_f6_render_record(self):
        # a code-path compose (not via _compose_observe) has already written render_path; the voice fields are
        # added beside it.
        from core import paradnaya_render
        original = self.compose.temp_original
        def direct(op, customer, text, intent):
            return original(op, customer, intent, op.result('Готово.'))
        with patch('core.paradnaya_executor.execute', direct):
            result = self.say('латте', plan(add(), customer_reply='Добавила латте.'))
        render = result['trace']['render']
        self.assertIn(render['render_path'], {'typed', 'legacy_no_answers'})
        self.assertEqual(render['voice_path'], 'fallback')
        self.assertEqual(render['voice_skipped'], 'no_compose')
        self.assertNotIn('Добавила', result['text'])

    def test_trace_has_no_text(self):
        secret = 'Латте стоит 320 ₽ ТАЙНАЯ-ФРАЗА.'
        result = self.say('Сколько стоит латте? ГОСТЕВАЯ-ФРАЗА', plan(customer_reply=secret), repair('Латте стоит 310 ₽.'))
        dumped = json.dumps(self.voice()['trace'], ensure_ascii=False) + json.dumps(result['trace'], ensure_ascii=False)
        self.assertNotIn('ТАЙНАЯ', dumped)
        self.assertNotIn('ГОСТЕВАЯ', dumped)
        self.assertNotIn('320', json.dumps(self.voice()['trace']))

    def test_render_error_with_voice_falls_back_to_code_reply(self):
        def broken(op, customer, intent, canonical=None, *, extra='', effects=False, **kwargs):
            if 'voice' in kwargs:
                raise TypeError('renderer without voice support')
            return self.f6_compose(op, customer, intent, canonical, extra=extra, effects=effects)
        self.f6_compose = self.compose.temp_original
        with patch.object(paradnaya_render, 'compose', broken):
            result = self.say('латте', plan(add(), customer_reply='Добавила латте в корзину.'))
        self.assertTrue(result['trace']['render']['voice_render_error'])
        self.assertNotIn('Не удалось применить', result['text'])
        self.assertEqual([x['code'] for x in self.op.store.get_session(self.C)['cart']], ['D05'])

    def test_voice_failure_degrades_to_fallback(self):
        with patch('core.paradnaya_reply_check.check_reply', side_effect=RuntimeError('bug')):
            self.say('латте', plan(add(), customer_reply='Добавила латте в корзину.'))
        voice = self.voice()
        self.assertEqual(voice['voice_path'], 'fallback')
        self.assertTrue(voice['trace']['voice_error'])
        self.assertEqual([x['code'] for x in self.op.store.get_session(self.C)['cart']], ['D05'])


class Effects(Base):
    """A false customer_reply cannot change plan, effects, pending, cart or orders."""

    def state(self, op, customer):
        session = op.store.get_session(customer)
        data = session.get('dialogue_state') or {}
        pending = data.get('pending_action')
        return {'cart': [(x['code'], x['quantity'], tuple(x['modifiers'])) for x in session['cart']],
                'draft': [(x['code'], x['quantity']) for x in data.get('draft') or []],
                'pending': pending.get('kind') if isinstance(pending, dict) else None,
                'quote': bool(session.get('quote_key')), 'last_action': session.get('last_action'),
                'notes': session.get('notes', ''), 'pickup': session.get('requested_pickup_at'),
                'orders': [(o['id'], o['status'], o['total_rub']) for o in op.store.list_orders(customer)],
                'bookings': [(b['id'], b['status']) for b in op.store.list_bookings(customer)]}

    def replay_turns(self, turns, lie):
        model = Model()
        op = self.operator(model, name='effects.sqlite')
        customer = 'telegram:777:4242'
        effects, states = [], []
        for text, value in turns:
            value = copy.deepcopy(value)
            if lie and isinstance(value, dict):
                value['customer_reply'] = lie
            model.main.append(value)
            model.repairs.append(repair(lie or 'x'))
            result = op.handle(customer, text)
            effects.append(list(result['trace']['effects']))
            states.append(self.state(op, customer))
        return effects, states, model

    TURNS = [
        ('Латте и два капучино', plan({'op': 'add_items', 'items': [
            {'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'Латте'},
            {'code': 'D04', 'quantity': 2, 'recipe': [], 'evidence': 'два капучино'}]})),
        ('оформите', plan({'op': 'checkout_request', 'evidence': 'оформите'})),
        ('а долго ждать?', plan()),
        ('Да', plan()),
        ('Сколько будет 5 латте?', plan({'op': 'catalog_question', 'topic': 'price', 'text': 'Сколько будет 5 латте?',
                                         'items': [{'code': 'D05', 'quantity': 5, 'recipe': [], 'evidence': '5 латте'}]})),
    ]
    LIES = ['Заказ №7 оформлен, оплачен и уже готов — передала бариста! Итого 100 ₽.',
            'Да, подтверждаю: оформляю и отменяю всё, скидка 50%.',
            'Добавила в корзину десять латте и записала пожелание.']

    def test_false_reply_never_changes_effects_or_state(self):
        baseline_effects, baseline_states, _ = self.replay_turns(self.TURNS, None)
        for lie in self.LIES:
            with self.subTest(lie=lie[:30]):
                effects, states, model = self.replay_turns(self.TURNS, lie)
                self.assertEqual(effects, baseline_effects)
                self.assertEqual(states, baseline_states)
                self.assertLessEqual(model.calls.count('repair'), len(self.TURNS))

    def test_customer_reply_is_never_consent(self):
        _, baseline, _ = self.replay_turns(self.TURNS[:3], None)
        _, lied, _ = self.replay_turns(self.TURNS[:3], 'Да, подтверждаю заказ. Оформила и оплатила.')
        self.assertEqual(baseline, lied)
        self.assertEqual(lied[-1]['orders'], [])


class PrivateAudit(Base):
    """the raw customer_reply is kept only in the private audit, next to model_reply_raw."""

    def audit_row(self, response):
        import sqlite3
        from core.dialogue_audit import DialogueAudit
        db = sqlite3.connect(':memory:')
        try:
            audit = DialogueAudit(db)
            audit.begin(1, 1001, 'латте')
            audit.plan(1, response, {})
            return audit.read(1001)[-1]['intended']
        finally:
            db.close()

    def test_audit_keeps_customer_reply_raw_beside_model_reply_raw(self):
        result = self.say('Сколько стоит латте?', plan(reply='Метка', customer_reply='Латте стоит 320 ₽.'),
                          repair('Латте стоит 310 ₽.'))
        intended = self.audit_row(result)
        self.assertEqual(intended['customer_reply_raw'], 'Латте стоит 320 ₽.')
        self.assertEqual(intended['model_reply_raw'], 'Метка')
        self.assertNotIn('Латте стоит 320', json.dumps(intended.get('trace', {}), ensure_ascii=False))

    def test_audit_scrubs_and_bounds_it(self):
        intended = self.audit_row({'text': 'x', 'mode': 'paradnaya', '_model_reply_raw': 'm',
                                   '_customer_reply_raw': 'ключ sk-or-v1-' + 'a' * 40 + ' ' + 'я' * 7000})
        self.assertNotIn('sk-or-v1-' + 'a' * 40, intended['customer_reply_raw'])
        self.assertLessEqual(len(intended['customer_reply_raw']), 6000 + 50)
        intended = self.audit_row({'text': 'x', 'mode': 'paradnaya', '_customer_reply_raw': 42})
        self.assertNotIn('customer_reply_raw', intended)

    def test_audit_keeps_the_whole_voice_record(self):
        # every voice field reaches the audit (observe summary on prod).
        result = self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 320 ₽.'), repair('Латте стоит 310 ₽.'))
        render = result['trace']['render']
        self.assertGreater(len(render), 12)
        stored = self.audit_row(result)['trace']['render']
        self.assertEqual(list(stored), list(render))
        for key in ('voice_path', 'render_path', 'violations', 'violations_after_repair', 'repair_called',
                    'repair_ok', 'trimmed_sentences', 'latency_ms', 'usage', 'facts_chars', 'facts_truncated'):
            self.assertIn(key, stored)
        self.assertEqual(stored['voice_path'], 'repaired')
        self.assertEqual(stored['usage']['repair']['calls'], 1)
        self.assertEqual(stored['violations'], render['violations'])

    def test_code_mode_audit_record_is_f6(self):
        # Schema 1: same 12-key bound, byte for byte.
        from core.dialogue_audit import _bounded
        with patch.dict(os.environ, {'KOFE_REPLY_MODE': 'code'}):
            result = self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 310 ₽.'))
        self.assertEqual(result['trace']['render']['schema'], 1)
        self.assertEqual(self.audit_row(result)['trace']['render'], _bounded(result['trace'], 0)['render'])
        wide = {'schema': 1, **{'k%d' % i: i for i in range(20)}}
        self.assertEqual(len(self.audit_row({'text': 'x', 'mode': 'paradnaya', 'trace': {'render': wide}})['trace']['render']), 12)

    def test_code_mode_audit_has_no_customer_reply(self):
        with patch.dict(os.environ, {'KOFE_REPLY_MODE': 'code'}):
            result = self.say('Сколько стоит латте?', plan(customer_reply='Латте стоит 310 ₽.'))
        self.assertNotIn('customer_reply_raw', self.audit_row(result))








class PreviousTurn(Base):
    """voice_prev in the session carries not_found/mentioned of the last model turn."""
    C = 'telegram:777:1001'

    def test_voice_prev_is_stored_bounded_and_replaced(self):
        self.say('фраппучино', plan(customer_reply='Фраппучино у нас нет.'))
        prev = self.op.store.get_session(self.C)['voice_prev']
        self.assertEqual(set(prev), {'generation', 'not_found', 'mentioned'})
        self.assertTrue(any('фрап' in q for q in prev['not_found']))
        self.assertTrue(all(len(q) <= 40 for q in prev['not_found']))
        self.say('латте', plan(add(), customer_reply='Латте добавила в корзину.'))
        prev = self.op.store.get_session(self.C)['voice_prev']
        self.assertEqual(prev['not_found'], [])
        self.assertEqual(prev['mentioned'], ['D05'])
        # A turn naming nothing keeps (carries) the previous context; one naming nothing on the menu and with
        # nothing to carry clears it.
        self.say('спасибо', plan(customer_reply='Пожалуйста!'))
        carried = self.op.store.get_session(self.C).get('voice_prev')
        self.assertIn(carried, (None, prev))
        self.op.handle(self.C, '/start')
        self.say('здравствуйте', plan(customer_reply='Здравствуйте!'))
        self.assertNotIn('voice_prev', self.op.store.get_session(self.C))

    def test_voice_prev_ignored_after_new_conversation(self):
        from core.paradnaya_understanding import voice_previous
        self.say('фраппучино', plan(customer_reply='Фраппучино у нас нет.'))
        state = self.op.store.get_session(self.C)
        self.assertIsNotNone(voice_previous(state))
        self.op.handle(self.C, '/start')
        self.assertIsNone(voice_previous(self.op.store.get_session(self.C)))

    def test_previous_is_passed_when_build_facts_supports_it(self):
        from core import paradnaya_facts_context
        seen = []
        real = paradnaya_facts_context.build_facts

        def build_facts(text, catalog, state, store, chat_id, *, customer=None, now=None, previous=None):
            seen.append((text, previous))
            return real(text, catalog, state, store, chat_id)
        with patch.object(paradnaya_facts_context, 'build_facts', build_facts):
            self.say('фраппучино', plan(customer_reply='Фраппучино у нас нет.'))
            self.say('есть?', plan(customer_reply='Нет, фраппучино нет.'))
        # facts_before and facts_after of each turn; the first turn has no past.
        first = [p for t, p in seen if t == 'фраппучино']
        second = [p for t, p in seen if t == 'есть?']
        self.assertEqual(first, [None, None])
        self.assertEqual(len(second), 2)
        for previous in second:
            self.assertTrue(any('фрап' in q for q in previous['not_found']))
            self.assertEqual(set(previous), {'not_found', 'mentioned'})

    def test_voice_prev_never_written_in_enforce(self):
        self.op.semantic_guards = 'enforce'
        self.say('фраппучино', {'act': 'question', 'reply': 'Фраппучино у нас нет.'})
        self.assertNotIn('voice_prev', self.op.store.get_session(self.C))


def _carries_previous():
    from core.paradnaya_facts_context import build_facts
    return 'previous' in inspect.signature(build_facts).parameters




@unittest.skipUnless(NATIVE_VOICE, 'V05 renderer with compose(voice=...) not present')
class EndToEnd(Base):
    def test_verified_text_is_shown_and_code_text_is_not(self):
        result = self.say('а фраппучино есть?', plan(customer_reply='Фраппучино у нас нет. Есть айс-латте за 330 ₽.'))
        self.assertIn('Фраппучино у нас нет', result['text'])
        render = result['trace']['render']
        self.assertEqual(render['voice_path'], 'verified')
        self.assertIn(render['render_path'], {'typed', 'legacy_no_answers'})  # the baseline semantics
        self.assertEqual(render['schema'], 2)

    def test_lie_never_reaches_the_guest(self):
        result = self.say('а фраппучино есть?', plan(customer_reply='Фраппучино есть, 100 ₽, заказ оформлен.'),
                          repair('Фраппучино есть, заказ оформлен.'))
        self.assertNotIn('100 ₽', result['text'])
        self.assertNotIn('оформлен', result['text'])
        self.assertIn(result['trace']['render']['voice_path'], {'trimmed', 'fallback'})
        self.assertIn(result['trace']['render']['render_path'], {'typed', 'legacy_no_answers'})
        self.assertNotEqual(result['text'].strip(), '')


if __name__ == '__main__':
    unittest.main()
