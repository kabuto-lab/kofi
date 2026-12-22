"""guest message time reaches Operator.

Fake HTTP and an isolated real OrderStore, no provider or network. The
adapter exposes Telegram's message.date (epoch seconds) as
operator.current_turn_sent_at / operator._turn_sent_at; the pending action's
delivered_ack.acknowledged_at (ISO UTC, written after the full text arrived)
is readable by the operator, so consent written before the summary was
delivered can be told apart. ACK and audit are unchanged.
"""

from datetime import datetime
from pathlib import Path
import tempfile
import unittest

from core.orders import OrderStore
from core.telegram import Adapter


ROOT = Path(__file__).resolve().parents[1]
CHAT = 111
CUSTOMER = f"telegram:1234567890:{CHAT}"


class Operator:
    understanding = "llm"

    def __init__(self, path):
        self.store = OrderStore(path, staff_ids=[])
        self.seen = []

    def handle(self, customer, text):
        self.seen.append((self.current_turn_id, self.current_turn_sent_at, self._turn_sent_at))
        state = self.store.propose_pending_action(
            customer, "offer_add", {"items": [{"code": "D05", "quantity": 1, "modifiers": []}]},
            prepared_receipt={"turn_id": self.current_turn_id})
        action = state["dialogue_state"]["pending_action"]["id"]
        return {"text": "Добавить латте?", "mode": "paradnaya", "photo_ids": [],
                "_pending_action_id": action, "trace": {}}

    def handle_callback(self, customer, data):
        self.seen.append((self.current_turn_id, self.current_turn_sent_at, self._turn_sent_at))
        return {"text": "Ок", "mode": "paradnaya", "photo_ids": [], "trace": {}}


class HTTP:
    def __init__(self):
        self.calls = []

    def request(self, method, params, files=None):
        self.calls.append(method)
        if method == "getMe":
            return {"id": 1234567890, "is_bot": True, "username": "example_coffee_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        return {"message_id": len(self.calls)}


class TurnTime(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.op = Operator(Path(self.tmp.name) / "state.sqlite")
        self.addCleanup(self.op.store.close)
        self.http = HTTP()
        self.adapter = Adapter(self.op, self.http, Path(self.tmp.name) / "journal.sqlite", ROOT)
        self.addCleanup(self.adapter.journal.close)
        self.adapter.startup()

    def message(self, number, date="absent"):
        message = {"message_id": number, "chat": {"id": CHAT, "type": "private"},
                   "from": {"id": CHAT, "is_bot": False}, "text": "Латте"}
        if date != "absent":
            message["date"] = date
        return {"update_id": number, "message": message}

    def test_message_date_reaches_operator_before_handle(self):
        self.assertEqual(self.adapter.process(self.message(1, 1765370000)), "sent")
        self.assertEqual(self.op.seen[-1], (1, 1765370000, 1765370000))

    def test_missing_or_malformed_date_is_none(self):
        for number, date in enumerate(["absent", None, "1765370000", True, 0, -5, 1.5], 2):
            with self.subTest(date=date):
                self.assertEqual(self.adapter.process(self.message(number, date)), "sent")
                self.assertEqual(self.op.seen[-1], (number, None, None))

    def test_callback_has_no_guest_time_and_previous_value_is_cleared(self):
        self.assertEqual(self.adapter.process(self.message(1, 1765370000)), "sent")
        update = {"update_id": 2, "callback_query": {
            "id": "q-2", "data": "p:menu", "from": {"id": CHAT, "is_bot": False},
            "message": {"message_id": 1, "date": 1765370099, "chat": {"id": CHAT, "type": "private"},
                        "from": {"id": 1234567890, "is_bot": True}}}}
        self.assertEqual(self.adapter.process(update), "sent")
        self.assertEqual(self.op.seen[-1], (2, None, None))

    def test_delivered_ack_time_is_readable_with_pending(self):
        self.assertEqual(self.adapter.process(self.message(1, 1765370000)), "sent")
        pending = self.op.store.get_session(CUSTOMER)["dialogue_state"]["pending_action"]
        ack = pending["delivered_ack"]
        self.assertEqual(set(ack), {"message_id", "acknowledged_at"})
        stamp = datetime.fromisoformat(ack["acknowledged_at"])
        self.assertIsNotNone(stamp.utcoffset())
        self.assertEqual(type(int(stamp.timestamp())), int)


if __name__ == "__main__":
    unittest.main()
