"""Day statistics of the operator panel; invented guests, temporary SQLite only.

Rows are written through the real Journal, OrderStore, Handoff and Decisions, so a
change of their schemas fails here. Only the clock columns are set by hand."""
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from core import panel_stats
from core.orders import OrderStore
from core.panel_contract import response_errors, utc_iso
from core.panel_stats import today
from core.telegram import Journal

MSK = timezone(timedelta(hours=3))
# The real date: the journals delete rows older than 30 days by the system clock.
MIDNIGHT = datetime.now(MSK).replace(hour=0, minute=0, second=0, microsecond=0)
NOW = MIDNIGHT + timedelta(hours=18, minutes=30)
BOT = 999
BARISTA = SimpleNamespace(key_id=1, name="Вера", role="operator")


def at(hour, minute=0, second=0, day=0):
    """day: 0 is today, -1 is yesterday."""
    return MIDNIGHT + timedelta(days=day, hours=hour, minutes=minute, seconds=second)


def sql(stamp):
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class PanelStatsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        self.number = 0
        self.open = {}

    def journal(self, name="telegram.sqlite3"):
        if name not in self.open:
            journal = Journal(self.state / name)
            journal.bind_bot(BOT)
            self.addCleanup(journal.close)
            self.open[name] = journal
        return self.open[name]

    def turn(self, chat, when, seconds=4, status="sent", *, mode="order", reason="", delivered=True,
             name="telegram.sqlite3"):
        """One turn as Adapter.process records it."""
        self.number += 1
        journal, state = self.journal(name), {"cart": [], **({"dialogue_mode": mode} if mode else {})}
        journal.claim(self.number, chat)
        journal.audit.begin(self.number, chat, "Можно капучино?")
        journal.audit.before(self.number, state)
        if status != "processing":
            journal.audit.plan(self.number, {"text": "Да", "mode": "paradnaya_llm"}, state)
            if delivered:
                journal.audit.receipt(self.number, {"kind": "text", "message_id": 1}, text="Да")
            journal.finish(self.number, "uncertain" if status == "uncertain" else "failed" if status == "partial"
                           else status, {"reason": reason}, after=state, audit_status=status)
        with journal.db:
            journal.db.execute("UPDATE dialogue_audit SET created_at=?,updated_at=? WHERE update_id=?",
                               (sql(when), sql(when + timedelta(seconds=seconds)), self.number))
        return self.number

    def store(self):
        if "orders" not in self.open:
            store = OrderStore(self.state / "paradnaya.sqlite", staff_ids=[7, -1001])
            self.addCleanup(store.close)
            self.open["orders"] = store
        return self.open["orders"]

    def order(self, chat, when, customer=None):
        store, customer = self.store(), customer or f"telegram:{BOT}:{chat}"
        stamp = when.astimezone(timezone.utc).isoformat(timespec="seconds")
        line = {"code": "C1", "name": "Капучино", "quantity": 1, "unit_price_rub": 200, "modifiers": []}
        number = store.db.execute(
            "INSERT INTO cafe_orders(customer_id,confirmation_key,status,lines,total_rub,notes,created_at,updated_at)"
            " VALUES(?,?,'pending',?,200,'',?,?)", (customer, str(time.time_ns()), json.dumps([line]), stamp, stamp)).lastrowid
        store.db.execute("INSERT INTO order_events(order_id,actor_id,previous_status,status,created_at)"
                         " VALUES(?,?,NULL,'pending',?)", (number, customer, stamp))
        return number

    def booking(self, chat, when):
        store, customer = self.store(), f"telegram:{BOT}:{chat}"
        stamp = when.astimezone(timezone.utc).isoformat(timespec="seconds")
        number = store.db.execute(
            "INSERT INTO table_bookings(customer_id,confirmation_key,status,guests,starts_at,notes,created_at,updated_at)"
            " VALUES(?,?,'pending',2,?,'',?,?)", (customer, str(time.time_ns()), stamp, stamp, stamp)).lastrowid
        store.db.execute("INSERT INTO booking_events(booking_id,actor_id,previous_status,status,created_at)"
                         " VALUES(?,?,NULL,'pending',?)", (number, customer, stamp))
        return number

    def last_event_at(self, table, when):
        self.store().db.execute(f"UPDATE {table} SET created_at=? WHERE id=(SELECT max(id) FROM {table})",
                                (when.astimezone(timezone.utc).isoformat(timespec="seconds"),))

    def handoff(self):
        if "handoff" not in self.open:
            from core.panel_handoff import Handoff
            handoff = Handoff(self.state / "operator-panel.sqlite3")
            self.addCleanup(handoff.close)
            self.open["handoff"] = handoff
        return self.open["handoff"]

    def paused(self, customer, when, ref=None):
        """ref: the update id when the message is in the channel journal too."""
        handoff = self.handoff()
        self.number += 1
        handoff.record_paused_inbound(customer, "Есть кто?", None, ref or self.number)
        self.move(when)

    def staff(self, customer, when, status="sent"):
        handoff = self.handoff()
        handoff.set_chat(BARISTA, customer, False)
        self.number += 1
        handoff.send_reply(BARISTA, customer, "Здравствуйте", f"client-{self.number:04}",
                           SimpleNamespace(send_text=lambda *_: {"status": status, "message_id": 5}))
        self.move(when)

    def move(self, when):
        stamp = when.astimezone(timezone.utc).isoformat(timespec="milliseconds")
        self.handoff().db.execute(
            "UPDATE handoff_messages SET created_at=?,sent_at=?,finished_at=CASE WHEN finished_at IS NULL THEN NULL ELSE ? END"
            " WHERE id=(SELECT max(id) FROM handoff_messages)", (stamp, stamp, stamp))

    def today(self, now=NOW):
        result = today(self.state, now)
        self.assertEqual(response_errors("getToday", result), [])
        self.assertEqual(sum(x["replies"] for x in result["hourly"]), result["repliesSent"])
        return result

    def texts(self, now=NOW):
        return [event["text"] for event in self.today(now)["events"]]

    # ---------------------------------------------------------------- sources
    EMPTY = {"repliesSent": 0, "newDialogs": 0, "decisionsMade": 0, "avgReplySeconds": None, "hourly": [], "events": []}

    def test_no_files_is_an_empty_day_and_creates_nothing(self):
        self.assertEqual(self.today(), self.EMPTY)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_existing_files_without_rows_or_tables(self):
        self.journal(), self.store()
        sqlite3.connect(self.state / "operator-panel.sqlite3").close()
        sqlite3.connect(self.state / "whatsapp.sqlite3").close()
        self.assertEqual(self.today(), self.EMPTY)

    def test_unreadable_journal_is_an_error_not_a_zero(self):
        (self.state / "telegram.sqlite3").write_bytes(b"not a database, not a database, no" * 50)
        with self.assertRaises(sqlite3.Error):
            today(self.state, NOW)

    def test_file_of_a_stopped_channel_is_read(self):
        self.turn(79990000001, at(12), mode=None, name="whatsapp.sqlite3")
        self.open["whatsapp.sqlite3"].close()
        self.assertEqual(self.today()["repliesSent"], 1)

    def test_naive_clock_is_refused(self):
        with self.assertRaises(ValueError):
            today(self.state, datetime.now())

    def test_the_writer_is_not_blocked(self):
        self.turn(1, at(12))
        with panel_stats._reader(self.state / "telegram.sqlite3") as reader:
            rows = reader.execute("SELECT * FROM dialogue_audit")
            rows.fetchone()
            self.turn(1, at(13))
            with self.assertRaises(sqlite3.OperationalError):
                reader.execute("DELETE FROM dialogue_audit")
        self.assertEqual(self.today()["repliesSent"], 2)

    # -------------------------------------------------------------- the day
    def test_day_is_the_moscow_day(self):
        self.turn(1, at(23, 59, 59, day=-1))
        self.turn(1, at(0, 0, 0))
        self.turn(1, at(23, 59, 59))
        self.turn(1, at(0, 0, 0, day=1))
        late = at(23, 59, 59)
        self.assertEqual([x["hour"] for x in self.today(late)["hourly"] if x["replies"]], [0, 23])
        self.assertEqual(self.today(at(12, day=-1))["repliesSent"], 1)
        self.assertEqual(self.today(at(0, 5, day=1))["repliesSent"], 1)

    def test_orders_use_the_same_day(self):
        self.order(1, at(23, 59, 59, day=-1))
        self.order(1, at(0))
        self.assertEqual(self.texts(), ["Заказ №2 ждёт кофейню"])

    def test_chart_hours(self):
        self.turn(1, at(11))
        self.turn(1, at(3))
        hours = {x["hour"]: x["replies"] for x in self.today()["hourly"]}
        self.assertEqual(hours, {3: 1, **dict.fromkeys(range(9, 19), 0), 11: 1})
        self.assertEqual([x["hour"] for x in self.today(at(22, 10))["hourly"]], [3, *range(9, 23)])
        self.assertEqual([x["hour"] for x in self.today(at(4))["hourly"] if x["hour"] <= 4], [3, 4])

    # ------------------------------------------------------------- numbers
    def test_only_delivered_replies_count(self):
        self.turn(1, at(10), 2)
        self.turn(1, at(11), 6, "partial")
        self.turn(1, at(12), 60, "failed", delivered=False)
        self.turn(1, at(13), 60, "uncertain", delivered=False)
        self.turn(1, at(14), 600, "uncertain", reason=panel_stats.INTERRUPTED, delivered=False)
        self.turn(1, at(15), 0, "processing")
        result = self.today()
        self.assertEqual((result["repliesSent"], result["avgReplySeconds"]), (2, 4.0))
        self.assertEqual([e["text"] for e in result["events"]], [
            "Ответ гостю прерван перезапуском бота", "Неизвестно, дошёл ли ответ гостю",
            "Не удалось отправить ответ гостю", "Ответ гостю дошёл не полностью",
            "Ответили гостю", "Новый диалог: гость"])

    def test_training_is_not_counted(self):
        self.turn(1, at(10), mode="test")
        self.turn(2, at(11), 9, "processing", mode="test")
        self.order(1, at(12), f"telegram:{BOT}:1:demo:55")
        self.assertEqual(self.today(), self.EMPTY)

    def test_new_dialog(self):
        self.turn(1, at(12, day=-6))            # came back
        self.turn(1, at(12))
        self.turn(2, at(12, day=-6), mode="test")  # only trained before
        self.turn(2, at(13))
        self.turn(3, at(14))
        self.turn(3, at(15))
        self.assertEqual(self.today()["newDialogs"], 2)

    def test_both_channels(self):
        self.turn(5, at(10))
        self.turn(5, at(11), mode=None, name="whatsapp.sqlite3")
        result = self.today()
        self.assertEqual((result["repliesSent"], result["newDialogs"]), (2, 2))
        self.assertEqual(len({e["id"] for e in result["events"]}), 4)

    def test_decisions_are_the_answers_of_the_cafe(self):
        numbers = [self.order(1, at(10)) for _ in range(5)]
        store = self.store()
        store.set_status(7, numbers[0], "accepted")
        self.last_event_at("order_events", at(11))
        store.set_status(7, numbers[0], "ready")
        self.last_event_at("order_events", at(12))
        store.set_status(7, numbers[1], "cancelled")
        self.last_event_at("order_events", at(13))
        store.db.execute("UPDATE cafe_orders SET status='cancelled' WHERE id=?", (numbers[2],))
        store.db.execute("INSERT INTO order_events(order_id,actor_id,previous_status,status,created_at) VALUES(?,?,'pending','cancelled',?)",
                         (numbers[2], f"telegram:{BOT}:1", at(14).isoformat()))
        store.set_status(7, numbers[3], "accepted")  # decided yesterday, cancelled by the cafe today
        self.last_event_at("order_events", at(20, day=-1))
        store.set_status(7, numbers[3], "cancelled")
        self.last_event_at("order_events", at(15))
        table = self.booking(1, at(16))
        store.set_booking_status(7, table, "accepted")
        self.last_event_at("booking_events", at(17))
        result = self.today()
        self.assertEqual(result["decisionsMade"], 3)
        self.assertEqual([e["text"] for e in result["events"]], [
            "Заявка на столик №1 подтверждена", "Новая заявка на столик №1", "Кофейня отменила заказ №4",
            "Гость отменил заказ №3", "Заказ №2 отклонён", "Заказ №1 готов", "Заказ №1 принят",
            "Заказ №5 ждёт кофейню", "Новый заказ №4", "Новый заказ №3", "Новый заказ №2", "Новый заказ №1"])

    # --------------------------------------------------------------- panel
    def decisions(self, now):
        from core.panel_decisions import Decisions
        decisions = Decisions(self.state / "operator-panel.sqlite3", self.store(), now=lambda: now[0])
        self.addCleanup(decisions.close)
        return decisions

    def test_panel_decision_is_counted_once_from_click_to_commit(self):
        self.order(1, at(18))
        now = [NOW]
        self.store()._now = lambda: now[0].astimezone(timezone.utc).isoformat(timespec="seconds")
        decisions = self.decisions(now)
        receipt = decisions.decide(BARISTA, "order_1", "approved")
        result = self.today()
        self.assertEqual(result["decisionsMade"], 1)
        self.assertEqual([e["text"] for e in result["events"]], ["Заказ №1: нажато «Принять» (Вера)", "Новый заказ №1"])
        decisions.undo(BARISTA, receipt["receiptId"])
        self.assertEqual(self.today()["decisionsMade"], 0)
        self.assertEqual(self.texts()[-1], "Заказ №1 ждёт кофейню")
        decisions.decide(BARISTA, "order_1", "approved")
        now[0] += timedelta(seconds=31)
        decisions.tick()
        result = self.today(now[0])
        self.assertEqual(result["decisionsMade"], 1)
        self.assertEqual([e["text"] for e in result["events"]],
                         ["Заказ №1 принят (Вера)", "Заказ №1: решение отменено (Вера)", "Новый заказ №1"])

    def test_barista_reply_is_measured_from_the_first_unanswered_message(self):
        guest = f"telegram:{BOT}:1"
        self.turn(1, at(9), 10)
        self.paused(guest, at(10, 0))
        self.paused(guest, at(10, 1))
        self.staff(guest, at(10, 2))
        self.staff(guest, at(10, 30))  # a second message in a row answers nothing new
        result = self.today()
        self.assertEqual((result["repliesSent"], result["avgReplySeconds"]), (3, 65.0))
        self.assertNotIn("Без ответа", " ".join(self.texts()))

    def test_paused_message_without_reply_is_shown_but_not_averaged(self):
        guest = f"telegram:{BOT}:1"
        self.handoff().save_contact(guest, "Анна")
        self.turn(1, at(9), 10)
        same = self.turn(1, at(10), 0, "ignored", reason="operator_paused", delivered=False)
        self.paused(guest, at(10), same)
        self.paused(guest, at(10, 5))
        self.staff(guest, at(11), "failed")
        result = self.today()
        self.assertEqual((result["repliesSent"], result["avgReplySeconds"]), (1, 10.0))
        self.assertEqual([e["text"] for e in result["events"]], [
            "Не удалось отправить ответ Анне", "Без ответа: Анна, сообщений: 2", "Ответили Анне", "Новый диалог: Анна"])
        self.turn(1, at(12), 5)  # the bot is on again and has answered
        self.assertNotIn("Без ответа", " ".join(self.texts()))

    def test_order_within_one_second(self):
        # The journal keeps whole seconds, the panel milliseconds.
        guest, start = f"telegram:{BOT}:1", at(10) + timedelta(milliseconds=200)
        ref = self.turn(1, at(10), 0, "ignored", reason="operator_paused", delivered=False)
        self.paused(guest, start, ref)
        self.staff(guest, start + timedelta(milliseconds=300))
        self.assertEqual(self.today()["avgReplySeconds"], 0.3)
        self.assertEqual(self.texts(), ["Ответили гостю", "Новый диалог: гость"])
        self.paused(guest, start + timedelta(milliseconds=500))
        self.assertEqual(self.texts()[0], "Без ответа: гость, сообщений: 1")

    def test_message_before_midnight_answered_after_it(self):
        guest = "whatsapp:79990000001"
        self.journal("whatsapp.sqlite3")
        self.paused(guest, at(23, 58, day=-1))
        self.staff(guest, at(0, 3))
        result = self.today()
        self.assertEqual((result["repliesSent"], result["avgReplySeconds"]), (1, 300.0))
        self.assertEqual(self.today(at(23, 59, day=-1))["repliesSent"], 0)

    def test_answer_of_the_bot_yesterday_closes_the_wait(self):
        guest = f"telegram:{BOT}:1"
        self.paused(guest, at(20, day=-1))
        self.turn(1, at(21, day=-1))
        self.staff(guest, at(10))
        result = self.today()
        self.assertEqual((result["repliesSent"], result["avgReplySeconds"]), (1, None))

    def hidden_guest(self, key="lid100200300400", name="whatsapp.sqlite3"):
        """A guest without a phone number, as the WhatsApp channel registers one. -> journal chat_id"""
        from core.whatsapp import Store
        self.journal(name)
        store = Store(self.state / name)
        self.addCleanup(store.close)
        self.number += 1
        store.receive({"chat_key": key, "id": f"WA{self.number}", "jid": key[3:] + "@lid", "name": "Не из панели",
                       "timestamp": int(time.time())})
        chat = store.contact(key)["chat_id"]
        self.assertNotIn(str(chat), key)
        return chat

    def test_guest_with_a_hidden_number(self):
        guest, name = "whatsapp:lid100200300400", "whatsapp.sqlite3"
        other = self.hidden_guest("lid555666777888")
        chat = self.hidden_guest()
        self.handoff().save_contact(guest, "Анна")
        self.turn(other, at(8), 4, mode=None, name=name)
        self.turn(chat, at(9), 4, mode=None, name=name)
        for minute in (0, 2):
            ref = self.turn(chat, at(10, minute), 0, "ignored", reason="operator_paused", delivered=False, mode=None, name=name)
            self.paused(guest, at(10, minute), ref)
        result = self.today()
        self.assertEqual((result["repliesSent"], result["newDialogs"], result["avgReplySeconds"]), (2, 2, 4.0))
        self.assertEqual([(e["id"], e["text"]) for e in result["events"]][:3], [
            ("unanswered_wa_lid100200300400", "Без ответа: Анна, сообщений: 2"),
            ("wa_%d" % (ref - 3), "Ответили Анне"), ("new_wa_lid100200300400", "Новый диалог: Анна")])
        self.staff(guest, at(10, 5))
        result = self.today()
        self.assertEqual((result["repliesSent"], result["avgReplySeconds"]), (3, round((4 + 4 + 300) / 3, 1)))
        self.assertNotIn("Без ответа", " ".join(self.texts()))

    def test_hidden_guest_answered_by_the_bot_is_not_waiting(self):
        guest, name = "whatsapp:lid100200300400", "whatsapp.sqlite3"
        chat = self.hidden_guest()
        self.paused(guest, at(10))
        self.turn(chat, at(11), 4, mode=None, name=name)
        self.assertEqual(self.texts(), ["Ответили гостю", "Новый диалог: гость"])

    def test_hidden_guest_unknown_to_the_channel_does_not_break_the_day(self):
        self.journal("whatsapp.sqlite3")
        self.paused("whatsapp:lid100200300400", at(10))
        self.assertEqual(self.texts(), ["Без ответа: гость, сообщений: 1"])

    def test_notice_of_the_cafe_is_not_a_reply(self):
        guest = f"telegram:{BOT}:1"
        self.paused(guest, at(10))
        for minute, status in enumerate(("sent", "failed", "unknown"), 1):
            self.handoff().send_notice(guest, "Заказ №1 готов", SimpleNamespace(
                send_text=lambda *_, value=status: {"status": value, "message_id": 5}))
            self.move(at(10, minute))
        result = self.today()
        self.assertEqual((result["repliesSent"], result["avgReplySeconds"]), (0, None))
        self.assertEqual([e["text"] for e in result["events"]], ["Без ответа: гость, сообщений: 1"])
        self.staff(guest, at(10, 10))
        self.assertEqual(self.today()["avgReplySeconds"], 600.0)  # the notice did not end the wait

    def test_old_whatsapp_message_is_an_inbound_without_reply(self):
        chat, name = 79990000001, "whatsapp.sqlite3"
        guest = f"whatsapp:{chat}"
        self.turn(chat, at(9), 0, "ignored", reason="stale_not_answered", delivered=False, mode=None, name=name)
        ref = self.turn(chat, at(10), 0, "ignored", reason="stale_not_answered", delivered=False, mode=None, name=name)
        result = self.today()  # only in the journal
        self.assertEqual((result["repliesSent"], result["newDialogs"], result["avgReplySeconds"]), (0, 1, None))
        self.assertEqual([e["text"] for e in result["events"]], ["Без ответа: гость, сообщений: 2", "Новый диалог: гость"])
        self.paused(guest, at(10), ref)  # and as a paused message
        self.assertEqual(self.texts()[0], "Без ответа: гость, сообщений: 2")
        self.staff(guest, at(10, 30))
        self.assertEqual(self.today()["avgReplySeconds"], 5400.0)
        self.assertEqual(self.texts(), ["Ответили гостю", "Новый диалог: гость"])

    def phone(self, chat, when, reason, ref=None):
        """The journal half of a reply written on the cafe's phone. -> its update id"""
        self.number += 1
        journal, ref = self.journal("whatsapp.sqlite3"), ref or self.number
        journal.claim(ref, chat)
        journal.finish(ref, "ignored", {"reason": reason})
        with journal.db:
            journal.db.execute("UPDATE updates SET updated_at=? WHERE update_id=?", (sql(when), ref))
        return ref

    def test_reply_from_the_phone_only_in_the_journal(self):
        guest = "whatsapp:lid100200300400"
        chat = self.hidden_guest()
        self.paused(guest, at(10))
        self.paused(guest, at(10, 5) + timedelta(milliseconds=500))
        self.phone(chat, at(10, 5), "written_from_the_phone")
        self.phone(chat, at(10, 6), "older_than_24_hours")
        result = self.today()
        self.assertEqual((result["repliesSent"], result["avgReplySeconds"]), (1, 301.0))
        self.assertEqual([e["text"] for e in result["events"]], ["Ответили гостю"])

    def test_reply_from_the_phone_in_both_tables_counts_once(self):
        guest = "whatsapp:lid100200300400"
        chat = self.hidden_guest()
        for hour, reason in ((10, "phone_reply_recorded"), (11, "written_from_the_phone")):
            with self.subTest(reason=reason):
                before = self.today()["repliesSent"]
                self.paused(guest, at(hour))
                # The rows are linked by the update id: here they are two seconds apart.
                ref = self.phone(chat, at(hour, 5, 2), reason)
                self.handoff().record_phone_reply(guest, "Сделаем к семи", None, ref)
                self.move(at(hour, 5))
                result = self.today()
                self.assertEqual((result["repliesSent"], result["avgReplySeconds"]), (before + 1, 300.0))
                self.assertEqual(result["events"][0]["at"], utc_iso(at(hour, 5)))
                self.assertNotIn("Без ответа", " ".join(self.texts()))

    def test_phone_reply_seen_after_an_outage(self):
        # Written yesterday, received with the question today: order and day are those of receipt.
        guest = "whatsapp:lid100200300400"
        chat = self.hidden_guest()
        self.paused(guest, at(14))
        ref = self.phone(chat, at(14, 0, 2), "written_from_the_phone")
        self.handoff().record_phone_reply(guest, "Да, работаем", int(at(23, day=-1).timestamp()), ref)
        self.handoff().db.execute("UPDATE handoff_messages SET created_at=?,finished_at=sent_at WHERE ref=?",
                                  (at(14, 0, 2).astimezone(timezone.utc).isoformat(timespec="milliseconds"), ref))
        result = self.today()
        self.assertEqual((result["repliesSent"], result["avgReplySeconds"]), (1, 2.0))
        self.assertEqual([e["text"] for e in result["events"]], ["Ответили гостю"])

    def test_two_phone_replies_of_one_second_are_two(self):
        guest = "whatsapp:lid100200300400"
        chat = self.hidden_guest()
        other = self.hidden_guest("lid555666777888")
        self.handoff().record_phone_reply(guest, "Здравствуйте", None, self.phone(chat, at(10), "phone_reply_recorded"))
        self.move(at(10))
        self.phone(chat, at(10), "written_from_the_phone")  # the panel database was busy for this one
        self.assertEqual(self.today()["repliesSent"], 2)
        self.phone(other, at(10), "phone_reply_recorded")   # its row in the panel database is gone
        self.assertEqual(self.today()["repliesSent"], 3)

    # -------------------------------------------------------------- events
    def test_names_only_from_contacts(self):
        for chat, name in enumerate(["Анна", "Мария", "Илья", "Иван", "Любовь", "Anna", "{0}", "Анна Котова"], 1):
            self.handoff().save_contact(f"telegram:{BOT}:{chat}", name)
            self.turn(chat, at(10, chat, day=-1))
            self.turn(chat, at(10, chat))
        self.assertEqual(self.texts()[::-1], [
            "Ответили Анне", "Ответили Марии", "Ответили Илье", "Ответили гостю: Иван", "Ответили гостю: Любовь",
            "Ответили гостю: Anna", "Ответили гостю: {0}", "Ответили гостю: Анна Котова"])

    def test_events_are_limited_and_a_dialogue_does_not_push_out_an_order(self):
        self.order(1, at(9))
        for minute in range(40):
            self.turn(1, at(10, minute))
        result = self.today()
        self.assertEqual([e["text"] for e in result["events"]],
                         ["Ответили гостю", "Новый диалог: гость", "Заказ №1 ждёт кофейню"])
        self.assertEqual(result["events"][0]["at"], utc_iso(at(10, 39, 4)))
        for minute in range(40):
            self.turn(2 + minute % 2, at(11, minute))
        self.assertEqual(len(self.today()["events"]), panel_stats.EVENT_LIMIT)


if __name__ == "__main__":
    unittest.main()
