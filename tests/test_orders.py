import concurrent.futures
import copy
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from core.orders import OrderStore, OrderConflict


LINE = {"code": "D04", "name": "Капучино", "quantity": 2, "volume_ml": 300,
        "unit_price_rub": 280, "modifiers": []}


class OrderStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "orders.sqlite"
        self.store = OrderStore(self.path, staff_ids=[123])

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def quote(self, customer="alice", notes="Крышка и салфетки"):
        state = self.store.get_session(customer)
        state["cart"] = [copy.deepcopy(LINE)]
        state["notes"] = notes
        state = self.store.save_session(customer, state, expected_version=state["version"])
        key = self.store.prepare_confirmation(customer, state["version"], state["cart"], 560, notes)
        return state, key

    def submit(self, customer="alice"):
        state, key = self.quote(customer)
        return self.store.create_order(customer, key, state["version"], state["cart"], 560, state["notes"])

    def test_confirm_clears_cart_and_preserves_notes_pending_without_pickup(self):
        order = self.submit()
        self.assertEqual(order["status"], "pending")
        self.assertEqual(order["notes"], "Крышка и салфетки")
        self.assertIsNone(order["accepted_at"])
        self.assertIsNone(order["pickup_at"])
        self.assertEqual(self.store.get_session("alice")["cart"], [])
        self.assertEqual(self.store.get_session("alice")["version"], 2)

    def test_confirmation_idempotent_after_restart(self):
        state, key = self.quote()
        first = self.store.create_order("alice", key, state["version"], state["cart"], 560, state["notes"])
        self.store.close()
        self.store = OrderStore(self.path, staff_ids=[123])
        second = self.store.create_order("alice", key, state["version"], state["cart"], 560, state["notes"])
        self.assertEqual(first, second)
        self.assertEqual(len(self.store.list_orders("alice")), 1)
        self.assertEqual(self.store.get_session("alice")["version"], 2)
        self.assertEqual(self.store.create_order("alice", key, 2, [], 0)["id"], first["id"])
        self.assertIsNone(self.store.get_confirmed_order("bob", key))
        self.assertEqual(self.store.get_confirmed_order("alice", key)["id"], first["id"])

    def test_cart_change_invalidates_old_confirmation(self):
        old, key = self.quote()
        newer = self.store.get_session("alice")
        newer["cart"][0]["quantity"] = 1
        saved = self.store.save_session("alice", newer, expected_version=newer["version"])
        self.assertIsNone(saved["quote_key"])
        with self.assertRaises(OrderConflict):
            self.store.create_order("alice", key, old["version"], old["cart"], 560, old["notes"])
        self.assertEqual(self.store.list_orders("alice"), [])

    def test_notes_change_invalidates_and_history_does_not_invalidate(self):
        state, key = self.quote()
        state["history"] = [{"role": "user", "content": "Спасибо"}]
        saved = self.store.save_session("alice", state, expected_version=state["version"])
        self.assertEqual(saved["quote_key"], key)
        self.assertEqual(saved["version"], state["version"])
        saved["notes"] = "Без крышки"
        saved = self.store.save_session("alice", saved, expected_version=saved["version"])
        self.assertIsNone(saved["quote_key"])
        self.assertEqual(saved["version"], state["version"] + 1)

    def test_cross_customer_read_and_confirm_denied(self):
        state, key = self.quote()
        with self.assertRaises(OrderConflict):
            self.store.create_order("bob", key, state["version"], state["cart"], 560, state["notes"])
        order = self.store.create_order("alice", key, state["version"], state["cart"], 560, state["notes"])
        self.assertIsNone(self.store.get_order("bob", order["id"]))
        self.assertEqual(self.store.list_orders("bob"), [])
        self.assertEqual(self.store.get_order("alice", order["id"])["id"], order["id"])

    def test_total_and_snapshot_must_match(self):
        state, key = self.quote()
        with self.assertRaises(ValueError):
            self.store.create_order("alice", key, state["version"], state["cart"], 1, state["notes"])
        forged = copy.deepcopy(state["cart"])
        forged[0]["unit_price_rub"] = 1
        with self.assertRaises(OrderConflict):
            self.store.create_order("alice", key, state["version"], forged, 2, state["notes"])

    def test_stale_writer_rejected(self):
        stale = self.store.get_session("alice")
        current = copy.deepcopy(stale)
        current["cart"] = [LINE]
        self.store.save_session("alice", current, expected_version=0)
        with self.assertRaises(OrderConflict):
            self.store.save_session("alice", stale, expected_version=0)

    def test_explicit_staff_event_only_and_midnight_pickup(self):
        order = self.submit()
        with patch.object(OrderStore, "_now", return_value="2026-11-30T20:50:00+00:00"):
            accepted = self.store.set_status(123, order["id"], "accepted")
        self.assertEqual(accepted["pickup_at"], "2026-12-01T00:05:00+03:00")
        pickup = datetime.fromisoformat(accepted["pickup_at"])
        self.assertEqual(pickup - datetime.fromisoformat(accepted["accepted_at"]), timedelta(minutes=15))
        with patch.object(OrderStore, "_now", return_value="2026-12-01T09:00:00+00:00"):
            self.assertEqual(self.store.get_order("alice", order["id"])["status"], "accepted")
        self.assertEqual(self.store.set_status(123, order["id"], "ready")["status"], "ready")
        self.assertEqual(self.store.set_status(123, order["id"], "issued")["status"], "issued")
        with self.assertRaises(OrderConflict):
            self.store.set_status(123, order["id"], "preparing")

    def test_staff_access_denied_and_transitions_checked(self):
        order = self.submit()
        for actor in [999, "123", True, None]:
            with self.assertRaises(PermissionError):
                self.store.list_queue(actor)
            with self.assertRaises(PermissionError):
                self.store.set_status(actor, order["id"], "accepted")
        with self.assertRaises(OrderConflict):
            self.store.set_status(123, order["id"], "ready")
        self.assertEqual(self.store.list_queue(123)[0]["id"], order["id"])
        self.store.set_status(123, order["id"], "cancelled")
        self.assertEqual(self.store.list_queue(123), [])

    def test_simultaneous_confirmation_commits_one_order(self):
        state, key = self.quote()
        def confirm():
            store = OrderStore(self.path)
            try:
                return store.create_order("alice", key, state["version"], state["cart"], 560, state["notes"])["id"]
            finally:
                store.close()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: confirm(), range(2)))
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(len(self.store.list_orders("alice")), 1)

    def test_requested_pickup_is_quote_bound_and_invalidates_old_confirmation(self):
        # Fixed store clock before the requested time: a past pickup time is never registered.
        clock = patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00")
        clock.start()
        self.addCleanup(clock.stop)
        state, key = self.quote()
        state["requested_pickup_at"] = "2026-12-01T11:00:00+03:00"
        updated = self.store.save_session("alice", state, expected_version=state["version"])
        self.assertEqual(updated["requested_pickup_at"], "2026-12-01T08:00:00+00:00")
        self.assertEqual(updated["version"], state["version"] + 1)
        self.assertIsNone(updated["quote_key"])
        with self.assertRaises(OrderConflict):
            self.store.create_order("alice", key, state["version"], state["cart"], 560, state["notes"])
        new_key = self.store.prepare_confirmation("alice", updated["version"], updated["cart"], 560, updated["notes"])
        order = self.store.create_order("alice", new_key, updated["version"], updated["cart"], 560, updated["notes"])
        self.assertEqual(order["requested_pickup_at"], updated["requested_pickup_at"])
        self.assertIsNone(self.store.get_session("alice")["requested_pickup_at"])
        self.assertEqual(self.store.create_order("alice", new_key, 0, [], 0)["requested_pickup_at"], updated["requested_pickup_at"])

    def test_requested_pickup_requires_aware_iso_and_equivalent_time_does_not_change_version(self):
        state = self.store.get_session("alice")
        for invalid in ["tomorrow at eleven", "2026-12-01", "2026-12-01T11:00:00", True, 123]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.save_session("alice", dict(state, requested_pickup_at=invalid))
        first = self.store.save_session("alice", dict(state, requested_pickup_at="2026-12-01T11:00:00+03:00"))
        second = self.store.save_session("alice", dict(first, requested_pickup_at="2026-12-01T08:00:00Z"))
        self.assertEqual(first["version"], second["version"])

    def test_scheduled_pickup_never_earlier_than_accepted_plus_fifteen_minutes(self):
        for customer, requested, expected in [
                ("later", "2026-12-01T11:00:00+03:00", "2026-12-01T11:00:00+03:00"),
                ("earlier", "2026-12-01T10:10:00+03:00", "2026-12-01T10:15:00+03:00")]:
            with self.subTest(customer=customer):
                self.store.save_session(customer, dict(self.store.get_session(customer), requested_pickup_at=requested))
                with patch.object(OrderStore, "_now", return_value="2026-12-01T06:55:00+00:00"):
                    order = self.submit(customer)
                with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
                    accepted = self.store.set_status(123, order["id"], "accepted")
                self.assertEqual(accepted["pickup_at"], expected)
                self.assertEqual(accepted["status"], "accepted")

    def test_customer_cancel_requires_own_explicit_token_and_replays_after_restart(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            order = self.submit()
            with self.assertRaises(OrderConflict):
                self.store.prepare_customer_cancel("bob", order["id"])
            key = self.store.prepare_customer_cancel("alice", order["id"])
            self.assertEqual(self.store.prepare_customer_cancel("alice", order["id"]), key)
            self.assertEqual(self.store.get_order("alice", order["id"])["status"], "pending")
            with self.assertRaises(OrderConflict):
                self.store.confirm_customer_cancel("bob", key)
            with self.assertRaises(OrderConflict):
                self.store.confirm_customer_cancel("alice", "0" * 32)
            cancelled = self.store.confirm_customer_cancel("alice", key)
        self.store.close()
        self.store = OrderStore(self.path, staff_ids=[123])
        with patch.object(OrderStore, "_now", return_value="2026-12-02T07:00:00+00:00"):
            replay = self.store.confirm_customer_cancel("alice", key)
        self.assertEqual(cancelled, replay)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM order_events WHERE order_id=? AND status='cancelled'", (order["id"],)).fetchone()[0], 1)
        self.assertNotIn("refund", cancelled)
        self.assertNotIn("paid", cancelled)

    def test_customer_cancel_window_rechecked_at_confirmation(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            order = self.submit()
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:04:59+00:00"):
            key = self.store.prepare_customer_cancel("alice", order["id"])
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:05:01+00:00"):
            with self.assertRaises(OrderConflict):
                self.store.confirm_customer_cancel("alice", key)
        self.assertEqual(self.store.get_order("alice", order["id"])["status"], "pending")

    def test_customer_cancel_after_five_minutes_policy_and_policy_binding(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            order = self.submit()
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:04:59+00:00"):
            with self.assertRaises(OrderConflict):
                self.store.prepare_customer_cancel("alice", order["id"], policy="after_5_minutes")
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:05:00+00:00"):
            key = self.store.prepare_customer_cancel("alice", order["id"], policy="after_5_minutes")
            with self.assertRaises(OrderConflict):
                self.store.confirm_customer_cancel("alice", key, policy="within_5_minutes")
            self.assertEqual(self.store.confirm_customer_cancel("alice", key, policy="after_5_minutes")["status"], "cancelled")

    def test_within_five_window_boundary_and_clock_before_created(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            order = self.submit()
        with patch.object(OrderStore, "_now", return_value="2026-12-01T06:59:59+00:00"):
            with self.assertRaises(OrderConflict):
                self.store.prepare_customer_cancel("alice", order["id"])
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:05:00+00:00"):
            key = self.store.prepare_customer_cancel("alice", order["id"])
            self.assertEqual(self.store.confirm_customer_cancel("alice", key)["status"], "cancelled")

    def test_customer_cancel_invalidated_by_staff_status_change_even_same_second(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            order = self.submit()
            key = self.store.prepare_customer_cancel("alice", order["id"])
            self.store.set_status(123, order["id"], "accepted")
            with self.assertRaises(OrderConflict):
                self.store.confirm_customer_cancel("alice", key)
            replacement = self.store.prepare_customer_cancel("alice", order["id"])
            self.assertNotEqual(replacement, key)
            self.assertEqual(self.store.confirm_customer_cancel("alice", replacement)["status"], "cancelled")

    def test_customer_cannot_cancel_preparing_ready_issued_or_staff_cancelled(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            for status in ["preparing", "ready", "issued", "cancelled"]:
                with self.subTest(status=status):
                    order = self.submit(status)
                    key = self.store.prepare_customer_cancel(status, order["id"])
                    if status == "cancelled":
                        self.store.set_status(123, order["id"], "cancelled")
                    else:
                        self.store.set_status(123, order["id"], "accepted")
                        self.store.set_status(123, order["id"], "ready" if status in {"ready", "issued"} else "preparing")
                        if status == "issued":
                            self.store.set_status(123, order["id"], "issued")
                    with self.assertRaises(OrderConflict):
                        self.store.prepare_customer_cancel(status, order["id"])
                    with self.assertRaises(OrderConflict):
                        self.store.confirm_customer_cancel(status, key)
                    self.assertEqual(self.store.get_order(status, order["id"])["status"], status)

    def test_simultaneous_customer_cancel_produces_single_audit_event(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            order = self.submit()
            key = self.store.prepare_customer_cancel("alice", order["id"])
            def cancel():
                store = OrderStore(self.path)
                try:
                    return store.confirm_customer_cancel("alice", key)
                finally:
                    store.close()
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: cancel(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM order_events WHERE order_id=? AND status='cancelled'", (order["id"],)).fetchone()[0], 1)

    def test_additive_schema_migration_preserves_old_order_and_explicit_old_insert(self):
        path = Path(self.temp.name) / "old-schema.sqlite"
        old = sqlite3.connect(path)
        old.execute("""CREATE TABLE cafe_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id TEXT NOT NULL,
            confirmation_key TEXT NOT NULL,status TEXT NOT NULL,lines TEXT NOT NULL,
            total_rub INTEGER NOT NULL,notes TEXT NOT NULL,created_at TEXT NOT NULL,
            accepted_at TEXT,pickup_at TEXT,updated_at TEXT NOT NULL,
            UNIQUE(customer_id,confirmation_key))""")
        sql = "INSERT INTO cafe_orders(customer_id,confirmation_key,status,lines,total_rub,notes,created_at,updated_at) VALUES(?,?,'pending',?,560,'',?,?)"
        old.execute(sql, ("alice", "old-key", json.dumps([LINE]), "2026-12-01T07:00:00+00:00", "2026-12-01T07:00:00+00:00"))
        old.commit()
        migrated = OrderStore(path)
        try:
            order = migrated.get_order("alice", 1)
            self.assertEqual(order["total_rub"], 560)
            self.assertIsNone(order["requested_pickup_at"])
            self.assertEqual(order["state_version"], 0)
            old.execute(sql, ("alice", "older-reader-new-key", json.dumps([LINE]), "2026-12-01T07:01:00+00:00", "2026-12-01T07:01:00+00:00"))
            old.commit()
            self.assertEqual(len(migrated.list_orders("alice")), 2)
        finally:
            migrated.close()
            old.close()

    def booking(self, customer="alice", guests=2, starts_at="2026-12-01T14:00:00+03:00"):
        key = self.store.prepare_booking(customer, guests, starts_at, notes="У окна, если возможно")
        return self.store.create_booking(customer, key)

    def test_booking_quote_is_not_booking_until_confirmed_and_is_stable(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            key = self.store.prepare_booking("alice", 2, "2026-12-01T14:00:00+03:00", "У окна")
            self.assertEqual(self.store.list_bookings("alice"), [])
            self.assertEqual(self.store.prepare_booking("alice", 2, "2026-12-01T11:00:00Z", "У окна"), key)
            booking = self.store.create_booking("alice", key)
        self.assertEqual(booking["kind"], "table")
        self.assertEqual(booking["status"], "pending")
        self.assertEqual(booking["guests"], 2)
        self.assertEqual(booking["starts_at"], "2026-12-01T11:00:00+00:00")
        self.assertEqual(booking["notes"], "У окна")

    def test_booking_confirmation_is_scoped_and_idempotent_after_restart(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            key = self.store.prepare_booking("alice", 2, "2026-12-01T14:00:00+03:00")
            with self.assertRaises(OrderConflict):
                self.store.create_booking("bob", key)
            original = self.store.create_booking("alice", key)
        self.store.close()
        self.store = OrderStore(self.path, staff_ids=[123])
        with patch.object(OrderStore, "_now", return_value="2026-12-02T07:00:00+00:00"):
            self.assertEqual(self.store.create_booking("alice", key), original)
        self.assertIsNone(self.store.get_booking("bob", original["id"]))
        self.assertEqual(self.store.list_bookings("bob"), [])
        self.assertEqual(len(self.store.list_bookings("alice")), 1)

    def test_changed_booking_details_revoke_old_confirmation(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            old_key = self.store.prepare_booking("alice", 2, "2026-12-01T14:00:00+03:00")
            key = self.store.prepare_booking("alice", 3, "2026-12-01T15:00:00+03:00")
            with self.assertRaises(OrderConflict):
                self.store.create_booking("alice", old_key)
            self.assertEqual(self.store.create_booking("alice", key)["guests"], 3)

    def test_booking_validates_technical_guest_limit_notes_and_future_aware_time(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            for guests in [0, 21, True, 2.5, "2"]:
                with self.subTest(guests=guests), self.assertRaises(ValueError):
                    self.store.prepare_booking("alice", guests, "2026-12-01T14:00:00+03:00")
            for starts_at in [None, "", "tomorrow", "2026-12-01T14:00:00", "2026-12-01T09:00:00+03:00"]:
                with self.subTest(starts_at=starts_at), self.assertRaises(ValueError):
                    self.store.prepare_booking("alice", 2, starts_at)
            with self.assertRaises(ValueError):
                self.store.prepare_booking("alice", 2, "2026-12-01T14:00:00+03:00", notes="x" * 2001)
            self.assertIsInstance(self.store.prepare_booking("alice", 20, "2026-12-01T14:00:00+03:00"), str)

    def test_booking_time_rechecked_when_confirmed(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            key = self.store.prepare_booking("alice", 2, "2026-12-01T10:01:00+03:00")
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:01:00+00:00"):
            with self.assertRaises(OrderConflict):
                self.store.create_booking("alice", key)
        self.assertEqual(self.store.list_bookings("alice"), [])

    def test_booking_staff_acl_and_only_legal_transitions(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            booking = self.booking()
            for actor in [999, "123", None]:
                with self.subTest(actor=actor), self.assertRaises(PermissionError):
                    self.store.list_booking_queue(actor)
                with self.assertRaises(PermissionError):
                    self.store.set_booking_status(actor, booking["id"], "accepted")
            self.assertEqual(self.store.list_booking_queue(123)[0]["id"], booking["id"])
            with self.assertRaises(OrderConflict):
                self.store.set_booking_status(123, booking["id"], "issued")
            self.assertEqual(self.store.set_booking_status(123, booking["id"], "accepted")["status"], "accepted")
            self.assertEqual(self.store.set_booking_status(123, booking["id"], "issued")["status"], "issued")
            self.assertEqual(self.store.list_booking_queue(123), [])
            with self.assertRaises(OrderConflict):
                self.store.set_booking_status(123, booking["id"], "accepted")

    def test_booking_cancel_owner_version_and_idempotent_replay(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            booking = self.booking()
            with self.assertRaises(OrderConflict):
                self.store.prepare_booking_cancel("bob", booking["id"])
            key = self.store.prepare_booking_cancel("alice", booking["id"])
            self.assertEqual(self.store.prepare_booking_cancel("alice", booking["id"]), key)
            with self.assertRaises(OrderConflict):
                self.store.confirm_booking_cancel("bob", key)
            self.store.set_booking_status(123, booking["id"], "accepted")
            with self.assertRaises(OrderConflict):
                self.store.confirm_booking_cancel("alice", key)
            new_key = self.store.prepare_booking_cancel("alice", booking["id"])
            cancelled = self.store.confirm_booking_cancel("alice", new_key)
        self.store.close()
        self.store = OrderStore(self.path, staff_ids=[123])
        with patch.object(OrderStore, "_now", return_value="2026-12-02T07:00:00+00:00"):
            self.assertEqual(self.store.confirm_booking_cancel("alice", new_key), cancelled)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM booking_events WHERE booking_id=? AND status='cancelled'", (booking["id"],)).fetchone()[0], 1)

    def test_booking_cancel_window_rechecked_and_issued_cannot_cancel(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            booking = self.booking()
            key = self.store.prepare_booking_cancel("alice", booking["id"])
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:05:01+00:00"):
            with self.assertRaises(OrderConflict):
                self.store.confirm_booking_cancel("alice", key)
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:04:00+00:00"):
            self.store.set_booking_status(123, booking["id"], "accepted")
            self.store.set_booking_status(123, booking["id"], "issued")
            with self.assertRaises(OrderConflict):
                self.store.prepare_booking_cancel("alice", booking["id"])
            with self.assertRaises(OrderConflict):
                self.store.confirm_booking_cancel("alice", key)

    def test_simultaneous_booking_confirmation_and_cancellation_are_single_effects(self):
        with patch.object(OrderStore, "_now", return_value="2026-12-01T07:00:00+00:00"):
            key = self.store.prepare_booking("alice", 2, "2026-12-01T14:00:00+03:00")
            def confirm():
                store = OrderStore(self.path)
                try:
                    return store.create_booking("alice", key)
                finally:
                    store.close()
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: confirm(), range(2)))
            self.assertEqual(results[0], results[1])
            self.assertEqual(len(self.store.list_bookings("alice")), 1)
            cancel_key = self.store.prepare_booking_cancel("alice", results[0]["id"])
            def cancel():
                store = OrderStore(self.path)
                try:
                    return store.confirm_booking_cancel("alice", cancel_key)
                finally:
                    store.close()
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: cancel(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM booking_events WHERE booking_id=? AND status='cancelled'", (results[0]["id"],)).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
