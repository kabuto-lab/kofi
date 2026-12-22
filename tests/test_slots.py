"""visit_mode / party_size slots with provenance, plan fields browse_category / about_bot, category
photos (read-only, <=6) and the neutral ready line. Fake model, temporary SQLite only; no network,
no paid calls, no Telegram.
"""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_semantic_boundaries import Harness, plan
from test_offer_with_time import OfferBase, IDLE

import core.paradnaya_facts_context as facts_context
import core.paradnaya_factual as factual
from core import paradnaya_state as S
from core.paradnaya_plan import (MAX_PHOTOS, TOP_FIELDS, ABOUT_BOT, apply_plan_extras,
                                 plan_extras, validate_plan)

TEA = ['D01', 'D02', 'D03', 'D04', 'D05', 'D06', 'D07', 'D08']
CATEGORIES = {'tea': {'title': 'Чай', 'codes': TEA}, 'cold': {'title': 'Холодное', 'codes': ['D10']}}
TABLE_TIME = {'kind': 'table', 'text': 'через 2 часа', 'value': {'kind': 'relative', 'minutes': 120}}


def table(reply='Подготовлю заявку.', **extra):
    value = {'act': 'book_table', 'reply': reply}
    value.update(extra)
    return value


class W1Integration:
    """paradnaya_factual applies plan_extras itself (plan and Intent JSON); only the category table is
    replaced by a fixed one here."""

    def setUp(self):
        super().setUp()
        # These behaviours are verified-mode only; the suite also runs with
        # KOFE_REPLY_MODE=code, so the mode is fixed here (tests switch to code explicitly).
        env = patch.dict(os.environ);env.start();self.addCleanup(env.stop);os.environ.pop('KOFE_REPLY_MODE', None)
        p = patch.object(facts_context, 'browse_categories', lambda catalog: CATEGORIES, create=True)
        p.start();self.addCleanup(p.stop)


# --------------------------------------------------------------------------
# visit_mode
# --------------------------------------------------------------------------
class VisitModeSlot(unittest.TestCase):
    def test_takeaway_only_from_explicit_words(self):
        for text in ('Давайте латте', 'Будем через час', 'Посидим у вас', 'Столик на двоих', 'Хочу кофе'):
            state = S.note_visit_mode({}, text, 't1')
            self.assertEqual(S.visit_mode(state), 'unknown', text);self.assertNotIn('visit_mode', state)
        for text in ('Заберу через 10 минут', 'Латте с собой', 'Два капучино на вынос'):
            state = S.note_visit_mode({}, text, 't2')
            self.assertEqual(S.visit_mode(state), 'takeaway', text)
            self.assertEqual(state['visit_mode']['source_turn'], 't2');self.assertTrue(state['visit_mode']['evidence'])
        self.assertEqual(S.visit_mode(S.note_visit_mode({}, 'Не с собой, посидим', 't3')), 'unknown')

    def test_takeaway_survives_neutral_turns_and_dine_in_resets_it(self):
        state = S.note_visit_mode({}, 'Латте с собой', 't1')
        S.note_visit_mode(state, 'А сколько стоит?', 't2');self.assertEqual(S.visit_mode(state), 'takeaway')
        S.note_visit_mode(state, 'Хотя нет, посидим у вас', 't3')
        self.assertEqual(S.visit_mode(state), 'unknown');self.assertEqual(state['visit_mode']['source_turn'], 't3')

    def test_model_value_or_garbage_is_unknown(self):
        for slot in (None, 'takeaway', {'value': 'dine_in'}, {'value': 'TAKEAWAY'}, []):
            self.assertEqual(S.visit_mode({'visit_mode': slot}), 'unknown')

    def test_conversation_boundary_resets_slots_refusal_keeps_them(self):
        base = {'cart': [], 'history': [], 'notes': ''}
        S.note_visit_mode(base, 'Нас пятеро, заберу с собой', 't1')
        S.note_variant(base, 'send_order_q', 'Отправить заказ?');S.note_identity_used(base, 'Я помощник.')
        S.note_shown_photos(base, ['D01'])
        self.assertEqual(S.party_size(base)['value'], 5)
        for reason in ('start', 'reset', 'mode_change'):
            after = S.invalidate_on(base, reason)
            for key in S.CONVERSATION_SLOTS:self.assertNotIn(key, after, (reason, key))
            # «No repeat in a row» spans the boundary (the /start notice is itself a variant).
            self.assertEqual(S.last_variant(after, 'send_order_q'), 'Отправить заказ?')
        for reason in ('refusal', 'whole_order_refusal', 'new_turn', 'withdrawn'):
            after = S.invalidate_on(base, reason)
            self.assertEqual(S.visit_mode(after), 'takeaway', reason);self.assertEqual(S.party_size(after)['value'], 5)


class VisitModeStart(Harness, unittest.TestCase):
    def test_start_resets_visit_mode_and_party(self):
        self.send('Привет', plan(answers=[]))
        state = self.state();S.note_visit_mode(state, 'Нас трое, заберём с собой', 't9')
        self.op.store.save_session(self.c, state, expected_version=state['version'])
        self.assertEqual(S.visit_mode(self.state()), 'takeaway')
        self.op.handle(self.c, '/start')
        state = self.state()
        self.assertEqual(S.visit_mode(state), 'unknown');self.assertIsNone(S.party_size(state))

    def test_slot_write_does_not_touch_version_or_pending(self):
        self.op._add(self.c, [{'code': 'D05'}]);before = self.state()
        state = S.note_visit_mode(self.state(), 'заберу', 't1')
        after = self.op.store.save_session(self.c, state, expected_version=state['version'])
        self.assertEqual(after['version'], before['version']);self.assertEqual(after['cart'], before['cart'])
        self.assertEqual(after['dialogue_state'], before['dialogue_state'])


# --------------------------------------------------------------------------
# party_size
# --------------------------------------------------------------------------
class PartyText(unittest.TestCase):
    def test_explicit_party_phrases(self):
        cases = {'нас пятеро': 5, 'Нас 5ро будет': 5, 'мы вдвоём': 2, 'столик на четверых': 4,
                 'нас 5': 5, '5 человек': 5, 'компания из 6': 6, 'будет трое': 3, 'нас будет 4': 4}
        for text, value in cases.items():
            self.assertEqual(S.party_size_in_text(text)[0], value, text)
        for text in ('столик на 7', 'будет 2 латте', '5 латте', 'через 5 минут', 'на 19:00', '5 латте на двоих и 3 человека'):
            self.assertIsNone(S.party_size_in_text(text), text)

    def test_note_party_size_provenance_and_conflict(self):
        state = S.note_party_size({}, 5, 't1', 'нас пятеро')
        self.assertEqual(state['party_size'], {'value': 5, 'source_turn': 't1', 'evidence': 'нас пятеро'})
        S.note_party_size(state, 6, 't2', 'нас шестеро')
        self.assertTrue(state['party_size']['conflict']);self.assertEqual(state['party_size']['previous'], 5)
        S.note_party_size(state, 6, 't3', '6', confirmed=True);self.assertNotIn('conflict', state['party_size'])
        for bad in (0, 21, '5', True, None):
            with self.assertRaises(S.StateConflict):S.note_party_size({}, bad, 't', 'x')

    def test_known_party_size_from_history(self):
        state = {'history': [{'role': 'user', 'content': 'Привет, нас пятеро', 'turn': 't1'},
                             {'role': 'assistant', 'content': 'Столик на 2 гостя', 'turn': 't1'}],
                 'conversation_boundary': 0}
        known = S.known_party_size(state)
        self.assertEqual((known['value'], known['source'], known['source_turn'], known['conflict']), (5, 'history', 't1', False))
        state['conversation_boundary'] = 2;self.assertIsNone(S.known_party_size(state))
        state['conversation_boundary'] = 0;state['history'].append({'role': 'user', 'content': 'ой, нас шестеро', 'turn': 't2'})
        known = S.known_party_size(state);self.assertTrue(known['conflict']);self.assertEqual(known['value'], 6)


class PartyBooking(W1Integration, Harness, unittest.TestCase):
    def booking(self):
        rows = self.op.store.list_bookings(self.c)
        return rows

    def test_known_party_size_is_not_asked_again(self):
        self.send('Привет, нас пятеро', plan(answers=[]))
        result = self.send('Столик через 2 часа', table(time=TABLE_TIME))
        self.assertNotIn('На сколько гостей', result['text'])
        self.assertIn('Заявка на столик: 5 гостей', result['text'])
        self.assertTrue(any(b.startswith('p:bookconfirm:') for row in result['reply_markup']['inline_keyboard'] for b in [x['callback_data'] for x in row]))
        state = self.state()
        self.assertEqual(state['booking_form']['guests'], 5)
        self.assertEqual(state['party_size']['value'], 5);self.assertEqual(state['party_size']['evidence'], 'нас пятеро')
        self.assertEqual(result['trace']['party_size']['source'], 'history')
        self.assertEqual(self.booking(), [])  # prepared only; registration needs its own consent

    def test_conflicting_party_size_is_confirmed_not_guessed(self):
        self.send('Привет, нас пятеро', plan(answers=[]))
        self.send('Ой, нас будет шестеро', plan(answers=[]))
        result = self.send('Столик через 2 часа', table(time=TABLE_TIME))
        self.assertIn('Гостей будет 6, верно?', result['text'])
        state = self.state()
        self.assertNotIn('guests', state['booking_form']);self.assertIsNone(state.get('booking_key'))
        self.assertEqual(self.booking(), [])
        result = self.send('Да', table())
        self.assertIn('Заявка на столик: 6 гостей', result['text']);self.assertEqual(self.state()['booking_form']['guests'], 6)
        self.assertEqual(self.booking(), [])

    def test_explicit_count_conflicting_with_earlier_party_is_confirmed(self):
        self.send('нас пятеро', plan(answers=[]))
        result = self.send('Столик на троих через 2 часа', table(guests=3, guests_evidence='на троих', time=TABLE_TIME))
        self.assertIn('Гостей будет 3, верно?', result['text']);self.assertIn('5', result['text'])
        state = self.state()
        self.assertNotIn('guests', state['booking_form']);self.assertIsNone(state.get('booking_key'))
        self.assertNotIn('p:bookconfirm:', str(result.get('reply_markup')))
        # The answer to the question is taken (no loop), still only a prepared request.
        result = self.send('Да, на троих', table(guests=3, guests_evidence='на троих'))
        self.assertIn('Заявка на столик: 3 гостя', result['text']);self.assertEqual(self.booking(), [])

    def test_same_explicit_count_is_not_questioned(self):
        self.send('нас пятеро', plan(answers=[]))
        result = self.send('Столик на пятерых через 2 часа', table(guests=5, guests_evidence='на пятерых', time=TABLE_TIME))
        self.assertIn('Заявка на столик: 5 гостей', result['text'])

    def test_explicit_guests_write_party_size(self):
        self.send('Столик на троих через 2 часа', table(guests=3, guests_evidence='на троих',
                  time=dict(TABLE_TIME, text='через 2 часа')))
        slot = self.state()['party_size']
        self.assertEqual((slot['value'], slot['evidence']), (3, 'на троих'));self.assertNotIn('conflict', slot)

    def test_code_mode_keeps_f6_question(self):
        self.send('Привет, нас пятеро', plan(answers=[]))
        with patch.dict(os.environ, {'KOFE_REPLY_MODE': 'code'}):
            result = self.send('Столик через 2 часа', table(time=TABLE_TIME))
        self.assertIn('На сколько гостей нужна заявка на столик?', result['text'])
        self.assertNotIn('guests', self.state()['booking_form'])

    def test_plural_in_booking_quote(self):
        for guests, words in ((1, '1 гость'), (2, '2 гостя'), (5, '5 гостей'), (11, '11 гостей'), (20, '20 гостей')):
            with self.subTest(guests=guests):
                self.op.handle(self.c, '/start')
                result = self.send(f'Столик на {guests} человек через 2 часа',
                                   table(guests=guests, guests_evidence=f'{guests} человек', time=TABLE_TIME))
                self.assertIn('Заявка на столик: ' + words + ',', result['text'])


# --------------------------------------------------------------------------
# plan fields
# --------------------------------------------------------------------------
class PlanFields(unittest.TestCase):
    def test_fields_known_and_enum(self):
        self.assertIn('browse_category', TOP_FIELDS);self.assertIn('about_bot', TOP_FIELDS)
        self.assertEqual(ABOUT_BOT, {'is_bot', 'is_human', 'who_made', 'which_model', 'name', 'memory'})

    def test_unknown_values_are_ignored_with_event(self):
        catalog = SimpleNamespace(items={})
        self.assertEqual(plan_extras({'browse_category': 'tea', 'about_bot': 'is_bot'}, catalog, CATEGORIES), ('tea', 'is_bot', []))
        self.assertEqual(plan_extras({}, catalog, CATEGORIES), (None, None, []))
        browse, about, events = plan_extras({'browse_category': 'vodka', 'about_bot': 'ceo'}, catalog, CATEGORIES)
        self.assertEqual((browse, about), (None, None))
        self.assertEqual(events, [{'kind': 'plan_field_ignored', 'field': 'browse_category', 'reason': 'unknown_value'},
                                  {'kind': 'plan_field_ignored', 'field': 'about_bot', 'reason': 'unknown_value'}])
        _, _, events = plan_extras({'browse_category': ['tea'], 'about_bot': 1}, catalog, CATEGORIES)
        self.assertEqual([x['reason'] for x in events], ['type', 'type'])


class PlanValidation(W1Integration, Harness, unittest.TestCase):
    def test_extras_never_fail_the_plan(self):
        state, _ = S.begin_turn({'cart': [], 'history': [], 'notes': ''})
        value = plan({'op': 'add_items', 'items': [{'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'латте'}]},
                     browse_category='nope', about_bot='nope')
        result = validate_plan(value, 'латте', state, self.op.catalog)
        self.assertEqual(result.errors, []);self.assertIsNone(result.browse_category);self.assertIsNone(result.about_bot)
        self.assertEqual(len(result.plan_events), 2);self.assertEqual(result.proposed_state['cart'][0]['code'], 'D05')

    def test_factual_plan_and_intent_accept_both_fields(self):
        state, _ = S.begin_turn({'cart': [], 'history': [], 'notes': ''})
        result = factual.validate_plan_factual(plan(answers=[], browse_category='tea', about_bot='is_bot'), 'Что за чай? ты бот?', state, self.op.catalog)
        self.assertEqual(result.errors, []);self.assertEqual((result.browse_category, result.about_bot), ('tea', 'is_bot'))
        self.assertEqual(result.plan_events, [])
        intent = factual.validate_intent_factual({'act': 'question', 'reply': 'Есть чай.', 'browse_category': 'tea', 'about_bot': 'name'},
                                                 'Что за чай? как тебя зовут?', state, self.op.catalog)
        self.assertEqual(intent.errors, []);self.assertEqual((intent.browse_category, intent.about_bot), ('tea', 'name'))
        bad = factual.validate_plan_factual(plan(answers=[], browse_category='vodka', about_bot='ceo'), 'Что за чай?', state, self.op.catalog)
        self.assertEqual(bad.errors, []);self.assertIsNone(bad.browse_category);self.assertEqual(len(bad.plan_events), 2)
        six = factual.validate_plan_factual(plan(answers=[], photo_codes=TEA[:6]), 'покажите', state, self.op.catalog)
        self.assertEqual(six.errors, []);self.assertEqual(six.photo_codes, TEA[:6])
        seven = factual.validate_plan_factual(plan(answers=[], photo_codes=TEA[:7]), 'покажите', state, self.op.catalog)
        self.assertIn('plan_photos', seven.errors)

    def test_presplit_fields_are_not_overwritten(self):
        target = SimpleNamespace(browse_category='tea', about_bot='name', plan_events=[])
        apply_plan_extras(target, {'plan_version': 1}, self.op.catalog)
        self.assertEqual((target.browse_category, target.about_bot, target.plan_events), ('tea', 'name', []))

    def test_about_bot_plan_is_not_a_stale_composition(self):
        self.op._add(self.c, [{'code': 'D05'}]);before = self.state()
        result = self.send('Ты бот?', plan(answers=[], speech_act='question', about_bot='is_bot'))
        self.assertNotIn('Состав изменился', result['text']);self.assertEqual(self.state()['cart'], before['cart'])

    def test_model_photo_codes_up_to_six(self):
        state, _ = S.begin_turn({'cart': [], 'history': [], 'notes': ''})
        self.assertEqual(MAX_PHOTOS, 6)
        ok = validate_plan(plan(photo_codes=TEA[:6]), 'покажите', state, self.op.catalog)
        self.assertEqual(ok.errors, []);self.assertEqual(ok.photo_codes, TEA[:6])
        bad = validate_plan(plan(photo_codes=TEA[:7]), 'покажите', state, self.op.catalog)
        self.assertIn('plan_photos', bad.errors)

    def test_executor_photo_cap_is_six(self):
        from core.paradnaya_executor import _photos
        self.assertEqual(_photos(self.op, SimpleNamespace(photo_codes=TEA + ['D10', 'D11'])), TEA[:6])


# --------------------------------------------------------------------------
# browse_category: read-only category photos
# --------------------------------------------------------------------------
class Browse(W1Integration, Harness, unittest.TestCase):
    def browse(self, text='Что у вас за чай?', **extra):
        return self.send(text, plan(answers=[], speech_act='question', browse_category='tea', **extra))

    def test_first_browse_sends_up_to_six_category_photos(self):
        result = self.browse()
        self.assertEqual(result['photo_ids'], TEA[:len(result['photo_ids'])]);self.assertGreaterEqual(len(result['photo_ids']), 3)
        self.assertEqual(result['album_more'], [self.op.catalog.items[c]['name'] for c in TEA[6:]])
        self.assertEqual(result['trace']['browse'], {'category': 'tea', 'photos': 6, 'more': 2, 'all_shown': False})

    def test_already_shown_photos_are_skipped(self):
        self.browse()
        state = S.note_shown_photos(self.state(), TEA[:6])
        self.op.store.save_session(self.c, state, expected_version=state['version'])
        result = self.browse('А какой ещё чай есть?')
        self.assertEqual(result['photo_ids'], TEA[6:]);self.assertFalse(result.get('album_more'))
        state = S.note_shown_photos(self.state(), TEA[6:])
        self.op.store.save_session(self.c, state, expected_version=state['version'])
        result = self.browse('Что у вас за чай?')
        self.assertFalse(result.get('photo_ids'));self.assertTrue(result['trace']['browse']['all_shown'])

    def test_no_photos_request_and_unknown_category(self):
        result = self.browse('Что у вас за чай? Без фото, пожалуйста')
        self.assertFalse(result.get('photo_ids'));self.assertEqual(result['trace']['browse_suppressed'], 'no_photos')
        result = self.send('Что у вас за чай?', plan(answers=[], speech_act='question', browse_category='vodka'))
        self.assertFalse(result.get('photo_ids'));self.assertNotIn('browse', result['trace'])
        self.assertTrue(result['trace'].get('plan_field_events') or result['trace'].get('plan_extras'))

    def test_code_mode_browses_too(self):
        # Photos are not voice: the rollback mode keeps the category showcase.
        with patch.dict(os.environ, {'KOFE_REPLY_MODE': 'code'}):
            result = self.browse()
        self.assertEqual(result['photo_ids'], TEA[:len(result['photo_ids'])]);self.assertEqual(result['trace']['browse']['photos'], 6)

    def test_intent_with_wrong_browse_is_not_a_showcase(self):
        for extra in ({'speech_act': 'request'}, {'speech_act': 'request', 'workflow': {'ready_to_checkout': False, 'open_question': True}},
                      {'unresolved': [{'slot': 'selection', 'question': 'Какой кофе приготовить?'}]}):
            value = plan(answers=[], browse_category='tea');value.update(extra)
            result = self.send('хочу чай', value)
            self.assertFalse(result.get('photo_ids'), extra);self.assertNotIn('browse', result['trace'])
            self.assertEqual(result['trace']['browse_suppressed'], 'not_a_question')

    def snapshot(self):
        state = self.state();pending = state['dialogue_state'].get('pending_action')
        return (state['cart'], state.get('requested_pickup_at'), state.get('notes'), state.get('quote_key') is not None,
                pending and pending['kind'], state.get('last_action'),
                [(o['status'], o['total_rub']) for o in self.op.store.list_orders(self.c)])

    def test_browse_and_about_bot_are_read_only(self):
        # Differential: the same turn without the new fields leaves the same state.
        observed = []
        for index, extra in enumerate(({}, {'browse_category': 'tea', 'about_bot': 'is_bot'})):
            self.c = 'offline-w6-ro-' + str(index)
            self.op._add(self.c, [{'code': 'D10'}])
            self.quote()
            before = self.snapshot()
            result = self.send('Что у вас за чай? Ты бот?', plan(answers=[], speech_act='question', **extra))
            self.assertEqual(bool(result.get('photo_ids')), bool(extra))
            after = self.snapshot()
            observed.append((before, after))
        self.assertEqual(observed[0], observed[1])
        self.assertEqual(self.op.store.list_orders(self.c), [])


# --------------------------------------------------------------------------
# no «самовывоз» in executor ready lines unless the guest said so
# --------------------------------------------------------------------------
class ReadyLineOffer(OfferBase):
    def test_kept_offer_time_is_neutral_by_default(self):
        self.offer('Обычный', [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}])
        result = self.time('Будем через полчаса', 30, 'Будем через полчаса')
        self.assertIn('Приготовим к ', result['text']);self.assertNotIn('самовывоз', result['text'].casefold())
        self.assertIn('Добавить этот напиток на 280 ₽?', result['text'])

    def test_kept_offer_time_says_samovyvoz_for_takeaway(self):
        self.offer('Обычный', [{'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'Обычный'}])
        state = S.note_visit_mode(self.state(), 'Заберу с собой', 't9')
        self.op.store.save_session(self.c, state, expected_version=state['version'])
        result = self.time('Будем через полчаса', 30, 'Будем через полчаса')
        self.assertIn('Желаемое время самовывоза: ', result['text'])


class ReadyLineDraft(Harness, unittest.TestCase):
    def draft_then_time(self):
        self.send('Латте и фрапучино', plan({'op': 'add_items', 'items': [{'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'Латте'}]},
                                            answers=[], unresolved=[{'slot': 'drink:2.code', 'question': 'Фрапучино нет. Что вместо него?'}]))
        self.assertTrue(self.state()['dialogue_state']['draft'])
        return self.send('Будем через час', plan({'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 60}, 'evidence': 'через час'},
                                                answers=[], workflow=IDLE))

    def test_draft_time_is_neutral_by_default(self):
        result = self.draft_then_time()
        self.assertEqual(self.state()['cart'], [])
        self.assertIn('Приготовим к ', result['text']);self.assertNotIn('самовывоз', result['text'].casefold())

    def test_draft_time_takeaway(self):
        self.send('Привет', plan(answers=[]))
        state = S.note_visit_mode(self.state(), 'на вынос', 't1')
        self.op.store.save_session(self.c, state, expected_version=state['version'])
        result = self.draft_then_time()
        self.assertIn('Желаемое время самовывоза: ', result['text'])


if __name__ == '__main__':
    unittest.main()
