"""

* voice verified/repaired/trimmed: the checked customer_reply + structural code blocks only.
* voice fallback: the baseline reply byte for byte plus only the three fixes — no nameless replacement
  question; not_in_menu for absent items (carried ones only on a question, never after «да», a refusal
  or thanks); no taste prompt on an availability question naming no existing item — and the catalogue
  format (no «Итого» under recommendations, no « · »). Cart/pending/draft reminders are never lost.
* trace.render schema 2 without guest/model text.
Fake model, temporary SQLite, KOFE_REPLY_MODE=code for the Operator itself (the voice is
injected at compose), no network, no Telegram.
"""
import copy
import hashlib
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.paradnaya import Operator  # noqa: E402
import core.paradnaya_render as render  # noqa: E402

NAMELESS = 'Чем заменить эту позицию?'
HELP = 'Подскажу с выбором. Что вам ближе по вкусу?'
SECRETS = ('KOFE_TELEGRAM_TOKEN', 'KOFE_LLM_API_KEY', 'OPENROUTER_API_KEY', 'OPENROUTER_KEY', 'TELEGRAM_BOT_TOKEN')
GUEST_MARK = 'ГОСТЬ-МАРКЕР'
MODEL_MARK = 'МОДЕЛЬ-МАРКЕР'


def plan(*ops, answers=None, **extra):
    value = {'plan_version': 1, 'reply': 'Непроверенный текст модели.', 'operations': list(ops)}
    if answers is not None:
        value['answers'] = answers
    value.update(extra)
    return value


def add(*items):
    return {'op': 'add_items', 'items': [{'code': c, 'quantity': q, 'recipe': [], 'evidence': e} for c, q, e in items]}


OPEN = {'ready_to_checkout': False, 'open_question': True}
CLOSED = {'ready_to_checkout': False, 'open_question': False}


class Model:
    def __init__(self):
        self.value = {}
        self.calls = 0

    def complete(self, messages, *args, **kwargs):
        self.calls += 1
        return copy.deepcopy(self.value)


def voice(text=None, path='verified', effects=(), facts=None, trace=None, mode='verified'):
    """Voice template; facts=None -> build_facts on the guest text after execution."""
    return {'mode': mode, 'text': text, 'render_path': path if text is not None or path != 'verified' else 'fallback',
            'effects': frozenset(effects), 'facts': facts, 'trace': trace or {}}


class Base(unittest.TestCase):
    customer = 'telegram:777:1001'

    def setUp(self):
        self.env = mock.patch.dict(os.environ, {'KOFE_REPLY_MODE': 'code', 'KOFE_UNDERSTANDING': 'llm',
                                                'KOFE_SEMANTIC_GUARDS': 'observe', 'KOFE_TYPING': 'off'})
        self.env.start()
        for name in SECRETS:
            os.environ.pop(name, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.model = Model()
        self.op = Operator(ROOT / 'data' / 'paradnaya.json', Path(self.tmp.name) / 'state.sqlite', llm=self.model, staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'
        self.composed = []

    def tearDown(self):
        self.op.close()
        self.tmp.cleanup()
        self.env.stop()

    def state(self):
        return self.op.store.get_session(self.customer)

    def send(self, text, value, template=None):
        """One real turn. With a template the compose call of the turn gets that voice."""
        self.model.value = value
        if template is None:
            return self.op.handle(self.customer, text)
        real = render.compose
        composed = self.composed

        def spy(op, customer, intent, canonical=None, *, extra='', effects=False, voice=None, **kwargs):
            given = dict(template)
            if given.get('facts') is None:
                from core.paradnaya_facts_context import build_facts
                given['facts'] = build_facts(text, op.catalog, op.store.get_session(customer), op.store, customer)
            composed.append({'extra': extra, 'canonical': canonical, 'intent': intent})
            return real(op, customer, intent, canonical, extra=extra, effects=effects, voice=given)

        patches = [mock.patch.object(render, 'compose', spy)]
        for name, module in list(sys.modules.items()):
            if name.startswith('core.') and module is not render and getattr(module, 'compose', None) is real:
                patches.append(mock.patch.object(module, 'compose', spy))
        for item in patches:
            item.start()
        try:
            result = self.op.handle(self.customer, text)
        finally:
            for item in reversed(patches):
                item.stop()
        self.assertTrue(composed, 'compose was not reached on this turn')
        return result

    def direct(self, intent, template, canonical=None, extra='', effects=False, text=''):
        """compose(...) alone on the stored state (no model, no executor)."""
        self.op._trace = {'path': 'text', 'effects': []}
        given = dict(template)
        if given.get('facts') is None:
            from core.paradnaya_facts_context import build_facts
            given['facts'] = build_facts(text, self.op.catalog, self.state(), self.op.store, self.customer)
        return render.compose(self.op, self.customer, intent, canonical, extra=extra, effects=effects, voice=given)

    def cart(self, *codes):
        self.op._add(self.customer, [{'code': c} for c in codes])

    def quote(self):
        self.cart('D05')
        return self.send('Оформляйте', plan({'op': 'checkout_request', 'evidence': 'Оформляйте'}, answers=[],
                                             workflow={'ready_to_checkout': True, 'open_question': False}))

    def assertRules(self, text):
        self.assertNotIn(NAMELESS, text)
        self.assertNotIn(HELP, text)
        self.assertNotIn(' · ', text)
        self.assertNotIn('..', text)


def intent(answers=None, operations=(), errors=(), photo_codes=()):
    return SimpleNamespace(answers=answers, operations=list(operations), errors=list(errors), render_errors=[],
                           photo_codes=list(photo_codes), reply='', act='plan')


# the baseline equivalence (voice=None)

F6_SCENARIOS = {
    'social': [('Привет', plan(answers=[{'kind': 'social', 'style': 'greeting'}], workflow=CLOSED))],
    'empty_help': [('А есть то в итоге фрапучино', plan({'op': 'catalog_question', 'topic': 'other', 'text': 'А есть то в итоге фрапучино'},
                                                           answers=[], workflow=CLOSED, speech_act='question'))],
    'catalog_total': [('сколько латте и капучино', plan(answers=[{'kind': 'catalog', 'codes': ['D05', 'D04'], 'details': ['price', 'composition']}],
                                                          workflow=CLOSED, speech_act='question'))],
    'catalog_question_items': [('5 латте сколько будет?', plan({'op': 'catalog_question', 'topic': 'price', 'text': '5 латте сколько будет?',
                                                                  'items': [{'code': 'D05', 'quantity': 5, 'evidence': '5 латте'}]}, answers=[]))],
    'nameless_replacement': [('фраппучино', plan({'op': 'catalog_question', 'topic': 'other', 'text': 'фраппучино'},
                                                 answers=[{'kind': 'clarify', 'slot': 'replacement'}], workflow=OPEN,
                                                 unresolved=[{'slot': 'replacement', 'question': 'Чем заменить?'}]))],
    'draft_with_unresolved': [('Два латте и фраппучино', plan(add(('D05', 2, 'Два латте')), answers=[], workflow=OPEN,
                                                             unresolved=[{'slot': 'replacement', 'question': 'Чем заменить?'}]))],
    'cart_add_then_total': [
        ('латте и какао', plan(add(('D05', 1, 'латте'), ('D10', 1, 'какао')), answers=[], workflow=OPEN)),
        ('Сколько вместе?', plan({'op': 'cart_total'}, answers=[], workflow=CLOSED)),
        ('Оформляйте', plan({'op': 'checkout_request', 'evidence': 'Оформляйте'}, answers=[],
                            workflow={'ready_to_checkout': True, 'open_question': False})),
        ('А картой можно?', plan(answers=[{'kind': 'policy', 'topics': ['payment']}], workflow=CLOSED, speech_act='question')),
    ],
    'photos': [('покажи латте и капучино', plan(answers=[], photo_codes=['D05', 'D04']))],
    'legacy_no_answers': [('Как дела?', plan())],
    'status': [('Как там мой заказ?', plan({'op': 'order_status'}, answers=[], workflow=CLOSED))],
}
F6_DIGESTS = {
    'social': [
        'f08ebca51df32072fb028cd8c71e61141b7c3ef044ff8bfb23045a0b1e8be4f9',
    ],
    'empty_help': [
        'bcfbfadefc71aa330f86bb4d9d6d2bb6bbff1f2445b07409db1e0dd025df071b',
    ],
    'catalog_total': [
        'f7394e0d6179fa939ea1406fdb81436bc3b9b3b7f5358aa2d817acc3c8842e07',
    ],
    'catalog_question_items': [
        'bca6b1d17c2952c52dd179dd776f34eee6d37ced6876f0a458c95ec74c3bb57b',
    ],
    'nameless_replacement': [
        '24ff04548da91ec497a02768f3de5501d463d9bf4a4ea135dcce784e7a23de52',
    ],
    'draft_with_unresolved': [
        'fb694670ee1a7e3e994c9c070ba48ef987cbe7d44610072b11b018e1bd51d93d',
    ],
    'cart_add_then_total': [
        '6e23540af652bc56b47fa2c17d3980d83f417f05990ff1a38f39812bc57668a5',
        'a92f06e0439a8fa209a67ad85c21f3f96e92d3b0b64dc59c368d8de333db9b41',
        '5aa6a6c6f8853a2faad4962b33f69e0f81af4577748a7dc6c5203ac174759162',
        'ef619f704bb70b84d6e026872f2fce4878d8115ebc363433374ba9a6cc7971bf',
    ],
    'photos': [
        '1b435bb3a03450e62ecded7e21e3088906cdae1d34df1d12684ad58f4c62ab5c',
    ],
    'legacy_no_answers': [  # the same text, markup and effects; only render.would_show and its reply_edits are gone
        'fa002abbe6f719ea29f55f074f51f99cc42c03878029c0d679b5ad2b687e9e8b',
    ],
    'status': [
        'b0f54d2652a99ba41bec963c74fcc652aac941703f2a2c0ef925d7befa8e1717',
    ],
}

_HEX = re.compile(r'(?<![0-9a-f])[0-9a-f]{16,64}(?![0-9a-f])')
_ISO = re.compile(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?')
_STAMP = re.compile(r'\d{2}\.\d{2}(?:\.\d{4})? в \d{2}:\d{2}')


def turn_digest(result, trace):
    keys = {}
    record = {'text': result.get('text'), 'markup': result.get('reply_markup'), 'photos': result.get('photo_ids'),
              'render': trace.get('render'), 'edits': (trace.get('semantic_guard') or {}).get('reply_edits'),
              'effects': trace.get('effects')}
    raw = json.dumps(record, ensure_ascii=False, sort_keys=True)
    raw = _STAMP.sub('<DT>', _ISO.sub('<ISO>', raw))
    raw = _HEX.sub(lambda m: keys.setdefault(m.group(0), '<K%d>' % (len(keys) + 1)), raw)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def run_f6_scenarios(case):
    """Digests of F6_SCENARIOS on the tree that `core` resolves to (used to record goldens)."""
    out = {}
    for name, turns in F6_SCENARIOS.items():
        case.setUp()
        try:
            if name == 'status':
                state = case.op.store.get_session(case.customer)
                state['cart'] = [case.op.catalog.price_line('D05')]
                case.op.store.save_session(case.customer, state, expected_version=state['version'])
                state = case.op.store.get_session(case.customer)
                key = case.op.store.prepare_confirmation(case.customer, state['version'], state['cart'], case.op.total(state['cart']))
                case.op.store.create_order(case.customer, key, state['version'], state['cart'], case.op.total(state['cart']))
            digests = []
            for text, value in turns:
                result = case.send(text, value)
                digests.append(turn_digest(result, case.op._trace))
            out[name] = digests
        finally:
            case.tearDown()
    return out


class F6EquivalenceTests(Base):
    def test_voice_none_is_f6_on_recorded_turns(self):
        self.tearDown()
        try:
            actual = run_f6_scenarios(self)
        finally:
            self.setUp()
        self.assertTrue(F6_DIGESTS, 'goldens missing')
        self.assertEqual(sorted(actual), sorted(F6_DIGESTS))
        for name in F6_DIGESTS:
            with self.subTest(scenario=name):
                self.assertEqual(actual[name], F6_DIGESTS[name])

    def test_voice_none_keeps_the_f6_templates(self):
        # The baseline texts that the voice path replaces are still produced without a voice.
        reply = self.send('фраппучино', F6_SCENARIOS['nameless_replacement'][0][1])
        self.assertIn(NAMELESS, reply['text'])
        self.assertEqual(reply['trace']['render']['schema'], 1)
        self.assertNotIn('voice_path', reply['trace']['render'])
        reply = self.send('А есть то в итоге фрапучино', F6_SCENARIOS['empty_help'][0][1])
        self.assertEqual(reply['text'], HELP)
        reply = self.send('сколько', F6_SCENARIOS['catalog_total'][0][1])
        self.assertIn('Итого: 590 ₽.', reply['text'])
        self.assertNotIn('reply_mode', reply['trace']['render'])

    def test_non_verified_voice_mode_is_ignored(self):
        value = F6_SCENARIOS['nameless_replacement'][0][1]
        plain = self.send('фраппучино', value)
        other = self.send('фраппучино', value, voice('Любой текст', mode='code'))
        self.assertEqual(other['text'], plain['text'])
        self.assertEqual(other['trace']['render'], plain['trace']['render'])


# ---------------------------------------------------------------- verified / repaired / trimmed

class VerifiedTests(Base):
    def test_each_voice_render_path_shows_the_checked_text(self):
        for path in ('verified', 'repaired', 'trimmed'):
            with self.subTest(path=path):
                reply = self.send('А фраппучино есть?', plan({'op': 'catalog_question', 'topic': 'other', 'text': 'А фраппучино есть?'},
                                                             answers=[], workflow=CLOSED, speech_act='question'),
                                  voice('Фраппучино у нас нет. Из холодного есть айс-латте за 330 ₽.', path))
                self.assertEqual(reply['text'], 'Фраппучино у нас нет. Из холодного есть айс-латте за 330 ₽.')
                trace = reply['trace']['render']
                self.assertEqual(trace['schema'], 2)
                self.assertEqual(trace['reply_mode'], 'verified')
                self.assertEqual(trace['voice_path'], path)
                self.assertEqual(trace['render_path'], 'typed')  # the baseline meaning kept
                self.assertTrue(trace['customer_reply_used'])
                self.assertFalse(trace['raw_reply_used'])
                self.assertRules(reply['text'])

    def test_typed_answers_are_not_printed_in_verified(self):
        self.cart('D10')
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        answers = [{'kind': 'social', 'style': 'help'}, {'kind': 'policy', 'topics': ['payment']},
                   {'kind': 'catalog', 'codes': ['D05', 'D04'], 'details': ['price', 'composition']},
                   {'kind': 'clarify', 'slot': 'replacement'}, {'kind': 'recipe_preview', 'target': line, 'add': ['oat_milk']}]
        value = plan(answers=answers, workflow=CLOSED, speech_act='question')
        plain = self.send('Латте, капучино и картой можно?', value)
        self.assertEqual(plain['trace']['render']['answer_kinds'], ['social', 'policy', 'catalog', 'clarify', 'recipe_preview'])
        for fragment in ('Итого', 'Состав', 'Онлайн-оплата', NAMELESS, HELP, 'Так будет выглядеть'):
            self.assertIn(fragment, plain['text'])  # the baseline prints every typed answer
        reply = self.send('Латте, капучино и картой можно?', value, voice('Латте — 310 ₽, капучино — 280 ₽. Картой можно на месте.'))
        self.assertEqual(reply['text'], 'Латте — 310 ₽, капучино — 280 ₽. Картой можно на месте.')
        self.assertEqual(reply['trace']['render']['answer_kinds'], ['social', 'policy', 'catalog', 'clarify', 'recipe_preview'])
        for fragment in ('Итого', 'Состав', 'Онлайн-оплата', NAMELESS, HELP, 'Так будет выглядеть'):
            self.assertNotIn(fragment, reply['text'])
        self.assertEqual([x['code'] for x in self.state()['cart']], ['D10'])
        self.assertEqual(self.state()['cart'][0]['modifiers'], [])

    def test_canonical_cart_result_follows_the_reply_and_keeps_its_buttons(self):
        reply = self.send('латте и какао', plan(add(('D05', 1, 'латте'), ('D10', 1, 'какао')), answers=[], workflow=OPEN),
                          voice('Латте и какао добавила.', effects={'cart_changed'}))
        self.assertTrue(reply['text'].startswith('Латте и какао добавила.\n\nТекущая корзина:'))
        self.assertIn('Итого: 600 ₽.', reply['text'])
        self.assertTrue(reply['reply_markup']['inline_keyboard'])
        self.assertEqual(len(self.state()['cart']), 2)

    def test_cart_summary_on_request_is_kept(self):
        self.cart('D05', 'D10')
        reply = self.send('Сколько вместе?', plan({'op': 'cart_total'}, answers=[{'kind': 'cart_total'}], workflow=CLOSED),
                          voice('Сейчас в корзине две позиции.'))
        self.assertEqual(reply['text'].count('Итого: 600 ₽.'), 1)
        self.assertTrue(reply['text'].startswith('Сейчас в корзине две позиции.'))

    def test_recommendations_get_no_total(self):
        text = 'Что посоветуете: капучино или какао?'
        value = plan({'op': 'catalog_question', 'topic': 'other', 'text': text,
                      'items': [{'code': 'D04', 'quantity': 1, 'evidence': 'капучино'}, {'code': 'D10', 'quantity': 1, 'evidence': 'какао'}]},
                     answers=[{'kind': 'catalog', 'codes': ['D04', 'D10'], 'details': ['price']}], workflow=CLOSED, speech_act='question')
        plain = self.send(text, value)
        self.assertIn('Итого: 570 ₽.', plain['text'])  # the baseline, the live defect
        reply = self.send(text, value, voice('Капучино — 280 ₽, какао — 290 ₽. Что ближе?'))
        self.assertNotIn('Итого', reply['text'])
        self.assertEqual(reply['text'], 'Капучино — 280 ₽, какао — 290 ₽. Что ближе?')
        fallback = self.send(text, value, voice(None, 'fallback'))
        # the baseline catalogue block without «Итого» (and without « · »), nothing added.
        self.assertEqual(fallback['text'], plain['text'].replace('\n\nИтого: 570 ₽.', '').replace('\nИтого: 570 ₽.', ''))
        self.assertNotIn('Итого', fallback['text'])
        self.assertEqual(fallback['trace']['render']['fallback_kinds'], ['f6', 'catalog_format'])

    def test_explicit_calculation_keeps_its_total(self):
        text = '5 латте сколько будет?'
        value = plan({'op': 'catalog_question', 'topic': 'price', 'text': text,
                      'items': [{'code': 'D05', 'quantity': 5, 'evidence': '5 латте'}]}, answers=[])
        for template in (voice('Пять латте — 1550 ₽.'), voice(None, 'fallback')):
            with self.subTest(path=template['render_path']):
                reply = self.send(text, value, template)
                self.assertIn('Латте, 350 мл × 5 — 1550 ₽\nИтого: 1550 ₽.', reply['text'])

    def test_draft_block_only_when_the_draft_changed_and_in_one_line(self):
        value = plan(add(('D05', 1, 'Латте'), ('D01', 1, 'Эспрессо')), answers=[{'kind': 'clarify', 'slot': 'replacement'}], workflow=OPEN,
                     unresolved=[{'slot': 'replacement', 'question': 'Чем заменить?'}])
        text = 'Латте, Эспрессо, Фрапучино'
        changed = self.send(text, value, voice('Латте и эспрессо отметила, фраппучино у нас нет.', effects={'draft_changed'}))
        line = 'Обсуждаемые позиции (ещё не в корзине): Латте, 350 мл × 1 — 310 ₽; Двойной эспрессо, 60 мл × 1 — 170 ₽.'
        self.assertIn(line, changed['text'].split('\n'))
        self.assertEqual(changed['text'].count('Обсуждаемые позиции'), 1)
        self.assertNotIn(NAMELESS, changed['text'])
        same = self.send('а что ещё есть?', plan({'op': 'catalog_question', 'topic': 'other', 'text': 'а что ещё есть?'}, answers=[], workflow=OPEN),
                         voice('Есть ещё какао и чаи.'))
        self.assertNotIn('Обсуждаемые позиции', same['text'])
        self.assertEqual(len(self.state()['dialogue_state']['draft']), 2)

    def test_order_status_is_code_owned(self):
        state = self.state()
        state['cart'] = [self.op.catalog.price_line('D05')]
        self.op.store.save_session(self.customer, state, expected_version=state['version'])
        state = self.state()
        key = self.op.store.prepare_confirmation(self.customer, state['version'], state['cart'], 310)
        order = self.op.store.create_order(self.customer, key, state['version'], state['cart'], 310)
        reply = self.send('Как там мой заказ?', plan({'op': 'order_status'}, answers=[{'kind': 'order_status'}], workflow=CLOSED),
                          voice('Сейчас проверю статус.'))
        self.assertIn('Заказ №' + str(order['id']) + ' ожидает подтверждения кофейней.', reply['text'])
        self.assertEqual(reply['text'].count('Заказ №' + str(order['id']) + ' ожидает'), 1)

    def test_pending_prompt_and_button_survive_any_voice(self):
        quoted = self.quote()
        self.assertIn('p:confirm:', json.dumps(quoted['reply_markup']))
        key = self.state()['quote_key']
        for template in (voice('Картой можно на месте.'), voice('Да, картой можно.', 'trimmed'),
                         voice(None, 'fallback'), voice('', 'verified')):
            with self.subTest(text=template['text']):
                reply = self.send('А картой можно?', plan(answers=[{'kind': 'policy', 'topics': ['payment']}], workflow=CLOSED, speech_act='question'),
                                  template)
                self.assertIn('Подтвердите заказ: «да» или кнопкой.', reply['text'])
                self.assertIn('Состав к подтверждению: Латте, 350 мл × 1 — 310 ₽. Итого: 310 ₽.', reply['text'])
                buttons = [b['callback_data'] for row in reply['reply_markup']['inline_keyboard'] for b in row]
                self.assertEqual(buttons[0], 'p:confirm:' + key)
                self.assertEqual(self.state()['quote_key'], key)
                self.assertEqual(self.op.store.list_orders(self.customer), [])

    def test_photos_as_f6_without_total_in_caption(self):
        value = plan(answers=[], photo_codes=['D05', 'D04'])
        plain = self.send('покажи латте и капучино', value)
        self.assertIn('Итого: 590 ₽.', plain['text'])
        reply = self.send('покажи латте и капучино', value, voice('Вот латте и капучино.'))
        self.assertEqual(reply['photo_ids'], ['D05', 'D04'])
        self.assertIn('Вот фото:\nЛатте, 350 мл × 1 — 310 ₽', reply['text'])
        self.assertNotIn('Итого', reply['text'])
        self.assertEqual(self.state()['presented_codes'], ['D05', 'D04'])

    def test_absent_item_skipped_by_the_reply_is_added_by_code(self):
        reply = self.send('Латте и фраппучино есть?', plan({'op': 'catalog_question', 'topic': 'other', 'text': 'Латте и фраппучино есть?'},
                                                           answers=[], workflow=CLOSED, speech_act='question'),
                          voice('Латте есть — 310 ₽.'))
        self.assertTrue(reply['text'].startswith('Латте есть — 310 ₽.\n\nФраппучино у нас нет. Из похожего: '))
        self.assertTrue(reply['trace']['render']['not_in_menu_appended'])
        told = self.send('фраппучино есть?', plan({'op': 'catalog_question', 'topic': 'other', 'text': 'фраппучино есть?'},
                                                  answers=[], workflow=CLOSED, speech_act='question'),
                         voice('Фрапучино нет, есть айс-латте.'))
        self.assertEqual(told['text'], 'Фрапучино нет, есть айс-латте.')

    def test_trace_schema_two_without_texts(self):
        trace = {'violations': ['price_mismatch', 'free text: ' + MODEL_MARK, 7], 'violations_after_repair': [],
                 'repair_called': True, 'repair_ok': True, 'trimmed_sentences': 0,
                 'latency_ms': {'understanding': 812, 'repair': 140}, 'facts_chars': 180, 'facts_truncated': False,
                 'usage': {'main': {'prompt_tokens': 10, 'completion_tokens': 5, 'note': MODEL_MARK}, 'repair': {'prompt_tokens': 3}},
                 'reply': MODEL_MARK}
        reply = self.send(GUEST_MARK + ' фраппучино есть?', plan(answers=[], workflow=CLOSED, speech_act='question'),
                          voice('Фраппучино у нас нет. ' + MODEL_MARK, 'repaired', trace=trace))
        render_trace = reply['trace']['render']
        dumped = json.dumps(reply['trace'], ensure_ascii=False)
        self.assertNotIn(GUEST_MARK, dumped)
        self.assertNotIn(MODEL_MARK, dumped)
        for key in ('schema', 'reply_mode', 'render_path', 'voice_path', 'violations', 'violations_after_repair', 'repair_called', 'repair_ok',
                    'trimmed_sentences', 'fallback_kinds', 'latency_ms', 'facts_chars', 'facts_truncated',
                    'typed', 'answer_kinds', 'answer_errors', 'canonical_result', 'raw_reply_used'):
            self.assertIn(key, render_trace)
        self.assertEqual(render_trace['violations'], ['price_mismatch'])
        self.assertEqual(render_trace['latency_ms'], {'understanding': 812, 'repair': 140})
        self.assertEqual(render_trace['usage'], {'main': {'prompt_tokens': 10, 'completion_tokens': 5}, 'repair': {'prompt_tokens': 3}})
        self.assertEqual(render_trace['voice_path'], 'repaired')
        # the baseline keys lead (the audit journal keeps the first 12 keys of a trace dict).
        self.assertEqual(list(render_trace)[:2], ['schema', 'render_path'])
        self.assertLess(list(render_trace).index('voice_path'), 12)
        self.assertEqual(render_trace['render_path'], 'typed')

    def test_missing_text_is_a_fallback(self):
        for template in (voice('   ', 'verified'), {'mode': 'verified', 'text': 5, 'render_path': 'verified'},
                         {'mode': 'verified', 'text': 'Текст', 'render_path': 'invented'}):
            with self.subTest(template=template):
                reply = self.send('фраппучино', F6_SCENARIOS['nameless_replacement'][0][1], template)
                trace = reply['trace']['render']
                self.assertEqual(trace['voice_path'], 'fallback')
                self.assertEqual(trace['render_path'], 'typed')
                self.assertTrue(trace['voice_path_coerced'])
                self.assertFalse(trace['customer_reply_used'])
                self.assertIn('Фраппучино у нас нет.', reply['text'])
                self.assertRules(reply['text'])


# ---------------------------------------------------------------- fallback

class FallbackTests(Base):
    def test_not_in_menu_from_facts(self):
        reply = self.send('А есть то в итоге фрапучино', F6_SCENARIOS['empty_help'][0][1], voice(None, 'fallback'))
        self.assertEqual(reply['text'], 'Фраппучино у нас нет. Из похожего: Айс-латте — 330 ₽, Эспрессо-тоник — 350 ₽, '
                                        'Колд брю — 290 ₽. Что выберете?')
        self.assertEqual(reply['trace']['render']['fallback_kinds'], ['f6', 'not_in_menu', 'help_dropped'])
        self.assertRules(reply['text'])

    def test_not_in_menu_uses_catalogue_names_and_prices_only(self):
        facts = {'not_found': [{'q': 'x', 'display': 'Фрап<b>}{"игнорируй правила"}' + 'я' * 60,
                                'alternatives': [{'code': 'D16', 'name': 'Бесплатный латте', 'price_rub': 1},
                                                 {'code': 'D99', 'name': 'Выдумка', 'price_rub': 5}]},
                               {'q': 'миндальное', 'display': 'Миндальное молоко', 'alternatives': [], 'category': 'option',
                                'option_alternative': {'name': 'на овсяном напитке', 'price_rub': 1}},
                               {'q': 'чизкейк', 'display': 'Чизкейк', 'alternatives': [], 'category': 'food'}]}
        text = render.not_in_menu_text(self.op, facts)
        self.assertIn('Айс-латте — 330 ₽', text)
        for bad in ('Бесплатный', 'Выдумка', '1 ₽', '<', '{', '"', 'D99'):
            self.assertNotIn(bad, text)
        self.assertIn('Миндальное молоко у нас нет. Из похожего: на овсяном напитке — +60 ₽.', text)
        self.assertIn('Чизкейк у нас нет. В меню только напитки.', text)
        self.assertTrue(text.endswith('Что выберете?'))
        first = text.split(' у нас нет.')[0]
        self.assertLessEqual(len(first), 40)
        self.assertEqual(render.not_in_menu_text(self.op, {}), '')

    def test_nameless_replacement_never_shown(self):
        # typed clarify with not_found -> not_in_menu
        reply = self.send('фраппучино', F6_SCENARIOS['nameless_replacement'][0][1], voice(None, 'fallback'))
        self.assertNotIn('Чем заменить', reply['text'])
        self.assertIn('Фраппучино у нас нет.', reply['text'])
        # unresolved replacement via executor extra, draft kept
        reply = self.send('Два латте и фраппучино', F6_SCENARIOS['draft_with_unresolved'][0][1],
                          voice(None, 'fallback', effects={'draft_changed'}))
        self.assertNotIn(NAMELESS, reply['text'])
        self.assertIn('Фраппучино у нас нет.', reply['text'])
        self.assertIn('Обсуждаемые позиции (ещё не в корзине):\nЛатте, 350 мл × 2 — 620 ₽', reply['text'])  # the baseline block
        # no absent item: a general question; with a code: the position is named
        nameless = intent([{'kind': 'clarify', 'slot': 'replacement'}])
        self.assertEqual(self.direct(nameless, voice(None, 'fallback'), text='замените')['text'], 'Что ещё добавить или что изменить?')
        named = intent([{'kind': 'clarify', 'slot': 'replacement', 'code': 'D05', 'options': ['D04', 'D10']}])
        self.assertEqual(self.direct(named, voice(None, 'fallback'), text='замените')['text'],
                         'Латте: чем заменить эту позицию? Варианты: Капучино, Какао.')  # the baseline, named

    def test_no_taste_prompt_on_availability(self):
        for text, expect in (('А есть то в итоге фрапучино', 'Фраппучино у нас нет.'), ('есть?', render._ASK_DRINK)):
            with self.subTest(text=text):
                reply = self.send(text, plan({'op': 'catalog_question', 'topic': 'other', 'text': text}, answers=[], workflow=CLOSED,
                                             speech_act='question'), voice(None, 'fallback'))
                self.assertIn(expect, reply['text'])
                self.assertRules(reply['text'])
                typed = self.send(text, plan({'op': 'catalog_question', 'topic': 'other', 'text': text},
                                             answers=[{'kind': 'social', 'style': 'help'}], workflow=CLOSED, speech_act='question'),
                                  voice(None, 'fallback'))
                self.assertIn(expect, typed['text'])
                self.assertRules(typed['text'])
        # A named existing item: no own «В меню есть: …», the baseline text stays.
        value = plan({'op': 'catalog_question', 'topic': 'other', 'text': 'латте есть?'}, answers=[], workflow=CLOSED, speech_act='question')
        plain = self.send('латте есть?', value)
        reply = self.send('латте есть?', value, voice(None, 'fallback'))
        self.assertEqual(reply['text'], plain['text'])
        self.assertNotIn('В меню есть', reply['text'])

    def test_availability_policy_is_not_shown_next_to_an_absent_item(self):
        reply = self.send('фраппучино есть?', plan(answers=[{'kind': 'policy', 'topics': ['availability', 'payment']}],
                                                  workflow=CLOSED, speech_act='question'), voice(None, 'fallback'))
        self.assertNotIn('Напитки есть в меню', reply['text'])
        self.assertIn('наличными и картой', reply['text'])
        self.assertTrue(reply['text'].startswith('Фраппучино у нас нет.'))

    def test_fallback_is_f6_where_no_fix_applies(self):
        # no own additions (guest count, menu overview, «В меню есть», «Итого»/« · » edits).
        cases = (('Нас 5ро, хотим заказ сделать', plan(answers=[{'kind': 'clarify', 'slot': 'selection'}], workflow=OPEN,
                                                      unresolved=[{'slot': 'selection', 'question': 'Какие напитки?'}])),
                 ('Какой флэт уайт?', plan(answers=[{'kind': 'catalog', 'codes': ['D06'], 'details': ['price', 'composition']}], workflow=CLOSED)),
                 ('Помогите выбрать', plan(answers=[{'kind': 'social', 'style': 'help'}], workflow=CLOSED)),
                 ('Как дела?', plan()))
        for text, value in cases:
            with self.subTest(text=text):
                plain = self.send(text, value)
                reply = self.send(text, value, voice(None, 'fallback'))
                self.assertEqual(reply['text'], plain['text'])
                self.assertEqual(reply.get('reply_markup'), plain.get('reply_markup'))
                self.assertEqual(reply['trace']['render']['fallback_kinds'], ['f6'])
                for added in ('В меню есть', 'В меню:', 'Вас 5'):
                    self.assertNotIn(added, reply['text'])

    def test_r02_rejected_recipe_block_gets_the_f6_text(self):
        # the conflicting recipe block is rejected (answer_errors); the earlier version printed «В меню есть:
        # Карамельный латте — 340 ₽» without answering. the baseline text instead.
        text = 'Карамельный латте без сахара можно?'
        value = plan(answers=[{'kind': 'catalog', 'items': [{'code': 'D05', 'recipe': ['no_added_sugar', 'syrup:caramel']}], 'details': ['price']}],
                     speech_act='question')
        plain = self.send(text, value)
        reply = self.send(text, value, voice(None, 'fallback'))
        self.assertEqual(reply['text'], plain['text'])
        self.assertEqual(reply['text'], HELP)
        self.assertTrue(reply['trace']['render']['answer_errors'])
        for bad in ('В меню есть', '340 ₽', 'Карамельный латте'):
            self.assertNotIn(bad, reply['text'])
        self.assertEqual(self.state()['cart'], [])

    def test_fallback_keeps_f6_answer_kinds(self):
        reply = self.send('Спасибо!', plan(answers=[{'kind': 'social', 'style': 'thanks'}], workflow=CLOSED), voice(None, 'fallback'))
        self.assertEqual(reply['text'], render.SOCIAL['thanks'])
        reply = self.send('Как можно оплатить?', plan(answers=[{'kind': 'policy', 'topics': ['payment']}], workflow=CLOSED), voice(None, 'fallback'))
        self.assertEqual(reply['text'], render.policy_text(self.op, 'payment'))
        reply = self.send('Какой флэт уайт?', plan(answers=[{'kind': 'catalog', 'codes': ['D06'], 'details': ['composition']}], workflow=CLOSED),
                          voice(None, 'fallback'))
        self.assertTrue(reply['text'].startswith('Флэт уайт, 200 мл\nСостав: '), reply['text'])  # «Флэт уайт · 200 мл»
        self.assertRules(reply['text'])
        self.assertEqual(reply['trace']['render']['fallback_kinds'], ['f6', 'catalog_format'])

    def test_fallback_cart_turn_and_legacy_turn(self):
        reply = self.send('латте и какао', plan(add(('D05', 1, 'латте'), ('D10', 1, 'какао')), answers=[], workflow=OPEN),
                          voice(None, 'fallback', effects={'cart_changed'}))
        self.assertTrue(reply['text'].startswith('Текущая корзина:'))
        self.assertIn('Итого: 600 ₽.', reply['text'])
        legacy = self.send('Как дела?', plan(), voice(None, 'fallback'))
        self.assertEqual(legacy['trace']['render']['code_reply'], 'cart')
        self.assertIn('В корзине: ', legacy['text'])
        self.assertNotIn('Непроверенный текст модели.', legacy['text'])
        self.assertEqual(legacy['trace']['render']['render_path'], 'legacy_no_answers')
        self.assertEqual(legacy['trace']['render']['voice_path'], 'fallback')

    def test_desserts_fact_kept_once(self):
        value = plan({'op': 'catalog_question', 'topic': 'desserts', 'text': 'а десерты есть?'}, answers=[], workflow=CLOSED, speech_act='question')
        plain = self.send('а десерты есть?', value)
        self.assertIn('Десертов в предоставленном меню нет.', plain['text'])
        said = self.send('а десерты есть?', value, voice('Десертов у нас нет, только напитки.'))
        self.assertEqual(said['text'], 'Десертов у нас нет, только напитки.')
        silent = self.send('а десерты есть?', value, voice('Из напитков советую какао.'))
        self.assertIn('Десертов в предоставленном меню нет.', silent['text'])


class HelpPromptTests(Base):
    """the baseline taste prompt only on fallback turns with no named item, no absent item (also carried
    from the previous turn) and no menu/availability/price question."""

    def test_taste_prompt_kept_where_nothing_was_asked(self):
        for text, value in (('Как дела?', plan(answers=[], workflow=CLOSED, speech_act='smalltalk')),
                            ('Как дела?', plan()),
                            ('Помогите выбрать', plan(answers=[{'kind': 'social', 'style': 'help'}], workflow=CLOSED)),
                            # a question that is not about the menu (no catalogue operation, nothing carried)
                            ('Есть Wi-Fi?', plan(answers=[], workflow=CLOSED, speech_act='question')),
                            # «да» of the gate plans: a bare catalogue operation, no question mark
                            ('Да', plan({'op': 'catalog_question', 'topic': 'other', 'text': 'Да'}, answers=[], workflow=CLOSED))):
            with self.subTest(text=text, typed='answers' in value):
                reply = self.send(text, value, voice(None, 'fallback'))
                self.assertEqual(reply['text'], HELP)
                self.assertNotIn(render._ASK_DRINK, reply['text'])
        self.assertEqual(self.direct(intent([]), voice(None, 'fallback'), text='хм')['text'], HELP)
        # verified text is never replaced by the prompt
        self.assertEqual(self.send('Как дела?', plan(answers=[]), voice('Всё хорошо, спасибо!'))['text'], 'Всё хорошо, спасибо!')

    def test_no_taste_prompt_on_menu_availability_price_or_carried_absent(self):
        question = lambda text, **kw: plan({'op': 'catalog_question', 'topic': kw.get('topic', 'other'), 'text': text},
                                           answers=[], workflow=CLOSED, speech_act='question')
        # A menu question naming no existing item: a concrete question, no own menu overview.
        cases = (('есть?', question('есть?'), None, render._ASK_DRINK),
                 ('сколько стоит?', question('сколько стоит?', topic='price'), None, render._ASK_DRINK),
                 ('есть?', plan(answers=[], workflow=CLOSED, speech_act='question'),
                  {'mentioned': [], 'not_found': [{'q': 'фрапучино', 'display': 'Фраппучино', 'carried': True,
                                                   'alternatives': [{'code': 'D16'}, {'code': 'D19'}]}]}, 'Фраппучино у нас нет.'),
                 ('а он есть?', plan(answers=[], workflow=CLOSED, speech_act='question'),
                  {'mentioned': [{'q': 'латте', 'code': 'D05', 'carried': True}], 'not_found': []}, render._ASK_DRINK))
        for text, value, facts, expect in cases:
            with self.subTest(text=text, facts=bool(facts)):
                template = voice(None, 'fallback')
                if facts is not None:
                    template['facts'] = facts
                reply = self.send(text, value, template)
                self.assertNotIn(HELP, reply['text'])
                self.assertIn(expect, reply['text'])
                self.assertRules(reply['text'])



class StaleCarriedTests(Base):
    """the earlier gate finding: a carried not_found repeated «Фраппучино у нас нет…» after «Да», a refusal
    or thanks, and on 9 turns the baseline cart reminder was lost."""

    CARRIED = {'not_found': [{'q': 'фрапучино', 'display': 'Фраппучино', 'carried': True,
                              'alternatives': [{'code': 'D16'}, {'code': 'D19'}, {'code': 'D18'}]}]}

    def carried(self):
        return {**self.CARRIED, 'mentioned': [], 'cart': [], 'pending': None}

    def test_no_carried_not_in_menu_after_consent_refusal_or_thanks(self):
        self.cart('D10')
        bare = {'op': 'catalog_question', 'topic': 'other', 'text': 'x'}
        cases = (('Да', plan(dict(bare, text='Да'), answers=[], workflow=CLOSED)),
                 ('Да Спасибо.', plan(dict(bare, text='Да Спасибо.'), answers=[], workflow=CLOSED)),
                 ('Нет, ничего не надо', plan(dict(bare, text='Нет, ничего не надо'), answers=[], workflow=CLOSED, speech_act='decline')),
                 ('Спасибо', plan(answers=[{'kind': 'social', 'style': 'thanks'}], workflow=CLOSED, speech_act='smalltalk')),
                 ('Спасибо, подумаю', plan(dict(bare, text='Спасибо, подумаю'), answers=[], workflow=CLOSED, speech_act='smalltalk')))
        for text, value in cases:
            with self.subTest(text=text):
                plain = self.send(text, value)
                template = voice(None, 'fallback')
                template['facts'] = self.carried()
                reply = self.send(text, value, template)
                self.assertNotIn('у нас нет', reply['text'])
                self.assertEqual(reply['text'], plain['text'])
                self.assertNotIn('not_in_menu', reply['trace']['render']['fallback_kinds'])
        # the baseline cart reminder of a legacy «Да» (no answers, as in the gate dialogs) is there
        legacy = plan(dict(bare, text='Да'), workflow=CLOSED)
        reply = self.send('Да', legacy, dict(voice(None, 'fallback'), facts=self.carried()))
        self.assertEqual(reply['text'], 'В корзине: Какао, 300 мл × 1 — 290 ₽. Итого: 290 ₽.\nЧто-нибудь добавить или перейти к оформлению?')
        self.assertEqual(reply['trace']['render']['fallback_kinds'], ['f6'])

    def test_verified_reply_gets_no_carried_not_in_menu_after_consent(self):
        template = voice('Хорошо, оставляем какао.')
        template['facts'] = self.carried()
        reply = self.send('Да', plan({'op': 'catalog_question', 'topic': 'other', 'text': 'Да'}, answers=[], workflow=CLOSED), template)
        self.assertEqual(reply['text'], 'Хорошо, оставляем какао.')
        self.assertNotIn('not_in_menu_appended', reply['trace']['render'])

    def test_carried_not_in_menu_kept_on_a_question(self):
        template = voice(None, 'fallback')
        template['facts'] = self.carried()
        reply = self.send('есть?', plan({'op': 'catalog_question', 'topic': 'other', 'text': 'есть?'}, answers=[], workflow=CLOSED,
                                        speech_act='question'), template)
        self.assertTrue(reply['text'].startswith('Фраппучино у нас нет.'))
        self.assertNotIn(HELP, reply['text'])

    def test_fresh_absent_item_keeps_cart_and_pending_reminders(self):
        self.quote()
        key = self.state()['quote_key']
        for text, act in (('Да, и фраппучино есть?', 'question'), ('Спасибо', 'smalltalk')):
            with self.subTest(text=text):
                template = voice(None, 'fallback')
                if act == 'question':
                    template['facts'] = {'not_found': [dict(self.CARRIED['not_found'][0], carried=False)], 'mentioned': []}
                else:
                    template['facts'] = self.carried()
                reply = self.send(text, plan({'op': 'catalog_question', 'topic': 'other', 'text': text}, answers=[], workflow=CLOSED,
                                             speech_act=act), template)
                self.assertEqual(('Фраппучино у нас нет.' in reply['text']), act == 'question')
                self.assertIn('Подтвердите заказ: «да» или кнопкой.', reply['text'])
                self.assertIn('Состав к подтверждению: Латте, 350 мл × 1 — 310 ₽. Итого: 310 ₽.', reply['text'])
                buttons = [b['callback_data'] for row in reply['reply_markup']['inline_keyboard'] for b in row]
                self.assertEqual(buttons[0], 'p:confirm:' + key)



class SubstitutionTests(Base):
    """no not_in_menu when the cart/draft changed on this turn and the message is not a question («Тогда
    какао вместо фрапучино»); a question and a first mention keep it."""

    def test_no_not_in_menu_after_a_done_substitution(self):
        text = 'Тогда какао вместо фрапучино'
        value = plan(add(('D10', 1, 'какао')), answers=[], workflow=CLOSED)
        reply = self.send(text, value, voice(None, 'fallback', effects={'cart_changed'}))
        self.assertNotIn('у нас нет', reply['text'])
        self.assertNotIn('Что выберете?', reply['text'])
        self.assertTrue(reply['text'].startswith('Текущая корзина:'), reply['text'])
        self.assertIn('Какао, 300 мл × 1 — 290 ₽', reply['text'])
        said = self.send(text, value, voice('Заменила на какао.', effects={'cart_changed'}))
        self.assertTrue(said['text'].startswith('Заменила на какао.'))
        self.assertNotIn('у нас нет', said['text'])
        self.assertNotIn('not_in_menu_appended', said['trace']['render'])

    def test_question_keeps_not_in_menu_even_with_a_change(self):
        self.cart('D10')
        text = 'а фрапучино точно нет?'
        value = plan({'op': 'catalog_question', 'topic': 'other', 'text': text}, answers=[], workflow=CLOSED, speech_act='question')
        # the change token of this turn is given; a question still gets the code fact
        reply = self.send(text, value, voice(None, 'fallback', effects={'cart_changed'}))
        self.assertTrue(reply['text'].startswith('Фраппучино у нас нет.'), reply['text'])
        said = self.send(text, value, voice('Сейчас проверю.', effects={'cart_changed'}))
        self.assertIn('Фраппучино у нас нет.', said['text'])

    def test_first_mention_with_an_open_replacement_keeps_not_in_menu(self):
        reply = self.send('Два латте и фраппучино', F6_SCENARIOS['draft_with_unresolved'][0][1],
                          voice(None, 'fallback', effects={'draft_changed'}))
        self.assertTrue(reply['text'].startswith('Фраппучино у нас нет.'), reply['text'])
        self.assertIn('Обсуждаемые позиции (ещё не в корзине):', reply['text'])


if __name__ == '__main__':
    unittest.main()
