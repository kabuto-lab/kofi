"""Cafe decisions of the operator panel: accept, reject, ready, issued.

OrderStore has no way back from a status, so a decision is first only an
intent in operator-panel.sqlite3 that can be withdrawn for UNDO_SECONDS.
tick() then performs the ordinary staff transition and never touches the
network; deliver(channel) tells the guest once, each channel on its own.

States of an intent:
    waiting -> undone                          withdrawn by the barista
    waiting -> executing -> closed             not applied (guest cancelled, ...)
    waiting -> executing -> notifying -> sending -> done

Every step is committed before the next one starts, so a restart continues
from the last known fact. No status can occur twice in the life of an order
(there are no reverse transitions), hence the event row of OrderStore tells
whose commit it was. A row left in "sending" has an unknown outcome and is
never sent again.

An order nobody answered for STALE_AFTER is rejected by tick() itself (rule of
the owner, 16.12.2026) and goes the same way from "executing" on, at most once.

One Decisions (and one OrderStore) per thread; only deliver() uses the notifier.
"""
import contextlib
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import panel_contract, panel_db
from .orders import OrderConflict
from .panel_contract import UNDO_SECONDS, PanelError, utc_iso
from .paradnaya import ADDRESS, MOD_NAMES
from .paradnaya_wording import address_line, count_ru

# A table accepted just before its time is still confirmed by the delayed
# tick; after a longer outage the confirmation would come too late.
LATE_GRACE = timedelta(minutes=5)
# A notice that could not be attempted for this long is no longer useful.
NOTICE_TTL = timedelta(minutes=15)
# An order without an answer for a day is rejected automatically and the guest is
# told. A table request a day past its time is only closed by hand, silently.
STALE_AFTER = timedelta(hours=24)
LIST_LIMIT = 200

ZONE = ZoneInfo("Europe/Moscow")
TARGETS = {"accept": "accepted", "reject": "cancelled", "ready": "ready"}
DECISIONS = {"approved": "accept", "rejected": "reject"}
REASONS = {"no_item": "нет позиции", "no_time": "не подходит время", "other": "другое"}
# Not a choice of the barista. Panel keys are numbered from 1, so AUTO_ACTOR is nobody's key.
TIMEOUT, TIMEOUT_TEXT = "timeout", "кофейня не ответила за сутки"
AUTO_ACTOR, AUTO_NAME = -1000, "автоматически"

CHANNELS = ("telegram", "whatsapp")

# (database, channel) with a request to the guest under way in this process.
# Nobody waits for it: the second deliver() of a channel returns at once. After
# a crash it is empty, so a row in "sending" is then known to be an orphan.
_SENDING = set()
_SENDING_GUARD = threading.Lock()


def actor_id(actor):
    """Staff number of a panel key; negative, so never a Telegram ID."""
    return -(1000 + int(actor.key_id))


def _time(value):
    return datetime.fromisoformat(value) if value else None


def _stamp(value):
    return _time(value).astimezone(ZONE).strftime("%d.%m в %H:%M") + " по Петербургу"


# ---------------------------------------------------------------------------
# Texts for the guest. Statements only, no questions: a following «да» must
# have nothing here to agree with.
# ---------------------------------------------------------------------------
def _composition(lines):
    parts = []
    for line in lines:
        mods = ", ".join(MOD_NAMES.get(x, x) for x in line["modifiers"])
        parts.append(line["name"] + (f" ({mods})" if mods else "") + f" × {line['quantity']}")
    return ", ".join(parts)


def notice_text(kind, action, item, reason=None, *, now):
    number = item["id"]
    if kind == "booking":
        details = f"{count_ru(item['guests'], 'гость')}, {_stamp(item['starts_at'])}"
        if action == "accept":
            return f"Заявка на столик №{number} подтверждена кофейней: {details}. " + address_line(None, ADDRESS)
        head = f"Кофейня не смогла подтвердить заявку на столик №{number} ({details})"
        if _time(item["starts_at"]) <= now:
            return head + ": это время уже прошло. Если столик ещё нужен, напишите новое время."
        if reason == "no_time":
            return head + ": принять на это время не получится. Напишите другое время — подготовим новую заявку."
        return head + ". Если столик ещё нужен, напишите другое время или число гостей — подготовим новую заявку."
    if action == "accept":
        return (f"Заказ №{number} принят кофейней. Ориентир выдачи: {_stamp(item['pickup_at'])}. "
                "Готовность подтверждается отдельно.")
    if action == "ready":
        return f"Заказ №{number} готов к выдаче: {_composition(item['lines'])}. " + address_line(None, ADDRESS)
    if reason == TIMEOUT:
        return f"Кофейня не успела подтвердить заказ №{number}. Если он ещё нужен, напишите — соберём заново."
    head = f"Кофейня не смогла принять заказ №{number}"
    wanted = item.get("requested_pickup_at")
    if reason == "no_item":
        return (head + ": не всё из него сейчас есть в наличии. "
                f"В заказе было: {_composition(item['lines'])}. Напишите, чем заменить, — соберём новый заказ.")
    if reason == "no_time":
        if wanted and _time(wanted) <= now:
            return head + f": желаемое время, {_stamp(wanted)}, уже прошло. Напишите новое время — соберём новый заказ."
        if wanted:
            return head + f": не успеваем приготовить к {_stamp(wanted)}. Напишите другое время — соберём новый заказ."
        return head + ": сейчас не успеваем его приготовить. Напишите, к какому времени он нужен, — соберём новый заказ."
    return head + ". Если он ещё нужен, напишите, что изменить, — соберём новый заказ."


class Decisions:
    """store: a separate OrderStore of this thread, never the bot's own one.

    staff: callable returning actor IDs of the keys active right now; without
    it store.staff_ids stays as given. name: customer_id -> shown guest name.
    """

    def __init__(self, path, store, notifier=None, *, staff=None, name=None, now=None):
        self.path = Path(path)
        self.store = store
        self.notifier = notifier
        self.staff = staff
        self.name = name or panel_contract.guest_name
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.db = panel_db.connect(path)
        with panel_db.transaction(self.db):
            self.db.execute("""CREATE TABLE IF NOT EXISTS panel_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_id TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL CHECK(kind IN ('order','booking')),
                number INTEGER NOT NULL,
                customer_id TEXT NOT NULL,
                action TEXT NOT NULL CHECK(action IN ('accept','reject','ready')),
                reason TEXT,
                actor_id INTEGER NOT NULL,
                actor_name TEXT NOT NULL,
                list_index INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                due_at TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN
                    ('waiting','undone','executing','notifying','sending','done','closed')),
                outcome TEXT,
                committed_at TEXT,
                notice TEXT,
                delivery TEXT CHECK(delivery IN ('sent','failed','unknown','skipped')),
                message_id TEXT,
                finished_at TEXT
            )""")
            # Two baristas can never hold two open decisions on one card.
            self.db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS panel_decisions_open
                ON panel_decisions(kind,number) WHERE state IN ('waiting','executing')""")
            self.db.execute("CREATE INDEX IF NOT EXISTS panel_decisions_state ON panel_decisions(state,due_at)")
            self.db.execute("""CREATE TABLE IF NOT EXISTS panel_decision_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('decision','error')),
                receipt_id TEXT,
                customer_id TEXT NOT NULL,
                text TEXT NOT NULL
            )""")

    def close(self):
        """Closes only the panel database; the store belongs to the caller."""
        self.db.close()

    # ------------------------------------------------------------- reading
    def _parsed(self, kind, row):
        if row is None or panel_contract.chat_id(row["customer_id"]) is None:
            return None
        return self.store._order(row) if kind == "order" else self.store._booking(row)

    def _item(self, kind, number):
        table = "cafe_orders" if kind == "order" else "table_bookings"
        return self._parsed(kind, self.store.db.execute(f"SELECT * FROM {table} WHERE id=?", (number,)).fetchone())

    def _require(self, kind, number):
        item = self._item(kind, number)
        if item is None:
            raise PanelError("not_found", "Такой карточки больше нет")
        return item

    def _items(self, kind, statuses):
        # list_queue()/list_booking_queue() return the first 100 rows of the
        # mixed queue: forgotten old orders would hide the new ones.
        table = "cafe_orders" if kind == "order" else "table_bookings"
        marks = ",".join("?" * len(statuses))
        rows = self.store.db.execute(f"SELECT * FROM {table} WHERE status IN ({marks}) ORDER BY id DESC LIMIT ?",
                                     (*statuses, LIST_LIMIT)).fetchall()
        return [(kind, item) for item in (self._parsed(kind, row) for row in rows) if item]

    @staticmethod
    def _wanted(kind, item):
        return item["starts_at"] if kind == "booking" else item.get("requested_pickup_at")

    def _overdue(self, kind, item):
        """Mark for the title of a waiting card; None for an ordinary one."""
        now, wanted = self.now(), self._wanted(kind, item)
        if item["status"] != "pending":
            return None
        if wanted:
            return "время прошло" if _time(wanted) <= now else None
        return "ждёт больше суток" if self._is_stale(kind, item) else None

    def _is_stale(self, kind, item):
        return _time(self._wanted(kind, item) or item["created_at"]) <= self.now() - STALE_AFTER

    def view(self, kind, item):
        """Decision of INTERFACES.md."""
        customer = item["customer_id"]
        is_order = kind == "order"
        overdue = self._overdue(kind, item)
        lines = None
        if is_order:
            lines = [{"name": x["name"], "details": ", ".join(MOD_NAMES.get(m, m) for m in x["modifiers"]) or None,
                      "quantity": x["quantity"], "sumRub": x["quantity"] * x["unit_price_rub"]} for x in item["lines"]]
        return {"id": panel_contract.decision_id(kind, item["id"]), "kind": kind, "number": item["id"],
                "chatId": panel_contract.chat_id(customer), "channel": panel_contract.channel(customer),
                "clientName": self.name(customer), "hue": panel_contract.hue(customer),
                "title": ("Заказ №" if is_order else "Столик №") + str(item["id"]) + (f" · {overdue}" if overdue else ""),
                "amount": item["total_rub"] if is_order else None, "items": lines,
                "guests": None if is_order else item["guests"],
                "requestedAt": utc_iso(self._wanted(kind, item)), "notes": item["notes"] or None,
                "createdAt": utc_iso(item["created_at"]), "status": item["status"],
                "pickupAt": utc_iso(item.get("pickup_at"))}

    def pending(self):
        """Cards waiting for the cafe, longest waiting first, outdated ones last."""
        decided = {(row["kind"], row["number"]) for row in self.db.execute(
            "SELECT kind,number FROM panel_decisions WHERE state IN ('waiting','executing')")}
        found = [x for x in self._items("order", ("pending",)) + self._items("booking", ("pending",))
                 if (x[0], x[1]["id"]) not in decided]
        found.sort(key=lambda x: (self._overdue(*x) is not None, utc_iso(x[1]["created_at"]), x[0], x[1]["id"]))
        return [self.view(*x) for x in found]

    def accepted(self):
        """Work of this shift: not issued, changed or due within the last day."""
        def due(kind, item):
            return _time(item["starts_at"] if kind == "booking" else item["pickup_at"] or item["updated_at"])
        edge = self.now() - STALE_AFTER
        found = [x for x in self._items("order", ("accepted", "preparing", "ready")) + self._items("booking", ("accepted",))
                 if max(due(*x), _time(x[1]["updated_at"])) > edge]
        found.sort(key=lambda x: (due(*x), x[0], x[1]["id"]))
        return [self.view(*x) for x in found]

    def events(self, limit=50):
        rows = self.db.execute("SELECT * FROM panel_decision_events ORDER BY id DESC LIMIT ?", (int(limit),))
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- helpers
    def _log(self, kind, customer_id, text, receipt_id=None):
        self.db.execute("INSERT INTO panel_decision_events(at,kind,receipt_id,customer_id,text) VALUES(?,?,?,?,?)",
                        (utc_iso(self.now()), kind, receipt_id, customer_id, text))

    def _authorized(self, number):
        if self.staff is not None:
            self.store.staff_ids = frozenset(self.staff())
        return number in self.store.staff_ids

    def _authorize(self, actor):
        number = actor_id(actor)
        if not self._authorized(number):
            raise PanelError("forbidden", "Этот ключ больше не действует")
        return number

    def _event(self, kind, number, status):
        """The single commit of this status, whoever made it."""
        table, column = ("order_events", "order_id") if kind == "order" else ("booking_events", "booking_id")
        return self.store.db.execute(f"SELECT * FROM {table} WHERE {column}=? AND status=? ORDER BY id LIMIT 1",
                                     (number, status)).fetchone()

    @staticmethod
    def _name(kind, number):
        return f"Заказ №{number}" if kind == "order" else f"Заявка на столик №{number}"

    def _situation(self, kind, item):
        """Why the card can no longer be decided, for the barista."""
        name, status, is_order = self._name(kind, item["id"]), item["status"], kind == "order"
        if status == "cancelled":
            event = self._event(kind, item["id"], "cancelled")
            if event is not None and event["actor_id"] == item["customer_id"]:
                return f"{name}: гость уже отменил {'заказ' if is_order else 'заявку'}"
            return f"{name} уже {'отклонён' if is_order else 'отклонена'} кофейней"
        order, booking = {"pending": ("ещё не принят", "ещё не подтверждена"),
                          "accepted": ("уже принят", "уже подтверждена"),
                          "preparing": ("уже готовится", ""), "ready": ("уже готов", ""),
                          "issued": ("уже выдан", "уже завершена")}[status]
        return f"{name} {order if is_order else booking}"

    def _receipt(self, row):
        # The card as it was decided: also a late repeat gets the same answer.
        card = {**self._require(row["kind"], row["number"]), "status": "pending", "pickup_at": None}
        return {"receiptId": row["receipt_id"], "decision": self.view(row["kind"], card),
                "index": row["list_index"], "previousStatus": "needs_decision", "undoUntil": row["due_at"]}

    def _insert(self, kind, item, action, reason, number, name, index, state, seconds):
        now, receipt = self.now(), uuid.uuid4().hex
        self.db.execute("""INSERT INTO panel_decisions(receipt_id,kind,number,customer_id,action,reason,
            actor_id,actor_name,list_index,created_at,due_at,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (receipt, kind, item["id"], item["customer_id"], action, reason, number, name, index,
                         utc_iso(now), utc_iso(now + timedelta(seconds=seconds)), state))
        return self._row(receipt)

    def _row(self, receipt_id):
        return self.db.execute("SELECT * FROM panel_decisions WHERE receipt_id=?", (receipt_id,)).fetchone()

    def _open(self, kind, number):
        return self.db.execute("""SELECT * FROM panel_decisions WHERE kind=? AND number=?
            AND state IN ('waiting','executing')""", (kind, number)).fetchone()

    # ------------------------------------------------------------- actions
    def decide(self, actor, decision_id, decision, reason=None):
        """Write the intent; a repeated identical request gets the same receipt."""
        kind, number = panel_contract.parse_decision_id(decision_id)
        action = DECISIONS.get(decision) if isinstance(decision, str) else None
        if action is None:
            raise PanelError("validation", "Выберите «Принять» или «Отклонить»")
        if action == "reject":
            reason = "other" if reason is None else reason
            if not isinstance(reason, str) or reason not in REASONS:
                raise PanelError("validation", "Неизвестная причина отказа")
            if kind == "booking" and reason == "no_item":
                raise PanelError("validation", "Для столика выберите причину про время или «Другое»")
        elif reason is not None:
            raise PanelError("validation", "Причина нужна только при отказе")
        staff_number = self._authorize(actor)
        index = next((i for i, x in enumerate(self.pending()) if x["id"] == decision_id), 0)
        with panel_db.transaction(self.db):
            item = self._require(kind, number)
            current = self._open(kind, number)
            if current is None and item["status"] == TARGETS[action]:
                # The same request delivered again after it was carried out.
                current = self.db.execute("""SELECT * FROM panel_decisions WHERE kind=? AND number=? AND action=?
                    AND state IN ('notifying','sending','done') ORDER BY id DESC LIMIT 1""",
                                          (kind, number, action)).fetchone()
            if current is not None:
                if current["action"] == action and current["reason"] == reason:
                    return self._receipt(current)
                if current["state"] in ("waiting", "executing") and current["action"] != "ready":
                    pressed = "Принять" if current["action"] == "accept" else "Отклонить"
                    raise PanelError("conflict", f"{self._name(kind, number)}: уже нажато «{pressed}» "
                                                 f"({current['actor_name']})")
            if item["status"] != "pending":
                raise PanelError("conflict", self._situation(kind, item))
            if kind == "booking" and action == "accept" and _time(item["starts_at"]) <= self.now():
                raise PanelError("conflict", "Время столика уже прошло, заявку можно только отклонить")
            return self._receipt(self._insert(kind, item, action, reason, staff_number, actor.name, index,
                                              "waiting", UNDO_SECONDS))

    def undo(self, actor, receipt_id):
        """Withdraw a decision (also a colleague's) before its term; returns the card."""
        self._authorize(actor)
        if not isinstance(receipt_id, str):
            raise PanelError("validation", "Неверный номер решения")
        with panel_db.transaction(self.db):
            # The clock is read under the write lock; tick() claims under the same lock.
            row = self._row(receipt_id)
            if row is None or row["action"] == "ready":
                raise PanelError("not_found", "Такого решения нет")
            if row["state"] == "closed":
                raise PanelError("too_late", "Решение не применилось, отменять нечего")
            if row["state"] != "undone":
                now = utc_iso(self.now())
                if row["state"] != "waiting" or now >= row["due_at"]:
                    raise PanelError("too_late", "Время отмены вышло, решение уже применяется")
                self.db.execute("UPDATE panel_decisions SET state='undone',finished_at=? WHERE id=?", (now, row["id"]))
                self._log("decision", row["customer_id"],
                          f"{self._name(row['kind'], row['number'])}: решение отменено ({actor.name})", receipt_id)
            return self.view(row["kind"], self._require(row["kind"], row["number"]))

    def ready(self, actor, decision_id):
        """Status now, message to the guest with the next deliver(); no undo."""
        kind, number = panel_contract.parse_decision_id(decision_id)
        if kind != "order":
            raise PanelError("validation", "«Готово» есть только у заказов")
        staff_number = self._authorize(actor)
        with panel_db.transaction(self.db):
            item = self._require(kind, number)
            row = self._open(kind, number)
            if row is None:
                if item["status"] == "ready":
                    return self.view(kind, item)
                if item["status"] not in ("accepted", "preparing"):
                    raise PanelError("conflict", self._situation(kind, item))
                row = self._insert(kind, item, "ready", None, staff_number, actor.name, 0, "executing", 0)
            elif row["action"] != "ready":
                raise PanelError("conflict", "Решение по заказу ещё можно отменить, подождите полминуты")
        self._guard(self._commit, row, "executing")
        item = self._require(kind, number)
        if self._row(row["receipt_id"])["state"] == "closed":
            raise PanelError("conflict", self._situation(kind, item))
        return self.view(kind, item)

    def issued(self, actor, decision_id):
        """Order handed over, or the table request finished. The guest is not messaged."""
        kind, number = panel_contract.parse_decision_id(decision_id)
        staff_number = self._authorize(actor)
        item = self._require(kind, number)
        if item["status"] == "issued":
            return self.view(kind, item)
        if kind == "order" and item["status"] in ("accepted", "preparing"):
            raise PanelError("conflict", "Сначала отметьте заказ «Готово»")
        try:
            item = self._transition(kind, staff_number, number, "issued")
        except OrderConflict:
            raise PanelError("conflict", self._situation(kind, self._require(kind, number))) from None
        self._log("decision", item["customer_id"],
                  f"{self._name(kind, number)} {'выдан' if kind == 'order' else 'завершена'} ({actor.name})")
        return self.view(kind, item)

    def _transition(self, kind, staff_number, number, status, expected=None):
        method = self.store.set_status if kind == "order" else self.store.set_booking_status
        return method(staff_number, number, status, expected=expected)

    # ---------------------------------------------------------- background
    def tick(self):
        """Carry out due intents: statuses only, no network. About once a second."""
        self.db.execute("UPDATE panel_decisions SET state='executing' WHERE state='waiting' AND due_at<=?",
                        (utc_iso(self.now()),))
        for row in self._rows("state='executing' ORDER BY id"):
            self._guard(self._commit, row, "executing")
        self._reject_unanswered()

    def _reject_unanswered(self):
        """Orders the cafe has not answered for STALE_AFTER since they were placed.

        One attempt per order: after an internal error the card stays with the
        barista, who is told about it. An open decision of a barista goes first."""
        edge = (self.now() - STALE_AFTER).astimezone(timezone.utc).isoformat(timespec="seconds")
        for order in self.store.db.execute("SELECT id,customer_id FROM cafe_orders WHERE status='pending' "
                                           "AND created_at<? ORDER BY id", (edge,)).fetchall():
            if panel_contract.chat_id(order["customer_id"]) is None:
                continue
            with panel_db.transaction(self.db):
                if self.db.execute("""SELECT 1 FROM panel_decisions WHERE kind='order' AND number=?
                        AND (state IN ('waiting','executing') OR reason=?)""", (order["id"], TIMEOUT)).fetchone():
                    continue
                row = self._insert("order", order, "reject", TIMEOUT, AUTO_ACTOR, AUTO_NAME, 0, "executing", 0)
            self._guard(self._commit, row, "executing")

    def deliver(self, channel):
        """Send the next notice of this channel, one request at most.

        -> True: call again, there may be more; False: nothing to do now. No lock
        and no transaction is held during the request, only the channel is marked
        as sending. Notices leave in the order in which the facts happened.
        """
        if channel not in CHANNELS:
            raise ValueError("Unknown channel")
        if self.notifier is None:
            return False
        sending, mine = (str(self.path.resolve()), channel), channel + ":%"
        with _SENDING_GUARD:
            if sending in _SENDING:
                return False
            _SENDING.add(sending)
        try:
            for row in self._rows("state='sending' AND customer_id LIKE ?", mine):
                self._guard(lambda row: self._finish_sending(row, "unknown", None), row, "sending")
            rows = self._rows("state='notifying' AND customer_id LIKE ? ORDER BY committed_at,id LIMIT 1", mine)
            return bool(rows) and self._guard(self._notify, rows[0], "notifying")
        finally:
            with _SENDING_GUARD:
                _SENDING.discard(sending)

    def _rows(self, condition, *values):
        return self.db.execute("SELECT * FROM panel_decisions WHERE " + condition, values).fetchall()

    def _guard(self, step, row, state):
        """One broken row never blocks the others. -> False: database busy, try later.

        Only the state this step started from is closed: another thread may have
        carried the row further, or even be sending it."""
        with contextlib.suppress(sqlite3.OperationalError):
            try:
                step(row)
            except sqlite3.OperationalError:
                raise
            except Exception as error:
                self._close(row, state, "internal:" + type(error).__name__,
                            f"{self._name(row['kind'], row['number'])}: внутренняя ошибка, проверьте карточку "
                            "и напишите гостю сами", error=True)
            return True
        return False

    def _move(self, row, old, new, event=None, **fields):
        """Compare-and-set of the state together with its event row."""
        names = "".join(f",{name}=?" for name in fields)
        with panel_db.transaction(self.db):
            moved = self.db.execute(f"UPDATE panel_decisions SET state=?{names} WHERE id=? AND state=?",
                                    (new, *fields.values(), row["id"], old)).rowcount == 1
            if moved and event:
                self._log(event[0], row["customer_id"], event[1], row["receipt_id"])
        return moved

    def _close(self, row, old, outcome, text, *, error=False):
        self._move(row, old, "closed", ("error" if error else "decision", text),
                   outcome=outcome, finished_at=utc_iso(self.now()))

    def _commit(self, row):
        kind, number, action = row["kind"], row["number"], row["action"]
        name, target = self._name(kind, number), TARGETS[action]
        item = self._item(kind, number)
        if item is None:
            return self._close(row, "executing", "missing", name + ": карточка не найдена", error=True)

        def changed(outcome="changed"):
            self._close(row, "executing", outcome,
                        self._situation(kind, self._item(kind, number)) + ", решение из панели не применено")

        event = self._event(kind, number, target)
        if event is None:
            # Rejecting what a colleague has just accepted in Telegram is a
            # legal store transition, but not what this barista decided. The
            # store repeats this check inside its transaction (expected). Ready
            # needs none: both its source statuses are right for it.
            if item["status"] not in (("accepted", "preparing") if action == "ready" else ("pending",)):
                return changed()
            if (kind == "booking" and action == "accept" and _time(item["starts_at"]) <= self.now()
                    and self.now() > _time(row["due_at"]) + LATE_GRACE):
                return self._close(row, "executing", "expired",
                                   name + ": время столика прошло раньше, чем решение применилось", error=True)
            automatic = row["reason"] == TIMEOUT
            if not automatic and not self._authorized(row["actor_id"]):
                return self._close(row, "executing", "key_revoked",
                                   f"{name}: ключ сотрудника ({row['actor_name']}) отозван, решение не применено",
                                   error=True)
            staff_ids = self.store.staff_ids
            try:
                if automatic:
                    self.store.staff_ids = frozenset((AUTO_ACTOR,))
                self._transition(kind, row["actor_id"], number, target,
                                 expected=None if action == "ready" else "pending")
            except OrderConflict:
                return changed()
            finally:
                self.store.staff_ids = staff_ids
            event = self._event(kind, number, target)
        if event["actor_id"] == row["customer_id"]:
            return changed("guest_cancelled")
        now, item = self.now(), self._item(kind, number)
        done = {"outcome": "committed" if event["actor_id"] == str(row["actor_id"]) else "already",
                "committed_at": utc_iso(event["created_at"])}
        order, booking = {"accept": ("принят", "подтверждена"), "reject": ("отклонён", "отклонена"),
                          "ready": ("готов", "")}[action]
        text = f"{name} {order if kind == 'order' else booking} ({row['actor_name']})"
        if row["reason"]:
            text += ", причина: " + {**REASONS, TIMEOUT: TIMEOUT_TEXT}[row["reason"]]
        if kind == "booking" and action == "reject" and self._is_stale(kind, item):
            return self._move(row, "executing", "done", ("decision", text + "; гостю не писали: прошло больше суток"),
                              delivery="skipped", finished_at=utc_iso(now), **done)
        self._move(row, "executing", "notifying", ("decision", text),
                   notice=notice_text(kind, action, item, row["reason"], now=now), **done)

    def _notify(self, row):
        name, now = self._name(row["kind"], row["number"]), self.now()
        item = self._item(row["kind"], row["number"])
        still_true = {"accept": ("accepted", "preparing"), "reject": ("cancelled",), "ready": ("ready",)}
        skipped = {"delivery": "skipped", "finished_at": utc_iso(now)}
        if item is None or item["status"] not in still_true[row["action"]]:
            self._move(row, "notifying", "done",
                       ("decision", name + ": статус уже сменился, прежнее уведомление не отправлено"), **skipped)
            return
        if now > _time(row["committed_at"]) + NOTICE_TTL:
            self._move(row, "notifying", "done",
                       ("error", name + ": уведомление не ушло вовремя, напишите гостю сами"), **skipped)
            return
        if not self._move(row, "notifying", "sending"):
            return
        # From here on a crash leaves "sending": the outcome is unknown.
        try:
            result = self.notifier.send(row["customer_id"], row["notice"])
            delivery, message_id = result.get("status"), result.get("message_id")
        except Exception:
            delivery, message_id = "unknown", None
        self._finish_sending(row, delivery if delivery in ("sent", "failed") else "unknown", message_id)

    def _finish_sending(self, row, delivery, message_id):
        name = self._name(row["kind"], row["number"])
        event = {"sent": None,
                 "failed": ("error", name + ": уведомление не доставлено, напишите гостю сами"),
                 "unknown": ("error", name + ": неизвестно, дошло ли уведомление; повторно не отправляем")}[delivery]
        self._move(row, "sending", "done", event, delivery=delivery, finished_at=utc_iso(self.now()),
                   message_id=None if message_id is None else str(message_id))
