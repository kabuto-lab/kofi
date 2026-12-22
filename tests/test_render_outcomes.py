"""compose(..., voice=...) with per-operation outcomes.

and item 3:
* voice['outcomes'] with a rejected/skipped operation and a reply that did not pass (fallback,
  trimmed) or says nothing about it: code gives a concrete human next step — no trace codes,
  no plan_evidence, no «Подскажу с выбором», no nameless «Чем заменить эту позицию?».
* unfinished objects (cart not sent; table named but no request): one «Ещё не оформлено: …» line
  with the next step when the reply is silent about them; never duplicated when it already said so.
* a live consent prompt is the next step itself: no extra line next to it.
* voice=None / code mode and a voice without 'outcomes' keep the previous render byte for byte. The
voice dict is built directly (puts outcomes there, produces them). Temporary SQLite, no network, no
model, no Telegram.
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
import core.paradnaya_render as render  # noqa: E402

SECRETS = ('KOFE_TELEGRAM_TOKEN', 'KOFE_LLM_API_KEY', 'OPENROUTER_API_KEY', 'OPENROUTER_KEY', 'TELEGRAM_BOT_TOKEN')
NAMELESS = 'Чем заменить эту позицию?'
HELP = 'Подскажу с выбором'
VAGUE = 'Уточните нужную часть заказа'
GROUP = ('D05', 'D01', 'D11', 'D16', 'D10')
TECH = re.compile(r'[a-z]+_[a-z_]+|plan|evidence|rejected|skipped')
PLAN_REJECTED = [{'op': 'plan', 'status': 'rejected', 'reason': 'plan_evidence', 'field': None, 'source_turn': None}]


def intent(answers=None, operations=(), errors=(), photo_codes=(), act='plan'):
    return SimpleNamespace(answers=answers, operations=list(operations), errors=list(errors), render_errors=[],
                           photo_codes=list(photo_codes), reply='', act=act)


def voice(text=None, path='verified', effects=(), facts=None, outcomes=None, mode='verified'):
    value = {'mode': mode, 'text': text, 'voice_path': path if text is not None else 'fallback',
             'effects': frozenset(effects), 'facts': facts if facts is not None else {}, 'trace': {}}
    if outcomes is not None:
        value['outcomes'] = outcomes
    return value


class Base(unittest.TestCase):
    customer = 'telegram:777:2001'

    def setUp(self):
        self.env = mock.patch.dict(os.environ, {'KOFE_REPLY_MODE': 'code', 'KOFE_UNDERSTANDING': 'llm',
                                                'KOFE_SEMANTIC_GUARDS': 'observe', 'KOFE_TYPING': 'off'})
        self.env.start()
        for name in SECRETS:
            os.environ.pop(name, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.op = Operator(ROOT / 'data' / 'paradnaya.json', Path(self.tmp.name) / 'state.sqlite', llm=None, staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'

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

    def cart(self, *codes):
        self.op._add(self.customer, [{'code': c} for c in codes])

    def group(self, minutes=60):
        """Regression cases."""
        self.cart(*GROUP)
        when = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=minutes)
        self.update(requested_pickup_at=when.isoformat())
        return when

    def compose(self, given, plan=None, canonical=None, extra='', effects=False):
        self.op._trace = {'path': 'llm_first', 'effects': []}
        plan = plan if plan is not None else intent(errors=['plan_evidence'], act='unclear')
        return render.compose(self.op, self.customer, plan, canonical, extra=extra, effects=effects, voice=given)

    def assertHuman(self, text):
        self.assertNotIn(NAMELESS, text)
        self.assertNotIn(HELP, text)
        self.assertNotIn(VAGUE, text)
        self.assertIsNone(TECH.search(text), text)


class FallbackStep(Base):
    def test_group_990_plan_rejected_fallback_names_unfinished_order(self):
        self.group()
        result = self.compose(voice(outcomes=PLAN_REJECTED))
        text = result['text']
        self.assertHuman(text)
        self.assertTrue(text.startswith('Не смогла точно понять последнее сообщение, поэтому ничего не меняла.'), text)
        self.assertIn('Ещё не оформлено: заказ — 5 напитков на 1450 ₽.', text)
        self.assertIn('«оформить заказ»', text)
        self.assertEqual(text.count('Ещё не оформлено'), 1)
        trace = self.op._trace['render']
        self.assertEqual(trace['voice_path'], 'fallback')
        self.assertEqual(trace['outcomes_not_applied'], ['plan'])
        self.assertEqual(trace['unfinished'], ['order'])
        self.assertIn('outcome_step', trace['fallback_kinds'])
        self.assertNotIn('Не смогла', repr(trace))

    def test_group_990_guests_rejected_names_table_with_known_time(self):
        when = self.group()
        outcomes = [{'op': 'plan', 'status': 'rejected', 'reason': 'plan_evidence', 'field': 'guests', 'source_turn': 6}]
        text = self.compose(voice(outcomes=outcomes, facts={'guests': 5}))['text']
        self.assertHuman(text)
        self.assertIn('Заявку на столик пока не создала.', text)
        clock = when.astimezone(render.ZONE).strftime('%H:%M')
        self.assertIn('«столик на 5 гостей к ' + clock + '»', text)
        # The table sentence already says it is not created: the line names only the order.
        self.assertIn('Ещё не оформлено: заказ — 5 напитков на 1450 ₽.', text)
        self.assertEqual(text.count('столик пока не'), 1)
        self.assertEqual(self.op._trace['render']['unfinished'], ['order'])
        # Nothing says the table or the order is done.
        self.assertNotRegex(text, r'(?i)договорились|(?<!не )оформлен[ао]?\b|на пятерых к|заявка (?:создана|отправлена)')

    def test_rejected_pickup_keeps_stored_time(self):
        when = self.group()
        outcomes = [{'op': 'set_pickup', 'status': 'rejected', 'reason': 'time_past', 'field': 'time', 'source_turn': None}]
        text = self.compose(voice(outcomes=outcomes), plan=intent(answers=None))['text']
        self.assertHuman(text)
        stamp = when.astimezone(render.ZONE).strftime('%d.%m в %H:%M')
        self.assertIn('Время самовывоза не меняла: остаётся ' + stamp + '.', text)
        self.assertIn('Ещё не оформлено: заказ — 5 напитков на 1450 ₽.', text)

    def test_rejected_pickup_without_time(self):
        self.cart('D05')
        outcomes = [{'op': 'set_pickup', 'status': 'skipped', 'reason': None, 'field': None, 'source_turn': None}]
        text = self.compose(voice(outcomes=outcomes))['text']
        self.assertHuman(text)
        self.assertIn('Время самовывоза пока не записала.', text)
        self.assertIn('Ещё не оформлено: заказ — 1 напиток на 310 ₽.', text)

    def test_rejected_items_names_cart_without_duplicate(self):
        self.cart('D05', 'D10')
        outcomes = [{'op': 'add_items', 'status': 'rejected', 'reason': 'plan_evidence', 'field': 'items', 'source_turn': None}]
        text = self.compose(voice(outcomes=outcomes))['text']
        self.assertHuman(text)
        self.assertIn('Состав заказа не изменился: в корзине 2 напитка на 600 ₽.', text)
        # «Состав заказа не изменился» already says the order is not done: no second line.
        self.assertNotIn('Ещё не оформлено', text)

    def test_rejected_checkout_and_cancel(self):
        self.cart('D05')
        outcomes = [{'op': 'checkout_request', 'status': 'rejected', 'reason': 'plan_evidence', 'field': None, 'source_turn': None},
                    {'op': 'cancel_request', 'status': 'rejected', 'reason': 'plan_evidence', 'field': None, 'source_turn': None}]
        text = self.compose(voice(outcomes=outcomes))['text']
        self.assertHuman(text)
        self.assertIn('Заказ пока не отправлен кофейне.', text)
        self.assertIn('Отмену пока не выполнила.', text)
        self.assertNotIn('Ещё не оформлено', text)

    def test_plan_rejected_empty_state_generic_step(self):
        text = self.compose(voice(outcomes=PLAN_REJECTED))['text']
        self.assertHuman(text)
        self.assertIn('Не смогла точно понять последнее сообщение', text)
        self.assertIn('Напишите, что сделать: выбрать напиток, указать время или оставить заявку на столик.', text)
        self.assertNotIn('Ещё не оформлено', text)

    def test_nameless_replacement_never_survives(self):
        self.cart('D05')
        given = voice(outcomes=[{'op': 'replace_item', 'status': 'rejected', 'reason': 'x', 'field': None, 'source_turn': None}])
        text = self.compose(given, extra=render.CLARIFY['replacement'])['text']
        self.assertHuman(text)
        self.assertIn('Состав заказа не изменился', text)


class ModelReply(Base):
    def test_calm_verified_claim_gets_step_and_unfinished_line(self):
        """Regression cases."""
        self.group()
        text = self.compose(voice('На пятерых к 01:34, вместе с заказом. Наличие столика подтвердит кофейня.',
                                  outcomes=PLAN_REJECTED))['text']
        self.assertIn('Не смогла точно понять последнее сообщение', text)
        self.assertIn('Ещё не оформлено: заказ — 5 напитков на 1450 ₽.', text)

    def test_trimmed_reply_gets_step(self):
        self.cart('D05')
        outcomes = [{'op': 'set_pickup', 'status': 'rejected', 'reason': None, 'field': None, 'source_turn': None}]
        text = self.compose(voice('Хорошо. Что-нибудь ещё?', path='trimmed', outcomes=outcomes))['text']
        self.assertTrue(text.startswith('Хорошо. Что-нибудь ещё?'), text)
        self.assertIn('Время самовывоза пока не записала.', text)

    def test_model_already_said_not_done_no_duplicate(self):
        self.group()
        self.update(booking_form={'guests': 5})
        said = ('Заказ ещё не оформлен — напишите «оформить заказ», и я покажу состав. '
                'Заявку на столик пока не создала: к какому времени нужен столик?')
        outcomes = [{'op': 'plan', 'status': 'rejected', 'reason': 'plan_evidence', 'field': 'guests', 'source_turn': None}]
        text = self.compose(voice(said, outcomes=outcomes))['text']
        self.assertTrue(text.startswith(said))
        self.assertNotIn('Ещё не оформлено', text)
        self.assertEqual(text.count('Заявку на столик пока не создала'), 1)

    def test_model_said_order_only_adds_table(self):
        self.cart('D05')
        self.update(booking_form={'guests': 3})
        said = 'Заказ пока не отправлен: напишите «оформить заказ», когда будете готовы.'
        text = self.compose(voice(said, outcomes=[]), plan=intent(answers=[]))['text']
        self.assertIn('Ещё не оформлено: заявка на столик.', text)
        self.assertIn('столик на 3 гостей', text)
        self.assertNotIn('Ещё не оформлено: заказ', text)

    def test_question_reply_with_failure_keeps_model_step(self):
        """A reply that asks the guest the next question is the step; only the unfinished line is added."""
        self.cart('D05')
        outcomes = [{'op': 'set_pickup', 'status': 'rejected', 'reason': None, 'field': None, 'source_turn': None}]
        said = 'К какому времени приготовить латте?'
        text = self.compose(voice(said, outcomes=outcomes))['text']
        self.assertTrue(text.startswith(said))
        self.assertNotIn('Время самовывоза пока не записала', text)
        self.assertIn('Ещё не оформлено: заказ — 1 напиток на 310 ₽.', text)

    def test_pickup_set_without_failure_reminds_order_not_sent(self):
        """time agreed, the order is still only a cart."""
        self.group()
        said = 'Время самовывоза — через час.'
        text = self.compose(voice(said, effects={'pickup_set'}, outcomes=[{'op': 'set_pickup', 'status': 'applied',
                                                                           'reason': None, 'field': None, 'source_turn': None}]),
                            plan=intent(answers=[]))['text']
        self.assertTrue(text.startswith(said))
        self.assertIn('Ещё не оформлено: заказ — 5 напитков на 1450 ₽.', text)
        self.assertEqual(self.op._trace['render'].get('unfinished'), ['order'])
        self.assertNotIn('outcomes_not_applied', self.op._trace['render'])

    def test_applied_cart_turn_without_pickup_unchanged(self):
        self.cart('D05')
        said = 'Добавила латте.'
        plain = self.compose(voice(said, effects={'cart_changed'}), plan=intent(answers=[]))['text']
        given = self.compose(voice(said, effects={'cart_changed'}, outcomes=[{'op': 'add_items', 'status': 'applied',
                                                                              'reason': None, 'field': None, 'source_turn': None}]),
                             plan=intent(answers=[]))['text']
        self.assertEqual(plain, given)
        self.assertNotIn('Ещё не оформлено', given)

    def test_live_consent_prompt_is_the_step(self):
        """A live pending (offer/quote) carries its own prompt: no unfinished line next to it."""
        from core.paradnaya_state import propose
        self.cart('D05')
        state = propose(self.state(), 'offer_add', {'items': []})
        self.op.store.save_session(self.customer, state, expected_version=state['version'])
        self.assertIsNotNone(render.active_pending(self.state()))
        text = self.compose(voice('Добавить эти напитки в корзину?', effects={'pickup_set'}, outcomes=PLAN_REJECTED),
                            plan=intent(answers=[]))['text']
        self.assertNotIn('Ещё не оформлено', text)


class Deferred(Base):
    """«латте и другое» stages a draft behind an open replacement question; That is not a failure: the code
    question is the next step and the fallback stays the earlier one."""

    def test_unresolved_skip_with_draft_keeps_general_question(self):
        pass
        extra = render.CLARIFY['replacement']
        skipped = [{'op': 'add_items', 'status': 'skipped', 'reason': 'unresolved', 'field': None, 'source_turn': 'T0:1'}]
        for outcomes in (skipped, [dict(skipped[0], reason=None)]):
            plain = self.compose(voice(effects={'draft_changed'}), plan=intent(answers=[]), extra=extra)['text']
            given = self.compose(voice(effects={'draft_changed'}, outcomes=outcomes), plan=intent(answers=[]), extra=extra)['text']
            self.assertEqual(given, plain)
            self.assertIn(render._GENERAL_QUESTION, given)
            self.assertNotIn('Состав заказа не изменился', given)
            self.assertNotIn('outcomes_not_applied', self.op._trace['render'])

    def test_unresolved_reason_without_draft_is_deferred_too(self):
        self.cart('D05')
        outcomes = [{'op': 'set_pickup', 'status': 'skipped', 'reason': 'unresolved', 'field': None, 'source_turn': None}]
        text = self.compose(voice('Во сколько вам удобно забрать?', outcomes=outcomes), plan=intent(answers=[]))['text']
        self.assertEqual(text, 'Во сколько вам удобно забрать?')


class Unchanged(Base):
    def test_no_outcomes_key_is_previous_render(self):
        """Without voice['outcomes'] nothing is added."""
        self.group()
        for given in (voice(), voice('На пятерых к 01:34.')):
            text = self.compose(given)['text']
            self.assertNotIn('Ещё не оформлено', text)
            self.assertNotIn('Не смогла точно понять', text)
            self.assertNotIn('outcomes_not_applied', self.op._trace['render'])

    def test_code_mode_and_none_ignore_outcomes(self):
        self.group()
        base = self.compose(None)
        self.assertEqual(self.compose(voice(mode='code', outcomes=PLAN_REJECTED)), base)
        self.assertNotIn('Ещё не оформлено', base['text'])
        self.assertNotIn('outcomes_not_applied', self.op._trace['render'])

    def test_malformed_outcomes_are_ignored(self):
        self.cart('D05')
        for bad in ('rejected', [None, 1, {'op': 5, 'status': 'rejected'}, {'status': 'rejected'}], {'op': 'plan'}):
            text = self.compose(voice('Хорошо.', outcomes=bad), plan=intent(answers=[]))['text']
            self.assertNotIn('Не смогла', text)
            self.assertNotIn('Ещё не оформлено', text)

    def test_trace_codes_only(self):
        self.group()
        outcomes = [{'op': 'plan', 'status': 'rejected', 'reason': 'Текст гостя', 'field': 'guests', 'source_turn': 3},
                    {'op': 'Чужой текст', 'status': 'rejected'}]
        self.compose(voice(outcomes=outcomes))
        trace = self.op._trace['render']
        self.assertEqual(trace['outcomes_not_applied'], ['plan'])
        self.assertNotIn('Текст гостя', repr(trace))
        self.assertNotIn('Чужой текст', repr(trace))


if __name__ == '__main__':
    unittest.main()
