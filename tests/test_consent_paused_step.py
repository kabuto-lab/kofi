"""a paused step is never a circle, and a message asks one question.

1. «Да» on a paused step: code shows the whole step with its own question, and the
   next «Да» acts on it. At most one extra «Да», also when the model answers
   «Чем ещё помочь?», asks something else, is refused or is unavailable.
2. An offer (a drink or a recipe) beside a live step: «да» answers the offer, the
   step waits with its details and button and is asked again after the answer.
3. «Скажите «да», и поменяю» is the model's question without a question mark.
4. «Чем ещё помочь?» never stands before a waiting step.
5. The price line of _fallback_edit (facts['truth'] of the reply check) is quiet
   when the facts have no 'truth'. KOFE_REPLY_MODE=code is unchanged.

Harness of test_consent_timing; every check reads SQLite.
"""
import random
import unittest

from core import paradnaya_dialogue as dialogue
from core import paradnaya_render as render
from test_consent_bare_yes import Base as R9Base, said
from test_consent_timing import CODE_MODE, P, READY, add, advance

HELP = 'Чем ещё помочь?'
WAITING = ('Заказ ещё не отправлен.', 'Заявка ещё не отправлена.', 'Заказ не отменён.', 'Заявка не отменена.')
DONE = {'order': (1, 0), 'table': (0, 1), 'cancel': (0, 0), 'cancel_table': (0, 0)}


def offer(text='Латте нежный. Добавить в корзину?'):
    return P({'op': 'offer_add', 'items': [{'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'латте'}]}, honest=text)


class Base(R9Base):
    def recipe(self, text='Вкусно. Добавить карамель?'):
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        return P({'op': 'offer_recipe', 'target': line, 'add': ['syrup:caramel'], 'remove': [], 'evidence': 'с карамелью'},
                 honest=text, speech_act='question')

    def one_question(self, text):
        self.assertEqual(text.count('?'), 1, text)
        self.assertNotIn('«да»', text)
        self.assertTrue(any(x in text for x in WAITING), text)


@unittest.skipIf(CODE_MODE, 'r10 changes verified mode only')
class NoCircle(Base):
    def test_yes_on_a_paused_step_shows_it_and_the_next_yes_acts(self):
        for kind in ('order', 'table'):
            for guest, reply in (('Да, на семерых', 'Поменять на семерых?'), ('Да, на семерых', 'Хорошо, на семерых.'),
                                 ('На троих', 'На какое время?'), ('Я ещё подумаю', 'Хорошо. ' + HELP)):
                with self.subTest(kind=kind, reply=reply):
                    self.restart_clean();before = self.step(kind)
                    self.msg(guest, said(reply));advance(3)
                    text = self.msg('да', said(HELP))[0];advance(3)
                    self.assertIn('пока ничего не отправляла', text);self.assertNotIn(HELP, text)
                    self.assertEqual(self.live_counts(), before)
                    self.msg('да');self.assertEqual((self.live_counts(), self.model.calls), (DONE[kind], 0))

    def test_open_question_needs_no_model(self):
        self.step('order');self.msg('На троих', said('На какое время?'));advance(3)
        self.assertIn('Итого: 310 ₽', self.msg('Да', said(HELP))[0]);self.assertEqual(self.model.calls, 0)

    def test_no_second_circle_when_the_model_asks_again_or_fails(self):
        for answer in (said('Сделать с корицей?'), None, P({'op': 'catalog_question', 'topic': 'taste', 'text': '?', 'items': []}, honest='Нежный.')):
            with self.subTest(answer=answer):
                self.restart_clean();self.step('order')
                self.msg('А можно на овсяном?', said('Сделать на овсяном?'));advance(3)
                text = self.msg('Да', answer)[0];advance(3)
                # the oat milk the guest agreed to is in the summary (310 -> 370 ₽).
                self.assertIn('овсяный напиток', text);self.assertIn('Итого: 370 ₽', text)
                self.assertNotIn('корицей', text);self.assertEqual(self.live_counts(), (0, 0))
                self.msg('Да');self.assertEqual(self.live_counts(), (1, 0))

    def test_thanks_after_the_clarification_is_not_consent(self):
        for kind in ('order', 'table'):
            with self.subTest(kind=kind):
                self.restart_clean();before = self.step(kind)
                self.msg('А можно на овсяном?', said('Сделать на овсяном?'));advance(3)
                self.msg('Да', said('Хорошо.'));advance(3);self.msg('Хорошо, спасибо', said('Пожалуйста!'))
                self.assertEqual(self.live_counts(), before)

    def test_yes_to_keep_withdraws_the_cancellation(self):
        for kind in ('cancel', 'cancel_table'):
            with self.subTest(kind=kind):
                self.restart_clean();before = self.step(kind)
                self.msg('А можно оставить?', said('Оставляем?'));advance(3)
                self.assertIn('не отменяю', self.msg('Да', said('Хорошо.'))[0]);advance(3)
                self.msg('Да', said(HELP));self.assertEqual(self.live_counts(), before)

    def test_two_paused_steps_are_both_shown(self):
        self.step('both');self.msg('На троих', said('На какое время?'));advance(3)
        text, buttons = self.msg('Да')[:2];advance(3)
        # «На троих» is applied to the table request (2 -> 3 guests).
        self.assertIn('Итого: 310 ₽', text);self.assertIn('3 гостя', text)
        self.assertEqual(self.live_counts(), (0, 0))
        self.assertTrue(any('confirm:' in b for b in buttons) and any('bookside:' in b for b in buttons))
        text = self.msg('Да')[0];advance(3)
        for part in ('два шага', 'Латте, 350 мл × 1 — 310 ₽', '3 гостя'):self.assertIn(part, text)
        self.assertEqual(self.live_counts(), (0, 0));self.msg('Оба');self.assertEqual(self.live_counts(), (1, 1))

    def test_a_command_between_the_step_and_yes(self):
        for command in ('/cart', '/menu'):
            with self.subTest(command=command):
                self.restart_clean();self.step('order');self.msg(command);advance(3)
                self.assertIn('пока ничего не отправляла', self.msg('Да')[0]);advance(3)
                self.assertEqual(self.live_counts(), (0, 0));self.msg('Да');self.assertEqual(self.live_counts(), (1, 0))

    def test_a_word_about_another_action_shows_the_step(self):
        for kind, word, details in (('cancel', 'Оформляйте', '310 ₽'), ('cancel_table', 'Оформляйте', '2 гостя'), ('order', 'Да, столик', '310 ₽'), ('table', 'Да, заказ', '2 гостя')):
            with self.subTest(kind=kind):
                self.restart_clean();before = self.step(kind);text = self.msg(word)[0];advance(3)
                self.assertIn('Действие не выполнено', text);self.assertIn(details, text);self.assertEqual(self.live_counts(), before)
                self.msg('Да');self.assertEqual(self.live_counts(), DONE[kind])

    def test_an_expired_or_lost_step_is_prepared_again(self):
        for kind in ('order', 'table'):
            for lose in (lambda: advance(400), lambda: self.msg('Хм')):
                with self.subTest(kind=kind):
                    self.restart_clean();before = self.step(kind);lose();advance(3)
                    self.msg('Да');advance(3);self.assertEqual(self.live_counts(), before)
                    self.msg('Да');self.assertEqual(self.live_counts(), DONE[kind])


@unittest.skipIf(CODE_MODE, 'r10 changes verified mode only')
class OfferBesideStep(Base):
    def test_one_question_then_the_step_is_asked_again(self):
        for kind in ('order', 'table', 'cancel', 'cancel_table'):
            for answer, lead in (('Да', 'обавлено'), ('Нет', 'не добавляю')):
                with self.subTest(kind=kind, answer=answer):
                    self.restart_clean();before = self.step(kind)
                    text, buttons = self.msg('А латте вкусный?', offer())[:2];advance(3)
                    self.one_question(text);self.assertIn('p:offer:', buttons[0])
                    self.assertTrue(any(x in buttons[-1] for x in ('confirm:', 'cancel:')), buttons)
                    text = self.msg(answer)[0];advance(3)
                    self.assertIn(lead, text);self.assertEqual(self.live_counts(), before)
                    self.msg('Да');self.assertEqual((self.live_counts(), self.model.calls), (DONE[kind], 0), text)

    def test_added_drink_is_in_the_new_summary(self):
        self.step('order');self.msg('А латте вкусный?', offer());advance(3)
        self.assertIn('Итого: 620 ₽', self.msg('Да')[0])

    def test_recipe_beside_the_order(self):
        for answer, total in (('Да', '340 ₽'), ('Нет', '310 ₽')):
            with self.subTest(answer=answer):
                self.restart_clean();self.step('order')
                text, buttons = self.msg('А с карамелью?', self.recipe())[:2];advance(3)
                self.one_question(text);self.assertIn('p:recipe:', buttons[0])
                self.assertIn('Итого: '+total, self.msg(answer)[0]);advance(3)
                self.assertEqual(self.live_counts(), (0, 0));self.msg('Да');self.assertEqual(self.live_counts(), (1, 0))

    def test_the_button_of_the_waiting_step_works(self):
        for kind in ('order', 'table', 'cancel', 'cancel_table'):
            with self.subTest(kind=kind):
                self.restart_clean();self.step(kind)
                buttons = self.msg('А латте вкусный?', offer())[1];advance(3)
                self.button(buttons[-1]);self.assertEqual(self.live_counts(), DONE[kind])

    def test_the_order_button_beside_a_recipe_shows_the_unchanged_cart(self):
        self.step('order');buttons = self.msg('А с карамелью?', self.recipe())[1];advance(3)
        self.assertIsNone(self.state()['quote_key'])  # the recipe offer withdraws the old quote
        self.assertIn('p:checkout', buttons[-1]);self.assertIn('Итого: 310 ₽', self.button(buttons[-1])[0]);advance(3)
        self.assertEqual(self.live_counts(), (0, 0));self.msg('Да');self.assertEqual(self.live_counts(), (1, 0))

    def test_a_command_after_a_recipe_offer(self):
        for command in ('/cart', '/menu'):
            with self.subTest(command=command):
                self.restart_clean();self.step('order');self.msg('А с карамелью?', self.recipe());advance(3);self.msg(command);advance(3)
                self.assertIn('Итого: 310 ₽', self.msg('Да')[0]);advance(3);self.assertEqual(self.live_counts(), (0, 0))
                self.msg('Да');self.assertEqual(self.live_counts(), (1, 0))

    def test_a_command_drops_the_offer_not_the_step(self):
        for kind in ('order', 'table', 'cancel', 'cancel_table'):
            for command in ('/cart', '/menu'):
                with self.subTest(kind=kind, command=command):
                    self.restart_clean();before = self.step(kind)
                    self.msg('А латте вкусный?', offer());advance(3);self.msg(command);advance(3)
                    self.assertIn('пока ничего не', self.msg('Да')[0]);advance(3);self.assertEqual(self.live_counts(), before)
                    self.msg('Да');self.assertEqual(self.live_counts(), DONE[kind])

    def test_a_recipe_beside_a_table_or_a_cancellation(self):
        for kind in ('table', 'cancel', 'cancel_table'):
            with self.subTest(kind=kind):
                self.restart_clean();self.step(kind);self.msg('А латте вкусный?', offer());advance(3);self.msg('Да');advance(3)
                before = self.live_counts();self.msg('А с карамелью?', self.recipe());advance(3)
                text = self.msg('Да')[0];advance(3);self.assertEqual(self.live_counts(), before)
                self.assertIn('Итого: 340 ₽', text);self.assertIn('2 гостя' if kind == 'table' else 'Отмену не выполняла', text)

    def test_both_steps_survive_an_offer(self):
        for answer in ('Да', 'Нет'):
            with self.subTest(answer=answer):
                self.restart_clean();self.step('both');self.msg('А латте вкусный?', offer());advance(3)
                text = self.msg(answer)[0];advance(3)
                self.assertIn('2 гостя', text);self.assertEqual(self.live_counts(), (0, 0))
                self.msg('Оба');self.assertEqual(self.live_counts(), (1, 1))

    def test_an_information_question_repeats_the_offer_and_the_step(self):
        self.step('order');self.msg('А латте вкусный?', offer());advance(3)
        text = self.msg('Есть Wi-Fi?', said('Да, есть. ' + HELP))[0];advance(3)
        self.one_question(text);self.assertIn('Латте, 350 мл × 1 — 310 ₽\nДобавить в корзину?', text)
        self.msg('Нет');advance(3);self.msg('Да');self.assertEqual(self.live_counts(), (1, 0))


@unittest.skipIf(CODE_MODE, 'r10 changes verified mode only')
class AskedWithoutQuestionMark(Base):
    def test_yes_belongs_to_the_model(self):
        for reply in ('Если да, поменяю на овсяное.', 'Скажите да, и поменяю.', 'Напишите «да» — сделаю на овсяном.', 'Если согласны, поменяю.'):
            for kind in ('order', 'table', 'cancel', 'cancel_table'):
                with self.subTest(kind=kind, reply=reply):
                    self.restart_clean();before = self.step(kind)
                    text = self.msg('Какое у вас молоко?', said(reply))[0];advance(3)
                    if reply not in text:  # the reply check cut it: only the question of the code is left
                        self.assertIn('«да» или кнопкой', text);continue
                    self.assertIn('пока ничего не', self.msg('Да', said(HELP))[0]);self.assertEqual(self.live_counts(), before)

    def test_help_phrase_is_dropped(self):
        self.step('order')
        self.assertNotIn('помочь', self.msg('Да, на семерых', said('Хорошо. ' + HELP))[0])
        self.restart_clean();self.step('order')
        text = self.msg('Спасибо!', said('Пожалуйста! ' + HELP))[0];advance(3)
        self.assertNotIn('помочь', text);self.msg('Да');self.assertEqual(self.live_counts(), (1, 0))


    def test_a_conditional_offer_is_shown_and_yes_does_not_act(self):
        for kind in ('order', 'table', 'cancel', 'cancel_table'):
            with self.subTest(kind=kind):
                self.restart_clean();before = self.step(kind)
                self.assertIn('Если да, поменяю на овсяное', self.msg('Какое у вас молоко?', said('Если да, поменяю на овсяное.'))[0]);advance(3)
                self.msg('Да', said(HELP));self.assertEqual(self.live_counts(), before)


@unittest.skipIf(CODE_MODE, 'r10 changes verified mode only')
class RepeatedCancelOrder(Base):
    """The same «Отмените заказ» again within 10 s of the request is a double send; another cancel act
    after the delivery second is consent."""
    ASK = {'cancel': ('Отмените заказ', P({'op': 'cancel_request', 'evidence': 'Отмените заказ'}, honest='Подтвердите отмену.')),
           'cancel_table': ('Отмените столик', {'act': 'cancel_booking', 'reply': 'x', 'booking_id': 1, 'customer_reply': 'Подтвердите отмену.'})}
    DETAILS = {'cancel': ('310 ₽', 'p:cancel:'), 'cancel_table': ('2 гостя', 'p:bookcancel:')}

    def asked(self, kind):
        """The cancellation question delivered in this very second; -> its buttons."""
        self.restart_clean();self.step('order' if kind == 'cancel' else 'table');self.msg('Да');advance(5)
        buttons = self.msg(*self.ASK[kind], latency=1.0)[1]
        self.assertEqual(self.live_counts(), (1, 0) if kind == 'cancel' else (0, 1))
        return buttons

    def repeated(self, kind, before):
        """The same text again: nothing is cancelled, the whole step is shown."""
        asked = self.state()['last_guest_text']
        text, buttons = self.msg(self.ASK[kind][0])[:2]
        self.assertEqual(self.live_counts(), before)
        self.assertIn('Сообщение пришло дважды, по нему пока ничего не отменено', text)
        self.assertIn(self.DETAILS[kind][0], text);self.assertTrue(any(self.DETAILS[kind][1] in b for b in buttons), buttons)
        self.assertEqual(self.state()['last_guest_text'], asked)  # the window does not move

    def test_delays_and_forms(self):
        for kind in self.ASK:
            # Seconds after the request; its question is delivered at second 1.
            for delay in (1, 2, 5, 9, 10, 11, 15):
                with self.subTest(kind=kind, form='same', delay=delay):
                    self.asked(kind);before = self.live_counts();advance(delay - 1)
                    if delay <= 10:
                        self.repeated(kind, before);advance(3);self.msg('Да')
                    else:self.msg(self.ASK[kind][0])
                    self.assertEqual((self.live_counts(), self.model.calls), ((0, 0), 0))
            # Another cancel act: seconds after the delivery.
            for form in ('Отмените', 'Отменяйте', 'Отмените, пожалуйста', 'Отмена'):
                for delay in (0, 1, 2, 5):
                    with self.subTest(kind=kind, form=form, delay=delay):
                        self.asked(kind);before = self.live_counts();advance(delay)
                        text = self.msg(form)[0]
                        self.assertEqual(self.live_counts(), (0, 0) if delay else before)
                        if not delay:self.assertIn('пришло раньше', text)

    def test_three_equal_texts_and_the_way_out(self):
        for kind in self.ASK:
            for last, delay in (('Да', 2), ('Отменяйте', 1), (self.ASK[kind][0], 7)):
                with self.subTest(kind=kind, last=last):
                    self.asked(kind);before = self.live_counts()
                    self.repeated(kind, before);advance(3);self.repeated(kind, before)
                    advance(delay);self.msg(last);self.assertEqual((self.live_counts(), self.model.calls), ((0, 0), 0))

    def test_yes_and_the_button_are_unchanged(self):
        for kind in self.ASK:
            for answer in ('Да', 'Да, отмените', None):
                with self.subTest(kind=kind, answer=answer):
                    buttons = self.asked(kind);advance(1)
                    self.msg(answer) if answer else self.button(buttons[0])
                    self.assertEqual(self.live_counts(), (0, 0))

    def test_an_order_act_is_unchanged(self):
        for kind, word in (('order', 'Оформляйте'), ('table', 'Отправляйте')):
            with self.subTest(kind=kind):
                self.restart_clean()
                self.quote(latency=1.0) if kind == 'order' else self.table_at()
                advance(1);self.msg(word);self.assertEqual(self.live_counts(), DONE[kind])


@unittest.skipIf(CODE_MODE, 'r10 changes verified mode only')
class RandomDialogues(Base):
    def test_two_yes_always_lead_somewhere(self):
        pool = [('Есть Wi-Fi?', said('Да, есть.')), ('Спасибо!', said(HELP)), ('Да, на семерых', said('Поменять на семерых?')), ('На троих', said('На какое время?')),
                ('Какое у вас молоко?', said('Если да, поменяю на овсяное.')), ('А латте вкусный?', offer()), ('Хм', None), ('Ну да', None), ('/cart', None),
                ('Хорошо', said(HELP)), ('Да', said(HELP))]
        for seed in range(30):
            rng = random.Random(seed);kind = rng.choice(sorted(DONE))
            turns = [rng.choice(pool) for _ in range(rng.randint(1, 4))]
            with self.subTest(seed=seed, kind=kind, turns=[x[0] for x in turns]):
                self.restart_clean();self.step(kind);last = ''
                for text, value in turns:
                    self.msg(text, value);advance(4)
                op = self.live;state = self.state();before = self.live_counts()
                if not (op._live_step(state) or op._parked(state)):continue
                for _ in range(2):
                    last = self.msg('Да', said(HELP))[0];advance(4)
                    if self.live_counts() != before:break
                self.assertTrue(self.live_counts() != before or 'два шага' in last or 'отмена ещё нужна' in last, last)


class Words(unittest.TestCase):
    def test_spoken_yes(self):
        shown = 'Состав к подтверждению: Латте, 350 мл × 1 — 310 ₽. Итого: 310 ₽.'
        for text in ('Если да, поменяю на овсяное.', 'Скажите «да», и поменяю.', 'Ответьте да, и исправлю.', 'Подтвердите, и поменяю на овсяное.', 'Если не против, сделаю.'):
            self.assertEqual(dialogue.step_questions(text, ('order',), shown)[0], text)
        for text in ('Да, картой.', 'Картой можно, да.', 'Если нужно, принесём терминал.', 'Напишите «да», и отправлю заказ.', 'Если всё верно, подтвердите заказ.'):
            self.assertIsNone(dialogue.step_questions(text, ('order',), shown)[0], text)

    def test_open_question(self):
        for text in ('На какое время?', 'Хорошо, а когда?', 'С карамелью или ванилью?', 'Сколько вам?'):self.assertTrue(dialogue.open_question(text), text)
        for text in ('Поменять на троих?', 'Есть что добавить?', 'Вам удобно в 18:00?'):self.assertFalse(dialogue.open_question(text), text)

    def test_help(self):
        self.assertEqual(dialogue.without_help('Пожалуйста! ' + HELP), 'Пожалуйста!')
        self.assertEqual(dialogue.without_help(HELP), '')
        self.assertEqual(dialogue.without_help('Помочь выбрать напиток?'), 'Помочь выбрать напиток?')

    def test_asked_price_line(self):
        row = {'code': 'D05', 'name': 'Латте', 'price_rub': 310}
        self.assertEqual(render._asked_price({'truth': {'cost': True}, 'mentioned': [row]}), 'Латте — 310 ₽.')
        for facts in (None, {}, {'mentioned': [row]}, {'truth': None, 'mentioned': [row]}, {'truth': {'cost': False}, 'mentioned': [row]},
                      {'truth': {'cost': True}, 'mentioned': [row] * 4}, {'truth': {'cost': True}, 'mentioned': [{'name': 'Латте', 'price_rub': None}]}):
            self.assertEqual(render._asked_price(facts), '', facts)


@unittest.skipUnless(CODE_MODE, 'rollback mode')
class CodeModeUnchanged(Base):
    def test_no_r10_state_in_code_mode(self):
        self.step('order');self.msg('А латте вкусный?', offer());advance(3)
        self.assertNotIn('step_parked', self.state())
        self.assertIn('Хорошо, не добавляю. Корзина без изменений.', self.msg('Нет')[0]);self.assertEqual(self.live_counts(), (0, 0))


if __name__ == '__main__':
    unittest.main()
