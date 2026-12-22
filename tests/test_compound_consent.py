"""compound «Да + время» and inherited confirmed slot for the table request. Fake model, temporary
SQLite only.

«5» contains no time, so time.text failed literal() -> plan_evidence.
"""
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from test_semantic_boundaries import Harness, plan
from core.paradnaya_factual import action_reference, validate_plan_factual, validate_intent_factual
from core.paradnaya_state import begin_turn

MSK = ZoneInfo('Europe/Moscow')
IDLE = {'ready_to_checkout': False, 'open_question': False}
OPEN = {'ready_to_checkout': False, 'open_question': True}


def at(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


class GroupBase(Harness, unittest.TestCase):
    def pending(self):
        return self.state()['dialogue_state'].get('pending_action')

    def offer_five(self):
        """prefix: three customer drafts, then the complete 1450 ₽ offer."""
        self.send('Латте, Эспрессо, Фрапучино, Матя, а че еще есть пятый спрашивает', plan(
            {'op': 'add_items', 'items': [
                {'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'Латте'},
                {'code': 'D01', 'quantity': 1, 'recipe': [], 'evidence': 'Эспрессо'},
                {'code': 'D11', 'quantity': 1, 'recipe': [], 'evidence': 'Матя'}]},
            answers=[], unresolved=[{'slot': 'replacement', 'question': 'Чем заменить фраппучино?'}], workflow=OPEN))
        draft = self.state()['dialogue_state']['draft']
        self.assertEqual([x['code'] for x in draft], ['D05', 'D01', 'D11'])
        refs = [{'draft_ref': x['line_id'], 'evidence': 'давайте'} for x in draft]
        result = self.send('Понял, тогда давайте для третьего айс-латте, а для пятого какао', plan(
            {'op': 'offer_add', 'items': refs + [
                {'code': 'D16', 'quantity': 1, 'recipe': [], 'evidence': 'айс-латте'},
                {'code': 'D10', 'quantity': 1, 'recipe': [], 'evidence': 'какао'}]},
            answers=[], workflow=IDLE))
        self.assertIn('1450 ₽', result['text'])
        self.assertEqual(self.pending()['kind'], 'offer_add')
        self.assertTrue(self.pending().get('delivered_ack'))
        return action_reference(self.pending())

    def yes_in_an_hour(self, ref):
        self.op._turn_received_at = datetime.now(timezone.utc) - timedelta(seconds=30)
        return self.send('Да, будем через час', plan(
            {'op': 'accept_pending', 'action_ref': ref, 'evidence': 'Да'},
            {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 60}, 'evidence': 'будем через час'},
            answers=[], workflow=IDLE))


class CompoundYesAndTime(GroupBase):
    def test_t2_yes_in_an_hour_adds_five_and_sets_pickup_in_one_turn(self):
        ref = self.offer_five()
        orders_before = len(self.op.store.list_orders(self.c))
        result = self.yes_in_an_hour(ref)
        state = self.state()
        self.assertEqual([(x['code'], x['quantity']) for x in state['cart']],
                         [('D05', 1), ('D01', 1), ('D11', 1), ('D16', 1), ('D10', 1)])
        self.assertEqual(sum(x['quantity'] * x['unit_price_rub'] for x in state['cart']), 1450)
        anchor = self.op._turn_received_at
        self.assertEqual(at(state['requested_pickup_at']), (anchor + timedelta(hours=1)).replace(microsecond=0))
        # No repeated request to type the time again («напишите … отдельно «через час»»).
        self.assertNotRegex(result['text'].casefold(), r'напиш\w*[^.!?\n]*(?:врем|через час)')
        self.assertNotIn('через час»', result['text'])
        self.assertIn('1450 ₽', result['text'])
        self.assertEqual(len(self.op.store.list_orders(self.c)), orders_before)
        self.assertIsNone(state.get('quote_key'))
        self.assertIn('cart:add', result['trace']['effects']);self.assertIn('pickup:set', result['trace']['effects'])
        outcomes = {x['op']: x['status'] for x in self.op._turn_outcomes}
        self.assertEqual(outcomes, {'accept_pending': 'applied', 'set_pickup': 'applied'})
        self.assertEqual(result['trace']['outcomes'], self.op._turn_outcomes)
        # The provenance of the confirmed slot is this turn, this conversation.
        self.assertEqual(state['pickup_provenance']['generation'], state.get('conversation_generation', 0))
        # A re-read never shifts the stored time.
        self.assertEqual(self.state()['requested_pickup_at'], state['requested_pickup_at'])

    def test_relative_time_crosses_midnight_in_moscow(self):
        state, _ = begin_turn({'cart': [], 'history': [], 'notes': ''})
        anchor = datetime(2026, 12, 10, 23, 34, 29, tzinfo=MSK)
        checked = validate_plan_factual(plan({'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 60},
                                              'evidence': 'через час'}, answers=[]),
                                        'через час', state, self.op.catalog, now=anchor)
        self.assertEqual(checked.errors, [])
        local = at(checked.proposed_state['requested_pickup_at']).astimezone(MSK)
        self.assertEqual((local.year, local.month, local.day, local.hour, local.minute), (2026, 12, 11, 0, 34))

    def test_yes_plus_question_is_not_a_commit(self):
        ref = self.offer_five()
        self.send('Да, а сахар есть?', plan(
            {'op': 'accept_pending', 'action_ref': ref, 'evidence': 'Да'},
            {'op': 'catalog_question', 'topic': 'other', 'text': 'а сахар есть?'}, answers=[]))
        self.assertEqual(self.state()['cart'], [])
        self.assertEqual(self.op.store.list_orders(self.c), [])
        statuses = {x['op']: x['status'] for x in self.op._turn_outcomes}
        self.assertEqual(statuses.get('plan'), 'rejected');self.assertNotEqual(statuses.get('accept_pending'), 'applied')

    def test_yes_plus_change_is_not_accepted_with_the_old_offer(self):
        ref = self.offer_five()
        self.send('Да, и ещё латте', plan(
            {'op': 'accept_pending', 'action_ref': ref, 'evidence': 'Да'},
            {'op': 'add_items', 'items': [{'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'ещё латте'}]}, answers=[]))
        self.assertEqual(self.state()['cart'], []);self.assertEqual(self.op.store.list_orders(self.c), [])

    def test_two_times_with_accept_are_rejected(self):
        ref = self.offer_five()
        self.send('Да, через час или через два', plan(
            {'op': 'accept_pending', 'action_ref': ref, 'evidence': 'Да'},
            {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 60}, 'evidence': 'через час'},
            {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 120}, 'evidence': 'через два'}, answers=[]))
        self.assertEqual(self.state()['cart'], []);self.assertIsNone(self.state().get('requested_pickup_at'))

    def test_accept_only_still_works_and_reports_outcome(self):
        ref = self.offer_five()
        self.send('Да', plan({'op': 'accept_pending', 'action_ref': ref, 'evidence': 'Да'}, answers=[]))
        # A bare closed «Да» may be served by the code consent path; the cart
        # result is what matters here.
        self.assertEqual(len(self.state()['cart']), 5);self.assertIsNone(self.state().get('requested_pickup_at'))


class GuestsAfterAgreedTime(GroupBase):
    def setUp(self):
        super().setUp()
        # Old registered request: one guest.
        old = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        key = self.op.store.prepare_booking(self.c, 1, old, '')
        self.old = self.op.store.create_booking(self.c, key)
        self.old_row = dict(self.op.store.list_bookings(self.c)[0])

    def agreed(self):
        self.yes_in_an_hour(self.offer_five())
        return self.state()['requested_pickup_at']

    def five(self, time=None, evidence='5'):
        value = {'act': 'book_table', 'reply': 'Столик', 'guests': 5, 'guests_evidence': evidence,
                 'answers': [], 'workflow': IDLE}
        if time is not None:value['time'] = time
        return self.send('5', value)

    def assert_new_request_prepared(self, result, pickup):
        self.assertNotIn('plan_evidence', result['trace'])
        state = self.state()
        self.assertEqual(state['booking_form']['guests'], 5)
        self.assertEqual(at(state['booking_form']['starts_at']), at(pickup))
        self.assertIn('p:bookconfirm:', str(result.get('reply_markup')))
        self.assertEqual([x['status'] for x in self.op._turn_outcomes], ['pending_confirmation'])
        # Not registered automatically; the old request is unchanged.
        self.assertEqual(len(self.op.store.list_bookings(self.c)), 1)
        self.assertEqual(dict(self.op.store.list_bookings(self.c)[0]), self.old_row)
        # Separate consent registers ONE new request, 5 guests, agreed time.
        self.op.handle_callback(self.c, 'p:bookconfirm:' + state['booking_key'])
        rows = self.op.store.list_bookings(self.c)
        self.assertEqual(len(rows), 2)
        new = [x for x in rows if x['id'] != self.old_row['id']][0]
        self.assertEqual(new['guests'], 5);self.assertEqual(at(new['starts_at']), at(pickup))
        self.assertEqual(dict([x for x in rows if x['id'] == self.old_row['id']][0]), self.old_row)
        self.assertEqual(len(self.state()['cart']), 5)

    def test_five_with_model_requoting_agreed_time_no_longer_fails_evidence(self):
        # The earlier shape: time quoted from an EARLIER message.
        pickup = self.agreed()
        result = self.five({'kind': 'table', 'text': 'через час', 'value': {'kind': 'relative', 'minutes': 60}})
        self.assertNotIn('plan_evidence', result['trace'])
        self.assert_new_request_prepared(result, pickup)

    def test_five_with_explicit_slot_reference(self):
        pickup = self.agreed()
        result = self.five({'kind': 'table', 'slot': 'pickup'})
        self.assertEqual(result['trace'].get('time_slot', {}).get('slot'), 'pickup')
        self.assert_new_request_prepared(result, pickup)

    def test_guest_evidence_from_another_message_is_still_rejected(self):
        self.agreed()
        result = self.five({'kind': 'table', 'slot': 'pickup'}, evidence='Нас 5ро')
        self.assertEqual(result['trace']['plan_evidence'], [{'field': 'guests_evidence', 'op_index': None, 'source_turn': None}])
        self.assertEqual(self.op._turn_outcomes[-1]['op'], 'plan');self.assertEqual(self.op._turn_outcomes[-1]['status'], 'rejected')
        self.assertIsNone(self.state().get('booking_key'));self.assertEqual(len(self.op.store.list_bookings(self.c)), 1)

    def test_different_unquoted_time_is_not_inherited(self):
        self.agreed()
        result = self.five({'kind': 'table', 'text': 'через три часа', 'value': {'kind': 'relative', 'minutes': 180}})
        self.assertEqual(result['trace']['plan_evidence'][0]['field'], 'time.text')
        self.assertIsNone(self.state().get('booking_key'))

    def test_slot_without_confirmed_pickup_is_rejected(self):
        result = self.five({'kind': 'table', 'slot': 'pickup'})
        self.assertEqual(result['trace']['plan_evidence'][0]['field'], 'time.slot')
        self.assertIsNone(self.state().get('booking_key'))

    def test_stale_or_tampered_slot_is_rejected(self):
        self.agreed()
        state = self.state()
        for name, change in {
                'old_conversation': lambda s: s['pickup_provenance'].update(generation=s.get('conversation_generation', 0) - 1),
                'tampered_value': lambda s: s['pickup_provenance'].update(value=(at(s['requested_pickup_at']) + timedelta(hours=2)).isoformat()),
                'no_provenance': lambda s: s.pop('pickup_provenance')}.items():
            with self.subTest(name):
                import copy
                probe = copy.deepcopy(state);change(probe)
                checked = validate_intent_factual({'act': 'book_table', 'reply': 'x', 'guests': 5, 'guests_evidence': '5',
                                                   'time': {'kind': 'table', 'slot': 'pickup'}}, '5', probe, self.op.catalog)
                self.assertEqual(checked.errors, ['plan_evidence']);self.assertEqual(checked.rejected_field, 'time.slot')

    def test_new_conversation_does_not_inherit_old_time(self):
        self.agreed()
        self.op.handle(self.c, '/start')
        result = self.five({'kind': 'table', 'text': 'через час', 'value': {'kind': 'relative', 'minutes': 60}})
        self.assertEqual(result['trace']['plan_evidence'][0]['field'], 'time.text')
        self.assertIsNone(self.state().get('booking_key'))

    def test_pickup_operation_still_needs_current_literal_evidence(self):
        self.agreed()
        result = self.send('5', plan({'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 60}, 'evidence': 'через час'}, answers=[]))
        self.assertEqual(result['trace']['plan_evidence'], [{'field': 'evidence', 'op_index': 0, 'source_turn': result['trace']['plan_evidence'][0]['source_turn']}])
        self.assertEqual([(x['op'], x['status']) for x in self.op._turn_outcomes], [('set_pickup', 'rejected'), ('plan', 'rejected')])


if __name__ == '__main__':
    unittest.main()
