"""

Doll only: render.compose with a built voice dict, or Operator.handle with an offline fake model.
Temporary SQLite; no network, no paid calls, no Telegram. Expected wording is taken from
core/paradnaya_wording.py itself, so the tests fix the set of variants, not one line.
KOFE_REPLY_MODE=code keeps the baseline.
"""
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.paradnaya import Operator  # noqa: E402
from core import paradnaya_wording as wording  # noqa: E402
from core.paradnaya_time import ZONE  # noqa: E402
import core.paradnaya_render as render  # noqa: E402

SECRETS = ('KOFE_TELEGRAM_TOKEN', 'KOFE_LLM_API_KEY', 'OPENROUTER_API_KEY', 'OPENROUTER_KEY', 'TELEGRAM_BOT_TOKEN')
PICKUP = re.compile('самовывоз', re.I)
MILK = ['D04', 'D05', 'D06', 'D07', 'D08', 'D09', 'D10', 'D11']
GROUP = ('D05', 'D01', 'D11', 'D16', 'D10')  # 1450 ₽
PLAN_REJECTED = [{'op': 'plan', 'status': 'rejected', 'reason': 'plan_evidence', 'field': None, 'source_turn': None}]


def variants(key, **fmt):
    return {wording.pick(key, seed='s%d' % i, **fmt) for i in range(400)} | set(wording.variants(key))


def identity_set(kind):
    return {wording.identity_answer(kind, seed='s%d' % i, used=[]) for i in range(400)} - {None}


def intent(answers=None, operations=(), errors=(), photo_codes=(), act='plan', **extra):
    value = SimpleNamespace(answers=answers, operations=list(operations), errors=list(errors), render_errors=[],
                            photo_codes=list(photo_codes), reply='', act=act)
    for key, item in extra.items():
        setattr(value, key, item)
    return value


def voice(text=None, facts=None, outcomes=None, effects=()):
    value = {'mode': 'verified', 'text': text, 'voice_path': 'verified' if text is not None else 'fallback',
             'effects': frozenset(effects), 'facts': facts if facts is not None else {}, 'trace': {}}
    if outcomes is not None:
        value['outcomes'] = outcomes
    return value


class Base(unittest.TestCase):
    customer = 'telegram:777:3003'
    mode = 'verified'

    def setUp(self):
        self.env = mock.patch.dict(os.environ, {'KOFE_REPLY_MODE': self.mode, 'KOFE_UNDERSTANDING': 'llm',
                                                'KOFE_SEMANTIC_GUARDS': 'observe', 'KOFE_TYPING': 'off',
                                                'KOFE_IDENTITY_POOL': 'on'})
        self.env.start()
        for name in SECRETS:
            os.environ.pop(name, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.op = Operator(ROOT / 'data' / 'paradnaya.json', Path(self.tmp.name) / 'state.sqlite', llm=None, staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'
        self.turn = 0

    def tearDown(self):
        self.op.close()
        self.tmp.cleanup()
        self.env.stop()

    def state(self):
        return self.op.store.get_session(self.customer)

    def update(self, **values):
        state = self.state()
        state.update(values)
        self.op.store.save_session(self.customer, state, expected_version=state['version'])

    def compose(self, given=None, plan=None, canonical=None, extra='', turn=None, trace=None):
        self.turn += 1
        self.op.current_turn_id = turn or 't%d' % self.turn
        self.op._trace = dict({'path': 'llm_first', 'effects': []}, **(trace or {}))
        plan = plan if plan is not None else intent(answers=[])
        return render.compose(self.op, self.customer, plan, canonical, extra=extra, voice=given)

    def caption_line(self, code):
        line = self.op.catalog.price_line(code)
        return line['name'] + ' — ' + str(line['unit_price_rub']) + ' ₽'

    def name(self, code):
        return self.op.catalog.items[code]['name']


class Album(Base):
    """The renderer shows exactly what the executor chose in intent.browse_photos; it never collects a
    category itself."""

    def browse(self, codes, more=(), text='Вот что есть из кофе с молоком.', category='coffee_milk', given=None, trace=None):
        info = {'category': category, 'title': 'Категория', 'codes': list(codes), 'more': list(more),
                'all_shown': not codes}
        plan = intent(answers=[], browse_category=category, browse_photos=info, photo_codes=list(codes))
        return self.compose(given if given is not None else voice(text), plan, trace=trace)

    def test_browse_gives_six_photos_caption_and_more(self):
        more = [self.name(x) for x in MILK[6:]]
        result = self.browse(MILK[:6], more)
        self.assertEqual(result['photo_ids'], MILK[:6])
        caption = result['album_caption']
        self.assertLessEqual(len(caption), 1024)
        lines = caption.split('\n')
        self.assertEqual(lines[:6], [self.caption_line(x) for x in MILK[:6]])
        self.assertEqual(lines[6], 'есть ещё: ' + ', '.join(more))
        self.assertEqual(result['album_more'], more)
        # The list goes into the caption, the text does not repeat it.
        self.assertNotIn('Вот фото', result['text'])
        for code in MILK:
            self.assertNotIn(self.caption_line(code), result['text'])
        self.assertEqual(self.state()['presented_codes'], MILK[:6])
        self.assertEqual(self.op._trace['render']['album'], {'photos': 6, 'more': 2})

    def test_fewer_than_six_without_more(self):
        result = self.browse(['D12', 'D13', 'D14', 'D15'], category='tea')
        self.assertEqual(result['photo_ids'], ['D12', 'D13', 'D14', 'D15'])
        self.assertEqual(result['album_more'], [])
        self.assertNotIn('есть ещё', result['album_caption'])

    def test_render_takes_the_executor_choice_minus_shown_and_foreign(self):
        # render takes only the executor's codes, never adds category codes, and drops codes the guest has
        # already seen and codes outside the browsed category.
        self.update(shown_photo_codes=['D05'])
        result = self.compose(voice('Вот.'),
                              intent(answers=[], browse_category='coffee_milk',
                                     browse_photos={'category': 'coffee_milk', 'codes': ['D04', 'D05', 'D12', 'X99', 7],
                                                    'more': [], 'all_shown': False}))
        ids = result['photo_ids']
        self.assertEqual(ids[0], 'D04')
        self.assertNotIn('D05', ids)
        self.assertNotIn('D12', ids)
        # Dropped slots are refilled from the browsed category only (never shown).
        from core.paradnaya_plan import _categories
        category = _categories(self.op.catalog)['coffee_milk']['codes']
        self.assertTrue(set(ids) <= set(category) - {'D05'}, ids)
        self.assertLessEqual(len(ids), 6)

    def test_repeated_browse_of_same_category_has_no_photos(self):
        # the album codes reach the slot shown_photo_codes in the same session save as presented_codes; the
        # executor's next choice is then empty and the renderer says «фото выше».
        first = self.browse(['D12', 'D13', 'D14', 'D15'], text='Вот наши чаи.', category='tea')
        self.assertEqual(first['photo_ids'], ['D12', 'D13', 'D14', 'D15'])
        self.assertEqual(self.state()['shown_photo_codes'], ['D12', 'D13', 'D14', 'D15'])
        second = self.browse([], text='Чаи у нас такие: чёрный, зелёный, облепиховый и вишнёвый.', category='tea')
        self.assertFalse(second.get('photo_ids'))
        self.assertNotIn('album_caption', second)
        self.assertIn('выше', second['text'])
        self.assertTrue(self.op._trace['render']['photos_above'])

    def test_w6_all_shown_marker_says_photos_above(self):
        result = self.compose(voice('Чай есть.'), intent(answers=[], browse_category='tea',
                                                         browse_photos={'codes': [], 'more': [], 'all_shown': True}))
        self.assertFalse(result.get('photo_ids'))
        self.assertIn('выше', result['text'])

    def test_browse_without_executor_choice_adds_no_photos(self):
        # Category named, but the executor gave no browse_photos: no showcase.
        result = self.compose(voice('Какой кофе вам приготовить?', facts={'categories': [{'id': 'coffee_milk', 'codes': MILK}]}),
                              intent(answers=[], browse_category='coffee_milk', photo_codes=['D05', 'D07']))
        self.assertFalse(result.get('photo_ids'))
        self.assertNotIn('album_caption', result)
        self.assertNotIn('выше', result['text'])

    def test_suppressed_browse_adds_no_photos(self):
        for reason in ('no_photos', 'not_a_question'):
            with self.subTest(reason=reason):
                result = self.compose(voice('Какой кофе вам приготовить?'), intent(answers=[], photo_codes=['D05', 'D07']),
                                      trace={'browse_suppressed': reason})
                self.assertFalse(result.get('photo_ids'))
                self.assertNotIn('выше', result['text'])

    def test_how_it_looks_still_gives_the_photo(self):
        result = self.compose(voice('Вот ванильный раф.'), intent(answers=[], photo_codes=['D07']))
        self.assertEqual(result['photo_ids'], ['D07'])
        self.assertEqual(result['album_caption'], self.caption_line('D07'))
        self.assertIn('Вот фото:', result['text'])
        self.assertIn('Ванильный раф', result['text'])
        self.assertEqual(self.state()['focus_code'], 'D07')
        self.assertEqual(self.state()['shown_photo_codes'], ['D07'])
        again = self.compose(voice('Это ванильный раф.'), intent(answers=[], photo_codes=['D07']))
        self.assertFalse(again.get('photo_ids'))
        self.assertIn('выше', again['text'])

    def test_how_they_look_several_explicit_codes_is_one_album(self):
        result = self.compose(voice('Вот они.'), intent(answers=[], photo_codes=['D18', 'D19', 'D20']))
        self.assertEqual(result['photo_ids'], ['D18', 'D19', 'D20'])
        self.assertEqual(result['album_caption'].split('\n'), [self.caption_line(x) for x in ('D18', 'D19', 'D20')])
        self.assertNotIn('Вот фото', result['text'])

    def test_fallback_path_and_no_voice_path_use_the_album_too(self):
        result = self.browse(['D16', 'D17', 'D18', 'D19', 'D20'], category='cold', given=voice(None))
        self.assertEqual(result['photo_ids'], ['D16', 'D17', 'D18', 'D19', 'D20'])
        self.assertIn('album_caption', result)
        result = self.compose(None, intent(answers=[], photo_codes=['D01', 'D02']))
        self.assertEqual(result['photo_ids'], ['D01', 'D02'])
        self.assertEqual(result['album_caption'].split('\n'), [self.caption_line('D01'), self.caption_line('D02')])

    def test_intent_without_browse_has_no_photos(self):
        result = self.compose(voice('Какой кофе вам приготовить: с молоком или чёрный?'), intent(answers=[]))
        self.assertFalse(result.get('photo_ids'))
        self.assertNotIn('album_caption', result)
        self.assertNotIn('выше', result['text'])

    def test_caption_is_capped_at_1024(self):
        long = {code: dict(item, name=item['name'] + ' ' + 'о' * 150) for code, item in self.op.catalog.items.items()}
        with mock.patch.dict(self.op.catalog.items, long):
            caption = render._album_caption(self.op, MILK[:6], ['x' * 400] * 3)
        self.assertLessEqual(len(caption), 1024)
        self.assertTrue(caption.endswith('…'))


class AlbumCodeMode(Base):
    mode = 'code'

    def test_code_mode_keeps_f6_photos(self):
        result = self.compose(None, intent(answers=[], photo_codes=['D18', 'D19', 'D20'], browse_category='coffee_milk'))
        self.assertEqual(result['photo_ids'], ['D18', 'D19', 'D20'])
        self.assertNotIn('album_caption', result)
        self.assertNotIn('album_more', result)
        self.assertIn('Вот фото:', result['text'])


class NoPickupWord(Base):
    """with visit_mode unknown no render path says «самовывоз»."""

    def future(self, minutes=60):
        when = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=minutes)
        return when, when.astimezone(ZONE).strftime('%d.%m в %H:%M')

    def test_foreign_code_templates_are_neutral(self):
        when, stamp = self.future()
        clock = when.astimezone(ZONE).strftime('%d.%m %H:%M')
        canonical = self.op.result('Желаемое время самовывоза: ' + stamp + ' по Петербургу; подтверждает кофейня.\n\n'
                                   'Корзина: латте, самовывоз сегодня к 15:30.\n'
                                   'Желаемое время самовывоза (' + stamp + ') уже прошло, поэтому заказ не отправлен. '
                                   'Укажите новое время самовывоза.')
        extra = 'Проверьте весь состав:\nЛатте\nИтого: 310 ₽.\nСамовывоз: ' + clock + '\nСамовывоз: наб. канала Грибоедова, 106'
        for given in (None, voice('Хорошо.'), voice(None)):
            with self.subTest(voice=bool(given)):
                text = self.compose(given, intent(answers=[]), canonical, extra=extra)['text']
                self.assertIsNone(PICKUP.search(text), text)
                self.assertIn(wording.ready_line('unknown', stamp), text)
                self.assertIn(wording.ready_line('unknown', clock), text)
                self.assertIn(wording.address_line('unknown', 'наб. канала Грибоедова, 106'), text)
                self.assertIn('приготовим сегодня к 15:30', text)

    def test_takeaway_keeps_the_guest_word(self):
        when, stamp = self.future()
        self.update(visit_mode={'value': 'takeaway', 'source_turn': '1', 'evidence': 'с собой'})
        canonical = self.op.result('Желаемое время самовывоза: ' + stamp + ' по Петербургу; подтверждает кофейня.')
        text = self.compose(voice('Хорошо.'), intent(answers=[]), canonical)['text']
        self.assertIn(wording.ready_line('takeaway', stamp), text)
        self.assertIsNotNone(PICKUP.search(text))

    def test_time_outcome_sentences(self):
        self.op._add(self.customer, [{'code': 'D05'}])
        failed = [{'op': 'set_pickup', 'status': 'rejected', 'reason': 'plan_evidence', 'field': 'time', 'source_turn': None}]
        text = self.compose(voice(None, outcomes=failed))['text']
        self.assertIn('Время пока не записала.', text)
        self.assertIsNone(PICKUP.search(text), text)
        when, stamp = self.future()
        self.update(requested_pickup_at=when.isoformat())
        text = self.compose(voice(None, outcomes=failed))['text']
        self.assertIn('Время не меняла: напитки приготовим к ' + stamp + '.', text)
        self.assertIsNone(PICKUP.search(text), text)
        self.update(visit_mode={'value': 'takeaway', 'source_turn': '1', 'evidence': 'заберу'})
        text = self.compose(voice(None, outcomes=failed))['text']
        self.assertIn('Время самовывоза не меняла: остаётся ' + stamp + '.', text)


class QuoteFlow(Base):
    """End to end on the doll (Operator.handle + fake model): the live quote
    reminder words the stored time by visit_mode."""

    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(ROOT / 'tests'))
        from test_semantic_boundaries import Model, plan, add
        self.plan, self.add = plan, add
        self.model = Model()
        self.op.close()
        self.op = Operator(ROOT / 'data' / 'paradnaya.json', Path(self.tmp.name) / 'flow.sqlite', llm=self.model, staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'

    def send(self, text, value):
        self.model.value = value
        return self.op.handle(self.customer, text)

    def quote_with_time(self):
        ready = {'ready_to_checkout': True, 'open_question': False}
        self.send('латте через два часа оформите', self.plan(self.add(), {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 120},
                  'evidence': 'через два часа'}, {'op': 'checkout_request', 'evidence': 'оформите'}, answers=[], workflow=ready))
        requested = self.state()['requested_pickup_at']
        self.assertTrue(requested)
        return datetime.fromisoformat(requested).astimezone(ZONE).strftime('%d.%m в %H:%M')

    def test_reminder_without_takeaway_words(self):
        stamp = self.quote_with_time()
        value = self.plan(answers=[{'kind': 'policy', 'topics': ['packing']}], speech_act='question')
        text = self.send('А сахар есть?', value)['text']
        reminder = text.split('Состав к подтверждению')[1]
        self.assertIn(wording.ready_line('unknown', stamp), reminder)
        self.assertIsNone(PICKUP.search(text), text)
        self.assertTrue(reminder.rstrip().endswith('Подтвердите заказ: «да» или кнопкой.'))

    def test_reminder_with_takeaway(self):
        stamp = self.quote_with_time()
        self.update(visit_mode={'value': 'takeaway', 'source_turn': '1', 'evidence': 'с собой'})
        value = self.plan(answers=[{'kind': 'policy', 'topics': ['packing']}], speech_act='question')
        text = self.send('А сахар есть?', value)['text']
        self.assertIn('Желаемое время самовывоза: ' + stamp + ' по Петербургу; подтверждает кофейня.', text)


class QuoteFlowCode(QuoteFlow):
    mode = 'code'

    def test_reminder_without_takeaway_words(self):
        stamp = self.quote_with_time()
        value = self.plan(answers=[{'kind': 'policy', 'topics': ['packing']}], speech_act='question')
        text = self.send('А сахар есть?', value)['text']
        # Rollback mode: the baseline line byte for byte.
        self.assertIn('Желаемое время самовывоза: ' + stamp + ' по Петербургу; подтверждает кофейня.', text)


class Variants(Base):
    def test_offer_question_variants_without_repeat_in_a_row(self):
        allowed = variants('offer_add_q')
        self.assertGreaterEqual(len(allowed), 2)
        shown = []
        for _ in range(6):
            text = self.compose(None, intent(answers=[]), extra='Проверьте весь состав:\nЛатте\nИтого: 310 ₽.\nДобавить эти напитки в корзину?',
                                turn='same')['text']
            last = text.split('\n')[-1]
            self.assertIn(last, allowed)
            shown.append(last)
        for before, after in zip(shown, shown[1:]):
            self.assertNotEqual(before, after)
        self.assertEqual(self.state()['last_variant']['offer_add_q'], shown[-1])

    def test_send_order_table_and_added_variants(self):
        canonical = self.op.result('Добавлено. Текущая корзина:\nЛатте\nОтправить заказ?')
        text = self.compose(None, intent(answers=[]), canonical)['text']
        lines = text.split('\n')
        self.assertIn(lines[0], variants('added_to_cart'))
        self.assertEqual(len([x for x in lines if x in variants('send_order_q')]), 1, text)
        canonical = self.op.result('Заявка на столик: 5 гостя, 10.12 в 19:00, по Петербургу. Наличие места подтвердит кофейня. Отправить заявку?')
        text = self.compose(None, intent(answers=[]), canonical)['text']
        self.assertIn('Заявка на столик: 5 гостей,', text)
        note = 'Наличие места подтвердит кофейня.'
        allowed = {' '.join(x.replace(note, '').split()) for x in variants('table_request_q')}
        self.assertTrue(any(text.endswith('Наличие места подтвердит кофейня. ' + x) for x in allowed), text)
        self.assertEqual(text.count(note), 1)

    def test_not_registered_variant_names_the_order(self):
        self.op._add(self.customer, [{'code': c} for c in GROUP])
        what = 'В корзине: 5 напитков на 1450 ₽.'
        allowed = variants('not_registered')
        seen = []
        for _ in range(4):
            text = self.compose(voice(None, outcomes=PLAN_REJECTED), turn='same')['text']
            line = next(x for x in text.split('\n') if what in x)
            self.assertEqual(text.count(what), 1)
            self.assertNotIn('Ещё не оформлено', text)
            self.assertTrue(any(line.startswith(x) for x in allowed), line)
            self.assertIn('«оформить заказ»', line)
            seen.append(next(x for x in allowed if line.startswith(x)))
        for before, after in zip(seen, seen[1:]):
            self.assertNotEqual(before, after)

    def test_bad_variant_keeps_the_code_line(self):
        for bad in ('Добавить {count} в корзину?', 'Добавить в корзину.', '', None):
            with self.subTest(bad=bad), mock.patch.object(wording, 'pick', return_value=bad):
                text = self.compose(None, intent(answers=[]), extra='Латте\nДобавить эти напитки в корзину?')['text']
                self.assertTrue(text.endswith('\nДобавить эти напитки в корзину?'))
        with mock.patch.object(wording, 'pick', side_effect=KeyError('offer_add_q')):
            text = self.compose(None, intent(answers=[]), extra='Латте\nДобавить эти напитки в корзину?')['text']
            self.assertTrue(text.endswith('\nДобавить эти напитки в корзину?'))


class VariantsCodeMode(Base):
    mode = 'code'

    def test_code_mode_keeps_f6_lines(self):
        with mock.patch.object(wording, 'pick', side_effect=AssertionError('pick in code mode')):
            for _ in range(3):
                text = self.compose(None, intent(answers=[]), extra='Латте\nДобавить эти напитки в корзину?')['text']
                self.assertTrue(text.endswith('\nДобавить эти напитки в корзину?'))
        self.assertNotIn('last_variant', self.state())


class Identity(Base):
    def test_about_bot_answer_comes_from_the_pool_without_repeat(self):
        allowed = identity_set('is_bot')
        first = self.compose(voice('Да, я бот. Латте стоит 310 ₽, приготовить?'), intent(answers=[], about_bot='is_bot'))['text']
        start = next((x for x in allowed if first.startswith(re.split(r'(?<=[.!?…])\s+', x)[0])), None)
        self.assertIsNotNone(start, first)
        self.assertNotIn('Да, я бот.', first)
        self.assertIn('Латте стоит 310 ₽, приготовить?', first)
        self.assertEqual(self.op._trace['render']['identity_pool'], 'is_bot')
        used = self.state()['identity_used']
        self.assertEqual(len(used), 1)
        second = self.compose(voice('Я бот.'), intent(answers=[], about_bot='is_bot'))['text']
        if len(allowed) > 1:
            self.assertNotEqual(second, first)
            self.assertNotIn(second, used)
        else:
            self.assertEqual(second, 'Я бот.')  # pool exhausted -> model phrase

    def test_identity_only_reply_is_the_pool_answer(self):
        text = self.compose(voice('Я цифровой помощник.'), intent(answers=[], about_bot='which_model'))['text']
        self.assertIn(text, identity_set('which_model'))

    def test_fallback_puts_pool_answer_first(self):
        text = self.compose(voice(None), intent(answers=[], about_bot='is_human'))['text']
        self.assertTrue(any(text.startswith(x) for x in identity_set('is_human')), text)

    def test_pool_off_or_no_about_bot_keeps_model_text(self):
        with mock.patch.object(wording, 'identity_pool_enabled', return_value=False):
            self.assertEqual(self.compose(voice('Я помощник кофейни.'), intent(answers=[], about_bot='is_bot'))['text'], 'Я помощник кофейни.')
        self.assertEqual(self.compose(voice('Я помощник кофейни.'), intent(answers=[]))['text'], 'Я помощник кофейни.')
        self.assertEqual(self.compose(voice('Я помощник кофейни.'), intent(answers=[], about_bot='секрет'))['text'], 'Я помощник кофейни.')
        self.assertNotIn('identity_used', self.state())


class IdentityCodeMode(Base):
    mode = 'code'

    def test_code_mode_never_uses_the_pool(self):
        with mock.patch.object(wording, 'identity_answer', side_effect=AssertionError('pool in code mode')):
            text = self.compose(voice('Я помощник кофейни.'), intent(answers=[], about_bot='is_bot'))['text']
        self.assertEqual(text, 'Я помощник кофейни.')


class Plurals(Base):
    def test_cart_phrase_and_guests(self):
        for n in (1, 2, 5, 11, 21, 22):
            cart = [{'code': 'D01', 'quantity': n}]
            with mock.patch.object(self.op, 'total', return_value=170 * n):
                self.assertEqual(render._cart_phrase(self.op, cart), wording.count_ru(n, 'напиток') + ' на ' + str(170 * n) + ' ₽')
        self.assertEqual([render._guests_on(n) for n in (1, 2, 3, 5, 11, 20, 21, 22)],
                         ['1 гостя', '2 гостей', '3 гостей', '5 гостей', '11 гостей', '20 гостей', '21 гостя', '22 гостя'])

    def test_nominative_numbers_are_fixed_and_prepositions_kept(self):
        text = render._plurals('Заявка на столик: 5 гостя, 21 гостей. Столик на 3 гостей; для 2 гостей. '
                               '2 напиток, 5 позиция, 22 порций; ещё позиций: 3.', wording)
        self.assertEqual(text, 'Заявка на столик: ' + wording.count_ru(5, 'гость') + ', ' + wording.count_ru(21, 'гость')
                         + '. Столик на 3 гостей; для 2 гостей. ' + wording.count_ru(2, 'напиток') + ', '
                         + wording.count_ru(5, 'позиция') + ', ' + wording.count_ru(22, 'порция') + '; ещё '
                         + wording.count_ru(3, 'позиция') + '.')

    def test_quote_summary_counts_hidden_positions(self):
        sys.path.insert(0, str(ROOT / 'tests'))
        from test_semantic_boundaries import Model, plan
        self.op.close()
        model = Model()
        self.op = Operator(ROOT / 'data' / 'paradnaya.json', Path(self.tmp.name) / 'many.sqlite', llm=model, staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'
        self.op._add(self.customer, [{'code': c} for c in ('D01', 'D02', 'D03', 'D04', 'D05', 'D06', 'D07')])
        model.value = plan({'op': 'checkout_request', 'evidence': 'оформите'}, answers=[],
                           workflow={'ready_to_checkout': True, 'open_question': False})
        text = self.op.handle(self.customer, 'оформите')['text']
        self.assertIsNone(PICKUP.search(text), text)
        model.value = plan(answers=[{'kind': 'policy', 'topics': ['packing']}], speech_act='question')
        text = self.op.handle(self.customer, 'А сахар есть?')['text']
        self.assertIn('Состав к подтверждению', text)
        self.assertIn('; ещё ' + wording.count_ru(2, 'позиция') + '. Итого: 1860 ₽.', text)
        self.assertNotIn('ещё позиций', text)
