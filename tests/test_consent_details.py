"""a detailed consent must repeat the shown step.

a guest count, clock, date or period that the shown table request does not contain, or anything the
echo reader cannot read, is not consent. a guest text lost with the model (provider failure,
rejected plan) holds EVERY form of consent, not only a bare «Да». a Telegram reply to another chat's
message (external_reply) is never an answer to our step.

Every check reads the orders and table requests in SQLite. The harness of
test_consent_timing (Telegram adapter, fake HTTP, puppet model, virtual
clock), no network.
"""
import unittest
from datetime import timedelta, timezone

import test_consent_timing as timing
from test_consent_timing import CODE_MODE, P, advance

MSK = timezone(timedelta(hours=3))
EXTERNAL = {'external_reply': {'origin': {'type': 'user', 'sender_user': {'id': 5, 'is_bot': False}},
                               'chat': {'id': -1009, 'type': 'supergroup'}, 'message_id': 77},
            'quote': {'text': 'Оформить заказ?', 'position': 0}}
LEAD = 'Прошлое сообщение не удалось обработать'


class Base(timing.Base):
    def tomorrow(self, days=1):
        day = timing.CLOCK['base'].astimezone(MSK).date() + timedelta(days=days)
        return '%02d.%02d' % (day.day, day.month)

    def table_at(self, hour=18, minute=0, days=1, minutes=None):
        """A delivered table request for two: tomorrow at 18:00 (or in `minutes`)."""
        if minutes is None:
            day = timing.CLOCK['base'].astimezone(MSK).date() + timedelta(days=days)
            at = timing._REAL(day.year, day.month, day.day, hour, minute, tzinfo=MSK).isoformat()
            value = {'kind': 'absolute', 'at': at}
        else:
            value = {'kind': 'relative', 'minutes': minutes}
        self.msg('Столик на двоих на это время', {
            'act': 'book_table', 'reply': 'Оформлю заявку.', 'guests': 2, 'guests_evidence': 'на двоих',
            'time': {'kind': 'table', 'text': 'на это время', 'value': value},
            'customer_reply': 'Заявка на столик готова к отправке.'}, latency=2.0)
        advance(2)

    def restart(self):
        """A fresh conversation in the same database; -> the ledger so far."""
        advance(30)
        self.msg('/start')
        advance(1)
        self.button('mode:order')
        advance(1)
        return tuple(len(x) for x in self.ledger())

    def both(self):
        self.quote(latency=1.0)
        advance(3)
        self.table_at()

    def counts(self):
        return tuple(len(x) for x in self.ledger())

    def each(self, prepare, texts, orders=0, tables=0):
        for text in texts:
            with self.subTest(text=text):
                before = self.restart()
                prepare()
                reply, _ = self.msg(text)
                after = self.counts()
                self.assertEqual((after[0] - before[0], after[1] - before[1]), (orders, tables), reply)

    def external(self, text, extra=EXTERNAL):
        self.uid += 1
        now = int((timing.CLOCK['base'] + timedelta(seconds=timing.CLOCK['offset'])).timestamp())
        return self._run({'update_id': self.uid, 'message': {
            'message_id': self.uid, 'chat': {'id': timing.CHAT, 'type': 'private'},
            'from': {'id': timing.CHAT, 'is_bot': False}, 'text': text, 'date': now, **extra}}, None, 0.0)


OTHER_PARTY = ('Да, столик для троих', 'Да, столик на 3', 'Ага, столик четверо', 'Да, бронь на 4', 'Да, столик втроём',
               'Да, столик, нас трое', 'Да, столик 3', 'Да, столик двое и двое', 'Да, столик на человека', 'Да, 2 столика',
               'Да, столик на 2 столика', 'Да, столик двое и ребёнок', 'Да, столик на двоих +1 человек', 'Да, столик на ³',
               'Да, столик на двоих, нас пятеро')


@unittest.skipIf(CODE_MODE, 'table echo consent is verified-mode')
class B1OtherParty(Base):
    def test_single_table_step(self):
        self.each(self.table_at, OTHER_PARTY)

    def test_beside_the_order(self):
        self.each(self.both, OTHER_PARTY[:4] + ('Да, заказ и столик на троих', 'Да, 2 латте', 'Да, заказ на 500'))


@unittest.skipIf(CODE_MODE, 'table echo consent is verified-mode')
class B2OtherTime(Base):
    def test_other_clock_or_date(self):
        self.each(self.table_at, (
            'Да, столик в 19.30', 'Да, столик к 20.00', 'Да, на двоих 19.30', 'Да, столик в 19 00', 'Да, столик в 19,30',
            'Да, столик в 19-30', 'Да, столик в 19:30', 'Да, столик в 18.10', 'Да, столик в 18.01', 'Да, столик в 7 вечера',
            'Да, столик в полвосьмого', 'Да, столик на вечер', 'Да, столик на сегодня', 'Да, столик на послезавтра',
            'Да, столик на ' + self.tomorrow(2), 'Да, столик на ' + self.tomorrow(4) + ' на двоих',
            'Да, на двоих в 18:00, в 19:00', 'Да, на двоих в 1800', 'Да, столик на 2 часа'))

    def test_other_clock_beside_the_order(self):
        self.each(self.both, ('Да, столик в 19.30', 'Да, столик к 20.00', 'Да, на двоих 19.30', 'Да, столик в 19 00',
                              'Да, столик на ' + self.tomorrow(2)))

    def test_other_period(self):
        self.each(lambda: self.table_at(minutes=60), (
            'Да, через 45 минут', 'Да, столик через 70 минут', 'Да, столик через 61 минуту', 'Да, столик через 59 минут',
            'Да, столик через полчаса', 'Да, столик через час 20', 'Да, столик через 45'))


@unittest.skipIf(CODE_MODE, 'table echo consent is verified-mode')
class ExactEchoStaysConsent(Base):
    def test_exact_echo_registers_the_table(self):
        self.each(self.table_at, (
            'Да', 'Ага', 'Оформляйте', 'Да, столик', 'Да, столик на двоих', 'Да, на двоих', 'Да, на двоих в 18:00',
            'Да, на двоих в 18.00', 'Да, столик на 2', 'Да, столик для двоих', 'Да, столик для двух гостей', 'Да, нас двое',
            'Да, столик в 6 вечера', 'Да, столик на завтра', 'Да, столик на ' + self.tomorrow() + ' в 18.00'), tables=1)

    def test_exact_period_registers(self):
        self.each(lambda: self.table_at(minutes=60), ('Да, через час', 'Да, на двоих через 60 минут', 'Да, столик через час'), tables=1)

    def test_beside_the_order(self):
        self.each(self.both, ('Да, столик', 'Да, столик на двоих', 'Да, на двоих в 18:00'), tables=1)
        self.each(self.both, ('Да, заказ',), orders=1)
        self.each(self.both, ('Оба', 'И то и другое', 'Да, заказ и столик'), orders=1, tables=1)


BOTH_FORMS = ('Оба', 'И то и другое', 'Да, заказ и столик', 'Да, на двоих', 'Да, столик на двоих', 'Да, столик', 'Да, заказ', 'Да')


@unittest.skipIf(CODE_MODE, 'two waiting steps are verified-mode')
class B3LostCorrection(Base):
    def lost(self, step, lost, value=None):
        step()
        self.msg(lost, value)
        advance(2)

    def test_every_consent_after_a_provider_failure_shows_the_step_again(self):
        for lost in ('Удалите латте', 'Перенесите на 19:00', 'Хочу поменять'):
            self.each(lambda: self.lost(self.both, lost), BOTH_FORMS)
            self.each(lambda: self.lost(self.table_at, lost), ('Да, на двоих', 'Да, столик на двоих', 'Да'))

    def test_both_steps_are_shown_again_and_the_next_answer_registers(self):
        self.lost(self.both, 'Удалите латте')
        reply, datas = self.msg('Оба')
        self.assertIn(LEAD, reply)
        self.assertIn('Заявка на столик тоже ждёт подтверждения', reply)
        self.assertTrue(any(x.startswith('m:o:p:confirm:') for x in datas), datas)
        self.assertTrue(any(x.startswith('m:o:p:bookside:') for x in datas), datas)
        self.assertEqual(self.counts(), (0, 0))
        advance(2)
        self.msg('Оба')  # the same word 2 s later is an answer, not a double send
        self.assertEqual(self.counts(), (1, 1))

    def test_a_plan_rejected_by_code_holds_consent_too(self):
        self.lost(self.both, 'Удалите латте', {'plan_version': 1, 'operations': 'x'})
        reply, _ = self.msg('Оба')
        self.assertEqual(self.counts(), (0, 0), reply)
        self.assertIn(LEAD, reply)

    def test_an_understood_turn_does_not_hold(self):
        self.both()
        self.msg('Сколько идти от метро?', P(honest='Уточните адрес у кофейни.'))
        advance(2)
        self.msg('Оба')
        self.assertEqual(self.counts(), (1, 1))


@unittest.skipIf(CODE_MODE, 'the code rollback keeps the f6 recipe echo')
class RecipeEchoHasNoUnreadWord(unittest.TestCase):
    def test_recipe_echo(self):
        from types import SimpleNamespace
        from core.paradnaya import Operator
        op = SimpleNamespace(semantic_guards='observe')
        state = {'dialogue_state': {'cart': [{'line_id': 'a', 'modifiers': []}]}}

        def echo(text, *modifiers):
            return Operator._recipe_echo_consent(op, text, state, {'payload': {'target': 'a', 'item': {'modifiers': list(modifiers)}}})
        for text, mods in (('Да, с карамелью', ['syrup:caramel']), ('Да, с карамельным сиропом', ['syrup:caramel']),
                           ('Да, с солёной карамелью', ['syrup:salted_caramel']), ('Да, с овсяным молоком', ['oat_milk'])):
            with self.subTest(text=text):
                self.assertTrue(echo(text, *mods))
        for text in ('Да, с двумя карамелями', 'Да, с большой карамелью', 'Да, с 2 карамельными сиропами', 'Да, с карамелью завтра'):
            with self.subTest(text=text):
                self.assertFalse(echo(text, 'syrup:caramel'))


class B4ReplyToAnotherChat(Base):
    """Runs in both reply modes."""

    def test_order(self):
        for extra in (EXTERNAL, {'external_reply': EXTERNAL['external_reply']}, {'quote': EXTERNAL['quote']},
                      {'reply_to_story': {'chat': {'id': 9, 'type': 'channel'}, 'id': 3}}):
            with self.subTest(extra=sorted(extra)):
                before = self.restart()
                self.quote(latency=1.0)
                key = self.state()['quote_key']
                advance(2)
                reply, datas = self.external('Да', extra)
                self.assertEqual(self.counts(), before, reply)
                self.assertIn('из другого чата', reply)
                self.assertIn('m:o:p:confirm:' + key, datas)
                self.assertEqual(self.model.calls, 0)
                advance(2)
                self.msg('Да')
                self.assertEqual(self.counts(), (before[0] + 1, before[1]))

    def test_cancel(self):
        self.quote(latency=1.0)
        advance(2)
        self.msg('Да')
        advance(5)
        self.msg('Отмените заказ', P({'op': 'cancel_request', 'evidence': 'Отмените заказ'}, honest='Подтвердите отмену.'), latency=1.0)
        advance(2)
        status = lambda: self.live.store.db.execute('SELECT status FROM cafe_orders WHERE id=1').fetchone()[0]
        reply, _ = self.external('Да')
        self.assertNotEqual(status(), 'cancelled')
        self.assertIn('из другого чата', reply)
        advance(2)
        self.msg('Да')
        self.assertEqual(status(), 'cancelled')

    @unittest.skipIf(CODE_MODE, 'table requests are verified-mode')
    def test_table_and_both(self):
        for step, text in ((self.table_at, 'Да'), (self.table_at, 'Да, на двоих'), (self.both, 'Оба'), (self.both, 'Да, столик'), (self.both, 'Да, заказ')):
            with self.subTest(text=text):
                before = self.restart()
                step()
                reply, _ = self.external(text)
                self.assertEqual(self.counts(), before, reply)
                self.assertIn('из другого чата', reply)

    def test_a_quoted_reply_to_our_step_is_consent(self):
        self.quote(latency=1.0)
        _, current = self.ack('checkout_quote')
        advance(2)
        self.external('Да', {'quote': {'text': 'Проверьте', 'position': 0}, 'reply_to_message': {
            'message_id': current, 'from': {'id': timing.BOT, 'is_bot': True}, 'date': 1, 'text': 'Сводка'}})
        self.assertEqual(self.counts(), (1, 0))


if __name__ == '__main__':
    unittest.main()
