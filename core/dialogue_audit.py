"""Private, bounded diagnostic transcript in the existing Telegram SQLite file.

This is evidence of handling and delivery, not conversational model memory.
Only confirmed HTTP receipts count as delivered; an interrupted attempt remains
uncertain and must never be resent automatically.
"""
from __future__ import annotations

import json
import os
import re


def scrub(value, limit=20000):
    """Keep useful conversation text while excluding common credential shapes."""
    if not isinstance(value, str):
        return ""
    for key in ("KOFE_TELEGRAM_TOKEN", "KOFE_LLM_API_KEY"):
        secret = os.environ.get(key)
        if secret:
            value = value.replace(secret, "[REDACTED]")
    patterns = [
        r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b",
        r"\bsk-[A-Za-z0-9_-]{15,}\b",
        r"\bBearer\s+\S+",
        r"\b(?:authorization|api[_ -]?key|token|password|пароль|cvv|cvc|код\s+из\s+смс|код\s+из\s+sms)\s*[:=]?\s*\S+",
        r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)",
    ]
    for pattern in patterns:
        value = re.sub(pattern, "[REDACTED]", value, flags=re.I)
    return value[:limit] + ("…[truncated]" if len(value) > limit else "")


def _bounded(value, depth=0):
    """JSON-safe, size-bounded copy of a small code-built trace."""
    if depth > 3:
        return None
    if isinstance(value, dict):
        return {scrub(str(k), 40): _bounded(v, depth + 1) for k, v in list(value.items())[:12]}
    if isinstance(value, (list, tuple)):
        return [_bounded(v, depth + 1) for v in list(value)[:12]]
    if isinstance(value, bool) or value is None or type(value) is int:
        return value
    return scrub(str(value), 120)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def callback_action(value):
    # Never retain confirmation/cancellation tokens, even though chat-scoped.
    scope = re.match(r'^m:([ot]):', value or '')
    if scope:
        return 'm:' + scope[1] + ':' + callback_action(value[scope.end():])
    match = re.match(r"^([a-z_]{1,32}):([a-z_]{1,32})(?::|$)", value or "")
    return ":".join(match.groups()) if match else "callback"


def state_summary(operator, customer):
    """Allowlist state, without history, free notes or internal quote keys."""
    store = getattr(operator, "store", None)
    getter = getattr(store, "get_session", None)
    if not callable(getter):
        return {}
    state = getter(customer)
    if not isinstance(state, dict):
        return {}
    result = {}
    for key in ("focus_code", "last_action", "requested_pickup_at"):
        if isinstance(state.get(key), str):
            result[key] = scrub(state[key], 100)
    cart = []
    for line in state.get("cart", [])[:20]:
        if not isinstance(line, dict):
            continue
        clean = {}
        if isinstance(line.get("code"), str):
            clean["code"] = scrub(line["code"], 30)
        for key in ("quantity", "unit_price_rub", "volume_ml"):
            if type(line.get(key)) is int:
                clean[key] = line[key]
        clean["modifiers"] = [scrub(x, 60) for x in line.get("modifiers", [])[:20] if isinstance(x, str)]
        cart.append(clean)
    result["cart"] = cart
    # Pending steps decide what a following "да" does; record them without tokens.
    offer = state.get("offer")
    if isinstance(offer, dict):
        items = offer.get("items") if isinstance(offer.get("items"), list) else [offer]
        result["offer"] = [scrub(x.get("code", ""), 10) for x in items[:5] if isinstance(x, dict)]
    result["quote_ready"] = bool(state.get("quote_key"))
    if isinstance(state.get("booking_form"), dict):
        result["booking_form"] = sorted(scrub(k, 20) for k in state["booking_form"])[:5]
    if state.get("pending_time_target"):
        result["time_target_question"] = True
    result["total_rub"] = sum(x.get("quantity", 0) * x.get("unit_price_rub", 0) for x in cart)
    for key, method in (("last_order_id", "get_order"), ("last_booking_id", "get_booking")):
        number = state.get(key)
        lookup = getattr(store, method, None)
        if type(number) is int and callable(lookup):
            row = lookup(customer, number)
            if row:
                result[key] = number
                result[key.replace("_id", "_status")] = scrub(row.get("status", ""), 40)
    return result


class DialogueAudit:
    """Uses Journal's connection/transactions, with additive backward-safe schema."""

    def __init__(self, db, retention_days=30, per_chat=2000, total=50000):
        if min(retention_days, per_chat, total) < 1:
            raise ValueError("Invalid audit retention")
        self.db = db
        self.retention_days, self.per_chat, self.total = retention_days, per_chat, total
        db.executescript("""
            CREATE TABLE IF NOT EXISTS dialogue_audit (
                update_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                input_kind TEXT NOT NULL,
                input_text TEXT NOT NULL,
                input_message_id INTEGER,
                state_before TEXT NOT NULL DEFAULT '{}',
                state_after TEXT NOT NULL DEFAULT '{}',
                intended TEXT NOT NULL DEFAULT '{}',
                delivered TEXT NOT NULL DEFAULT '[]',
                attempted TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'processing',
                reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS dialogue_audit_chat_time ON dialogue_audit(chat_id, created_at, update_id);
            CREATE INDEX IF NOT EXISTS dialogue_audit_time ON dialogue_audit(created_at, update_id);
        """)
        with db:
            db.execute("UPDATE dialogue_audit SET status='uncertain',reason='interrupted_processing_no_automatic_retry',updated_at=CURRENT_TIMESTAMP WHERE status='processing'")
        self.prune()

    def prune(self, chat_id=None):
        with self.db:
            self.db.execute("DELETE FROM dialogue_audit WHERE created_at < datetime('now', ?)", (f"-{self.retention_days} days",))
            if chat_id is not None:
                self.db.execute("DELETE FROM dialogue_audit WHERE chat_id=? AND update_id NOT IN (SELECT update_id FROM dialogue_audit WHERE chat_id=? ORDER BY created_at DESC,update_id DESC LIMIT ?)", (chat_id, chat_id, self.per_chat))
            self.db.execute("DELETE FROM dialogue_audit WHERE update_id NOT IN (SELECT update_id FROM dialogue_audit ORDER BY created_at DESC,update_id DESC LIMIT ?)", (self.total,))

    def begin(self, update_id, chat_id, text, *, callback=False, message_id=None):
        with self.db:
            self.db.execute("INSERT INTO dialogue_audit(update_id,chat_id,input_kind,input_text,input_message_id) VALUES(?,?,?,?,?)",
                            (update_id, chat_id, "callback" if callback else "message",
                             callback_action(text) if callback else scrub(text, 12000),
                             message_id if type(message_id) is int else None))
        self.prune(chat_id)

    def before(self, update_id, value):
        with self.db:
            self.db.execute("UPDATE dialogue_audit SET state_before=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (encoded(value), update_id))

    def plan(self, update_id, response, after):
        intended = {"text": scrub(response["text"]), "photo_ids": [scrub(x, 80) for x in response.get("photo_ids", [])[:10]],
                    "mode": scrub(response["mode"], 100), "action": after.get("last_action", "")}
        trace = response.get("trace")
        if isinstance(trace, dict):
            # Which handler answered, what the model proposed and what actually changed.
            intended["trace"] = _bounded(trace)
        with self.db:
            self.db.execute("UPDATE dialogue_audit SET intended=?,state_after=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (encoded(intended), encoded(after), update_id))

    def attempt(self, update_id, kind, index, photo_id=None):
        item = {"kind": kind, "index": index}
        if photo_id is not None:
            item["photo_id"] = scrub(photo_id, 80)
        with self.db:
            previous = json.loads(self.db.execute("SELECT attempted FROM dialogue_audit WHERE update_id=?", (update_id,)).fetchone()[0])
            self.db.execute("UPDATE dialogue_audit SET attempted=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (encoded(previous + [item]), update_id))

    def receipt(self, update_id, receipt, *, text=None, photo_id=None):
        item = dict(receipt)
        if text is not None:
            item["text"] = scrub(text)
        if photo_id is not None:
            item["photo_id"] = scrub(photo_id, 80)
        with self.db:
            previous = json.loads(self.db.execute("SELECT delivered FROM dialogue_audit WHERE update_id=?", (update_id,)).fetchone()[0])
            self.db.execute("UPDATE dialogue_audit SET delivered=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (encoded(previous + [item]), update_id))

    def finish(self, update_id, status, reason="", after=None):
        # Called inside Journal.finish transaction so delivery and dedup agree.
        if after is None:
            self.db.execute("UPDATE dialogue_audit SET status=?,reason=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (status, reason, update_id))
        else:
            self.db.execute("UPDATE dialogue_audit SET status=?,reason=?,state_after=?,updated_at=CURRENT_TIMESTAMP WHERE update_id=?", (status, reason, encoded(after), update_id))

    def read(self, chat_id, limit=100):
        """Read one explicitly selected chat; never silently export all customers."""
        limit = max(1, min(int(limit), self.per_chat))
        rows = self.db.execute("SELECT update_id,input_kind,input_text,input_message_id,state_before,state_after,intended,delivered,attempted,status,reason,created_at,updated_at FROM dialogue_audit WHERE chat_id=? ORDER BY update_id DESC LIMIT ?", (chat_id, limit)).fetchall()
        fields = ("update_id", "input_kind", "input_text", "input_message_id", "state_before", "state_after", "intended", "delivered", "attempted", "status", "reason", "created_at", "updated_at")
        result = []
        for row in reversed(rows):
            value = dict(zip(fields, row))
            for key in ("state_before", "state_after", "intended", "delivered", "attempted"):
                value[key] = json.loads(value[key])
            result.append(value)
        return result
