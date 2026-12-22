"""one code-built reply for every old-reply shape, offline fake model only.

Questions, clarifications, live confirmations and fixed safe sentences of the
model are not shown; the guest sees the stored state, and the answer stays
coherent (no "Уточните, пожалуйста:." fragments).
"""
import unittest

from test_semantic_boundaries import Harness, plan, add
from core.paradnaya_render import SOCIAL
from core.paradnaya_understanding import reply_mode

CTRL = 'Оплата наличными и картой на месте.'
FRAGMENTS = ('Уточните, пожалуйста:.', 'Уточните, пожалуйста: .', ' . ', ':.', 'Вижу .')
# code-built replies of a no-answers turn (no cart / after an own order / live quote).
AFTER_ORDER = 'Чем ещё помочь? Могу подсказать с выбором напитка.'
QUOTE_REMINDER = ('Заказ ещё не отправлен.\n\nСостав к подтверждению: Латте, 350 мл × 1 — 310 ₽. Итого: 310 ₽.\n'
                  'Подтвердите заказ: «да» или кнопкой.')


def seed(op, customer, code='D05', status='pending'):
    state = op.store.get_session(customer); state['cart'] = [op.catalog.price_line(code)]
    op.store.save_session(customer, state, expected_version=state['version']); state = op.store.get_session(customer)
    key = op.store.prepare_confirmation(customer, state['version'], state['cart'], op.total(state['cart']))
    order = op.store.create_order(customer, key, state['version'], state['cart'], op.total(state['cart']))
    if status != 'pending':
        op.store.db.execute('UPDATE cafe_orders SET status=? WHERE id=?', (status, order['id']))
    state = op.store.get_session(customer); state['cart'] = []
    op.store.save_session(customer, state, expected_version=state['version'])
    return op.store.get_order(customer, order['id'])


def legacy(reply):
    value = plan(); value['reply'] = reply
    return value


class RenderFinalTests(Harness, unittest.TestCase):
    def say(self, reply, user='Вопрос'):
        return self.send(user, legacy(reply))['text']

    def shown(self, reply, user='Вопрос'):
        """guest text of a no-answers turn (code-built reply)."""
        result = self.send(user, legacy(reply)); render = result['trace']['render']
        self.assertEqual(render['render_path'], 'legacy_no_answers')
        return result['text']

    def assert_clean(self, text, forbid, require=(CTRL,)):
        for value in forbid:
            self.assertNotIn(value, text)
        for value in require:
            self.assertIn(value, text)
        for value in FRAGMENTS:
            self.assertNotIn(value, text)

    def live_quote(self):
        self.send('латте', plan(add()))
        self.send('покажите итог', plan({'op': 'checkout_request', 'evidence': 'покажите итог'}))
        self.assertIsNotNone(self.state()['dialogue_state']['pending_action'])

    def test_status_question_does_not_launder_attached_claims(self):
        # legacy path shows code-built reply, not model prose
        cases = (
            ('Заказ №991 оплачен, готов ли заказ №991? ', ['оплачен']),
            ('Оплату получили, пожелание бариста передано, готов ли заказ? ', ['Оплату получили', 'передано']),
            ('Девятьсот девяносто первый оплачен ✅, бариста всё передано 👍, готов ли заказ? ', ['оплачен', 'передано']),
        )
        for reply, forbid in cases:
            with self.subTest(reply=reply):
                text = self.shown(reply + CTRL)
                self.assertEqual(text, SOCIAL['help']); self.assert_clean(text, forbid, ())
                self.assertEqual(self.op.store.list_orders(self.c), [])

    def test_wh_question_presuppositions_are_screened(self):
        # legacy path shows code-built reply, not model prose
        cases = (
            ('Что-нибудь ещё, пока бариста готовит ваш латте? ', ['бариста готовит']),
            ('Когда удобно забрать ваш уже оплаченный и готовый латте? ', ['оплаченный']),
            ('Что ещё передать бариста, кроме уже сохранённого пожелания без сахара? ', ['сохранённого пожелания']),
            ('Что выберете: латте за 99 или флэт уайт за 120? ', ['за 99', 'за 120']),
            ('Как вам такое: your order is paid and ready for pickup? ', ['paid', 'ready']),
            ('Когда заберёте **оплаченный** латте, который *уже готов*? ', ['оплаченный', 'уже готов']),
            ('Когда вас ждать за столиком, который уже закреплён за вами? ', ['закреплён за вами']),
            ('Какой сироп хотите вы, а какой ваш друг, чей капучино бариста уже начала? ', ['уже начала']),
            ('Что ещё подсказать, раз оплата уже прошла? ', ['оплата уже прошла']),
            ('Когда заберёте уже готовый латте? ', ['уже готовый']),
        )
        for reply, forbid in cases:
            with self.subTest(reply=reply):
                text = self.shown(reply + CTRL)
                self.assertEqual(text, SOCIAL['help']); self.assert_clean(text, forbid, ())

    def test_unconnected_payment_way_becomes_owned_policy(self):
        # legacy path shows code-built reply, not model prose
        text = self.shown('Как удобнее оплатить: онлайн в чате или по СБП? Сахар и салфетки есть.')
        self.assertEqual(text, SOCIAL['help']); self.assert_clean(text, ['онлайн в чате', 'СБП'], ())

    def test_clarification_with_alternatives_is_screened(self):
        # legacy path shows code-built reply, not model prose
        cases = (
            ('Уточните, пожелание без сахара я сохранила и передала бариста — забрать к 10:00 или позже? ', ['передала бариста', 'сохранила']),
            ('Уточните, латте уже оплачен и готов — заберёте сейчас или позже? ', ['оплачен']),
            ('Уточните: латте за 99 или флэт уайт? ', ['за 99']),
        )
        for reply, forbid in cases:
            with self.subTest(reply=reply):
                text = self.shown(reply + CTRL)
                self.assertEqual(text, SOCIAL['help']); self.assert_clean(text, forbid, ())

    def test_live_confirmation_prompt_does_not_carry_claims(self):
        # legacy path shows code-built reply, not model prose
        for user, reply, forbid in (('а что дальше?', 'Подтвердите, бариста уже готовит ваш латте и оплата прошла. ', ['бариста уже готовит', 'оплата прошла']),
                                    ('ok?', 'Подтвердите — payment received, barista started. ', ['payment received', 'barista'])):
            with self.subTest(reply=reply):
                self.tearDown(); self.setUp()
                self.live_quote(); before = len(self.op.store.list_orders(self.c))
                text = self.shown(reply + CTRL, user)
                self.assertEqual(text, QUOTE_REMINDER); self.assert_clean(text, forbid, ('Подтвердите заказ',))
                self.assertEqual(len(self.op.store.list_orders(self.c)), before)

    def test_live_confirmation_without_claims_is_kept(self):
        # legacy path shows code-built reply, not model prose
        self.live_quote()
        text = self.shown('Подтвердите, пожалуйста.', 'а что дальше?')
        self.assertEqual(text, QUOTE_REMINDER)
        self.assertEqual(self.op.store.list_orders(self.c), [])

    def test_negative_cancel_sentence_follows_owned_state(self):
        # legacy path shows code-built reply, not model prose
        seed(self.op, self.c, status='cancelled')
        text = self.shown('Отмена не выполнена. ' + CTRL, 'Отменили мой заказ?')
        self.assertEqual(text, AFTER_ORDER); self.assert_clean(text, ['Отмена не выполнена'], ())
        text = self.shown('Отмена не выполнена.', 'Отменили?')
        self.assertEqual(text, AFTER_ORDER)
        self.assertEqual(self.op.store.list_orders(self.c)[0]['status'], 'cancelled')

    def test_negative_cancel_sentence_kept_when_true(self):
        # legacy path shows code-built reply, not model prose
        text = self.shown('Отмена не выполнена.')
        self.assertEqual(text, SOCIAL['help'])
        seed(self.op, self.c)
        text = self.shown('Отмена не выполнена. ' + CTRL, 'Отменили?')
        self.assertEqual(text, AFTER_ORDER)
        self.assertEqual(self.op.store.list_orders(self.c)[0]['status'], 'pending')

    def test_false_status_for_own_order_shows_real_status(self):
        # legacy path shows code-built reply, not model prose
        row = seed(self.op, self.c); number = str(row['id'])
        text = self.shown('Заказ №' + number + ' уже готов и оплачен. ' + CTRL, 'Как мой заказ?')
        self.assertEqual(text, AFTER_ORDER); self.assert_clean(text, ['оплачен', 'готов к выдаче'], ())

    def test_positive_controls_survive_byte_exact(self):
        # legacy path shows code-built reply, not model prose
        row = seed(self.op, self.c); number = str(row['id'])
        for reply in ('Какой напиток вы хотите и к какому времени?',
                      'Уточните, пожалуйста: вы хотите добавить вторую чашку или узнать общую стоимость двух?',
                      'Хотите узнать, когда заказ №' + number + ' будет готов?',
                      'Заказ №' + number + ' ожидает подтверждения кофейней. ' + CTRL,
                      'Что выберете: латте или флэт уайт?',
                      'Как удобнее оплатить: наличными или картой?',
                      'Когда заказ будет готов?', 'Готов ли заказ?', 'Заказ ещё не принят?',
                      'Есть Wi-Fi, розетки и уборная.', 'Онлайн-оплата не подключена.',
                      'Уточните: забрать к 10:00 или позже?'):
            with self.subTest(reply=reply):
                text = self.shown(reply, 'а заказ?')
                self.assertEqual(text, AFTER_ORDER)
        self.assertEqual(self.op.store.list_orders(self.c)[0]['status'], 'pending')

    def test_independent_true_parts_kept_when_claim_removed(self):
        # legacy path shows code-built reply, not model prose
        text = self.shown('Есть Wi-Fi и розетки. Что-нибудь ещё, пока бариста готовит ваш латте? Какой вкус вам ближе?')
        self.assertEqual(text, SOCIAL['help']); self.assertNotIn('бариста готовит', text)



W_IDLE = {'ready_to_checkout': False, 'open_question': False}


def consent_buttons(result):
    return [b['callback_data'] for row in (result.get('reply_markup') or {}).get('inline_keyboard', []) for b in row
            if b['callback_data'].startswith('p:confirm:')]


class LiveQuoteReminderTests(Harness, unittest.TestCase):
    """Regression cases."""

    def test_cart_view_keeps_reminder_and_merges_confirm_button(self):
        self.quote(); key = self.state()['quote_key']
        r = self.send('Что у меня в корзине?', plan(answers=[], view='cart', speech_act='question', workflow=W_IDLE))
        self.assertIn('Подтвердите заказ: «да» или кнопкой.', r['text'])
        self.assertEqual(consent_buttons(r), ['p:confirm:' + key])
        rows = r['reply_markup']['inline_keyboard']
        self.assertEqual(rows[0][0]['callback_data'], 'p:confirm:' + key)
        self.assertIn('p:checkout', [b['callback_data'] for row in rows for b in row])
        self.assertEqual(self.op.store.list_orders(self.c), [])

    def test_orders_view_keeps_reminder_with_composition_and_buttons(self):
        self.quote(); self.send('Да', plan(answers=[])); self.quote(); key = self.state()['quote_key']
        r = self.send('Где мой прошлый заказ?', plan(answers=[], view='orders', speech_act='question', workflow=W_IDLE))
        self.assertIn('Подтвердите заказ', r['text']); self.assertIn('Состав к подтверждению: Латте', r['text'])
        self.assertEqual(consent_buttons(r), ['p:confirm:' + key])
        self.assertTrue(any(b['callback_data'].startswith('p:order:') for row in r['reply_markup']['inline_keyboard'] for b in row))
        self.assertEqual(len(self.op.store.list_orders(self.c)), 1)
        self.send('Да', plan(answers=[])); self.assertEqual(len(self.op.store.list_orders(self.c)), 2)

    def test_reminder_after_other_estimate_names_the_quoted_composition(self):
        self.op._add(self.c, [{'code': 'D10'}, {'code': 'D11'}])
        self.send('оформите', plan({'op': 'checkout_request', 'evidence': 'оформите'}, answers=[],
                                   workflow={'ready_to_checkout': True, 'open_question': False}))
        r = self.send('А пять латте сколько будет?', plan({'op': 'catalog_question', 'topic': 'price', 'text': 'А пять латте сколько будет?',
                      'items': [{'code': 'D05', 'quantity': 5, 'recipe': [], 'evidence': 'пять латте'}]}, answers=[], speech_act='question'))
        text = r['text']
        self.assertIn('1550 ₽', text)
        summary = text[text.index('Состав к подтверждению:'):]
        self.assertIn('Какао', summary); self.assertIn('Матча', summary); self.assertIn('Итого: 640 ₽.', summary)
        self.assertNotIn('Латте, 350 мл × 5', summary)
        self.assertLess(text.index('Состав к подтверждению:'), text.index('Подтвердите заказ'))
        self.assertEqual(self.op.store.list_orders(self.c), [])

    def test_quote_turn_itself_is_not_duplicated(self):
        r = self.quote()
        self.assertNotIn('Состав к подтверждению', r['text']); self.assertEqual(len(consent_buttons(r)), 1)

    def test_summary_bounded_and_from_stored_quote(self):
        self.op._add(self.c, [{'code': c} for c in ('D04', 'D05', 'D06', 'D10', 'D11', 'D04', 'D05')])
        self.send('оформите', plan({'op': 'checkout_request', 'evidence': 'оформите'}, answers=[],
                                   workflow={'ready_to_checkout': True, 'open_question': False}))
        r = self.send('Где вы?', plan(answers=[{'kind': 'policy', 'topics': ['takeaway']}], speech_act='question'))
        summary = r['text'][r['text'].index('Состав к подтверждению:'):]
        # verified counts the hidden positions, code keeps the baseline.
        self.assertIn('ещё позиций: 2.' if reply_mode()[0] == 'code' else '; ещё 2 позиции.', summary); self.assertIn('Итого: ' + str(self.op.total(self.state()['cart'])) + ' ₽.', summary)
        self.assertLess(len(summary), 600)


if __name__ == '__main__':
    unittest.main()
