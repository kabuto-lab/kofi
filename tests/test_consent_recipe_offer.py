"""

Fake model, temporary SQLite, observe mode; no network and no paid calls.
Contract: a recipe edit never creates a financial quote while the choice is
open (draft / unresolved / selection_open), never closes someone else's open
question, and never registers an order with the same "Да" that applied it.
"""
import copy
import tempfile
import unittest
from pathlib import Path

from core.paradnaya import Operator
from core.paradnaya_state import has_selection_open

ROOT = Path(__file__).resolve().parents[1]
READY = {'ready_to_checkout': True, 'open_question': False}


def plan(*ops, answers=None, **extra):
    value = {'plan_version': 1, 'reply': 'Непроверенный текст модели.', 'operations': list(ops)}
    if answers is not None:
        value['answers'] = answers
    value.update(extra)
    return value


def add(code='D05', evidence='латте', mods=(), quantity=1):
    return {'op': 'add_items', 'items': [{'code': code, 'quantity': quantity, 'recipe': list(mods), 'evidence': evidence}]}


class Model:
    def __init__(self):
        self.value = {}
        self.calls = 0
        self.raise_exc = None

    def complete(self, messages):
        self.calls += 1
        if self.raise_exc:
            raise self.raise_exc
        return copy.deepcopy(self.value)


class RecipeFinalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'state.sqlite'
        self.model = Model()
        self.op = Operator(ROOT / 'data/paradnaya.json', self.path, llm=self.model, staff_ids=[])
        self.op.understanding = 'llm'
        self.op.semantic_guards = 'observe'
        self.c = 'fix09-recipe'

    def tearDown(self):
        self.op.close()
        self.tmp.cleanup()

    # helpers
    def send(self, text, value):
        self.model.value = value
        return self.op.handle(self.c, text)

    def state(self):
        return self.op.store.get_session(self.c)

    def pending(self):
        return copy.deepcopy(self.state()['dialogue_state']['pending_action'])

    def cart(self):
        return [(x['code'], x['quantity'], tuple(x['modifiers']), x['unit_price_rub']) for x in self.state()['cart']]

    def orders(self):
        return self.op.store.list_orders(self.c)

    def offer(self, line_id, remove=(), add_=(), text='А без карамели?'):
        op = {'op': 'offer_recipe', 'target': line_id, 'remove': list(remove), 'add': list(add_),
              'evidence': text.rstrip('?')}
        return self.send(text, plan(op, answers=[], speech_act='question'))

    def caramel_latte_line(self):
        self.op._add(self.c, [{'code': 'D05', 'modifiers': ['syrup:caramel']}])
        return self.state()['dialogue_state']['cart'][0]['line_id']

    def test_r15_yes_with_checkout_wording_applies_offer_then_needs_separate_consent(self):
        line = self.caramel_latte_line()
        self.offer(line, remove=['syrup:caramel'])
        offered = self.pending()
        self.assertEqual(offered['kind'], 'recipe_offer')
        # The model would request checkout of the un-edited basket; consent to
        # the displayed recipe question is handled by code before the model.
        calls = self.model.calls
        reply = self.send('Да, оформляйте', plan({'op': 'checkout_request', 'evidence': 'оформляйте'}, answers=[], workflow=READY))
        self.assertEqual(self.model.calls, calls)
        self.assertEqual(self.cart(), [('D05', 1, (), 310)])
        quote = self.pending()
        self.assertEqual(quote['kind'], 'checkout_quote')
        self.assertNotEqual(quote['id'], offered['id'])
        self.assertIn('310 ₽', reply['text'])
        self.assertNotIn('карамел', reply['text'].casefold())
        self.assertIn('p:confirm:' + self.state()['quote_key'], str(reply.get('reply_markup')))
        self.assertEqual(self.orders(), [])  # same "Да" never registers
        self.send('Да', plan(answers=[]))
        rows = self.orders()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['total_rub'], 310)
        self.assertEqual([(x['code'], x['modifiers']) for x in rows[0]['lines']], [('D05', [])])

    def test_r15_order_wording_alone_never_silently_quotes_unedited_basket(self):
        # Round 2: only an affirmative closed consent ("Да, отправляйте") accepts the recipe offer. Bare
        # checkout wording ("Оформляйте", "Оформите заказ пожалуйста") is a new request: it withdraws the
        # offer and quotes the current basket, saying so explicitly ("Изменение рецепта не применено.") -
        # never silently. Round 1 expected the edit applied.
        for index, (text, mods) in enumerate((('Оформляйте', [['syrup:caramel']]),
                                              ('Оформите заказ пожалуйста', [['syrup:caramel']]),
                                              ('Да, отправляйте', [[]]))):
            c = self.c + str(index)
            self.op._add(c, [{'code': 'D05', 'modifiers': ['syrup:caramel']}])
            line = self.op.store.get_session(c)['dialogue_state']['cart'][0]['line_id']
            self.model.value = plan({'op': 'offer_recipe', 'target': line, 'remove': ['syrup:caramel'], 'evidence': 'без карамели'},
                                    answers=[], speech_act='question')
            self.op.handle(c, 'А без карамели?')
            self.model.value = plan({'op': 'checkout_request', 'evidence': 'оформ'}, answers=[], workflow=READY)
            reply = self.op.handle(c, text)
            session = self.op.store.get_session(c)
            self.assertEqual([x['modifiers'] for x in session['cart']], mods, text)
            if mods == [['syrup:caramel']]:
                self.assertTrue(reply['text'].startswith('Изменение рецепта не применено.'), text)
            self.assertEqual(session['dialogue_state']['pending_action']['kind'], 'checkout_quote', text)
            self.assertIn('p:confirm:' + session['quote_key'], str(reply.get('reply_markup')), text)
            self.assertEqual(self.op.store.list_orders(c), [], text)

    def test_r15_question_or_refusal_does_not_apply_offer(self):
        line = self.caramel_latte_line()
        self.offer(line, remove=['syrup:caramel'])
        self.send('Да, оформляйте?', plan(answers=[{'kind': 'social', 'style': 'acknowledge'}], speech_act='question'))
        self.assertEqual(self.cart(), [('D05', 1, ('syrup:caramel',), 340)])
        self.assertEqual(self.orders(), [])
        self.offer(line, remove=['syrup:caramel'])
        self.send('Нет, не надо', plan(answers=[]))
        self.assertEqual(self.cart(), [('D05', 1, ('syrup:caramel',), 340)])
        self.assertIsNone(self.state()['quote_key'])
        self.assertEqual(self.orders(), [])

    def _open_draft_with_offer(self):
        line = self.caramel_latte_line()
        self.send('И ещё неизвестный напиток', plan(add('D10', evidence='И ещё'), answers=[{'kind': 'clarify', 'slot': 'replacement'}],
                                                  unresolved=[{'slot': 'replacement', 'question': 'Чем заменить?'}]))
        data = self.state()['dialogue_state']
        self.assertEqual([x['code'] for x in data['draft']], ['D10'])
        self.assertEqual([x['slot'] for x in data['unresolved']], ['replacement'])
        self.offer(line, remove=['syrup:caramel'])
        self.assertEqual(self.pending()['kind'], 'recipe_offer')
        return line

    def test_r16_recipe_yes_with_open_draft_applies_edit_but_creates_no_quote(self):
        self._open_draft_with_offer()
        reply = self.send('Да', plan(answers=[]))
        session = self.state()
        data = session['dialogue_state']
        self.assertEqual(self.cart(), [('D05', 1, (), 310)])  # agreed edit applied
        self.assertIsNone(session['quote_key'])
        self.assertIsNone(data['pending_action'])
        self.assertEqual([x['code'] for x in data['draft']], ['D10'])  # discussed drink kept
        self.assertEqual([x['slot'] for x in data['unresolved']], ['replacement'])
        self.assertTrue(has_selection_open(session))
        self.assertNotIn('p:confirm:', str(reply.get('reply_markup')))
        self.assertIn('ещё не в корзине', reply['text'])
        self.assertIn('Какао', reply['text'])
        self.assertIn('Чем заменить', reply['text'])
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.orders(), [])
        self.assertIsNone(self.state()['quote_key'])
        self.assertEqual([x['code'] for x in self.state()['dialogue_state']['draft']], ['D10'])

    def test_r16_button_path_is_equally_bounded(self):
        self._open_draft_with_offer()
        action = self.pending()['id']
        reply = self.op.handle_callback(self.c, 'p:recipe:' + action)
        self.assertEqual(self.cart(), [('D05', 1, (), 310)])
        self.assertIsNone(self.state()['quote_key'])
        self.assertNotIn('p:confirm:', str(reply.get('reply_markup')))
        self.assertEqual([x['code'] for x in self.state()['dialogue_state']['draft']], ['D10'])
        # Repeated click is a no-op.
        version = self.state()['version']
        self.op.handle_callback(self.c, 'p:recipe:' + action)
        self.assertEqual(self.state()['version'], version)
        self.assertEqual(self.orders(), [])

    def test_r16_store_refuses_quote_while_choice_open(self):
        self._open_draft_with_offer()
        action = self.pending()['id']
        session = self.op.store.consume_recipe_offer(self.c, action, prepare_checkout=True)
        self.assertIsNone(session['quote_key'])
        self.assertIsNone(session['dialogue_state']['pending_action'])
        self.assertEqual([x['modifiers'] for x in session['cart']], [[]])

    def test_r16_refusal_of_recipe_keeps_open_draft(self):
        self._open_draft_with_offer()
        self.send('Нет', plan(answers=[]))
        data = self.state()['dialogue_state']
        self.assertEqual(self.cart(), [('D05', 1, ('syrup:caramel',), 340)])
        self.assertEqual([x['code'] for x in data['draft']], ['D10'])
        self.assertEqual([x['slot'] for x in data['unresolved']], ['replacement'])
        self.assertIsNone(data['pending_action'])
        self.assertEqual(self.orders(), [])

    def test_r17_open_milk_question_survives_recipe_edit_and_later_closes_normally(self):
        self.send('Латте с карамелью, а молоко какое бывает?',
                  plan(add(evidence='Латте с карамелью', mods=['syrup:caramel']), answers=[{'kind': 'clarify', 'slot': 'milk'}],
                       workflow={'ready_to_checkout': False, 'open_question': True}))
        self.assertTrue(has_selection_open(self.state()))
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        self.offer(line, remove=['syrup:caramel'])
        self.assertTrue(has_selection_open(self.state()))  # offer does not close it
        reply = self.send('Да', plan(answers=[]))
        self.assertEqual(self.cart(), [('D05', 1, (), 310)])
        self.assertTrue(has_selection_open(self.state()))
        self.assertIsNone(self.state()['quote_key'])
        self.assertIsNone(self.pending())
        self.assertNotIn('p:confirm:', str(reply.get('reply_markup')))
        self.assertEqual(self.orders(), [])
        # Positive control: answering the open question closes the choice and
        # produces a fresh quote with the applied edit; separate "Да" registers.
        reply = self.send('Обычное', plan(answers=[{'kind': 'social', 'style': 'acknowledge'}], workflow=READY, speech_act='request'))
        self.assertEqual(self.state()['last_action'], 'quote')
        self.assertIn('Подтвердить заказ', str(reply.get('reply_markup')))
        self.assertEqual(self.orders(), [])
        self.send('Да', plan(answers=[]))
        rows = self.orders()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['total_rub'], 310)
        self.assertEqual([(x['code'], x['modifiers']) for x in rows[0]['lines']], [('D05', [])])

    # Positive controls with a closed choice
    def test_closed_choice_recipe_edit_fresh_quote_then_exactly_one_order(self):
        self.op._add(self.c, [{'code': 'D05', 'modifiers': ['oat_milk', 'syrup:caramel']}, {'code': 'D10'}])
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        self.offer(line, remove=['syrup:caramel'])
        offered = self.pending()
        self.assertEqual(self.cart(), [('D05', 1, ('oat_milk', 'syrup:caramel'), 400), ('D10', 1, (), 290)])
        reply = self.send('Да', plan(answers=[]))
        quote = self.pending()
        self.assertEqual(quote['kind'], 'checkout_quote')
        self.assertNotEqual(quote['id'], offered['id'])
        self.assertEqual(self.cart(), [('D05', 1, ('oat_milk',), 370), ('D10', 1, (), 290)])
        self.assertIn('660 ₽', reply['text'])
        self.assertEqual(self.orders(), [])
        key = self.state()['quote_key']
        self.op.handle_callback(self.c, 'p:confirm:' + key)
        self.op.handle_callback(self.c, 'p:confirm:' + key)  # duplicate click: same order
        rows = self.orders()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['total_rub'], 660)
        self.assertEqual([(x['code'], x['modifiers']) for x in rows[0]['lines']], [('D05', ['oat_milk']), ('D10', [])])

    def test_closed_choice_button_path_creates_quote_not_order(self):
        line = self.caramel_latte_line()
        self.offer(line, remove=['syrup:caramel'])
        reply = self.op.handle_callback(self.c, 'p:recipe:' + self.pending()['id'])
        self.assertEqual(self.pending()['kind'], 'checkout_quote')
        self.assertIn('Подтвердить заказ', str(reply.get('reply_markup')))
        self.assertEqual(self.orders(), [])
        self.send('Да', plan(answers=[]))
        self.assertEqual([x['total_rub'] for x in self.orders()], [310])


    # FB15: an unprocessed (fallback) turn never lets a later "Да" commit the old scope
    def quote(self):
        return self.send('латте оформите', plan(add(), {'op': 'checkout_request', 'evidence': 'оформите'}, answers=[], workflow=READY))

    def model_down(self):
        from core.provider import ProviderError
        self.model.raise_exc = ProviderError('down')

    def test_fb15_yes_after_fallback_redisplays_quote_instead_of_registering(self):
        self.quote()
        before = self.pending()
        self.model_down()
        fallback = self.send('Добавьте ещё капучино', plan(add('D04', evidence='капучино'), answers=[]))
        self.assertEqual(fallback['trace']['path'], 'llm_fallback')
        held = self.pending()
        for key in ('id', 'created_at', 'ttl', 'kind', 'revision', 'payload'):
            self.assertEqual(held[key], before[key])  # FB16: identity and TTL unchanged
        self.assertEqual(self.cart(), [('D05', 1, (), 310)])
        reply = self.send('Да', plan(answers=[]))
        self.assertEqual(self.orders(), [])
        self.assertIn('не удалось обработать', reply['text'])
        self.assertIn('310 ₽', reply['text'])
        self.assertIn('p:confirm:' + self.state()['quote_key'], str(reply.get('reply_markup')))
        # Explicit re-display done; the next separate "Да" is consent to what was shown.
        self.send('Да', plan(answers=[]))
        rows = self.orders()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['total_rub'], 310)

    def test_fb15_yes_after_fallback_does_not_accept_offer_or_recipe(self):
        self.op._add(self.c, [{'code': 'D05', 'modifiers': ['syrup:caramel']}])
        line = self.state()['dialogue_state']['cart'][0]['line_id']
        self.send('Давай ещё такой', plan({'op': 'offer_add', 'items': [{'draft_ref': line, 'evidence': 'Давай'}]}, answers=[]))
        self.assertEqual(self.pending()['kind'], 'offer_add')
        self.model_down()
        self.send('И ещё какао', plan(answers=[]))
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.cart(), [('D05', 1, ('syrup:caramel',), 340)])
        self.assertIsNone(self.pending())
        self.assertIsNone(self.state()['quote_key'])
        self.model.raise_exc = None
        self.offer(line, remove=['syrup:caramel'])
        self.model_down()
        self.send('Что-то непонятное', plan(answers=[]))
        self.send('Да', plan(answers=[]))
        self.assertEqual(self.cart(), [('D05', 1, ('syrup:caramel',), 340)])
        self.assertIsNone(self.state()['quote_key'])
        self.assertEqual(self.orders(), [])

    def test_fb15_controls_yes_right_after_quote_and_working_model_change(self):
        self.quote()
        self.send('Да', plan(answers=[]))
        self.assertEqual([x['total_rub'] for x in self.orders()], [310])
        c = self.c + '-change'
        self.model.value = plan(add(), {'op': 'checkout_request', 'evidence': 'оформите'}, answers=[], workflow=READY)
        self.op.handle(c, 'латте оформите')
        old = self.op.store.get_session(c)['quote_key']
        self.model.value = plan(add('D04', evidence='капучино'), answers=[], workflow=READY)
        self.op.handle(c, 'Добавьте ещё капучино')
        new = self.op.store.get_session(c)['quote_key']
        self.assertTrue(new)
        self.assertNotEqual(new, old)
        self.op.handle_callback(c, 'p:confirm:' + old)
        self.assertEqual(self.op.store.list_orders(c), [])
        self.op.handle(c, 'Да')
        self.assertEqual([x['total_rub'] for x in self.op.store.list_orders(c)], [590])

    def _delivered_offer(self, visible, customer=None):
        c = customer or self.c
        self.op._add(c, [{'code': 'D05'}])
        line = self.op.store.get_session(c)['dialogue_state']['cart'][0]['line_id']
        self.model.value = plan({'op': 'offer_add', 'items': [{'draft_ref': line, 'evidence': 'Давай'}]}, answers=[])
        self.op.handle(c, 'Давай ещё один')
        pending = copy.deepcopy(self.op.store.get_session(c)['dialogue_state']['pending_action'])
        self.assertEqual(pending['kind'], 'offer_add')
        self.assertTrue(pending['delivered_ack'])  # text chunk ACKed, overall outcome decided by guard
        calls = []
        self.op.delivery_guard = lambda customer, expected=None: calls.append(expected) or visible
        return pending, calls

    def _accept(self, pending, text, customer=None):
        from core.paradnaya_factual import action_reference
        self.model.value = plan({'op': 'accept_pending', 'action_ref': action_reference(pending), 'evidence': text}, answers=[])
        return self.op.handle(customer or self.c, text)

    def test_x1_unknown_delivery_offer_is_not_consumed_by_model_accept_pending(self):
        for index, text in enumerate(('Да, оформляйте', 'кидайте в корзину')):
            c = self.c + '-x1-' + str(index)
            pending, calls = self._delivered_offer(False, c)
            self._accept(pending, text, c)
            session = self.op.store.get_session(c)
            self.assertIn('offer_add', calls, text)
            self.assertEqual([(x['code'], x['quantity']) for x in session['cart']], [('D05', 1)], text)
            self.assertIsNone(session['quote_key'], text)
            self.assertIsNone(session['dialogue_state']['pending_action'], text)
            self.op.delivery_guard = lambda customer, expected=None: True
            self.model.value = plan(answers=[])
            self.op.handle(c, 'Да')
            self.assertEqual(self.op.store.list_orders(c), [], text)
            self.assertEqual(len(self.op.store.get_session(c)['cart']), 1, text)
            self.op.delivery_guard = None

    def test_x1_unknown_delivery_offer_plain_yes_is_revoked(self):
        self._delivered_offer(False)
        reply = self.send('Да', plan(answers=[]))
        self.assertIn('устарело', reply['text'])
        self.assertEqual(self.cart(), [('D05', 1, (), 310)])
        self.assertIsNone(self.pending())

    def test_x1_delivered_offer_is_accepted_once_then_separate_order_consent(self):
        pending, calls = self._delivered_offer(True)
        self._accept(pending, 'Да, оформляйте')
        self.assertIn('offer_add', calls)
        self.assertEqual(sum(x[1] for x in self.cart()), 2)
        quote = self.pending()
        self.assertEqual(quote['kind'], 'checkout_quote')
        self.assertIsNone(quote['delivered_ack'])  # quote never inherits the offer ACK
        self.assertEqual(self.orders(), [])
        with self.assertRaises(ValueError):  # the consumed offer cannot be replayed
            self.op.store.consume_pending_offer(self.c, pending['id'], self.state()['cart'])
        self.op.store.ack_pending_delivery(self.c, quote['id'], {'message_id': 9})
        self.send('Да', plan(answers=[]))
        rows = self.orders()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['total_rub'], 620)

if __name__ == '__main__':
    unittest.main()
