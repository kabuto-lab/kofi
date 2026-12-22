"""a shorter model answer, visible call facts, bounded repair, compact history.

* core.provider records who answered and the hidden token counts; never content;
* a plan that leaves default fields out is the same plan (verified and code mode);
* code-owned lines of earlier replies are short in the request, prose is untouched;
* at most one repair, with a deadline, and none when the checked cut is enough.
Fake model only: no network, no paid calls.
"""
import copy
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import paradnaya_understanding as U  # noqa: E402
from core.paradnaya import Operator  # noqa: E402
from core.provider import Provider, ProviderError, SHORT_LABEL  # noqa: E402

ME = 'telegram:777:1001'
CLOSED = {'ready_to_checkout': False, 'open_question': False}
PROMPT = ROOT / 'prompts' / 'understanding.ru.txt'


def shorten(full):
    """The form the prompt asks for: no empty list, no false; every true is explicit."""
    short = {k: v for k, v in full.items() if k not in {'plan_version', 'reply', 'workflow'}
             and not (k in {'operations', 'answers'} and v == [])}
    true = {k: v for k, v in (full.get('workflow') or {}).items() if v is True}
    for workflow in (true, full.get('workflow')):
        value = {**short, **({'workflow': workflow} if workflow else {})}
        if U.expand_short_plan(value).get('workflow') == U.expand_short_plan(full).get('workflow'):
            return value
    raise AssertionError('no short form')


def full_plan(*operations, answers=(), workflow=CLOSED, **extra):
    return {'plan_version': 1, 'reply': 'Метка', 'operations': list(operations), 'answers': list(answers),
            'workflow': dict(workflow), **extra}


def add(code='D05', evidence='латте', quantity=1):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': quantity, 'recipe': [], 'evidence': evidence}]}




class ProviderCase(unittest.TestCase):
    def provider(self, body, chunks=None):
        provider = Provider('https://example.invalid/v1', 'fake', 'not-a-key')
        response = Mock()
        data = json.dumps(body).encode()
        response.read.return_value = data
        response.read1.side_effect = list(chunks) if chunks is not None else [data, b'']
        provider.opener = Mock()
        provider.opener.open.return_value.__enter__ = Mock(return_value=response)
        provider.opener.open.return_value.__exit__ = Mock(return_value=False)
        return provider

    @staticmethod
    def body(content='{"reply":"Ответ"}', **extra):
        return {'choices': [{'message': {'content': content}}], **extra}

    def test_call_facts_are_recorded_without_content(self):
        provider = self.provider(self.body(
            provider='Azure', id='gen-1765791234-AbC', model='m', usage={
                'prompt_tokens': 11000, 'completion_tokens': 190, 'cost': 0.01,
                'prompt_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 10900, 'audio_tokens': 3},
                'completion_tokens_details': {'reasoning_tokens': 96}}))
        provider.complete([{'role': 'user', 'content': 'СЕКРЕТ'}])
        self.assertEqual(provider.usage_records, [{
            'model': 'm', 'prompt_tokens': 11000, 'completion_tokens': 190, 'cost_usd': 0.01, 'provider': 'Azure',
            'id': 'gen-1765791234-AbC', 'cached_tokens': 0, 'cache_write_tokens': 10900, 'reasoning_tokens': 96}])

    def test_missing_or_bad_facts_are_absent(self):
        for extra in ({}, {'usage': None}, {'provider': 7, 'id': 'a\nb', 'usage': {
                'prompt_tokens_details': None, 'completion_tokens_details': {'reasoning_tokens': '9'}}},
                {'provider': 'x' * 200, 'usage': {'prompt_tokens_details': {'cached_tokens': -1}}}):
            with self.subTest(extra=extra):
                provider = self.provider(self.body(**extra))
                provider.complete([])
                self.assertEqual(set(provider.usage_records[0]), {'model', 'prompt_tokens', 'completion_tokens', 'cost_usd'})

    def test_answer_without_the_service_label(self):
        value = self.provider(self.body('{"customer_reply":"Привет!"}')).complete([])
        self.assertEqual(value, {'customer_reply': 'Привет!', 'reply': SHORT_LABEL})
        for content in ('{"operations":[]}', '{"reply":null,"customer_reply":"Привет!"}', '{"customer_reply":5}'):
            with self.subTest(content=content), self.assertRaises(ProviderError):
                self.provider(self.body(content)).complete([])

    def test_deadline_bounds_a_dripping_answer(self):
        provider = self.provider({}, chunks=[b' '] * 50)
        provider.deadline_s = 5
        clock = iter(range(0, 400, 2))
        with patch('core.provider.time.monotonic', lambda: next(clock)), self.assertRaises(ProviderError) as caught:
            provider.complete([])
        self.assertEqual(caught.exception.kind, 'unavailable')  # never retried as malformed JSON
        self.assertEqual(provider.opener.open.call_count, 1)
        self.assertEqual(provider.opener.open.call_args.kwargs['timeout'], 5)

    def test_without_deadline_the_call_is_unchanged(self):
        provider = self.provider(self.body())
        provider.complete([])
        self.assertEqual(provider.opener.open.call_args.kwargs['timeout'], 65)
        payload = json.loads(provider.opener.open.call_args.args[0].data)
        self.assertEqual(payload['max_tokens'], 950)
        self.assertEqual(set(payload), {'model', 'messages', 'max_tokens', 'temperature', 'response_format'})


class ShortForm(unittest.TestCase):
    def test_prompt_examples_are_short_and_complete(self):
        examples = [json.loads(x) for x in PROMPT.read_text(encoding='utf-8').splitlines() if x.startswith('{')]
        self.assertGreaterEqual(len(examples), 33)
        for value in examples:
            with self.subTest(value=value):
                self.assertFalse({'plan_version', 'reply'} & set(value))
                self.assertNotIn([], [value.get('operations'), value.get('answers')])
                self.assertTrue(all(value.get('workflow', {True: True}).values()))
                full = U.expand_short_plan(value)
                self.assertEqual(shorten(full), value)
                if 'act' not in full:
                    self.assertLessEqual({'plan_version', 'reply', 'operations', 'answers', 'workflow'}, set(full))


    def test_defaults_are_fail_safe(self):
        ask = {'customer_reply': 'x', 'answers': [{'kind': 'clarify', 'slot': 'drink'}]}
        self.assertEqual(U.expand_short_plan(ask)['workflow'], {'ready_to_checkout': False, 'open_question': True})
        left = {'customer_reply': 'x', 'unresolved': [{'slot': 'milk', 'question': '?'}]}
        self.assertTrue(U.expand_short_plan(left)['workflow']['open_question'])
        self.assertEqual(U.expand_short_plan({'customer_reply': 'x'})['workflow'], CLOSED)
        self.assertNotIn('workflow', U.expand_short_plan({'act': 'notes', 'reply': 'x'}))
        self.assertNotIn('plan_version', U.expand_short_plan({'act': 'book_table'}))
        explicit = {'plan_version': 2, 'reply': 'r', 'operations': None, 'answers': 'x', 'workflow': 5}
        self.assertEqual(U.expand_short_plan(explicit), explicit)  # bad values stay for the validator


class Doll:
    def __init__(self, facts=None):
        self.answers, self.messages, self.usage_records = [], [], []
        self.max_tokens, self.deadline_s, self.seen, self.facts = 950, None, [], facts or {}

    def complete(self, messages):
        self.messages.append(copy.deepcopy(messages))
        self.seen.append((self.max_tokens, self.deadline_s))
        self.usage_records.append({'model': 'fake', 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0.0, **self.facts})
        value = self.answers.pop(0)
        if isinstance(value, BaseException):
            raise value
        return copy.deepcopy(value)


class TurnCase(unittest.TestCase):
    def operator(self, mode='verified', facts=None):
        env = patch.dict(os.environ, {'KOFE_REPLY_MODE': mode})
        env.start()
        self.addCleanup(env.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        op = Operator(ROOT / 'data' / 'paradnaya.json', Path(folder.name) / 's.sqlite', llm=Doll(facts), staff_ids=[])
        self.addCleanup(op.close)
        op.understanding, op.semantic_guards = 'llm', 'observe'
        return op

    def say(self, op, text, *answers):
        op.llm.answers = list(answers)
        return op.handle(ME, text)


class SameTurn(TurnCase):
    TURNS = [('Здравствуйте', full_plan(answers=[{'kind': 'social', 'style': 'greeting'}], speech_act='smalltalk'), 'Здравствуйте!'),
             ('А латте сколько?', full_plan(speech_act='question'), 'Латте — 310 ₽.'),
             ('латте', full_plan(add(), workflow={'ready_to_checkout': True, 'open_question': False}), 'Латте — отличный выбор!'),
             ('и ещё капучино', full_plan(add('D04', 'ещё капучино'), workflow={'ready_to_checkout': False, 'open_question': True}),
              'Капучино тоже. Какое молоко?'),
             ('что ещё есть?', full_plan(answers=[{'kind': 'clarify', 'slot': 'drink'}], workflow={'ready_to_checkout': False, 'open_question': True}),
              'Могу предложить какао.'),
             ('столик на двоих через час', {'act': 'book_table', 'reply': 'Метка', 'guests': 2, 'guests_evidence': 'на двоих',
              'time': {'kind': 'table', 'text': 'через час', 'value': {'kind': 'relative', 'minutes': 60}}, 'answers': [],
              'workflow': dict(CLOSED)}, 'Двое, через час — поняла.')]

    def run_all(self, mode, short):
        op, out = self.operator(mode), []
        for text, plan, reply in self.TURNS:
            value = {**plan, 'customer_reply': reply}
            result = self.say(op, text, shorten(value) if short else value)
            self.assertEqual(op.llm.answers, [])
            state = op.store.get_session(ME)
            trace = result['trace']
            out.append({'text': re.sub(r'\d\d\.\d\d|\d\d:\d\d', '#', result['text']), 'effects': trace['effects'],
                        'render': trace['render'].get('render_path'), 'gate': trace.get('quote_gate'),
                        'cart': [(x['code'], x['quantity']) for x in state['cart']], 'open': bool(state.get('selection_open')),
                        'pending': (state['dialogue_state'].get('pending_action') or {}).get('kind'),
                        'errors': trace['understanding']['errors']})
        return out

    def test_short_and_full_answers_are_one_turn(self):
        for mode in ('verified', 'code'):
            with self.subTest(mode=mode):
                full = self.run_all(mode, False)
                self.assertEqual(full, self.run_all(mode, True))
                self.assertEqual(full[2]['cart'], [('D05', 1)])
                self.assertTrue(all(not x['errors'] and SHORT_LABEL not in x['text'].split('\n') for x in full))

    def test_plan_without_customer_reply_keeps_its_old_meaning(self):
        with patch.object(U, 'expand_short_plan', side_effect=AssertionError('not for the old contract')):
            result = self.say(self.operator(), 'латте', {'plan_version': 1, 'reply': 'Метка', 'operations': [add()]})
        self.assertEqual(result['trace']['understanding']['errors'], [])


class CallFacts(TurnCase):
    FACTS = {'provider': 'Azure', 'id': 'gen-1', 'cached_tokens': 0, 'reasoning_tokens': 96}

    def test_trace_names_the_call_in_both_modes(self):
        for mode in ('verified', 'code'):
            with self.subTest(mode=mode):
                result = self.say(self.operator(mode, self.FACTS), 'Спасибо', full_plan(customer_reply='Пожалуйста!'))
                self.assertEqual(result['trace']['model_call'], [{'kind': 'understanding', **self.FACTS}])

    def test_no_facts_no_key(self):
        result = self.say(self.operator(), 'Спасибо', full_plan(customer_reply='Пожалуйста!'))
        self.assertNotIn('model_call', result['trace'])

    def test_repair_call_is_named_too(self):
        result = self.say(self.operator(facts=self.FACTS), 'Сколько стоит латте?', full_plan(customer_reply='Латте стоит 320 ₽.'),
                          {'customer_reply': 'Латте стоит 310 ₽.'})
        self.assertEqual([x['kind'] for x in result['trace']['model_call']], ['understanding', 'repair'])


class History(TurnCase):
    SHOWN = ('Отличный выбор!\n\nПроверьте обновлённый заказ:\n[показана сводка: 1 напиток, 310 ₽]\n'
             'Адрес: Санкт-Петербург, наб. канала Грибоедова, 106.\n'
             'После отправки заказ ожидает подтверждения кофейней. Ориентир выдачи — через 15 минут после принятия сотрудником.\n'
             'Отправляем заказ в кофейню?')

    def test_only_code_lines_are_shortened(self):
        self.assertEqual(U.compact_history_text(self.SHOWN),
                         'Отличный выбор!\n\nПроверьте обновлённый заказ:\n[показана сводка: 1 напиток, 310 ₽]\n[показан адрес]\n'
                         'Отправляем заказ в кофейню?')
        for text in ('Второй — капучино за 280 ₽, такой же как первый.', 'Адрес: наб. канала Грибоедова, 106 — заходите!',
                     'Латте, 350 мл × 1 — 310 ₽', 'Заказ №4 зарегистрирован.\nЖелаемое время: 10.12 в 19:40.',
                     'После отправки заказ ожидает подтверждения кофейней.', ''):
            self.assertEqual(U.compact_history_text(text), text)
        self.assertEqual(U.compact_history_text('Выберите, что хотите сделать:'), 'Выберите, что хотите сделать:')

    def request(self, mode, guards='observe'):
        op = self.operator(mode)
        op.semantic_guards = guards
        state = op.store.get_session(ME)
        state['history'] = [U.history_entry('user', 'латте', 't1'), U.history_entry('assistant', self.SHOWN, 't1'),
                            U.history_entry('user', self.SHOWN.split('\n')[4], 't2')]
        op.store.save_session(ME, state, expected_version=state['version'])
        op._trace = {'path': 'text', 'effects': []}
        messages = U.build_context(op, ME, 'такой же')
        self.assertEqual(op.store.get_session(ME)['history'][1]['content'], self.SHOWN)  # storage is untouched
        return [m['content'] for m in messages if m['role'] != 'system'], op._trace

    def test_request_is_compact_only_in_verified_mode(self):
        sent, trace = self.request('verified')
        self.assertEqual(sent, ['латте', U.compact_history_text(self.SHOWN), self.SHOWN.split('\n')[4], 'такой же'])
        self.assertEqual(trace['context']['chars'], sum(map(len, sent[:-1])))
        self.assertGreater(trace['context']['chars_stored'], trace['context']['chars'])
        sent, trace = self.request('code')
        self.assertEqual(sent[1], self.SHOWN)
        self.assertNotIn('context', trace)

    def test_enforce_guards_keep_the_previous_request_in_every_reply_mode(self):
        for mode in ('verified', 'code'):
            with self.subTest(mode=mode):
                sent, trace = self.request(mode, guards='enforce')
                self.assertEqual(sent, ['латте', self.SHOWN, self.SHOWN.split('\n')[4], 'такой же'])
                self.assertNotIn('context', trace)


class Repair(TurnCase):
    def test_one_bounded_repair_and_limits_are_restored(self):
        for answer in ({'customer_reply': 'Латте стоит 310 ₽.'}, {'customer_reply': 'Латте стоит 330 ₽.'}, ProviderError('x'), TimeoutError()):
            with self.subTest(answer=answer):
                op = self.operator()
                result = self.say(op, 'Сколько стоит латте?', full_plan(customer_reply='Латте стоит 320 ₽.'), answer)
                self.assertEqual(op.llm.seen, [(950, None), (U.REPAIR_MAX_TOKENS, U.REPAIR_DEADLINE_S)])
                self.assertEqual((op.llm.max_tokens, op.llm.deadline_s), (950, None))
                self.assertNotIn('320', result['text'])

    def test_cut_is_enough_only_for_a_process_remark_beside_a_code_block(self):
        def result(code='promise_without_effect', safe='Через 10 минут, поняла.'):
            return {'violations': [{'code': code, 'span': (0, 5)}], 'safe_text': safe}
        good = {'quote_prepared'}
        self.assertTrue(U.trim_is_enough('Да, через 10', result(), good))
        self.assertFalse(U.trim_is_enough('А через 10 можно?', result(), good))        # an answer could be lost
        self.assertFalse(U.trim_is_enough('сколько всё вместе', result(), good))
        self.assertFalse(U.trim_is_enough('Да, через 10', result('false_effect_claim'), good))  # a lie is rewritten
        self.assertFalse(U.trim_is_enough('Да, через 10', result(), {'estimate'}))     # no code block
        self.assertFalse(U.trim_is_enough('Да, через 10', result(), set()))
        for safe in (None, '', 'Хорошо.'):
            self.assertFalse(U.trim_is_enough('Да, через 10', result(safe=safe), good))

    def test_no_paid_repair_when_the_cut_is_enough(self):
        op = self.operator()
        plan = full_plan(add(), workflow={'ready_to_checkout': True, 'open_question': False},
                         customer_reply='Латте — отличный мягкий выбор! Позвоню вам, когда всё будет хорошо.')
        result = self.say(op, 'Мне латте', plan)
        render = result['trace']['render']
        self.assertEqual((render['voice_path'], render['repair_called'], len(op.llm.seen)), ('trimmed', False, 1))
        self.assertEqual(render['violations'], ['promise_without_effect'])
        self.assertIn('Латте — отличный мягкий выбор!', result['text'])
        self.assertNotIn('Позвоню', result['text'])
        self.assertIn('310 ₽', result['text'])


if __name__ == '__main__':
    unittest.main()
