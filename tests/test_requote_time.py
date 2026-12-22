"""a pickup time after a LIVE quote re-quotes with the new time regardless of the model's readiness
flag. Proven not to be an earlier code regression: the earlier version and the earlier behave
identically for the same plan; the earlier model sent workflow ready=false on the time turn. Fake
model, temporary SQLite only.
"""
import json
import unittest

from test_semantic_boundaries import Harness, plan

READY = {'ready_to_checkout': True, 'open_question': False}
IDLE = {'ready_to_checkout': False, 'open_question': False}
OPEN = {'ready_to_checkout': False, 'open_question': True}


def confirm_key(result):
    keys = [b['callback_data'][len('p:confirm:'):] for row in result.get('reply_markup', {}).get('inline_keyboard', []) for b in row
            if b.get('callback_data', '').startswith('p:confirm:')]
    return keys[0] if keys else None


class TimeAfterLiveQuote(Harness, unittest.TestCase):
    def orders(self):
        return self.op.store.list_orders(self.c)

    def quoted_raf(self):
        result = self.send('Давайте раф', plan({'op': 'add_items', 'items': [{'code': 'D07', 'quantity': 1, 'recipe': [], 'evidence': 'раф'}]},
                                               answers=[], workflow=READY))
        key = confirm_key(result);self.assertTrue(key)
        return key

    def run_case(self, text, evidence, workflow=IDLE, question_turn=True):
        old = self.quoted_raf()
        if question_turn:
            self.send('Сколько он стоит?', plan({'op': 'catalog_question', 'topic': 'price', 'text': 'Сколько он стоит?',
                                                 'items': [{'code': 'D07', 'quantity': 1, 'recipe': [], 'evidence': 'Сколько он стоит?'}]},
                                                answers=[], workflow=IDLE, speech_act='question'))
            self.assertEqual(self.state()['last_action'], 'quote')
        result = self.send(text, plan({'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 10}, 'evidence': evidence},
                                      answers=[], workflow=workflow))
        return old, result

    def assert_requoted_and_yes_registers(self, old, result):
        self.assertIn('quote:prepare', result['trace']['effects']);self.assertIn('pickup:set', result['trace']['effects'])
        new = confirm_key(result)
        self.assertTrue(new);self.assertNotEqual(new, old)
        # verified (production) shows the neutral ready line to a guest without takeaway words;
        # KOFE_REPLY_MODE=code keeps the earlier line. the earlier version: ten minutes is earlier than the
        # 15-minute guideline, so it is worded as the guest's wish.
        self.assertIn('Желаемое время самовывоза' if self.op._verified() is False else 'Вы просили к ', result['text'])
        self.assertEqual(self.orders(), [])
        # The old button cannot commit the superseded terms.
        self.op.handle_callback(self.c, 'p:confirm:' + old);self.assertEqual(self.orders(), [])
        self.send('да', plan(answers=[]))
        rows = self.orders()
        self.assertEqual(len(rows), 1);self.assertEqual(rows[0]['total_rub'], 350)
        self.assertTrue(rows[0].get('requested_pickup_at'))

    def test_r04_ok_in_ten_minutes_after_price_question(self):
        old, result = self.run_case('Ок, через 10 минут', 'через 10 минут')
        self.assertTrue(result['trace'].get('time_requote'))
        self.assert_requoted_and_yes_registers(old, result)

    def test_r11_short_minutes(self):
        old, result = self.run_case('через 10 мин', 'через 10 мин', question_turn=False)
        self.assert_requoted_and_yes_registers(old, result)

    def test_model_ready_flag_path_unchanged(self):
        old, result = self.run_case('Ок, через 10 минут', 'через 10 минут', workflow=READY)
        self.assertNotIn('time_requote', result['trace'])
        self.assert_requoted_and_yes_registers(old, result)

    def test_open_question_withholds_requote_and_yes_does_not_register(self):
        old = self.quoted_raf()
        result = self.send('Через 10 минут, а молоко какое?', plan(
            {'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 10}, 'evidence': 'Через 10 минут'},
            answers=[{'kind': 'clarify', 'slot': 'milk'}], workflow=OPEN))
        self.assertNotIn('quote:prepare', result['trace']['effects']);self.assertIsNone(confirm_key(result))
        self.op.handle_callback(self.c, 'p:confirm:' + old)
        self.send('да', plan(answers=[]))
        self.assertEqual(self.orders(), [])

    def test_time_without_live_quote_does_not_quote(self):
        self.op._add(self.c, [{'code': 'D07'}])
        result = self.send('через 10 минут', plan({'op': 'set_pickup', 'time': {'kind': 'relative', 'minutes': 10}, 'evidence': 'через 10 минут'},
                                                 answers=[], workflow=IDLE))
        self.assertNotIn('quote:prepare', result['trace']['effects']);self.assertIsNone(self.state().get('quote_key'))
        self.send('да', plan(answers=[]));self.assertEqual(self.orders(), [])


if __name__ == '__main__':
    unittest.main()
