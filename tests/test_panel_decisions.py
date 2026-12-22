"""Operator panel decisions: deferred commit, one transition, one notice attempt.

Temporary SQLite files, a substituted clock and a fake channel; no waiting.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from core import panel_decisions
from core.orders import OrderConflict, OrderStore
from core.panel_contract import PanelError, response_errors, utc_iso
from core.panel_decisions import Decisions, actor_id
from core.paradnaya import Operator
from core.paradnaya_catalog import ParadnayaCatalog

CATALOG = Path(__file__).resolve().parents[1] / "data" / "paradnaya.json"
START = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)  # 12:00 in Petersburg
GUEST = "telegram:777:700000001"
PHONE_GUEST = "whatsapp:79990000002"
TELEGRAM_STAFF = 99


class Person:
    def __init__(self, key_id, name, role="operator"):
        self.key_id, self.name, self.role = key_id, name, role


ANNA, BORIS = Person(1, "Анна"), Person(2, "Борис")


class Clock:
    def __init__(self):
        self.value = START

    def __call__(self):
        return self.value

    def forward(self, seconds):
        self.value += timedelta(seconds=seconds)


class Channel:
    """Fake notifier: send(customer_id, text) -> {'status', 'message_id'}."""

    def __init__(self, answer="sent"):
        self.answer, self.sent = answer, []

    def send(self, customer_id, text):
        self.sent.append((customer_id, text))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return {"status": self.answer, "message_id": len(self.sent)}


class Crash(BaseException):
    """The process dies here: not an Exception, so nothing handles it."""


class PanelCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.clock, self.channel = Clock(), Channel()
        self.active = {actor_id(ANNA), actor_id(BORIS)}
        self.catalog = ParadnayaCatalog(CATALOG)
        self.bot = self.store(staff=[TELEGRAM_STAFF])  # what the Telegram thread uses
        self.panel = self.process()

    def store(self, staff=(), clock=None):
        store = OrderStore(self.folder / "paradnaya.sqlite", staff_ids=staff)
        self.addCleanup(store.close)
        clock = clock or self.clock
        store._now = lambda: clock().isoformat(timespec="seconds")
        return store

    def process(self, clock=None, **options):
        """A Decisions of another thread, or of the process after a restart."""
        clock = clock or self.clock
        options.setdefault("staff", lambda: self.active)
        panel = Decisions(self.folder / "operator-panel.sqlite3", self.store(clock=clock), self.channel,
                          now=clock, **options)
        self.addCleanup(panel.close)
        return panel

    def order(self, *drinks, customer=GUEST, pickup=None, notes=""):
        lines = [self.catalog.price_line(*x) for x in drinks or [("D04", 1, ["oat_milk"])]]
        state = self.bot.get_session(customer)
        state.update(cart=lines, notes=notes, requested_pickup_at=pickup and pickup.isoformat())
        state = self.bot.save_session(customer, state)
        total = sum(x["quantity"] * x["unit_price_rub"] for x in lines)
        key = self.bot.prepare_confirmation(customer, state["version"], lines, total, notes)
        return self.bot.create_order(customer, key, state["version"], lines, total, notes)["id"]

    def booking(self, customer=GUEST, guests=2, after=timedelta(hours=7)):
        key = self.bot.prepare_booking(customer, guests, (self.clock() + after).isoformat())
        return self.bot.create_booking(customer, key)["id"]

    def guest_cancels(self, number, customer=GUEST):
        key = self.bot.prepare_customer_cancel(customer, number)
        return self.bot.confirm_customer_cancel(customer, key)

    def status(self, number, customer=GUEST):
        return self.bot.get_order(customer, number)["status"]

    def commits(self, number, table="order_events", column="order_id"):
        return [(x["status"], x["actor_id"]) for x in self.bot.db.execute(
            f"SELECT * FROM {table} WHERE {column}=? ORDER BY id", (number,))]

    def row(self, receipt_id):
        return dict(self.panel._row(receipt_id))

    def ids(self, cards=None):
        return [x["id"] for x in (self.panel.pending() if cards is None else cards)]

    def run_out(self, panel=None, seconds=30):
        self.clock.forward(seconds)
        self.work(panel)

    def work(self, panel=None):
        """What the background threads of the service do, one after another."""
        panel = panel or self.panel
        panel.tick()
        for channel in panel_decisions.CHANNELS:
            while panel.deliver(channel):
                pass

    def refused(self, code, call, *args):
        with self.assertRaises(PanelError) as caught:
            call(*args)
        self.assertEqual(code, caught.exception.code)
        return caught.exception.message

    def crash_at(self, panel, new_state):
        """The process dies just before this state is written."""
        move = panel._move

        def dying(row, old, new, *args, **fields):
            if new == new_state:
                raise Crash()
            return move(row, old, new, *args, **fields)
        with patch.object(panel, "_move", dying), self.assertRaises(Crash):
            self.work(panel)


class Cards(PanelCase):
    def test_order_card_has_human_names_and_contract_shape(self):
        pickup = self.clock() + timedelta(hours=1)
        self.order(("D04", 2, ["oat_milk", "syrup:vanilla"]), ("D02", 1), pickup=pickup, notes="погорячее")
        card = self.panel.pending()[0]
        price = self.catalog.price_line("D04", 2, ["oat_milk", "syrup:vanilla"])["unit_price_rub"]
        self.assertEqual([
            {"name": "Капучино", "details": "овсяный напиток, ванильный сироп", "quantity": 2, "sumRub": 2 * price},
            {"name": "Американо", "details": None, "quantity": 1, "sumRub": 220}], card["items"])
        self.assertEqual(2 * price + 220, card["amount"])
        self.assertEqual(("order_1", "Заказ №1", "tg_700000001", "telegram", "Гость 0001", "погорячее", "pending"),
                         tuple(card[x] for x in ("id", "title", "chatId", "channel", "clientName", "notes", "status")))
        self.assertEqual((utc_iso(pickup), None, None), (card["requestedAt"], card["pickupAt"], card["guests"]))

    def test_booking_card_and_whatsapp_channel(self):
        self.booking(PHONE_GUEST, guests=4)
        card = self.panel.pending()[0]
        self.assertEqual(("booking_1", "Столик №1", "wa_79990000002", "whatsapp", 4, None, None),
                         tuple(card[x] for x in ("id", "title", "chatId", "channel", "guests", "amount", "items")))
        self.assertEqual(utc_iso(START + timedelta(hours=7)), card["requestedAt"])

    def test_everything_shown_matches_the_contract(self):
        self.order()
        self.booking(PHONE_GUEST)
        receipt = self.panel.decide(ANNA, "order_1", "approved")
        self.assertEqual([], response_errors("decide", receipt))
        self.run_out()
        overview = {"autoreplies": True, "counts": dict.fromkeys(("active", "waitingClient", "needsDecision", "errors"), 0),
                    "decisions": self.panel.pending(), "accepted": self.panel.accepted()}
        self.assertEqual([1, 1], [len(overview["decisions"]), len(overview["accepted"])])
        self.assertEqual([], response_errors("getOverview", overview))

    def test_demo_dialogues_are_never_shown(self):
        self.order(customer=GUEST + ":demo:5")
        self.assertEqual([], self.panel.pending())
        self.refused("not_found", self.panel.decide, ANNA, "order_1", "approved")

    def test_overdue_cards_are_marked_and_go_last(self):
        self.booking(after=timedelta(hours=1))
        self.order(pickup=self.clock() + timedelta(hours=2))
        self.order()
        self.clock.forward(3 * 3600)
        self.order()
        self.assertEqual(["Заказ №2", "Заказ №3", "Столик №1 · время прошло", "Заказ №1 · время прошло"],
                         [x["title"] for x in self.panel.pending()])
        self.clock.forward(22 * 3600)
        self.assertIn("Заказ №2 · ждёт больше суток", [x["title"] for x in self.panel.pending()])
        self.assertEqual("order_3", self.ids()[0])

    def test_old_queue_does_not_hide_new_orders(self):
        for _ in range(105):
            self.bot.set_status(TELEGRAM_STAFF, self.order(), "accepted")
        number = self.order()
        self.assertEqual([f"order_{number}"], self.ids())

    def test_accepted_list_is_this_shift_only(self):
        forgotten, waiting = self.order(), self.order(pickup=self.clock() + timedelta(days=3))
        for number in (forgotten, waiting):
            self.bot.set_status(TELEGRAM_STAFF, number, "accepted")
        self.assertEqual(["order_1", "order_2"], self.ids(self.panel.accepted()))
        self.clock.forward(25 * 3600)
        self.assertEqual(["order_2"], self.ids(self.panel.accepted()))


class Deciding(PanelCase):
    def test_nothing_happens_before_the_term_and_once_after(self):
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", "approved")
        self.assertEqual((utc_iso(START + timedelta(seconds=30)), 0, "needs_decision"),
                         (receipt["undoUntil"], receipt["index"], receipt["previousStatus"]))
        self.assertEqual([], self.panel.pending())
        self.run_out(seconds=29.9)
        self.assertEqual(("pending", []), (self.status(1), self.channel.sent))
        self.run_out(seconds=0.1)
        for _ in range(3):
            self.run_out(seconds=1)
        self.assertEqual([("pending", GUEST), ("accepted", "-1001")], self.commits(1))
        self.assertEqual([(GUEST, "Заказ №1 принят кофейней. Ориентир выдачи: 17.12 в 12:15 по Петербургу. "
                                  "Готовность подтверждается отдельно.")], self.channel.sent)
        self.assertEqual(("done", "committed", "sent", "1"),
                         tuple(self.row(receipt["receiptId"])[x] for x in ("state", "outcome", "delivery", "message_id")))
        self.assertEqual("accepted", self.panel.accepted()[0]["status"])

    def test_pickup_time_is_the_one_of_set_status(self):
        self.order(pickup=self.clock() + timedelta(hours=2))
        self.panel.decide(ANNA, "order_1", "approved")
        self.run_out()
        self.assertIn("Ориентир выдачи: 17.12 в 14:00 по Петербургу", self.channel.sent[0][1])
        self.assertEqual(utc_iso(START + timedelta(hours=2)), self.panel.accepted()[0]["pickupAt"])

    def test_order_whose_time_passed_can_be_accepted_with_a_new_time(self):
        self.order(pickup=self.clock() + timedelta(minutes=5))
        self.clock.forward(3600)
        self.assertIn("время прошло", self.panel.pending()[0]["title"])
        self.panel.decide(ANNA, "order_1", "approved")
        self.run_out()
        self.assertIn("Ориентир выдачи: 17.12 в 13:15 по Петербургу", self.channel.sent[0][1])

    def test_repeated_request_gets_the_same_receipt_before_and_after_the_commit(self):
        for number, decision, reason in ((self.order(), "approved", None), (self.order(), "rejected", "no_item")):
            with self.subTest(decision):
                args = (ANNA, f"order_{number}", decision, reason)
                first = self.panel.decide(*args)
                self.assertEqual(first, self.panel.decide(*args))
                self.run_out()
                self.assertEqual(first, self.panel.decide(*args))
                self.assertEqual([], response_errors("decide", first))
                self.run_out()
        self.assertEqual(2, len(self.channel.sent))
        self.assertEqual([2, 2], [len(self.commits(1)), len(self.commits(2))])

    def test_validation(self):
        self.order()
        self.booking()
        self.refused("validation", self.panel.decide, ANNA, "order_0", "approved")
        self.refused("validation", self.panel.decide, ANNA, None, "approved")
        self.refused("validation", self.panel.decide, ANNA, "order_1", "maybe")
        self.refused("validation", self.panel.decide, ANNA, "order_1", "rejected", "lazy")
        self.refused("validation", self.panel.decide, ANNA, "order_1", "approved", "no_time")
        self.refused("validation", self.panel.decide, ANNA, "booking_1", "rejected", "no_item")
        self.refused("not_found", self.panel.decide, ANNA, "order_5", "approved")
        self.refused("forbidden", self.panel.decide, Person(7, "Чужой"), "order_1", "approved")
        self.assertEqual(2, len(self.panel.pending()))

    def test_rejection_frees_nothing_else_and_tells_the_reason(self):
        self.order()
        self.panel.decide(ANNA, "order_1", "rejected", "no_item")
        self.run_out()
        self.assertEqual("cancelled", self.status(1))
        self.assertEqual("Кофейня не смогла принять заказ №1: не всё из него сейчас есть в наличии. "
                         "В заказе было: Капучино (овсяный напиток) × 1. Напишите, чем заменить, — соберём новый заказ.",
                         self.channel.sent[0][1])
        self.assertIn("причина: нет позиции", self.panel.events()[0]["text"])

    def test_booking_is_confirmed_without_a_particular_table(self):
        self.booking()
        self.panel.decide(ANNA, "booking_1", "approved")
        self.run_out()
        self.assertEqual([("pending", GUEST), ("accepted", "-1001")], self.commits(1, "booking_events", "booking_id"))
        self.assertEqual("Заявка на столик №1 подтверждена кофейней: 2 гостя, 17.12 в 19:00 по Петербургу. "
                         "Адрес: Санкт-Петербург, наб. канала Грибоедова, 106.", self.channel.sent[0][1])
        self.assertEqual("booking_1", self.panel.accepted()[0]["id"])


class TwoBaristas(PanelCase):
    def together(self, *calls):
        """Really concurrent: own connections, common start."""
        barrier, results = threading.Barrier(len(calls)), [None] * len(calls)

        def work(index, actor, decision):
            store = OrderStore(self.folder / "paradnaya.sqlite")
            panel = Decisions(self.folder / "operator-panel.sqlite3", store, staff=lambda: self.active, now=self.clock)
            try:
                barrier.wait()
                results[index] = panel.decide(actor, "order_1", decision)["receiptId"]
            except PanelError as error:
                results[index] = error
            finally:
                panel.close()
                store.close()
        threads = [threading.Thread(target=work, args=(i, *call)) for i, call in enumerate(calls)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        return results

    def test_same_decision_at_once_is_one_decision(self):
        self.order()
        first, second = self.together((ANNA, "approved"), (BORIS, "approved"))
        self.assertIsInstance(first, str)
        self.assertEqual(first, second)
        self.run_out()
        self.assertEqual((2, 1), (len(self.commits(1)), len(self.channel.sent)))

    def test_opposite_decisions_at_once_first_wins(self):
        self.order()
        results = self.together((ANNA, "approved"), (BORIS, "rejected"))
        errors = [x for x in results if isinstance(x, PanelError)]
        self.assertEqual(["conflict"], [x.code for x in errors])
        self.run_out()
        expected = "accepted" if isinstance(results[0], str) else "cancelled"
        self.assertEqual(expected, self.status(1))
        self.assertEqual((2, 1), (len(self.commits(1)), len(self.channel.sent)))

    def test_second_barista_sees_who_pressed_and_may_undo(self):
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", "approved")
        self.assertIn("«Принять» (Анна)", self.refused("conflict", self.panel.decide, BORIS, "order_1", "rejected"))
        self.refused("conflict", self.panel.decide, BORIS, "order_1", "rejected", "no_time")
        self.assertEqual("pending", self.panel.undo(BORIS, receipt["receiptId"])["status"])
        self.panel.decide(BORIS, "order_1", "rejected")
        self.run_out()
        self.assertEqual([("pending", GUEST), ("cancelled", "-1002")], self.commits(1))

    def test_different_reason_is_a_different_decision(self):
        self.order()
        self.panel.decide(ANNA, "order_1", "rejected", "no_item")
        self.refused("conflict", self.panel.decide, BORIS, "order_1", "rejected", "no_time")

    def test_decision_after_the_commit_is_refused_with_the_fact(self):
        self.order()
        self.panel.decide(ANNA, "order_1", "approved")
        self.run_out()
        self.assertEqual("Заказ №1 уже принят", self.refused("conflict", self.panel.decide, BORIS, "order_1", "rejected"))


class Undoing(PanelCase):
    def test_undo_returns_the_card_to_its_place_and_is_repeatable(self):
        for _ in range(3):
            self.order()
        receipt = self.panel.decide(ANNA, "order_2", "approved")
        self.assertEqual(1, receipt["index"])
        self.assertEqual(["order_1", "order_3"], self.ids())
        self.clock.forward(29.9)
        for _ in range(2):
            self.panel.undo(ANNA, receipt["receiptId"])
        self.run_out()
        self.assertEqual(["order_1", "order_2", "order_3"], self.ids())
        self.assertEqual((1, []), (len(self.commits(2)), self.channel.sent))

    def test_undo_at_the_term_is_too_late_even_before_the_tick(self):
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", "approved")["receiptId"]
        self.clock.forward(30)
        self.refused("too_late", self.panel.undo, ANNA, receipt)
        self.work()
        self.refused("too_late", self.panel.undo, ANNA, receipt)
        self.assertEqual("accepted", self.status(1))
        self.refused("not_found", self.panel.undo, ANNA, "0" * 32)

    def test_undo_with_an_earlier_clock_after_the_tick_claimed_is_too_late(self):
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", "approved")["receiptId"]
        slow = Clock()
        slow.value = self.clock() + timedelta(seconds=29.999)
        self.run_out()
        self.refused("too_late", self.process(clock=slow).undo, ANNA, receipt)
        self.assertEqual("done", self.row(receipt)["state"])

    def test_last_moment_undo_against_a_tick_has_exactly_one_winner(self):
        """The HTTP thread still reads 29.999 s while the tick reads 30.000 s."""
        for round_number in range(1, 13):
            number = self.order()
            receipt = self.panel.decide(ANNA, f"order_{number}", "approved")["receiptId"]
            early, late = Clock(), Clock()
            early.value, late.value = self.clock() + timedelta(seconds=29.999), self.clock() + timedelta(seconds=30)
            barrier, undone, sent_before = threading.Barrier(2), [], len(self.channel.sent)

            def in_thread(clock, action):
                store = OrderStore(self.folder / "paradnaya.sqlite")
                store._now = lambda: clock().isoformat(timespec="seconds")
                panel = Decisions(self.folder / "operator-panel.sqlite3", store, self.channel,
                                  staff=lambda: self.active, now=clock)
                try:
                    barrier.wait()
                    action(panel)
                finally:
                    panel.close()
                    store.close()

            def undo(panel):
                try:
                    panel.undo(ANNA, receipt)
                    undone.append(True)
                except PanelError as error:
                    undone.append(error.code)
            threads = [threading.Thread(target=in_thread, args=x) for x in ((early, undo), (late, Decisions.tick))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            self.work()
            sent = len(self.channel.sent) - sent_before
            self.assertIn((undone[0], self.status(number), sent),
                          [(True, "pending", 0), ("too_late", "accepted", 1)], round_number)


class ChangedMeanwhile(PanelCase):
    def test_guest_cancelled_within_the_term(self):
        for number, decision in ((self.order(), "approved"), (self.order(), "rejected")):
            with self.subTest(decision):
                receipt = self.panel.decide(ANNA, f"order_{number}", decision)["receiptId"]
                self.clock.forward(10)
                self.guest_cancels(number)
                self.run_out()
                self.assertEqual([("pending", GUEST), ("cancelled", GUEST)], self.commits(number))
                self.assertEqual(("closed", None), (self.row(receipt)["state"], self.row(receipt)["delivery"]))
                self.assertIn("гость уже отменил заказ", self.panel.events()[0]["text"])
                self.assertNotIn(f"order_{number}", self.ids())
                self.refused("too_late", self.panel.undo, ANNA, receipt)
        self.assertEqual([], self.channel.sent)

    def test_guest_cancelled_between_commit_and_notice(self):
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", "approved")["receiptId"]
        with patch.object(self.panel, "_notify", side_effect=sqlite3.OperationalError("locked")):
            self.run_out()
        self.guest_cancels(1)
        self.run_out(seconds=1)
        self.assertEqual(([], "skipped"), (self.channel.sent, self.row(receipt)["delivery"]))

    def test_staff_accepted_in_telegram_same_decision_tells_the_guest_once(self):
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", "approved")["receiptId"]
        self.bot.set_status(TELEGRAM_STAFF, 1, "accepted")
        self.run_out()
        self.assertEqual([("pending", GUEST), ("accepted", "99")], self.commits(1))
        self.assertEqual((1, "already"), (len(self.channel.sent), self.row(receipt)["outcome"]))

    def test_staff_accepted_in_telegram_panel_rejection_is_not_applied(self):
        """accepted -> cancelled is legal for the store, but nobody decided that."""
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", "rejected", "no_time")["receiptId"]
        self.bot.set_status(TELEGRAM_STAFF, 1, "accepted")
        self.run_out()
        self.assertEqual(("accepted", [], "changed"), (self.status(1), self.channel.sent, self.row(receipt)["outcome"]))
        self.assertIn("уже принят, решение из панели не применено", self.panel.events()[0]["text"])

    def test_staff_accepts_between_the_check_and_the_commit_of_a_rejection(self):
        """The narrowest window: the panel has just read «pending»."""
        operator = Operator(CATALOG, self.folder / "paradnaya.sqlite", llm=False, staff_ids=[TELEGRAM_STAFF])
        self.addCleanup(operator.close)
        operator.store._now = self.bot._now
        staff_commands = {
            "order": lambda: operator.handle(f"telegram:777:{TELEGRAM_STAFF}", "/staff 1 accepted"),
            "booking": lambda: self.bot.set_booking_status(TELEGRAM_STAFF, 1, "accepted")}
        self.order()
        self.booking()
        for kind, method in (("order", "set_status"), ("booking", "set_booking_status")):
            with self.subTest(kind):
                receipt = self.panel.decide(ANNA, f"{kind}_1", "rejected", "no_time")["receiptId"]
                real = getattr(self.panel.store, method)

                def late(*args, **options):
                    staff_commands[kind]()
                    return real(*args, **options)
                with patch.object(self.panel.store, method, late):
                    self.run_out()
                self.assertEqual([("pending", GUEST), ("accepted", "99")],
                                 self.commits(1, f"{kind}_events", f"{kind}_id"))
                self.assertEqual(("closed", "changed", None),
                                 tuple(self.row(receipt)[x] for x in ("state", "outcome", "delivery")))
                self.assertIn(", решение из панели не применено", self.panel.events()[0]["text"])
        self.assertEqual([], self.channel.sent)
        self.assertEqual({"order_1", "booking_1"}, set(self.ids(self.panel.accepted())))

    def test_rejection_and_staff_acceptance_at_once_have_one_winner(self):
        for round_number in range(1, 13):
            number = self.order()
            self.panel.decide(ANNA, f"order_{number}", "rejected")
            self.clock.forward(30)
            barrier, refused, sent_before = threading.Barrier(2), [], len(self.channel.sent)

            def staff():
                store = OrderStore(self.folder / "paradnaya.sqlite", staff_ids=[TELEGRAM_STAFF])
                store._now = lambda: self.clock().isoformat(timespec="seconds")
                try:
                    barrier.wait()
                    store.set_status(TELEGRAM_STAFF, number, "accepted")
                except OrderConflict:
                    refused.append(True)
                finally:
                    store.close()
            thread = threading.Thread(target=staff)
            thread.start()
            barrier.wait()
            self.work()
            thread.join(30)
            self.assertIn((self.commits(number)[1:], bool(refused), len(self.channel.sent) - sent_before),
                          [([("cancelled", "-1001")], True, 1), ([("accepted", "99")], False, 0)], round_number)

    def test_store_expected_is_optional_and_changes_nothing_when_refused(self):
        self.order()
        self.booking()
        for set_status in (self.bot.set_status, self.bot.set_booking_status):
            set_status(TELEGRAM_STAFF, 1, "accepted", expected="pending")
            with self.assertRaises(OrderConflict):
                set_status(TELEGRAM_STAFF, 1, "cancelled", expected="pending")
            self.assertEqual("accepted", set_status(TELEGRAM_STAFF, 1, "accepted", expected="pending")["status"])
            self.assertEqual("cancelled", set_status(TELEGRAM_STAFF, 1, "cancelled")["status"])
        self.assertEqual(["pending", "accepted", "cancelled"], [x[0] for x in self.commits(1)])

    def test_staff_rejected_in_telegram_panel_acceptance_is_not_applied(self):
        self.order()
        self.panel.decide(ANNA, "order_1", "approved")
        self.bot.set_status(TELEGRAM_STAFF, 1, "cancelled")
        self.run_out()
        self.assertEqual(("cancelled", []), (self.status(1), self.channel.sent))
        self.assertIn("уже отклонён кофейней", self.panel.events()[0]["text"])

    def test_real_staff_command_of_the_bot(self):
        self.order()
        self.panel.decide(ANNA, "order_1", "approved")
        operator = Operator(CATALOG, self.folder / "paradnaya.sqlite", llm=False, staff_ids=[TELEGRAM_STAFF])
        self.addCleanup(operator.close)
        operator.store._now = self.bot._now
        operator.store.set_status(TELEGRAM_STAFF, 1, "accepted")
        self.assertIn("Готовится", operator.handle(f"telegram:777:{TELEGRAM_STAFF}", "/staff 1 preparing")["text"])
        self.run_out()
        self.assertEqual(("preparing", 1), (self.status(1), len(self.channel.sent)))

    def test_revoked_key_does_not_execute_and_the_card_comes_back(self):
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", "approved")["receiptId"]
        self.active.discard(actor_id(ANNA))
        self.refused("forbidden", self.panel.undo, ANNA, receipt)
        self.run_out()
        self.assertEqual(("pending", [], "key_revoked"), (self.status(1), self.channel.sent, self.row(receipt)["outcome"]))
        self.assertEqual(["order_1"], self.ids())
        self.assertEqual("error", self.panel.events()[0]["kind"])
        self.panel.decide(BORIS, "order_1", "approved")
        self.run_out()
        self.assertEqual("accepted", self.status(1))

    def test_past_booking_can_only_be_rejected(self):
        self.booking(after=timedelta(hours=1))
        self.clock.forward(2 * 3600)
        self.assertEqual("Столик №1 · время прошло", self.panel.pending()[0]["title"])
        self.refused("conflict", self.panel.decide, ANNA, "booking_1", "approved")
        self.panel.decide(ANNA, "booking_1", "rejected", "no_time")
        self.run_out()
        self.assertIn("это время уже прошло", self.channel.sent[0][1])

    def test_booking_accepted_seconds_before_its_time(self):
        self.booking(after=timedelta(seconds=10))
        self.panel.decide(ANNA, "booking_1", "approved")
        self.run_out()
        self.assertEqual(1, len(self.channel.sent))

    def test_booking_time_passed_during_an_outage(self):
        self.booking(after=timedelta(minutes=30))
        self.panel.decide(ANNA, "booking_1", "approved")
        self.run_out(self.process(), seconds=3600)
        self.assertEqual(("pending", []), (self.bot.get_booking(GUEST, 1)["status"], self.channel.sent))
        self.assertEqual(["booking_1"], self.ids())

    def test_cleaning_up_yesterdays_tables_does_not_message_guests(self):
        self.booking(after=timedelta(hours=1))
        self.clock.forward(26 * 3600)
        self.work()
        self.assertEqual(["booking_1"], self.ids())  # the one-day rule is about orders only
        receipt = self.panel.decide(ANNA, "booking_1", "rejected")["receiptId"]
        self.run_out()
        self.assertEqual(("cancelled", [], "skipped"),
                         (self.bot.get_booking(GUEST, 1)["status"], self.channel.sent, self.row(receipt)["delivery"]))
        self.assertIn("гостю не писали", self.panel.events()[0]["text"])


class Unanswered(PanelCase):
    """The owner's rule of 16.12.2026: no answer for a day means a rejection with a message."""
    DAY = 24 * 3600
    TEXT = "Кофейня не успела подтвердить заказ №{}. Если он ещё нужен, напишите — соберём заново."

    def told(self, *numbers, customer=GUEST):
        return [(customer, self.TEXT.format(number)) for number in numbers]

    def test_rejected_after_a_day_once_and_the_guest_is_told(self):
        self.order()
        self.run_out(seconds=self.DAY)
        self.assertEqual(("pending", []), (self.status(1), self.channel.sent))
        for _ in range(3):
            self.run_out(seconds=1)
        self.assertEqual([("pending", GUEST), ("cancelled", "-1000")], self.commits(1))
        self.assertEqual(self.told(1), self.channel.sent)
        self.assertEqual([], self.panel.pending())
        self.assertEqual("Заказ №1 отклонён (автоматически), причина: кофейня не ответила за сутки",
                         self.panel.events()[0]["text"])
        self.work(self.process())
        self.assertEqual(1, len(self.channel.sent))

    def test_counted_from_the_order_not_from_the_wanted_time(self):
        self.order(pickup=self.clock() + timedelta(minutes=30))
        self.order(pickup=self.clock() + timedelta(days=3))
        self.run_out(seconds=self.DAY - 60)
        self.assertEqual([], self.channel.sent)
        self.run_out(seconds=120)
        self.assertEqual(self.told(1, 2), self.channel.sent)

    def test_whatsapp_guest_and_demo_order(self):
        self.order(customer=PHONE_GUEST)
        self.order(customer=GUEST + ":demo:5")
        self.run_out(seconds=self.DAY + 1)
        self.assertEqual(self.told(1, customer=PHONE_GUEST), self.channel.sent)
        self.assertEqual("pending", self.status(2, GUEST + ":demo:5"))

    def test_answered_orders_are_left_alone(self):
        for _ in range(4):
            self.order()
        for number, status in ((1, "accepted"), (2, "accepted"), (2, "ready"), (3, "cancelled")):
            self.bot.set_status(TELEGRAM_STAFF, number, status)
        self.guest_cancels(4)
        before = [self.commits(number) for number in range(1, 5)]
        self.run_out(seconds=2 * self.DAY)
        self.assertEqual((before, []), ([self.commits(number) for number in range(1, 5)], self.channel.sent))

    def test_barista_who_pressed_in_time_wins_and_an_undone_press_does_not(self):
        for _ in range(3):
            self.order()
        self.clock.forward(self.DAY - 10)
        self.panel.decide(ANNA, "order_1", "approved")
        self.panel.decide(ANNA, "order_2", "rejected", "no_item")
        undone = self.panel.decide(ANNA, "order_3", "approved")["receiptId"]
        self.run_out(seconds=15)
        self.assertEqual(["pending"] * 3, [self.status(x) for x in (1, 2, 3)])
        self.panel.undo(ANNA, undone)
        self.run_out(seconds=15)
        self.assertEqual(["accepted", "cancelled", "cancelled"], [self.status(x) for x in (1, 2, 3)])
        texts = sorted(text for _, text in self.channel.sent)
        self.assertEqual(3, len(texts))
        self.assertIn("Заказ №1 принят", texts[0])
        self.assertIn("заказ №2: не всё из него", texts[1])
        self.assertEqual(self.TEXT.format(3), texts[2])

    def test_works_without_any_key_and_gives_nobody_staff_rights(self):
        self.order()
        self.active.clear()
        self.run_out(seconds=self.DAY + 1)
        self.assertEqual(self.told(1), self.channel.sent)
        self.assertNotIn(panel_decisions.AUTO_ACTOR, self.panel.store.staff_ids)
        self.order()
        with self.assertRaises(PermissionError):
            self.panel.store.set_status(panel_decisions.AUTO_ACTOR, 2, "accepted")
        self.refused("forbidden", self.panel.decide, Person(0, "Сервер", "admin"), "order_2", "approved")

    def test_barista_can_not_name_this_reason(self):
        self.order()
        self.refused("validation", self.panel.decide, ANNA, "order_1", "rejected", panel_decisions.TIMEOUT)

    def test_guest_cancels_between_the_check_and_the_commit(self):
        self.order()
        self.clock.forward(self.DAY + 1)
        transition = self.panel._transition

        def late(*args, **options):
            self.bot.db.execute("UPDATE cafe_orders SET status='cancelled' WHERE id=1")
            self.bot.db.execute("INSERT INTO order_events(order_id,actor_id,previous_status,status,created_at) "
                                "VALUES(1,?,'pending','cancelled',?)", (GUEST, self.clock().isoformat(timespec="seconds")))
            return transition(*args, **options)
        with patch.object(self.panel, "_transition", late):
            self.work()
        self.assertEqual([], self.channel.sent)
        self.assertIn("гость уже отменил", self.panel.events()[0]["text"])

    def test_crash_at_each_step_never_tells_twice(self):
        self.order()
        self.clock.forward(self.DAY + 1)
        self.crash_at(self.panel, "notifying")
        self.assertEqual(("cancelled", []), (self.status(1), self.channel.sent))
        after = self.process()
        self.work(after)
        self.work(after)
        self.assertEqual(([("pending", GUEST), ("cancelled", "-1000")], self.told(1)), (self.commits(1), self.channel.sent))

    def test_busy_database_is_retried_and_an_error_is_not(self):
        self.order()
        self.order()
        self.clock.forward(self.DAY + 1)
        with patch.object(self.panel.store, "set_status", side_effect=sqlite3.OperationalError("database is locked")):
            self.work()
        self.assertEqual(["pending"] * 2, [self.status(x) for x in (1, 2)])
        real = self.panel.store.set_status

        def broken(actor, number, *args, **options):
            if number == 1:
                raise KeyError("lines")
            return real(actor, number, *args, **options)
        with patch.object(self.panel.store, "set_status", broken):
            for _ in range(3):
                self.work()
        self.assertEqual((self.told(2), ["order_1"]), (self.channel.sent, self.ids()))
        self.assertEqual(1, sum("внутренняя ошибка" in x["text"] for x in self.panel.events()))

    def test_text_is_the_owners_and_can_not_be_agreed_with(self):
        order = self.bot.get_order(GUEST, self.order())
        text = panel_decisions.notice_text("order", "reject", order, panel_decisions.TIMEOUT, now=self.clock())
        self.assertEqual(self.TEXT.format(1), text)
        self.assertNotIn("?", text)


class Restarts(PanelCase):
    def decided(self, decision="approved"):
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", decision)["receiptId"]
        self.clock.forward(30)
        return receipt

    def test_intent_survives_a_restart(self):
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", "approved")["receiptId"]
        self.panel.close()
        self.panel = self.process()
        self.assertEqual([], self.panel.pending())
        self.clock.forward(10)
        self.panel.undo(ANNA, receipt)
        self.panel.decide(ANNA, "order_1", "approved")
        self.panel.close()
        self.panel = self.process()
        self.run_out()
        self.assertEqual((2, 1), (len(self.commits(1)), len(self.channel.sent)))

    def test_crash_after_set_status_before_the_intent_knows(self):
        for decision, status in (("approved", "accepted"), ("rejected", "cancelled")):
            with self.subTest(decision):
                number = self.order()
                receipt = self.panel.decide(ANNA, f"order_{number}", decision)["receiptId"]
                self.clock.forward(30)
                before = len(self.channel.sent)
                self.crash_at(self.panel, "notifying")
                self.assertEqual((status, "executing", before),
                                 (self.status(number), self.row(receipt)["state"], len(self.channel.sent)))
                self.active.discard(actor_id(ANNA))  # already committed: the guest must still be told
                self.work(self.process())
                self.assertEqual([("pending", GUEST), (status, "-1001")], self.commits(number))
                self.assertEqual((before + 1, "committed"), (len(self.channel.sent), self.row(receipt)["outcome"]))
                self.active.add(actor_id(ANNA))

    def test_crash_after_commit_before_the_notice(self):
        receipt = self.decided()
        self.crash_at(self.panel, "sending")
        self.assertEqual(("accepted", []), (self.status(1), self.channel.sent))
        self.work(self.process())
        self.work(self.process())
        self.assertEqual((2, 1, "sent"), (len(self.commits(1)), len(self.channel.sent), self.row(receipt)["delivery"]))

    def test_crash_after_sending_before_the_record_is_unknown_and_not_repeated(self):
        receipt = self.decided()
        with patch.object(self.panel, "_finish_sending", side_effect=Crash), self.assertRaises(Crash):
            self.work()
        self.assertEqual((1, "sending"), (len(self.channel.sent), self.row(receipt)["state"]))
        restarted = self.process()
        self.work(restarted)
        self.work(restarted)
        self.assertEqual((1, "unknown"), (len(self.channel.sent), self.row(receipt)["delivery"]))
        self.assertIn("неизвестно, дошло ли", self.panel.events()[0]["text"])

    def test_late_notice_after_an_outage_is_left_to_the_barista(self):
        receipt = self.decided()
        self.crash_at(self.panel, "notifying")
        self.run_out(self.process(), seconds=3600)
        self.assertEqual(([], "skipped"), (self.channel.sent, self.row(receipt)["delivery"]))
        self.assertEqual("error", self.panel.events()[0]["kind"])

    def test_unknown_and_failed_outcomes_are_not_repeated(self):
        cases = (("unknown", "unknown"), (OSError("timeout"), "unknown"), ("strange", "unknown"), ("failed", "failed"))
        for count, (answer, delivery) in enumerate(cases, 1):
            with self.subTest(answer=answer):
                self.channel.answer = answer
                number = self.order()
                receipt = self.panel.decide(ANNA, f"order_{number}", "approved")["receiptId"]
                self.run_out()
                self.run_out()
                self.assertEqual((count, delivery, "accepted"),
                                 (len(self.channel.sent), self.row(receipt)["delivery"], self.status(number)))
                self.assertEqual("error", self.panel.events()[0]["kind"])

    def test_busy_database_is_retried(self):
        self.decided()
        with patch.object(self.panel.store, "set_status", side_effect=sqlite3.OperationalError("database is locked")):
            self.work()
        self.assertEqual("pending", self.status(1))
        self.assertEqual([], self.panel.pending())
        self.work()
        self.assertEqual(("accepted", 1), (self.status(1), len(self.channel.sent)))

    def test_one_broken_card_does_not_stop_the_others(self):
        self.order()
        self.order()
        for number in (1, 2):
            self.panel.decide(ANNA, f"order_{number}", "approved")
        real = panel_decisions.notice_text

        def broken(kind, action, item, *args, **options):
            if item["id"] == 1:
                raise KeyError("name")
            return real(kind, action, item, *args, **options)
        with patch.object(panel_decisions, "notice_text", broken):
            self.run_out()
        self.assertEqual(1, len(self.channel.sent))
        self.assertIn("Заказ №2", self.channel.sent[0][1])
        self.assertIn("Заказ №1: внутренняя ошибка", "".join(x["text"] for x in self.panel.events()))


class Hanging(Channel):
    """WhatsApp does not answer until released; Telegram does."""

    def __init__(self):
        super().__init__()
        self.reached, self.release = threading.Event(), threading.Event()

    def send(self, customer_id, text):
        if customer_id == PHONE_GUEST:
            self.reached.set()
            if not self.release.wait(30):
                raise AssertionError("never released")
        return super().send(customer_id, text)


class Channels(PanelCase):
    def in_thread(self, action):
        """Runs action(panel) with connections of its own thread."""
        def run():
            store = OrderStore(self.folder / "paradnaya.sqlite")
            store._now = lambda: self.clock().isoformat(timespec="seconds")
            panel = Decisions(self.folder / "operator-panel.sqlite3", store, self.channel,
                              staff=lambda: self.active, now=self.clock)
            try:
                action(panel)
            finally:
                panel.close()
                store.close()
        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 30)
        return thread

    def hang(self):
        """order_1 of WhatsApp is accepted and its notice hangs in the network."""
        self.channel = Hanging()
        self.addCleanup(self.channel.release.set)
        self.panel = self.process()
        self.order(customer=PHONE_GUEST)
        receipt = self.panel.decide(ANNA, "order_1", "approved")["receiptId"]
        self.clock.forward(30)
        self.panel.tick()
        thread = self.in_thread(lambda panel: panel.deliver("whatsapp"))
        self.assertTrue(self.channel.reached.wait(30))
        self.assertEqual("sending", self.row(receipt)["state"])
        return receipt, thread

    def notices(self):
        return [(customer, text.split(".")[0].split(":")[0]) for customer, text in self.channel.sent]

    def test_hung_whatsapp_delays_neither_decisions_nor_telegram(self):
        receipt, thread = self.hang()
        telegram, whatsapp = self.order(), self.order(customer=PHONE_GUEST)
        undone = self.panel.decide(ANNA, f"order_{telegram}", "rejected")["receiptId"]
        self.panel.undo(BORIS, undone)
        self.panel.decide(ANNA, f"order_{telegram}", "approved")
        self.panel.decide(ANNA, f"order_{whatsapp}", "approved")
        self.clock.forward(30)
        self.panel.tick()
        self.assertEqual(["accepted", "accepted"], [self.status(telegram), self.status(whatsapp, PHONE_GUEST)])
        self.assertTrue(self.panel.deliver("telegram"))
        self.assertEqual([(GUEST, f"Заказ №{telegram} принят кофейней")], self.notices())
        self.assertEqual("ready", self.panel.ready(ANNA, "order_1")["status"])
        self.assertFalse(self.panel.deliver("whatsapp"))
        # No transaction is open anywhere: a writer that refuses to wait gets in.
        for name in ("operator-panel.sqlite3", "paradnaya.sqlite"):
            db = sqlite3.connect(self.folder / name, timeout=0, isolation_level=None)
            db.execute("BEGIN IMMEDIATE")
            db.execute("ROLLBACK")
            db.close()
        self.assertEqual("sending", self.row(receipt)["state"])
        self.channel.release.set()
        thread.join(30)
        self.work()
        self.assertEqual([(GUEST, f"Заказ №{telegram} принят кофейней"), (PHONE_GUEST, "Заказ №1 принят кофейней"),
                          (PHONE_GUEST, f"Заказ №{whatsapp} принят кофейней"), (PHONE_GUEST, "Заказ №1 готов к выдаче")],
                         self.notices())
        self.assertEqual("sent", self.row(receipt)["delivery"])

    def test_notices_stuck_behind_a_hung_one_expire_but_decisions_stand(self):
        _, thread = self.hang()
        number = self.order(customer=PHONE_GUEST)
        receipt = self.panel.decide(ANNA, f"order_{number}", "approved")["receiptId"]
        self.clock.forward(30)
        self.panel.tick()
        self.clock.forward(16 * 60)
        self.channel.release.set()
        thread.join(30)
        self.work()
        self.assertEqual([(PHONE_GUEST, "Заказ №1 принят кофейней")], self.notices())
        self.assertEqual(("accepted", "skipped"), (self.status(number, PHONE_GUEST), self.row(receipt)["delivery"]))
        self.assertIn("напишите гостю сами", self.panel.events()[0]["text"])

    def test_tick_and_ready_never_touch_the_network(self):
        self.channel.answer = Crash()
        self.order()
        self.panel.decide(ANNA, "order_1", "approved")
        self.clock.forward(30)
        self.panel.tick()
        self.panel.ready(ANNA, "order_1")
        self.panel.tick()
        self.assertEqual(("ready", []), (self.status(1), self.channel.sent))

    def test_parallel_deliveries_of_a_channel_send_each_notice_once(self):
        numbers = [self.order() for _ in range(12)]
        for number in numbers:
            self.panel.decide(ANNA, f"order_{number}", "approved")
        self.clock.forward(30)
        self.panel.tick()
        barrier = threading.Barrier(4)

        def drain(panel):
            barrier.wait()
            for _ in range(200):
                panel.deliver("telegram")
        for thread in [self.in_thread(drain) for _ in range(4)]:
            thread.join(60)
        self.assertEqual([f"Заказ №{x} принят кофейней" for x in numbers], [x[1] for x in self.notices()])
        self.assertEqual({"sent"}, {x[0] for x in self.panel.db.execute("SELECT delivery FROM panel_decisions")})

    def test_one_guest_reads_the_facts_in_their_order(self):
        """order_2 was decided later but committed earlier."""
        self.order()
        self.bot.set_status(TELEGRAM_STAFF, self.order(), "accepted")
        self.panel.decide(ANNA, "order_1", "approved")
        self.clock.forward(10)
        self.panel.ready(ANNA, "order_2")
        self.clock.forward(20)
        self.work()
        self.assertEqual(["Заказ №2 готов к выдаче", "Заказ №1 принят кофейней"], [x[1] for x in self.notices()])

    def test_crash_in_the_middle_of_sending(self):
        """The first of two notices was leaving when the process died."""
        self.order()
        self.order()
        self.order(customer=PHONE_GUEST)
        receipts = [self.panel.decide(ANNA, f"order_{x}", "approved")["receiptId"] for x in (1, 2, 3)]
        self.clock.forward(30)
        self.panel.tick()
        self.channel.answer = Crash()
        with self.assertRaises(Crash):
            self.panel.deliver("telegram")
        self.channel.answer = "sent"
        restarted = self.process()
        self.assertTrue(restarted.deliver("whatsapp"))
        self.assertEqual("sending", self.row(receipts[0])["state"])  # not the business of another channel
        self.assertTrue(restarted.deliver("telegram"))
        self.assertFalse(restarted.deliver("telegram"))
        self.assertEqual(["unknown", "sent", "sent"], [self.row(x)["delivery"] for x in receipts])
        self.assertEqual(["Заказ №1 принят кофейней", "Заказ №3 принят кофейней", "Заказ №2 принят кофейней"],
                         [x[1] for x in self.notices()])

    def test_failed_step_never_closes_a_row_another_thread_has_taken_further(self):
        self.order()
        receipt = self.panel.decide(ANNA, "order_1", "approved")["receiptId"]
        self.clock.forward(30)
        real = panel_decisions.notice_text

        def overtaken(*args, **options):
            with patch.object(panel_decisions, "notice_text", real):
                self.process().tick()
            raise KeyError("name")
        with patch.object(panel_decisions, "notice_text", overtaken):
            self.panel.tick()
        self.assertEqual("notifying", self.row(receipt)["state"])
        self.work()
        self.assertEqual(1, len(self.channel.sent))

    def test_unknown_channel_and_a_panel_without_notifier(self):
        with self.assertRaises(ValueError):
            self.panel.deliver("email")
        self.order()
        self.panel.decide(ANNA, "order_1", "approved")
        self.clock.forward(30)
        self.panel.notifier = None
        self.work()
        self.assertEqual("notifying", self.panel.db.execute("SELECT state FROM panel_decisions").fetchone()[0])


class ReadyAndIssued(PanelCase):
    def accepted_order(self):
        number = self.order()
        self.bot.set_status(TELEGRAM_STAFF, number, "accepted")
        return f"order_{number}"

    def test_ready_then_issued(self):
        card = self.accepted_order()
        self.assertEqual("ready", self.panel.ready(ANNA, card)["status"])
        self.assertEqual("ready", self.status(1))
        self.panel.ready(BORIS, card)
        self.work()
        self.panel.ready(ANNA, card)
        self.work()
        self.assertEqual([(GUEST, "Заказ №1 готов к выдаче: Капучино (овсяный напиток) × 1. "
                                  "Адрес: Санкт-Петербург, наб. канала Грибоедова, 106.")], self.channel.sent)
        for _ in range(2):
            self.assertEqual("issued", self.panel.issued(ANNA, card)["status"])
        self.work()
        self.assertEqual(["pending", "accepted", "ready", "issued"], [x[0] for x in self.commits(1)])
        self.assertEqual((1, []), (len(self.channel.sent), self.panel.accepted()))

    def test_ready_is_not_undoable_and_needs_acceptance(self):
        self.order()
        self.assertEqual("Заказ №1 ещё не принят", self.refused("conflict", self.panel.ready, ANNA, "order_1"))
        self.panel.decide(ANNA, "order_1", "approved")
        self.refused("conflict", self.panel.ready, ANNA, "order_1")
        self.run_out()
        self.panel.ready(ANNA, "order_1")
        receipt = self.panel.db.execute("SELECT receipt_id FROM panel_decisions WHERE action='ready'").fetchone()[0]
        self.refused("not_found", self.panel.undo, ANNA, receipt)

    def test_ready_pressed_before_the_acceptance_notice_left(self):
        self.order()
        self.panel.decide(ANNA, "order_1", "approved")
        with patch.object(self.panel, "_notify", side_effect=sqlite3.OperationalError("locked")):
            self.run_out()
        self.panel.ready(ANNA, "order_1")
        self.work()
        self.assertEqual(1, len(self.channel.sent))
        self.assertIn("готов к выдаче", self.channel.sent[0][1])

    def test_crash_inside_ready_is_finished_by_the_tick(self):
        card = self.accepted_order()
        with patch.object(self.panel.store, "set_status", side_effect=Crash), self.assertRaises(Crash):
            self.panel.ready(ANNA, card)
        self.work(self.process())
        self.assertEqual(("ready", 1), (self.status(1), len(self.channel.sent)))

    def test_issued_order_is_not_called_ready_afterwards(self):
        card = self.accepted_order()
        self.panel.ready(ANNA, card)
        self.panel.issued(ANNA, card)
        self.work()
        self.assertEqual([], self.channel.sent)

    def test_issued_needs_ready_and_finishes_a_table(self):
        card = self.accepted_order()
        self.refused("conflict", self.panel.issued, ANNA, card)
        self.booking()
        self.refused("validation", self.panel.ready, ANNA, "booking_1")
        self.refused("conflict", self.panel.issued, ANNA, "booking_1")
        self.bot.set_booking_status(TELEGRAM_STAFF, 1, "accepted")
        self.panel.issued(ANNA, "booking_1")
        self.assertEqual("issued", self.bot.get_booking(GUEST, 1)["status"])
        self.assertEqual([], self.channel.sent)


class GuestTexts(PanelCase):
    def every_text(self):
        wanted = self.clock() + timedelta(hours=1)
        plain = self.bot.get_order(GUEST, self.order())
        timed = self.bot.get_order(GUEST, self.order(("D04", 2), ("D02", 1), pickup=wanted))
        table = self.bot.get_booking(GUEST, self.booking(after=timedelta(hours=1)))
        accepted = self.bot.set_status(TELEGRAM_STAFF, plain["id"], "accepted")
        later = self.clock() + timedelta(hours=2)
        yield panel_decisions.notice_text("order", "accept", accepted, now=self.clock())
        yield panel_decisions.notice_text("order", "ready", timed, now=self.clock())
        yield panel_decisions.notice_text("booking", "accept", table, now=self.clock())
        for now in (self.clock(), later):
            for reason in panel_decisions.REASONS:
                for order in (plain, timed):
                    yield panel_decisions.notice_text("order", "reject", order, reason, now=now)
                if reason != "no_item":
                    yield panel_decisions.notice_text("booking", "reject", table, reason, now=now)

    def test_texts_are_short_statements_and_never_a_question(self):
        for text in self.every_text():
            with self.subTest(text):
                self.assertNotIn("?", text)
                self.assertLess(len(text), 300)
                self.assertNotRegex(text.casefold(), r"извин|к сожалению|гарант|оплат|брон")
                self.assertNotRegex(text, r"D\d\d|oat_milk|syrup|None|\+00:00")

    def test_notice_itself_touches_no_consent_of_the_guest(self):
        """Regression cases."""
        self.order()
        state = self.bot.get_session(GUEST)
        state["cart"] = [self.catalog.price_line("D02")]
        state = self.bot.save_session(GUEST, state)
        self.bot.prepare_confirmation(GUEST, state["version"], state["cart"], 220)
        before = self.bot.get_session(GUEST)
        self.panel.decide(ANNA, "order_1", "rejected", "no_item")
        self.run_out()
        self.assertEqual(before, self.bot.get_session(GUEST))
        self.assertEqual(1, len(self.bot.list_orders(GUEST)))


if __name__ == "__main__":
    unittest.main()
