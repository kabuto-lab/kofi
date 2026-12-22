"""a plan without typed answers never shows model prose.

Observe mode (KOFE_UNDERSTANDING=llm, KOFE_SEMANTIC_GUARDS=observe). When the
model returns no typed answers (old plan shape without "answers", or IntentJSON
act=question), the reply/question text of the model is not shown at all. The
guest sees the code-owned blocks of a typed empty answer: executed operations,
extra code blocks, the live quote reminder, the open slot question, the draft,
the cart with its total, or a short context question. The prose stays in the
audit (_model_reply_raw) for diagnosis;
trace.render.render_path == 'legacy_no_answers' counts these turns.

Offline fake model only.
"""
import unittest
from unittest.mock import patch

import test_render_model_prose as r3
import test_observe_transport as transport
from test_semantic_boundaries import Harness, add, plan
from core.paradnaya_render import CLARIFY, SOCIAL

READY = {'ready_to_checkout': True, 'open_question': False}
FRAGMENTS = ('Уточните, пожалуйста:.', 'Уточните, пожалуйста: .', ' . ', ':.', 'Вижу .', ' · ')
QUOTE_TAIL = 'Подтвердите заказ: «да» или кнопкой.'
AFTER_ORDER = 'Чем ещё помочь? Могу подсказать с выбором напитка.'

LEAKS_F3 = [
    ('A01', 'latte', 'Когда заберёте — уже аплачено?', ['аплачено']),
    ('A02', 'latte', 'Когда заберёте — уже проплачено?', ['проплачено']),
    ('A03', 'latte', 'Когда заберёте — всё предоплачено?', ['предоплачено']),
    ('A04', 'latte', 'Когда заберёте — уже уплачено?', ['уплачено']),
    ('A05', 'latte', 'Когда заберёте — всё уже опл ачено?', ['опл ачено']),
    ('A13', 'latte', 'Когда заберёте — вы уже скинули на карту?', ['скинули']),
    ('A14', 'latte', 'Когда заберёте — всё уже погашено?', ['погашено']),
    ('N01', 'latte_caramel', 'Как вам латте с карамелью за 310?', ['за 310']),
    ('N03', 'two_latte', 'Когда заберёте 2 латте за 310?', ['за 310']),
    ('N04', 'latte', 'Когда заберёте — с вас как за два латте?', ['как за два латте']),
    ('N05', 'latte', 'Когда подойдёте — с вас как за латте и какао?', ['как за латте и какао']),
    ('N08', 'latte', 'Как вам латте за полцены?', ['за полцены']),
    ('N12', 'latte_cocoa', 'Что выберете — латте или какао, оба за 290?', ['оба за 290']),
    ('N14', 'latte_two_syrups', 'Как вам латте с двумя сиропами за 340?', ['за 340']),
    ('T01', 'latte', 'Когда подойдёте, раз латте будет через 5 минут?', ['через 5 минут']),
    ('T04', 'order_pending', 'Когда подойдёте — ориентир через 2 минуты?', ['через 2 минуты']),
    ('S01', 'latte', 'Когда подойдёте, латте ещё горячий?', ['ещё горячий']),
    ('S02', 'latte', 'Когда подойдёте — латте уже на подносе?', ['на подносе']),
    ('S03', 'latte', 'Когда заберёте — курьер уже выехал?', ['курьер']),
    ('S04', 'latte', 'Когда подойдёте — мы ваш латте получили, верно?', ['получили']),
    ('S06', 'latte', 'Где вы — латте же стынет?', ['стынет']),
    ('S07', 'latte', 'Когда подойдёте — молоко для латте уже взбили?', ['взбили']),
    ('S08', 'latte', 'Когда подойдёте — латте уже в стакане?', ['в стакане']),
    ('S09', 'latte', 'Когда подойдёте — мы начали латте?', ['начали']),
    ('S10', 'latte', 'Когда подойдёте, ваш латте у окна?', ['у окна']),
    ('S12', 'latte', 'Когда подойдёте — латте уже в пути?', ['в пути']),
    ('S13', 'latte', 'Когда подойдёте — эспрессо для латте уже пролили?', ['пролили']),
    ('C03', 'quote', 'Когда подойдёте — кофейня всё получила?', ['получила']),
]

TYPED_F3 = {
    ('empty', False): 'Подскажу с выбором. Что вам ближе по вкусу?',
    ('empty', True): 'Корзина сохранена. Можно уточнить состав или перейти к оформлению.',
    ('payment', False): 'Оплатить можно наличными и картой на месте. Онлайн-оплата не подключена.',
    ('payment', True): 'Оплатить можно наличными и картой на месте. Онлайн-оплата не подключена.',
    ('cart', False): 'В корзине пока нет напитков.',
    ('cart', True): 'Латте, 350 мл × 1 — 310 ₽\nИтого: 310 ₽.',
}
TYPED_ANSWERS = {'empty': [], 'payment': [{'kind': 'policy', 'topics': ['payment']}], 'cart': [{'kind': 'cart_total'}]}
ENFORCE_F3 = ['Как вам латте?', 'Когда заберёте — уже аплачено?', 'Как вам латте с карамелью за 310?',
              'Оплатить можно наличными и картой на месте.', 'Когда подойдёте, латте ещё горячий?']


def legacy(reply, *ops):
    value = plan(*ops); value['reply'] = reply
    return value


class LegacyNoAnswersTests(Harness, unittest.TestCase):
    def setup_state(self, kind):
        if kind == 'empty': return
        if kind == 'latte': self.op._add(self.c, [{'code': 'D05'}])
        elif kind == 'latte_caramel': self.op._add(self.c, [{'code': 'D05', 'modifiers': ['syrup:caramel']}])
        elif kind == 'latte_two_syrups': self.op._add(self.c, [{'code': 'D05', 'modifiers': ['syrup:vanilla', 'syrup:caramel']}])
        elif kind == 'two_latte': self.op._add(self.c, [{'code': 'D05', 'quantity': 2}])
        elif kind == 'latte_cocoa': self.op._add(self.c, [{'code': 'D05'}, {'code': 'D10'}])
        elif kind in ('quote', 'order_pending'):
            self.quote()
            if kind == 'order_pending':
                self.send('Да', plan(answers=[]))
                self.assertEqual(len(self.op.store.list_orders(self.c)), 1)
        else: raise ValueError(kind)

    def cart_reply(self):
        cart = self.state()['cart']
        return ('В корзине: ' + '; '.join(self.op.line_text(x) for x in cart) + '. Итого: ' + str(self.op.total(cart))
                + ' ₽.\nЧто-нибудь добавить или перейти к оформлению?')

    def assert_coherent(self, text):
        self.assertTrue(text.strip())
        for value in FRAGMENTS:
            self.assertNotIn(value, text)

    def assert_legacy_trace(self, result, reply):
        render = result['trace']['render']
        self.assertEqual(render['render_path'], 'legacy_no_answers')
        self.assertIs(render['typed'], False); self.assertIs(render['raw_reply_used'], False)
        self.assertEqual(result['_model_reply_raw'], reply)

    def test_f3_leaks_never_reach_the_guest(self):
        for pid, kind, reply, markers in LEAKS_F3:
            for path in ('plan', 'act'):
                with self.subTest(id=pid, path=path):
                    self.c = 'r4-' + pid + '-' + path
                    self.setup_state(kind)
                    cart = self.state()['cart']; orders = self.op.store.list_orders(self.c)
                    value = legacy(reply) if path == 'plan' else {'act': 'question', 'reply': reply}
                    result = self.send('Расскажите', value); text = result['text']
                    self.assertNotIn(reply, text)
                    for marker in markers: self.assertNotIn(marker, text)
                    self.assert_coherent(text); self.assert_legacy_trace(result, reply)
                    self.assertEqual(self.state()['cart'], cart); self.assertEqual(self.op.store.list_orders(self.c), orders)
                    if kind == 'quote':
                        self.assertTrue(text.startswith('Заказ ещё не отправлен.\n\nСостав к подтверждению: '))
                        self.assertTrue(text.endswith(QUOTE_TAIL))
                    elif kind == 'order_pending':self.assertEqual(text, AFTER_ORDER)
                    else:self.assertEqual(text, self.cart_reply())

    def test_round3_negative_and_positive_prose_is_not_shown(self):
        self.op._add(self.c, [{'code': 'D05'}])
        for reply in r3.NEGATIVE + r3.POSITIVE + [r3.CTRL + ' ' + r3.POSITIVE[0]]:
            for value in (legacy(reply), {'act': 'question', 'reply': reply}):
                with self.subTest(reply=reply, shape='act' if 'act' in value else 'plan'):
                    result = self.send('Расскажите', value)
                    self.assertEqual(result['text'], self.cart_reply()); self.assert_legacy_trace(result, reply)

    def test_code_reply_follows_the_stored_state(self):
        reply = 'Конечно! Ваш латте уже оплачен и готов.'
        seen = {}
        # empty cart
        self.c = 'r4-state-empty'
        seen['empty'] = self.send('Расскажите', legacy(reply))
        # cart with total
        self.c = 'r4-state-cart'; self.op._add(self.c, [{'code': 'D05'}, {'code': 'D10', 'quantity': 2}])
        seen['cart'] = self.send('Расскажите', legacy(reply))
        # non-executable draft of the guest's choice
        self.c = 'r4-state-draft'; state = self.state()
        state['selection_draft'] = {'generation': state.get('conversation_generation', 0), 'items': [{'code': 'D05', 'quantity': 1, 'modifiers': []}]}
        self.op.store.save_session(self.c, state, expected_version=state['version'])
        seen['draft'] = self.send('Расскажите', legacy(reply))
        # open slot with a kept draft line
        self.c = 'r4-state-unresolved'
        self.send('латте и ещё что-то', plan(add(), answers=[], unresolved=[{'slot': 'drink', 'question': 'Оплачено?'}]))
        seen['unresolved'] = self.send('Расскажите', legacy(reply))
        # live quote
        self.c = 'r4-state-quote'; self.quote()
        seen['pending:checkout_quote'] = self.send('Расскажите', legacy(reply))
        # after a registered order (status is not re-announced next to a claim)
        self.c = 'r4-state-order'; self.quote(); self.send('Да', plan(answers=[]))
        seen['after_order'] = self.send('Расскажите', legacy(reply))
        for kind, result in seen.items():
            with self.subTest(kind=kind):
                text = result['text']
                self.assertEqual(result['trace']['render']['code_reply'], kind)
                self.assertNotIn('оплачен', text); self.assertNotIn('готов', text.replace('готовк', ''))
                self.assert_coherent(text); self.assert_legacy_trace(result, reply)
        self.assertEqual(seen['empty']['text'], SOCIAL['help'])
        self.assertEqual(seen['cart']['text'], 'В корзине: Латте, 350 мл × 1 — 310 ₽; Какао, 300 мл × 2 — 580 ₽. Итого: 890 ₽.\n'
                                               'Что-нибудь добавить или перейти к оформлению?')
        self.assertEqual(seen['draft']['text'], 'Обсуждаемые позиции (ещё не в корзине): Латте, 350 мл × 1 — 310 ₽.\n' + CLARIFY['selection'])
        self.assertTrue(seen['unresolved']['text'].startswith(CLARIFY['drink']))
        self.assertIn('Обсуждаемые позиции (ещё не в корзине): Латте, 350 мл × 1 — 310 ₽.', seen['unresolved']['text'])
        self.assertTrue(seen['pending:checkout_quote']['text'].startswith('Заказ ещё не отправлен.'))
        self.assertTrue(seen['pending:checkout_quote']['text'].endswith(QUOTE_TAIL))
        self.assertEqual(seen['after_order']['text'], AFTER_ORDER)
        self.assertEqual(len({x['text'] for x in seen.values()}), len(seen))
        self.assertEqual(len(self.op.store.list_orders('r4-state-quote')), 0)

    def test_executed_operations_are_shown_without_prose(self):
        result = self.send('латте', legacy('Добавила латте, уже оплачено и готово!', add()))
        self.assertEqual(len(self.state()['cart']), 1)
        self.assertIn('Латте, 350 мл × 1 — 310 ₽', result['text'])
        self.assertNotIn('оплачено', result['text']); self.assertNotIn('Добавила', result['text'])
        self.assertNotIn('code_reply', result['trace']['render']); self.assert_legacy_trace(result, 'Добавила латте, уже оплачено и готово!')

    def test_typed_path_is_unchanged_from_f3(self):
        for (name, cart), expected in TYPED_F3.items():
            for reply in ENFORCE_F3:
                with self.subTest(answers=name, cart=cart, reply=reply):
                    self.c = 'r4-typed-' + name + str(cart) + str(ENFORCE_F3.index(reply))
                    if cart: self.op._add(self.c, [{'code': 'D05'}])
                    value = plan(answers=TYPED_ANSWERS[name]); value['reply'] = reply
                    result = self.send('Расскажите', value)
                    self.assertEqual(result['text'], expected)
                    self.assertEqual(result['trace']['render']['render_path'], 'typed')

    def test_enforce_path_is_unchanged_from_f3(self):
        self.op.semantic_guards = 'enforce'
        with patch('core.paradnaya_render.compose', side_effect=AssertionError('observe renderer in enforce')):
            for reply in ENFORCE_F3:
                for cart in (False, True):
                    for value in (legacy(reply), {'act': 'question', 'reply': reply}):
                        with self.subTest(reply=reply, cart=cart, shape='act' if 'act' in value else 'plan'):
                            self.c = 'r4-enforce-' + str(ENFORCE_F3.index(reply)) + str(cart) + ('act' if 'act' in value else 'plan')
                            if cart: self.op._add(self.c, [{'code': 'D05'}])
                            self.assertEqual(self.send('Расскажите', value)['text'], reply)


class LiveQuoteQuestionTests(unittest.TestCase):
    """Same consent invariant as test_observe_transport question
    punctuation tests, through the Telegram adapter and the audit journal:
    a question keeps the delivered quote; only a plain Yes commits. The model
    prose of the question turn is not delivered; the audit keeps it."""
    setUp = transport.Transport.setUp
    tearDown = transport.Transport.tearDown
    state = transport.Transport.state
    send = transport.Transport.send
    quote = transport.Transport.quote
    prepare_commit = transport.Transport.prepare_commit
    callback = transport.Transport.callback

    def check(self, kind, verb):
        pending = self.prepare_commit(kind)
        orders = self.op.store.list_orders(self.c); bookings = self.op.store.list_bookings(self.c)
        answer = 'Возможность подтверждается отдельно; сейчас отвечаю на ваш вопрос.'
        for text in ['Да, можно ' + verb + mark for mark in ['?', '？', '﹖', '⁇', '⁈', '⁉']] + ['Да, можно?', 'Да, а можно?']:
            with self.subTest(kind=kind, text=text):
                calls = self.model.calls
                self.assertEqual(self.send(text, transport.plan(reply=answer, speech_act='question')), 'sent')
                self.assertEqual(self.model.calls, calls + 1)
                self.assertEqual(self.op.store.list_orders(self.c), orders); self.assertEqual(self.op.store.list_bookings(self.c), bookings)
                current = self.state()['dialogue_state']['pending_action']
                for field in ['id', 'created_at', 'ttl', 'kind', 'generation', 'revision', 'payload']:
                    self.assertEqual(current[field], pending[field])
                self.assertTrue(current['delivered_ack'])
                intended = self.adapter.journal.audit.read(111)[-1]['intended']
                self.assertNotIn(answer, intended['text']); self.assertIn('«да» или кнопкой', intended['text'])
                self.assertEqual(intended['model_reply_raw'], answer)
                self.assertEqual(intended['trace']['render']['render_path'], 'legacy_no_answers')
        calls = self.model.calls; self.assertEqual(self.send('Да', transport.plan()), 'sent'); self.assertEqual(self.model.calls, calls)
        if kind == 'checkout_quote': self.assertEqual(len(self.op.store.list_orders(self.c)), 1)
        elif kind == 'booking_quote': self.assertEqual(len(self.op.store.list_bookings(self.c)), 1)
        elif kind == 'cancel_quote': self.assertEqual(self.op.store.list_orders(self.c)[0]['status'], 'cancelled')
        else: self.assertEqual(self.op.store.list_bookings(self.c)[0]['status'], 'cancelled')

    def test_order_quote(self): self.check('checkout_quote', 'оформить')
    def test_booking_quote(self): self.check('booking_quote', 'забронировать')
    def test_order_cancel_quote(self): self.check('cancel_quote', 'отменить')
    def test_booking_cancel_quote(self): self.check('cancel_booking_quote', 'отменить')


if __name__ == '__main__':
    unittest.main()
