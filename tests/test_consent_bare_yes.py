"""a bare «да» acts only on a reply that is wholly about the step.

1. An order act written after the code-made summary was delivered is consent to it.
2. The same order act written after the summary is an answer, not a double send;
   a real double send with a live step says that nothing was sent and shows it.
3. A question of the model beside the step: «да» answers that question.
4. The guest spoke about the step and nothing was done: the step is paused.
Plain information questions keep the step; thanks never cancel anything;
«Да)», «Да 👍», «Да-да» are «Да». KOFE_REPLY_MODE=code is unchanged.

Every check reads the orders and table requests in SQLite (harness of
test_consent_timing: Telegram adapter, fake HTTP, puppet model, virtual clock).
"""
import unittest

from core import paradnaya_dialogue as dialogue
from test_consent_details import Base as R8Base
from test_consent_timing import CODE_MODE, P, READY, add, advance


def said(text):
    return P(honest=text)


class Base(R8Base):
    def live_counts(self):
        db = self.live.store.db
        return (db.execute("SELECT count(*) FROM cafe_orders WHERE status!='cancelled'").fetchone()[0],
                db.execute("SELECT count(*) FROM table_bookings WHERE status!='cancelled'").fetchone()[0])

    def step(self, kind):
        """A delivered step: order / table / both / cancel / cancel_table."""
        if kind in {'order', 'cancel'}:
            self.quote(latency=1.0)
        elif kind == 'both':
            self.both()
        else:
            self.table_at()
        advance(3)
        if kind == 'cancel':
            self.msg('Да');advance(5)
            self.msg('Отмените заказ', P({'op': 'cancel_request', 'evidence': 'Отмените заказ'}, honest='Подтвердите отмену.'), latency=1.0)
        if kind == 'cancel_table':
            self.msg('Да');advance(5)
            self.msg('Отмените столик', {'act': 'cancel_booking', 'reply': 'x', 'booking_id': 1,
                                         'customer_reply': 'Подтвердите отмену.'}, latency=1.0)
        advance(3)
        return self.live_counts()

    def talk(self, *turns):
        """(guest text, model reply or None) -> the last reply (text, buttons)."""
        for text, reply in turns:
            out = self.msg(text, said(reply) if reply else None)
            self.assertEqual(self.model.calls, 1 if reply else 0, text)  # the puppet counts per turn
            advance(3)
        return out

    def check(self, kind, want, *turns):
        with self.subTest(kind=kind, turns=turns):
            self.restart_clean();self.step(kind)
            out = self.talk(*turns)
            self.assertEqual(self.live_counts(), want, out[0])
            return out

    def restart_clean(self):
        """A new guest: its own database, journal and clock."""
        self.doCleanups()
        self.setUp()


@unittest.skipIf(CODE_MODE, 'r9 changes verified mode only')
class OrderActAfterDelivery(Base):
    def code_summary(self):
        self.msg('Латте', P(add('D05', 'Латте')), latency=1.0);advance(3)
        out = self.msg('Оформляйте через 20 минут')
        state = self.state()
        self.assertEqual(state['code_quote_key'], state['quote_key'])
        return out

    def test_order_act_on_delivered_code_summary_registers(self):
        for n, text in enumerate(('Отправляйте', 'Оформляйте', 'Оформите', 'Отправляйте заказ', 'Да'), 1):
            with self.subTest(text=text):
                self.restart();self.code_summary();advance(4)
                out = self.msg(text)
                self.assertEqual((self.live_counts()[0], self.model.calls), (n, 0), out[0])

    def test_order_act_in_the_delivery_second_is_asked_again(self):
        self.code_summary()
        self.msg('Отправляйте')
        self.assertEqual(self.live_counts(), (0, 0))
        advance(3);self.msg('Отправляйте')
        self.assertEqual(self.live_counts(), (1, 0))

    def test_same_order_act_after_the_summary_is_an_answer(self):
        for n, latency in enumerate((1.0, 3.0, 6.0), 1):
            with self.subTest(latency=latency):
                self.restart()
                self.msg('Латте', P(add('D05', 'Латте')), latency=1.0);advance(5)
                self.msg('Оформляйте', P({'op': 'checkout_request', 'evidence': 'Оформляйте'}, workflow=READY, honest='Проверьте заказ.'), latency=latency)
                self.assertEqual(self.state()['last_action'], 'quote')
                advance(2);self.msg('Оформляйте')
                self.assertEqual(self.live_counts(), (n, 0))

    def test_double_send_beside_a_live_step_shows_it(self):
        self.msg('Латте', P(add('D05', 'Латте'), workflow=READY, honest='Латте готов к оформлению.'), latency=1.0)
        self.assertEqual(self.state()['last_action'], 'quote')
        key = self.state()['quote_key'];advance(2)
        text, buttons = self.msg('Латте')[:2]
        self.assertIn('пришло дважды, по нему пока ничего не отправлено', text);self.assertIn('Итого: 310 ₽', text)
        self.assertTrue(any(key in b for b in buttons), buttons)
        self.assertEqual(self.live_counts(), (0, 0))
        advance(3);self.msg('Да');self.assertEqual(self.live_counts(), (1, 0))


@unittest.skipIf(CODE_MODE, 'r9 changes verified mode only')
class OneQuestionPerStep(Base):
    def test_yes_answers_the_models_own_question(self):
        for kind, want, guest, question in (
                ('cancel', (1, 0), 'А можно оставить?', 'Оставляем заказ?'),
                ('cancel_table', (0, 1), 'А можно оставить столик?', 'Оставляем столик?'),
                ('table', (0, 0), 'А на троих можно?', 'Поменять на троих?'),
                ('order', (0, 0), 'А можно на овсяном?', 'Сделать на овсяном?'),
                ('both', (0, 0), 'А на троих можно?', 'Поменять на троих?')):
            self.restart_clean();self.step(kind)
            with self.subTest(kind=kind):
                text, buttons = self.msg(guest, said(question))[:2];advance(3)
                self.assertIn(question, text);self.assertEqual(text.count('?'), 1, text)
                self.assertNotIn('«да»', text);self.assertTrue(buttons)
                self.msg('Да', said('Хорошо.'));advance(3)
                self.assertEqual((self.live_counts(), self.model.calls), (want, 1))

    def test_order_act_after_the_models_question_shows_the_step_again(self):
        out = self.check('order', (0, 0), ('Какое у вас молоко?', 'Есть овсяное. Сделать на овсяном?'), ('Оформляйте', None))
        self.assertIn('пока ничего не отправляла', out[0]);self.assertIn('Итого: 310 ₽', out[0])
        self.check('order', (1, 0), ('Какое у вас молоко?', 'Есть овсяное. Сделать на овсяном?'), ('Оформляйте', None), ('Да', None))

    def test_spoken_edit_or_refusal_pauses_the_step(self):
        for kind, want, guest, reply in (
                ('cancel', (1, 0), 'Оставьте заказ', 'Хорошо, оставляем.'),
                ('cancel_table', (0, 1), 'Оставьте столик', 'Хорошо, столик остаётся.'),
                ('table', (0, 0), 'Нет, нас будет трое', 'Хорошо, трое.'),
                ('table', (0, 0), 'Лучше к семи', 'Хорошо, к семи.'),
                ('order', (0, 0), 'Давайте на овсяном', 'Хорошо, на овсяном.'),
                ('both', (0, 0), 'Нас будет трое', 'Хорошо, трое.')):
            self.check(kind, want, (guest, reply), ('Хорошо, спасибо', 'Пожалуйста!'))
            self.check(kind, want, (guest, reply), ('Да', None))
        # Shown again in full, the next «Да» is consent to exactly that.
        self.check('table', (0, 1), ('Нет, нас будет трое', 'Хорошо, трое.'), ('Да', None), ('Да', None))

    def test_new_order_beside_the_table_does_not_hide_another_party(self):
        self.step('table')
        self.msg('Добавьте латте, и нас будет трое', P(add('D05', 'латте'), honest='Добавила латте.'));advance(3)
        self.msg('Да, столик');self.assertEqual(self.live_counts(), (0, 0))
        self.restart_clean();self.step('table')
        self.msg('Добавьте латте', P(add('D05', 'латте'), honest='Добавила латте.'));advance(3)
        self.msg('Да, столик');self.assertEqual(self.live_counts(), (0, 1))

    def test_false_claim_of_the_model_does_not_excuse_the_edit(self):
        self.check('table', (0, 0), ('Нет, нас будет трое', 'Хорошо, заявку на троих отправила.'), ('Да', None))

    def test_information_question_keeps_the_step(self):
        for kind, want, yes in (('order', (1, 0), 'Да'), ('order', (1, 0), 'Оформляйте'), ('table', (0, 1), 'Да'), ('table', (0, 1), 'Да, на двоих'),
                                ('both', (1, 1), 'Оба'), ('cancel', (0, 0), 'Да'), ('cancel_table', (0, 0), 'Да')):
            self.check(kind, want, ('Можно картой?', 'Да, картой или наличными.'), (yes, None))

    def test_brief_step_names_what_yes_would_do(self):
        for kind, detail in (('table', '2 гостя'), ('cancel', 'Заказ №1: Латте, 350 мл × 1 — 310 ₽'), ('cancel_table', 'Заявка на столик №1: 2 гостя')):
            with self.subTest(kind=kind):
                self.restart_clean();self.step(kind)
                text, buttons = self.msg('Можно картой?', said('Да, картой или наличными.'))[:2]
                self.assertIn(detail, text);self.assertIn('«да» или кнопкой', text);self.assertTrue(buttons)

    def test_catalogue_page_between_step_and_yes(self):
        self.step('order');self.button('m:o:p:catalog:1');advance(3)
        self.assertIn('пока ничего не отправляла', self.msg('Да')[0]);self.assertEqual(self.live_counts(), (0, 0))


@unittest.skipIf(CODE_MODE, 'r9 changes verified mode only')
class PoliteAndDecorated(Base):
    def test_thanks_never_cancel(self):
        for text in ('Хорошо, спасибо', 'Спасибо, всё хорошо', 'Хорошо', 'Отлично'):
            for kind, want in (('cancel', (1, 0)), ('cancel_table', (0, 1))):
                out = self.check(kind, want, (text, None))
                self.assertIn('пока ничего не отменяла', out[0])
            self.check('order', (1, 0), (text, None))
            self.check('order', (0, 0), ('Можно картой?', 'Да, картой.'), (text, 'Пожалуйста!'))

    def test_trailing_decoration_is_the_same_yes(self):
        for text in ('Да)', 'Да))', 'Да 👍', 'Да 👍🏻', 'Да-да', 'Да!)'):
            self.check('order', (1, 0), (text, None));self.check('table', (0, 1), (text, None))
            self.check('cancel', (0, 0), (text, None))

    def test_decoration_alone_or_on_anything_else_is_not_consent(self):
        for text in ('👍', '+', ')', 'Ну да)', 'Да?)', 'Да 🤔', 'Да 👎', 'Да, но без молока)'):
            with self.subTest(text=text):
                self.restart_clean();self.step('order');self.msg(text, said('Уточните.'))
                self.assertEqual(self.live_counts(), (0, 0))


class Words(unittest.TestCase):
    def test_undecorated(self):
        for text in ('Да)', 'Да 👍', 'Да!)', 'Да-да', 'Да )'):self.assertIn(dialogue.undecorated(text).casefold(), {'да', 'да!'}, text)
        for text in ('👍', ')', '+', 'Да?)', 'Да 🤔', 'Нас трое)', 'Да', 'Привет)'):self.assertEqual(dialogue.undecorated(text), text)

    def test_polite(self):
        for text in ('Хорошо, спасибо', 'Спасибо, всё хорошо', 'Хорошо', 'Отлично', 'Ок, спасибо'):self.assertTrue(dialogue.polite(text), text)
        for text in ('Да', 'Да, спасибо', 'Конечно', 'Да, отменяйте', 'Оформляйте', 'Ок', 'Нет'):self.assertFalse(dialogue.polite(text), text)

    def test_step_remark(self):
        shown = 'Заявка на столик: 2 гостя, 14.12 в 18:00, по Петербургу.'
        for text in ('Оставьте заказ', 'Нет, нас будет трое', 'А на троих можно?', 'Лучше к семи', 'А можно на овсяном?', 'Я подумаю',
                     'А на троих сколько будет стоить?'):
            self.assertTrue(dialogue.step_remark(text, shown), text)
        for text in ('Есть Wi-Fi?', 'Где вы находитесь?', 'Спасибо!', 'Сколько стоит латте?', 'До скольки работаете?', 'Нас двое',
                     'А пять латте сколько будет?', 'Спасибо за ответ'):
            self.assertFalse(dialogue.step_remark(text, shown), text)

    def test_step_questions(self):
        shown = 'Заявка на столик: 2 гостя, 14.12 в 18:00, по Петербургу.'
        for text in ('Отправить заявку?', 'Всё верно?', 'Столик на двоих завтра в 18:00. Отправляем заявку?', 'Отправить заявку на двоих?'):
            self.assertIsNone(dialogue.step_questions(text, ('table',), shown)[0], text)
        for text in ('Поменять на троих?', 'Отправить заявку на троих?', 'Хотите у окна?', 'Перенести на завтра?'):
            self.assertEqual(dialogue.step_questions(text, ('table',), shown)[0], text)
        self.assertIsNone(dialogue.step_questions('Оставить заявку?', ('table',), shown)[0])
        self.assertIsNotNone(dialogue.step_questions('Оставить заявку?', ('cancel',), shown)[0])


@unittest.skipUnless(CODE_MODE, 'rollback mode')
class CodeModeUnchanged(Base):
    def test_code_mode_keeps_the_former_paths(self):
        self.step('order');self.msg('Да)', said('Уточните.'))
        self.assertEqual(self.live_counts(), (0, 0));self.assertNotIn('step_view', self.state())
        advance(3);self.msg('Нас будет трое', said('Хорошо.'));self.assertNotIn('step_view', self.state())


if __name__ == '__main__':
    unittest.main()
