"""Repository limits remain authoritative when a dialogue edit bypasses add."""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from core.orders import OrderConflict, OrderStore


class OrderReviewLimits(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = OrderStore(Path(self.temp.name) / "orders.sqlite")
        self.addCleanup(self.store.close)

    @staticmethod
    def lines(quantities):
        return [{"code": "D05", "quantity": quantity, "unit_price_rub": 310 + index}
                for index, quantity in enumerate(quantities)]

    def save(self, lines):
        state = self.store.get_session("alice")
        state["cart"] = copy.deepcopy(lines)
        return self.store.save_session("alice", state, expected_version=state["version"])

    def test_exact_global_limits_can_be_confirmed(self):
        lines = self.lines([2] * 20)
        state = self.save(lines)
        total = sum(line["quantity"] * line["unit_price_rub"] for line in lines)
        key = self.store.prepare_confirmation("alice", state["version"], lines, total)
        order = self.store.create_order("alice", key, state["version"], lines, total)
        self.assertEqual(len(order["lines"]), 20)
        self.assertEqual(sum(line["quantity"] for line in order["lines"]), 40)

    def test_over_limit_cart_is_never_quoted_or_registered(self):
        for quantities in ([20, 10, 20], [1] * 21):
            with self.subTest(quantities=quantities):
                lines = self.lines(quantities)
                state = self.save(lines)
                total = sum(line["quantity"] * line["unit_price_rub"] for line in lines)
                with self.assertRaises(ValueError):
                    self.store.prepare_confirmation("alice", state["version"], lines, total)
                self.assertIsNone(self.store.get_session("alice")["quote_key"])
                with self.assertRaises(ValueError):
                    self.store.create_order("alice", "a" * 32, state["version"], lines, total)
                self.assertEqual(self.store.list_orders("alice"), [])
                self.assertEqual(self.store.get_session("alice")["cart"], lines)

    def test_withdrawn_order_quote_cannot_commit_but_fresh_quote_can(self):
        lines = self.lines([1])
        state = self.save(lines)
        key = self.store.prepare_confirmation("alice", state["version"], lines, 310)
        # Revoking another customer's proposal must not affect Alice's.
        self.assertFalse(self.store.invalidate_confirmation("bob"))
        self.assertEqual(self.store.get_session("alice")["quote_key"], key)
        self.assertTrue(self.store.invalidate_confirmation("alice"))
        with self.assertRaises(OrderConflict):
            self.store.create_order("alice", key, state["version"], lines, 310)
        self.assertEqual(self.store.list_orders("alice"), [])
        self.assertEqual(self.store.get_session("alice")["cart"], lines)
        fresh = self.store.prepare_confirmation("alice", state["version"], lines, 310)
        self.assertNotEqual(fresh, key)
        order = self.store.create_order("alice", fresh, state["version"], lines, 310)
        self.store.invalidate_confirmation("alice")
        replay = self.store.create_order("alice", fresh, state["version"], lines, 310)
        self.assertEqual(replay["id"], order["id"])
        self.assertEqual(len(self.store.list_orders("alice")), 1)

    def test_withdrawn_booking_quote_cannot_commit_but_receipts_survive(self):
        when = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        key = self.store.prepare_booking("alice", 2, when)
        self.assertEqual(self.store.invalidate_booking_quotes("bob"), 0)
        self.assertEqual(self.store.invalidate_booking_quotes("alice"), 1)
        with self.assertRaises(OrderConflict):
            self.store.create_booking("alice", key)
        self.assertEqual(self.store.list_bookings("alice"), [])
        fresh = self.store.prepare_booking("alice", 2, when)
        self.assertNotEqual(fresh, key)
        booking = self.store.create_booking("alice", fresh)
        self.store.invalidate_booking_quotes("alice")
        replay = self.store.create_booking("alice", fresh)
        self.assertEqual(replay["id"], booking["id"])
        self.assertEqual(len(self.store.list_bookings("alice")), 1)

    def test_withdrawn_cancellations_need_fresh_consent_and_preserve_receipts(self):
        lines = self.lines([1])
        state = self.save(lines)
        quote = self.store.prepare_confirmation("alice", state["version"], lines, 310)
        order = self.store.create_order("alice", quote, state["version"], lines, 310)
        when = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        booking_quote = self.store.prepare_booking("alice", 2, when)
        booking = self.store.create_booking("alice", booking_quote)
        for item, prepare, revoke, confirm, get in [
            (order, self.store.prepare_customer_cancel,
             self.store.invalidate_customer_cancellations,
             self.store.confirm_customer_cancel, self.store.get_order),
            (booking, self.store.prepare_booking_cancel,
             self.store.invalidate_booking_cancellations,
             self.store.confirm_booking_cancel, self.store.get_booking),
        ]:
            with self.subTest(kind=item.get("kind", "order")):
                key = prepare("alice", item["id"])
                self.assertEqual(revoke("bob"), 0)
                self.assertEqual(prepare("alice", item["id"]), key)
                self.assertEqual(revoke("alice"), 1)
                with self.assertRaises(OrderConflict):
                    confirm("alice", key)
                self.assertEqual(get("alice", item["id"])["status"], "pending")
                fresh = prepare("alice", item["id"])
                self.assertNotEqual(fresh, key)
                cancelled = confirm("alice", fresh)
                self.assertEqual(cancelled["status"], "cancelled")
                self.assertEqual(revoke("alice"), 0)
                self.assertEqual(confirm("alice", fresh)["id"], item["id"])


if __name__ == "__main__":
    unittest.main()
