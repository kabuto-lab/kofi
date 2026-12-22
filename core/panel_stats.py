"""Day statistics of the operator panel (getToday). Strictly read-only.

Every source is opened with mode=ro on the calling thread and closed at once, so
the bot stays the only writer and is never blocked (all files are in WAL mode).
Definitions follow the owner's daily summary (kofe_daily.py):
- the day is a Moscow day; a turn belongs to the day of the guest's message;
- a turn with dialogue_mode "test" is training and is not counted;
- a reply is a turn whose delivery is confirmed: status sent or partial; a
  barista's reply (panel or the cafe's phone) counts too, on the day it was sent;
  a notice of the cafe about an order does not.
A missing file or table means "nothing yet". An unreadable file raises
sqlite3.Error: the panel must show a failure, never a false zero.
"""
import contextlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .panel_contract import utc_iso
from .panel_db import FILENAME as PANEL_DB

ZONE = ZoneInfo("Europe/Moscow")
JOURNALS = (("telegram", "tg", "telegram.sqlite3"), ("whatsapp", "wa", "whatsapp.sqlite3"))
ORDERS_DB = "paradnaya.sqlite"
EVENT_LIMIT = 30
# The panel draws 9:00-21:00. The cafe works round the clock, so an hour outside
# this range is added when it has replies: the bars always sum to repliesSent.
CHART_HOURS = range(9, 22)
INTERRUPTED = "interrupted_processing_no_automatic_retry"
# Guest messages the bot left to the barista: a paused chat, an old WhatsApp message.
UNANSWERED = ("operator_paused", "operator_paused_not_recorded", "stale_not_answered")
# A barista may answer after midnight what was written before it.
LOOKBACK = timedelta(days=1)
SENDING_MAX = timedelta(seconds=120)  # As panel_handoff: later the outcome is unknown.

# Same precedence as read_turns() of the daily summary. state_before is an extra
# fallback for a turn interrupted before its result was recorded.
_TEST = """COALESCE(
 CASE WHEN json_valid(state_after) THEN json_extract(state_after,'$.dialogue_mode') END,
 CASE WHEN json_valid(intended) THEN json_extract(intended,'$.trace.dialogue_mode') END,
 CASE WHEN json_valid(intended) AND json_extract(intended,'$.mode') LIKE 'test:%' THEN 'test' END,
 CASE WHEN json_valid(state_before) THEN json_extract(state_before,'$.dialogue_mode') END,
 'order')='test'"""

_ORDER_TEXTS = {
    "cafe_orders": {
        "waiting": "Заказ №{} ждёт кофейню", "new": "Новый заказ №{}", "accepted": "Заказ №{} принят",
        "rejected": "Заказ №{} отклонён", "guest": "Гость отменил заказ №{}",
        "cancelled": "Кофейня отменила заказ №{}", "preparing": "Заказ №{} готовится",
        "ready": "Заказ №{} готов", "issued": "Заказ №{} выдан"},
    "table_bookings": {
        "waiting": "Заявка на столик №{} ждёт кофейню", "new": "Новая заявка на столик №{}",
        "accepted": "Заявка на столик №{} подтверждена", "rejected": "Заявка на столик №{} отклонена",
        "guest": "Гость отменил заявку на столик №{}", "cancelled": "Кофейня отменила заявку на столик №{}",
        "issued": "Заявка на столик №{} завершена"},
}


@contextlib.contextmanager
def _reader(path):
    """Read-only connection, or None when the file does not exist yet."""
    if not path.exists():
        yield None
        return
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1, isolation_level=None)
    try:
        db.execute("PRAGMA query_only=ON")
        yield db
    finally:
        db.close()


def _exists(db, table):
    return db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                         (table,)).fetchone() is not None


def _time(value):
    """CURRENT_TIMESTAMP ("YYYY-MM-DD HH:MM:SS", UTC) or ISO 8601 with an offset."""
    stamp = datetime.fromisoformat(value)
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)


def _sql(stamp):
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _dative(name):
    """«Анне», «гостю: Иван». Only Russian names in -а/-я decline without a dictionary."""
    if not name:
        return "гостю"
    if re.fullmatch(r"[А-ЯЁ][а-яё]+", name):
        if name.endswith("ия"):
            return name[:-1] + "и"
        if name.endswith("я") or re.search(r"[^аеёиоуыэюя]а$", name):
            return name[:-1] + "е"
    return "гостю: " + name


class _Day:
    """Collects one day; nothing here outlives a single call."""

    def __init__(self, start, end, now):
        self.start, self.end, self.now = start, end, now
        self.window = (_sql(start), _sql(end))
        self.lookback = _sql(start - LOOKBACK)
        self.replies, self.waits, self.events = [], [], []
        self.new_dialogs = 0
        self.decided = set()    # (kind, number) with the cafe's answer today
        self.names = {}         # customer_id -> name from panel_contacts
        self.talks = {}         # customer_id -> [(time, what, id)] where a barista or a pause took part
        self.recorded = set()   # (customer_id, update id) of phone replies found in handoff_messages
        self.open = set()       # (kind, number) decided in the panel, still within the undo term
        self.panel_log = False  # panel_decisions writes its own events

    def event(self, at, kind, ident, text, *args):
        # The text is built only for the few events that are shown.
        self.events.append((at, len(self.events), kind, ident, text, args))

    def panel(self, db):
        """Tables of panel_handoff and panel_decisions, each may be absent."""
        today = "datetime({0})>=? AND datetime({0})<? AND customer_id NOT LIKE '%:demo:%'"
        if _exists(db, "panel_contacts"):
            self.names = dict(db.execute("SELECT customer_id,name FROM panel_contacts WHERE name IS NOT NULL"))
        if _exists(db, "handoff_messages"):
            # sender 'cafe' is a notice about an order: nobody's reply to the guest.
            for ident, guest, sender, status, ref, created, finished in db.execute(
                    "SELECT id,customer_id,sender,status,ref,created_at,finished_at FROM handoff_messages "
                    "WHERE sender IN ('guest','operator') AND " + today.format("created_at") + " ORDER BY id",
                    (self.lookback, self.window[1])):
                # finished_at of a phone reply (it has a ref) is the phone's own clock: after
                # an outage it is hours before the question. created_at keeps their order.
                at = _time(created if ref is not None else finished or created)
                if status == "sending" and self.now - at > SENDING_MAX:
                    status = "unknown"
                # ref: the update id of the same message in the channel journal.
                if sender == "operator" and ref is not None:
                    self.recorded.add((guest, ref))
                self.talks.setdefault(guest, []).append(
                    (at, "guest", f"row{ident}" if ref is None else ref) if sender == "guest" else (at, status, ident))
        if _exists(db, "panel_decisions"):
            for receipt, kind, number, action, name, at in db.execute(
                    "SELECT receipt_id,kind,number,action,actor_name,created_at FROM panel_decisions "
                    "WHERE state IN ('waiting','executing') AND action<>'ready' AND " + today.format("created_at"),
                    self.window):
                self.open.add((kind, number))
                subject = "Заказ" if kind == "order" else "Заявка на столик"
                button = "Принять" if action == "accept" else "Отклонить"
                self.event(_time(at), "decision", receipt, f"{subject} №{number}: нажато «{button}» ({name})")
        if _exists(db, "panel_decision_events"):
            self.panel_log = True
            for ident, at, kind, text in db.execute(
                    "SELECT id,at,kind,text FROM panel_decision_events WHERE " + today.format("at"), self.window):
                self.event(_time(at), kind, f"decision_{ident}", text)

    def journal(self, db, channel, prefix):
        """One turn = one inbound row with its own delivery status."""
        if not _exists(db, "dialogue_audit"):
            return
        scope = channel + ":"
        if channel == "telegram":
            bot = db.execute("SELECT value FROM metadata WHERE key='bot_id'").fetchone()
            scope += (bot[0] if bot else "") + ":"
        # A guest with a hidden number: the journal has only a conditional chat_id,
        # the real key lid<digits> is in wa_contacts of the same file.
        hidden = {}
        if channel == "whatsapp" and _exists(db, "wa_contacts"):
            hidden = dict(db.execute("SELECT chat_id,chat_key FROM wa_contacts WHERE chat_key LIKE 'lid%'"))
        numbers = {scope + key: chat for chat, key in hidden.items()}
        rows = db.execute(
            f"SELECT update_id,chat_id,status,reason,created_at,updated_at,delivered<>'[]',{_TEST} "
            "FROM dialogue_audit WHERE created_at>=? AND created_at<? ORDER BY created_at,update_id",
            self.window).fetchall()
        first = {}
        for ident, chat, status, reason, created, updated, delivered, test in rows:
            if test:
                continue
            created, guest = _time(created), f"{scope}{hidden.get(chat, chat)}"
            first.setdefault(chat, created)
            if reason in UNANSWERED:
                self.talks.setdefault(guest, [])
            answered = status in ("sent", "partial") and delivered
            key = f"{prefix}_{ident}"
            if answered:
                sent = _time(updated)
                self.replies.append(created)
                self.waits.append(max(0.0, (sent - created).total_seconds()))
                if status == "sent":
                    self.event(sent, "reply", key, "Ответили {}", guest)
            if status == "partial":
                self.event(_time(updated), "error", key, "Ответ {} дошёл не полностью", guest)
            elif status == "failed":
                self.event(_time(updated), "error", key, "Не удалось отправить ответ {}", guest)
            elif status == "uncertain":
                self.event(_time(updated), "error", key, "Ответ {} прерван перезапуском бота"
                           if reason == INTERRUPTED else "Неизвестно, дошёл ли ответ {}", guest)
        for chat, at in first.items():
            # «Новый» = no working turn in the journal before today (it keeps 30 days).
            if db.execute(f"SELECT 1 FROM dialogue_audit WHERE chat_id=? AND created_at<? AND NOT {_TEST} LIMIT 1",
                          (chat, self.window[0])).fetchone() is None:
                self.new_dialogs += 1
                key = hidden.get(chat, chat)
                self.event(at, "new", f"new_{prefix}_{key}", "Новый диалог: {}", f"{scope}{key}")
        if channel == "whatsapp" and _exists(db, "updates"):
            # Written to the guest from the cafe's own phone: a barista's reply. It is
            # normally in handoff_messages with this update id as ref and is taken from
            # there; the journal alone has it when the panel database was not available.
            # Whole seconds: the end is taken, so a question of that second stays before it.
            for ident, chat, at in db.execute(
                    "SELECT update_id,chat_id,updated_at FROM updates WHERE state='ignored' AND updated_at>=? AND updated_at<? "
                    "AND json_valid(outcome) AND json_extract(outcome,'$.reason') IN "
                    "('written_from_the_phone','phone_reply_recorded')", (self.lookback, self.window[1])):
                guest = f"{scope}{hidden.get(chat, chat)}"
                if (guest, ident) not in self.recorded:
                    self.talks.setdefault(guest, []).append(
                        (_time(at) + timedelta(milliseconds=999), "sent", f"phone_{ident}"))
        # The bot's side of the conversations in which a barista took part.
        for guest, talk in self.talks.items():
            if not guest.startswith(scope):
                continue
            key = guest[len(scope):]
            paused = {ident for _, what, ident in talk if what == "guest"}
            chat = numbers.get(guest) if key.startswith("lid") else int(key)
            for ident, created, updated, reason, delivered in db.execute(
                    "SELECT update_id,created_at,updated_at,reason,status IN ('sent','partial') AND delivered<>'[]' "
                    f"FROM dialogue_audit WHERE chat_id=? AND created_at>=? AND created_at<? AND NOT {_TEST}",
                    (chat, self.lookback, self.window[1])).fetchall():
                if ident in paused:
                    continue  # The same message, already taken from handoff_messages.
                talk.append((_time(created), "guest", ident if reason in UNANSWERED else None))
                if delivered:
                    talk.append((_time(updated), "bot", None))

    def barista(self):
        """Replies from the panel and from the cafe's phone. The wait is counted from
        the first message that nobody answered; messages of a paused chat that are
        still without an answer do not enter the average and are shown as an event."""
        for guest, talk in self.talks.items():
            waiting, paused = None, []
            for at, what, ident in sorted(talk, key=lambda item: item[0]):
                if what == "guest":
                    waiting = waiting or at
                    if ident is not None:
                        paused.append(at)
                elif what == "bot":
                    waiting, paused = None, []
                elif self.start <= at < self.end:
                    key = f"staff_{ident}"
                    if what == "sent":
                        self.replies.append(at)
                        if waiting:
                            self.waits.append(max(0.0, (at - waiting).total_seconds()))
                        self.event(at, "reply", key, "Ответили {}", guest)
                    elif what == "failed":
                        self.event(at, "error", key, "Не удалось отправить ответ {}", guest)
                    elif what == "unknown":
                        self.event(at, "error", key, "Неизвестно, дошёл ли ответ {}", guest)
                if what == "sent":
                    waiting, paused = None, []
            if paused:
                prefix = "wa" if guest.startswith("whatsapp:") else "tg"
                self.event(paused[-1], "new", f"unanswered_{prefix}_{guest.rsplit(':', 1)[1]}",
                           "Без ответа: {}, сообщений: %d" % len(paused), guest)

    def orders(self, db, table, events, key, prefix):
        if not _exists(db, events):
            return
        texts = _ORDER_TEXTS[table]
        between = "datetime(e.created_at)>=? AND datetime(e.created_at)<?"
        rows = db.execute(
            f"SELECT e.id,e.{key},e.previous_status,e.status,e.created_at,o.status,e.actor_id,o.customer_id "
            f"FROM {events} e JOIN {table} o ON o.id=e.{key} "
            f"WHERE {between} AND o.customer_id NOT LIKE '%:demo:%' ORDER BY e.id", self.window).fetchall()
        for ident, number, previous, status, at, current, actor, customer in rows:
            by_guest = actor == customer
            # A decision = the cafe's answer to a waiting order or table request.
            if previous == "pending" and not by_guest:
                self.decided.add((prefix, number))
            if self.panel_log and actor.startswith("-"):
                continue  # Done in the panel: panel_decisions has already described it.
            if previous is None:
                name = "waiting" if current == "pending" and (prefix, number) not in self.open else "new"
            elif status == "cancelled":
                name = "guest" if by_guest else "rejected" if previous == "pending" else "cancelled"
            else:
                name = status
            if name in texts:
                self.event(_time(at), "decision", f"{prefix}_event_{ident}", texts[name].replace("{}", str(number)))

    def result(self):
        waits, hours = self.waits, {}
        for at in self.replies:
            hour = at.astimezone(ZONE).hour
            hours[hour] = hours.get(hour, 0) + 1
        if hours:
            current = self.now.astimezone(ZONE).hour
            # Up to the current hour: the panel marks the last bar as "now".
            for hour in [h for h in CHART_HOURS if h <= current] + [current]:
                hours.setdefault(hour, 0)
        return {"repliesSent": len(self.replies), "newDialogs": self.new_dialogs,
                "decisionsMade": len(self.decided | self.open),
                "avgReplySeconds": round(sum(waits) / len(waits), 1) if waits else None,
                "hourly": [{"hour": hour, "replies": hours[hour]} for hour in sorted(hours)],
                "events": self.last_events()}

    def last_events(self):
        """Newest first. A run of replies to one guest is one line: the panel has
        room for a few events and a lively dialogue must not push out an order."""
        shown, previous = [], None
        for at, _, kind, ident, text, args in sorted(self.events, key=lambda e: e[:2], reverse=True):
            run = (kind, args) if kind == "reply" else None
            if run and run == previous:
                continue
            previous = run
            if args:
                name = self.names.get(args[0], "")
                text = text.format((name or "гость") if kind == "new" else _dative(name))
            shown.append({"id": ident, "at": utc_iso(at), "kind": kind, "text": text})
            if len(shown) == EVENT_LIMIT:
                break
        return shown


def today(state_dir, now=None):
    """Contract type Today for the Moscow day that contains `now` (aware datetime)."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    state = Path(state_dir)
    start = datetime.combine(now.astimezone(ZONE).date(), datetime.min.time(), ZONE)
    day = _Day(start, start + timedelta(days=1), now)
    with _reader(state / PANEL_DB) as db:
        day.panel(db)
    for channel, prefix, filename in JOURNALS:
        with _reader(state / filename) as db:
            day.journal(db, channel, prefix)
    day.barista()
    with _reader(state / ORDERS_DB) as db:
        day.orders(db, "cafe_orders", "order_events", "order_id", "order")
        day.orders(db, "table_bookings", "booking_events", "booking_id", "booking")
    return day.result()
