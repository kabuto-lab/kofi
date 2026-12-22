"""one rule for every text commit.

A guest text may confirm a step only when its Telegram message.date is strictly
after the second the step was delivered (the same second counts as before), and,
when it is a reply, only a reply to the delivered message of that step. The rule
is Operator.consent_timing / consent_gate; every text commit point calls it
(order, table, «оба», table echo, cancel, recipe, offer). Buttons are bound to
their own message and are not affected.

The Telegram adapter with a fake HTTP client, a puppet model, a temporary SQLite and a virtual clock
(datetime patched in every core module, as in the harness): message dates and delivery seconds are
exact. No network, no paid calls, nothing is sent to people.
"""
import contextlib
import copy
import datetime as _dtm
import os
import sys
import tempfile
import unittest
from datetime import timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.paradnaya import Operator
from core.telegram import Adapter, TelegramError
from core.provider import ProviderError

ROOT = Path(__file__).resolve().parents[1]
BOT = 777
CHAT = 1001
CLOSED = {'ready_to_checkout': False, 'open_question': False}
READY = {'ready_to_checkout': True, 'open_question': False}
CODE_MODE = os.environ.get('KOFE_REPLY_MODE', '').strip().lower() == 'code'
RECHECK = 'Чтобы оформить, подтвердите, пожалуйста, ещё раз — кнопкой или словом «да».'

_REAL = _dtm.datetime
CLOCK = {'base': None, 'offset': 0.0}


class _Meta(type):
    def __instancecheck__(cls, obj):
        return isinstance(obj, _REAL)

    def __subclasscheck__(cls, sub):
        return issubclass(sub, _REAL)


class VDatetime(_REAL, metaclass=_Meta):
    @classmethod
    def now(cls, tz=None):
        value = CLOCK['base'] + timedelta(seconds=CLOCK['offset'])
        return value.astimezone(tz) if tz is not None else value.astimezone().replace(tzinfo=None)

    @classmethod
    def utcnow(cls):
        return (CLOCK['base'] + timedelta(seconds=CLOCK['offset'])).replace(tzinfo=None)


def advance(seconds):
    CLOCK['offset'] += seconds


def second():
    """The current virtual second as an offset from the base."""
    return int(CLOCK['offset'])


def P(*ops, workflow=CLOSED, honest='Хорошо.', **extra):
    value = {'plan_version': 1, 'reply': 'Служебная метка.', 'operations': list(ops), 'answers': [],
             'workflow': dict(workflow), 'customer_reply': honest}
    value.update(extra)
    return value


def add(code, evidence):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': 1, 'recipe': [], 'evidence': evidence}]}


def checkout(evidence):
    return {'op': 'checkout_request', 'evidence': evidence}


def table(text, gev='на двоих', tev='через 2 часа'):
    return {'act': 'book_table', 'reply': 'Оформлю заявку.', 'guests': 2, 'guests_evidence': gev,
            'time': {'kind': 'table', 'text': tev, 'value': {'kind': 'relative', 'minutes': 120}},
            'customer_reply': 'Заявка на столик готова к отправке.'}


class HTTP:
    def __init__(self):
        self.calls = []
        self.next_id = 1000
        self.skew = None  # Telegram clock ahead of the server by `skew` s (sendMessage returns its date)

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params)))
        if method == 'getMe':
            return {'id': BOT, 'is_bot': True, 'username': 'timing_bot'}
        if method == 'getWebhookInfo':
            return {'url': ''}
        if method in {'answerCallbackQuery', 'sendChatAction'}:
            return True
        if method == 'sendMediaGroup':
            out = []
            for _ in params.get('media') or []:
                self.next_id += 1
                out.append({'message_id': self.next_id})
            return out
        self.next_id += 1
        if self.skew is not None:
            return {'message_id': self.next_id, 'date': int(VDatetime.now(timezone.utc).timestamp()) + self.skew}
        return {'message_id': self.next_id}


class Puppet:
    """One scripted plan per guest turn; `latency` seconds of model thinking."""

    def __init__(self):
        self.main = None
        self.latency = 0.0
        self.calls = 0

    def arm(self, value, latency=0.0):
        self.main = copy.deepcopy(value)
        self.latency = latency
        self.calls = 0

    def complete(self, messages, *args, **kwargs):
        text = messages if isinstance(messages, str) else ' '.join(
            str(m.get('content')) if isinstance(m, dict) else str(m) for m in messages or [])
        if '"draft_reply"' in text:
            honest = self.main.get('customer_reply') if isinstance(self.main, dict) else None
            if not honest:
                raise ProviderError('no repair')
            return {'reply': 'repair', 'customer_reply': honest}
        self.calls += 1
        advance(self.latency)
        if self.main is None or self.calls > 1:
            raise ProviderError('no scripted answer')
        return copy.deepcopy(self.main)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if k not in {'OPENROUTER_API_KEY', 'KOFE_DOUBLE_SEND'}}
        env.update(KOFE_UNDERSTANDING='llm', KOFE_SEMANTIC_GUARDS='observe', KOFE_TYPING='off',
                   KOFE_EXPECTED_BOT_ID='', KOFE_EXPECTED_BOT_USERNAME='')
        env.setdefault('KOFE_REPLY_MODE', 'verified')
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        CLOCK['base'] = _REAL.now(timezone.utc).replace(microsecond=0)
        CLOCK['offset'] = 0.0
        stack.enter_context(patch.object(_dtm, 'datetime', VDatetime))
        for name, module in list(sys.modules.items()):
            if (name == 'core' or name.startswith('core.')) and getattr(module, 'datetime', None) is _REAL:
                stack.enter_context(patch.object(module, 'datetime', VDatetime))
        path = Path(self.tmp.name)
        self.model = Puppet()
        self.live = Operator(ROOT / 'data/paradnaya.json', path / 'live.sqlite', llm=self.model, staff_ids=[])
        self.test = Operator(ROOT / 'data/paradnaya.json', path / 'test.sqlite', llm=self.model, staff_ids=[])
        self.addCleanup(self.live.close)
        self.addCleanup(self.test.close)
        self.http = HTTP()
        self.ad = Adapter(self.live, self.http, path / 'journal.sqlite', ROOT, test_operator=self.test)
        self.addCleanup(self.ad.journal.close)
        self.ad.startup()
        self.uid = 5000
        self.msg('/start')
        advance(1)
        self.button('mode:order')
        advance(1)

    @property
    def c(self):
        return f'telegram:{BOT}:{CHAT}'

    def _run(self, update, value, latency):
        self.model.arm(value, latency)
        before = len(self.http.calls)
        self.assertEqual(self.ad.process(update), 'sent')
        texts, datas = [], []
        for method, params in self.http.calls[before:]:
            if method == 'sendMessage':
                texts.append(params.get('text') or '')
                markup = params.get('reply_markup')
                for row in (markup or {}).get('inline_keyboard', []) if isinstance(markup, dict) else []:
                    datas += [b.get('callback_data', '') for b in row]
        return '\n'.join(texts), datas

    def msg(self, text, value=None, *, at=None, latency=0.0, reply_to=None):
        """at: message.date as an offset (s) from the virtual base; default now."""
        self.uid += 1
        offset = CLOCK['offset'] if at is None else at
        date = int((CLOCK['base'] + timedelta(seconds=offset)).timestamp())
        message = {'message_id': self.uid, 'chat': {'id': CHAT, 'type': 'private'},
                   'from': {'id': CHAT, 'is_bot': False}, 'text': text, 'date': date}
        if reply_to is not None:
            message['reply_to_message'] = {'message_id': reply_to, 'from': {'id': BOT, 'is_bot': True},
                                           'chat': {'id': CHAT, 'type': 'private'}, 'date': 1, 'text': 'Сводка'}
            # The adapter binds the replied bot message (requests-telegram.diff);
            # set here too so the operator rule is tested on its own.
            for op in (self.live, self.test):
                op.current_turn_reply_to = reply_to
        try:
            return self._run({'update_id': self.uid, 'message': message}, value, latency)
        finally:
            for op in (self.live, self.test):
                op.current_turn_reply_to = None

    def button(self, data):
        self.uid += 1
        update = {'update_id': self.uid, 'callback_query': {
            'id': 'cb-%d' % self.uid, 'data': data, 'from': {'id': CHAT, 'is_bot': False},
            'message': {'message_id': self.http.next_id, 'chat': {'id': CHAT, 'type': 'private'},
                        'from': {'id': BOT, 'is_bot': True}, 'date': int(VDatetime.now(timezone.utc).timestamp())}}}
        return self._run(update, None, 0.0)

    def state(self):
        return self.live.store.get_session(self.c)

    def ack(self, kind=None):
        """(delivery second as an offset, delivered message id) of a live step."""
        data = self.state()['dialogue_state']
        rows = [data.get('pending_action')] + list(data.get('side_actions') or [])
        row = next(x for x in rows if isinstance(x, dict) and (kind is None or x.get('kind') == kind))
        value = row['delivered_ack']
        shown = _REAL.fromisoformat(value['acknowledged_at']).timestamp() - CLOCK['base'].timestamp()
        return int(shown), value['message_id']

    def ledger(self):
        db = self.live.store.db
        return ([r[0] for r in db.execute('SELECT id FROM cafe_orders ORDER BY id')],
                [r[0] for r in db.execute('SELECT id FROM table_bookings ORDER BY id')])

    def quote(self, latency=3.0, text='Латте, оформите'):
        t0 = second()
        self.msg(text, P(add('D05', 'Латте'), checkout('оформите'), workflow=READY, honest='Проверьте заказ.'),
                 at=t0, latency=latency)
        return t0

    def table(self, text='Столик на двоих через 2 часа', latency=4.0):
        t0 = second()
        self.msg(text, table(text), at=t0, latency=latency)
        return t0


@unittest.skipIf(CODE_MODE, 'the table and two-step paths are verified-mode (f6 rollback keeps V09)')
class F1TableEcho(Base):
    def test_echo_written_before_or_in_the_delivery_second_registers_nothing(self):
        t0 = self.table()
        shown, _ = self.ack('booking_quote')
        self.assertEqual(shown, t0 + 4)
        replies = []
        for text in ('Да, столик на двоих через 2 часа', 'Да, на двоих через 2 часа', 'Да, на двоих', 'Да, через 2 часа'):
            for at in (t0, t0 + 1, shown):
                with self.subTest(text=text, at=at):
                    reply, _ = self.msg(text, at=at)
                    replies.append(reply)
                    self.assertEqual(self.ledger(), ([], []), reply)
                    self.assertEqual(self.state()['dialogue_state']['pending_action']['kind'], 'booking_quote')
        # The first early echo is answered by the shared rule (later repeats may be double sends).
        self.assertIn('пришло раньше, чем заявка на столик', replies[0])
        # The real consent afterwards still works.
        self.msg('Да', at=shown + 1)
        self.assertEqual(self.ledger(), ([], [1]))

    def test_echo_after_delivery_registers_the_table(self):
        self.table()
        shown, _ = self.ack('booking_quote')
        self.msg('Да, на двоих через 2 часа', at=shown + 1)
        self.assertEqual(self.ledger(), ([], [1]))

    def test_bare_yes_two_seconds_after_delivery_registers(self):
        self.table()
        shown, _ = self.ack('booking_quote')
        self.msg('Да', at=shown + 2)
        self.assertEqual(self.ledger(), ([], [1]))

    def test_button_in_the_delivery_second_still_registers(self):
        self.table()
        key = self.state()['booking_key']
        self.button('m:o:p:bookconfirm:' + key)
        self.assertEqual(self.ledger(), ([], [1]))


@unittest.skipIf(CODE_MODE, 'the table and two-step paths are verified-mode (f6 rollback keeps V09)')
class F2BothSteps(Base):
    def two_steps(self):
        self.quote(latency=1.0)
        advance(5)
        t1 = second()
        self.msg('А столик на двоих через 2 часа?', table('А столик на двоих через 2 часа?'), at=t1, latency=4.0)
        side = next(x for x in self.state()['dialogue_state'].get('side_actions') or [] if x.get('kind') == 'booking_quote')
        self.assertTrue(side['delivered_ack'])
        return t1

    def test_both_before_the_table_block_was_delivered_registers_nothing(self):
        t1 = self.two_steps()
        shown, _ = self.ack('booking_quote')
        self.assertEqual(shown, t1 + 4)
        for text in ('Оба', 'да, оба', 'И то и другое', 'Да, и заказ, и столик', 'Подтверждаю оба',
                     'Да, на двоих через 2 часа', 'Да, столик', 'Да, заказ'):
            for at in (t1 + 1, shown):
                with self.subTest(text=text, at=at):
                    reply, _ = self.msg(text, at=at)
                    self.assertEqual(self.ledger(), ([], []), reply)

    def test_both_after_both_were_delivered_registers_both(self):
        self.two_steps()
        shown, _ = self.ack('booking_quote')
        self.msg('Оба', at=shown + 1)
        self.assertEqual(self.ledger(), ([1], [1]))

    def test_bare_yes_after_delivery_asks_which_then_both(self):
        self.two_steps()
        shown, _ = self.ack('booking_quote')
        reply, datas = self.msg('Да', at=shown + 2)
        self.assertIn('Отправить и заказ, и заявку на столик?', reply)
        self.assertEqual(self.ledger(), ([], []))
        advance(5)
        self.msg('оба')
        self.assertEqual(self.ledger(), ([1], [1]))


class A1dSameSecond(Base):
    def test_yes_in_the_delivery_second_of_a_model_summary_is_not_consent(self):
        t0 = self.quote(latency=3.0)
        shown, _ = self.ack('checkout_quote')
        self.assertEqual(shown, t0 + 3)
        reply, _ = self.msg('Да', at=shown)
        self.assertEqual(self.ledger(), ([], []))
        self.assertIn('пришло раньше, чем сводка заказа', reply)
        self.msg('Да', at=shown + 1)
        self.assertEqual(self.ledger(), ([1], []))

    def test_confirm_button_in_the_delivery_second_registers(self):
        self.quote(latency=3.0)
        self.button('m:o:p:confirm:' + self.state()['quote_key'])
        self.assertEqual(self.ledger(), ([1], []))

    def test_cancel_consent_in_the_delivery_second_is_not_consent(self):
        self.quote(latency=1.0)
        advance(5)
        self.msg('Да')
        self.assertEqual(self.ledger(), ([1], []))
        advance(5)
        t1 = second()
        self.msg('Отмените заказ', P({'op': 'cancel_request', 'evidence': 'Отмените заказ'}, honest='Подтвердите отмену.'),
                 at=t1, latency=3.0)
        shown, _ = self.ack('cancel_quote')
        self.msg('Да', at=shown)
        status = self.live.store.db.execute('SELECT status FROM cafe_orders WHERE id=1').fetchone()[0]
        self.assertNotEqual(status, 'cancelled')
        self.msg('Да', at=shown + 1)
        status = self.live.store.db.execute('SELECT status FROM cafe_orders WHERE id=1').fetchone()[0]
        self.assertEqual(status, 'cancelled')


class A3q3ReplyToOldSummary(Base):
    def test_reply_to_an_old_summary_shows_the_current_one_and_commits_nothing(self):
        self.quote(latency=1.0)
        _, old = self.ack('checkout_quote')
        advance(5)
        self.msg('Ещё какао и оформите', P(add('D10', 'какао'), checkout('оформите'), workflow=READY, honest='Проверьте.'),
                 latency=1.0)
        _, current = self.ack('checkout_quote')
        self.assertNotEqual(old, current)
        advance(5)
        reply, datas = self.msg('Да', reply_to=old)
        self.assertEqual(self.ledger(), ([], []))
        self.assertIn('ответ на прежнее сообщение', reply)
        self.assertIn('Итого: 600 ₽', reply)
        self.assertIn('m:o:p:confirm:' + self.state()['quote_key'], datas)
        _, reshown = self.ack('checkout_quote')
        advance(5)
        self.msg('Да', reply_to=reshown)
        self.assertEqual(self.ledger(), ([1], []))

    def test_reply_to_the_current_summary_registers(self):
        self.quote(latency=1.0)
        _, current = self.ack('checkout_quote')
        advance(5)
        self.msg('Да', reply_to=current)
        self.assertEqual(self.ledger(), ([1], []))


class CodeSummaryTiming(Base):
    """The model-free summary (offer shown with the guest's time + «Да») is delivered in the second of that
    «Да»: the next «Да» in that second or the next one has not read it."""

    def test_yes_after_offer_with_time_summary(self):
        self.msg('Обычный капучино', P({'op': 'offer_add', 'items': [
            {'code': 'D04', 'quantity': 1, 'recipe': [], 'evidence': 'капучино'}]}), latency=1.0)
        advance(3)
        from core.paradnaya_factual import action_reference
        ref = action_reference(self.state()['dialogue_state']['pending_action'])
        self.msg('Через 15 минут заберу', P({'op': 'accept_pending', 'action_ref': ref, 'evidence': 'заберу'},
                 {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 15}, 'evidence': 'Через 15 минут'}), latency=1.0)
        advance(3)
        t = second()
        reply, datas = self.msg('Да', at=t)
        self.assertEqual(self.state()['dialogue_state']['pending_action']['kind'], 'checkout_quote', reply)
        shown, _ = self.ack('checkout_quote')
        self.assertEqual(shown, t)
        for at in (t, t + 1):
            reply, datas = self.msg('Да', at=at)
            self.assertEqual(self.ledger(), ([], []))
        # the same rule, neutral words (not «пришло раньше»).
        self.assertIn(RECHECK, reply)
        self.assertNotIn('пришло раньше', reply)
        self.msg('Да', at=t + 2)
        self.assertEqual(self.ledger(), ([1], []))


IRONIC = ('да ну', 'Да ну!', 'ДА НУ', 'Ну да', 'ну да.', 'Ну конечно', 'Ага, конечно', 'ага конечно', 'Да ладно',
          'да ладно...', 'Конечно-конечно', 'конечно конечно', 'Ну, оформляйте', 'Ну давайте', 'Да ну, оформляйте',
          'Ну ок')
PLAIN = ('Да', 'Конечно', 'Ага', 'Ок', 'Оформляйте', 'Да, оформляйте')


class IronicLexicon(unittest.TestCase):
    def test_ironic_forms_are_never_consent(self):
        from core.paradnaya_dialogue import closed_consent, consent, both_steps, booking_echo, ironic_consent
        from core.paradnaya_plan import acceptance_word
        for text in IRONIC + ('ну оба', 'Да ну, на двоих'):
            with self.subTest(text=text):
                self.assertTrue(ironic_consent(text))
                self.assertIsNone(consent(text));self.assertIsNone(closed_consent(text))
                self.assertFalse(both_steps(text));self.assertFalse(acceptance_word(text))
        self.assertFalse(booking_echo('Да ну, на двоих', 2, '2030-01-01T12:00:00+00:00'))

    def test_plain_forms_stay_consent(self):
        from core.paradnaya_dialogue import closed_consent, ironic_consent, both_steps
        for text in PLAIN + ('Да, конечно', 'Хорошо', 'Давайте'):
            with self.subTest(text=text):
                self.assertFalse(ironic_consent(text));self.assertIsNotNone(closed_consent(text))
        self.assertTrue(both_steps('оба'))


class IronicOnLiveSteps(Base):
    def test_ironic_forms_ask_again_with_the_same_button(self):
        self.quote(latency=1.0)
        key = self.state()['quote_key']
        shown, _ = self.ack('checkout_quote')
        at = shown + 2
        for text in IRONIC:
            with self.subTest(text=text):
                advance(11)  # outside the double-send window
                at += 11
                reply, datas = self.msg(text, P(checkout('оформите'), workflow=READY), at=at)
                self.assertEqual(self.model.calls, 0)  # the model is not asked on this step
                self.assertEqual(self.ledger(), ([], []), reply)
                self.assertIn(RECHECK, reply)
                self.assertIn('m:o:p:confirm:' + key, datas)
                self.assertEqual(self.state()['quote_key'], key)
        advance(11)
        self.msg('Да', at=at + 11)
        self.assertEqual(self.ledger(), ([1], []))

    def test_plain_forms_register(self):
        for n, text in enumerate(PLAIN, 1):
            with self.subTest(text=text):
                advance(11)
                self.quote(latency=1.0)
                shown, _ = self.ack('checkout_quote')
                self.msg(text, at=shown + 2)
                advance(3)
                self.assertEqual(len(self.ledger()[0]), n)

    @unittest.skipIf(CODE_MODE, 'table requests are verified-mode')
    def test_ironic_on_a_table_request_asks_again(self):
        self.table(latency=1.0)
        key = self.state()['booking_key']
        shown, _ = self.ack('booking_quote')
        reply, datas = self.msg('Ну да', at=shown + 2)
        self.assertEqual(self.ledger(), ([], []))
        self.assertIn('подтвердите, пожалуйста, ещё раз', reply)
        self.assertIn('m:o:p:bookconfirm:' + key, datas)
        self.msg('Да', at=shown + 4)
        self.assertEqual(self.ledger(), ([], [1]))

    @unittest.skipIf(CODE_MODE, 'two waiting steps are verified-mode')
    def test_ironic_both_registers_nothing(self):
        self.quote(latency=1.0)
        advance(5)
        self.msg('А столик на двоих через 2 часа?', table('А столик на двоих через 2 часа?'), latency=1.0)
        shown, _ = self.ack('booking_quote')
        for text in ('ну оба', 'Да ну, оба', 'Ну да, и заказ, и столик'):
            advance(11)
            self.msg(text, at=shown + 2 + second())
            self.assertEqual(self.ledger(), ([], []))


class TelegramClockAhead(Base):
    """sendMessage returns message.date on Telegram's clock; the server clock is 1-2 s behind."""

    def test_yes_in_the_telegram_delivery_second_is_not_consent(self):
        for skew in (1, 2):
            with self.subTest(skew=skew):
                advance(11)
                orders = len(self.ledger()[0])
                self.http.skew = skew
                self.quote(latency=1.0)
                shown, _ = self.ack('checkout_quote')
                server = second()
                self.assertEqual(shown, server + skew)  # max(server, Telegram)
                self.msg('Да', at=server + skew)
                self.assertEqual(len(self.ledger()[0]), orders)
                self.msg('Да', at=server + skew + 1)
                self.assertEqual(len(self.ledger()[0]), orders + 1)

    def test_without_a_returned_date_the_server_time_is_used(self):
        self.quote(latency=1.0)
        shown, _ = self.ack('checkout_quote')
        self.assertEqual(shown, second())


if __name__ == '__main__':
    unittest.main()
