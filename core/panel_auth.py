"""Staff keys, roles, action journal and rate limits of the operator panel.

A key is 256 random bits, shown once and stored only as SHA-256: with that much
entropy a salt or a slow hash adds nothing.  Revocation is read from the
database on every request, so it acts at once.  The journal never receives
guest text, a guest phone number or a key.  Every call opens its own SQLite
connection, so one PanelAuth may be shared by all threads of the service.
"""
import contextlib
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from . import panel_db
from .panel_contract import PanelError, ROLES, utc_iso

KEY = re.compile(r"kofe_[A-Za-z0-9_-]{43}")
DIGEST = re.compile(r"[0-9a-f]{64}")
BEARER = re.compile(r"Bearer +(\S+)", re.IGNORECASE)
BOOTSTRAP_ENV = "KOFE_PANEL_ADMIN_KEY_SHA256"
BOOTSTRAP_NAME = "Администратор"
MAX_ACTIVE_KEYS = 50
MAX_NAME = 60
AUDIT_DAYS = 365
TOUCH_SECONDS = 300
KEY_RATE, KEY_BURST = 5.0, 60          # one staff key: requests per second, reserve
BAD_RATE, BAD_BURST = 10 / 60, 10      # unknown keys from one address
BAD_AUDIT_SECONDS = 600
GUEST_DAYS = 30                        # as dialogue_audit of the channel journals
PURGE_SECONDS = 24 * 3600
# Tables of the other panel modules in the same file that hold guest data, and
# when a row may go. A contact or a summary comes back with the next message.
# handoff_flags stays: its counter tells a session about a later pause.
GUEST_TABLES = {
    "handoff_messages": "substr(created_at,1,10)<:day",
    "panel_contacts": "substr(updated_at,1,10)<:day",
    "panel_summaries": "substr(created_at,1,10)<:day",
    "panel_decisions": "finished_at IS NOT NULL AND substr(finished_at,1,10)<:day",
    "panel_decision_events": "substr(at,1,10)<:day",
}

ACTION = re.compile(r"[A-Za-z]{1,40}")
RESULT = re.compile(r"[a-z_]{1,32}")
TARGET = re.compile(r"tg_-?\d{1,20}|(?:order|booking|key)_\d{1,12}|all|whatsapp")
GUEST_PHONE = re.compile(r"(?:wa_|whatsapp:)(?:lid|\+)?(\d{4,20})")
GUEST_TELEGRAM = re.compile(r"telegram:\d{1,20}:(-?\d{1,20})")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS panel_keys(
        key_id INTEGER PRIMARY KEY AUTOINCREMENT, digest TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('operator','admin')),
        created_at TEXT NOT NULL, created_by INTEGER NOT NULL,
        revoked_at TEXT, revoked_by INTEGER, last_used_at TEXT)""",
    # A used hash stays here for good: leaving it in the environment after the
    # key was revoked must not bring the key back.
    """CREATE TABLE IF NOT EXISTS panel_key_bootstrap(
        digest TEXT PRIMARY KEY, key_id INTEGER NOT NULL, adopted_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS panel_audit(
        id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, key_id INTEGER NOT NULL,
        name TEXT NOT NULL, role TEXT NOT NULL, action TEXT NOT NULL,
        target TEXT NOT NULL, result TEXT NOT NULL)""",
    """CREATE TRIGGER IF NOT EXISTS panel_keys_final BEFORE UPDATE ON panel_keys
        WHEN NEW.key_id<>OLD.key_id OR NEW.digest<>OLD.digest OR NEW.role<>OLD.role
          OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS NOT OLD.revoked_at)
        BEGIN SELECT RAISE(ABORT,'panel key is final'); END""",
    """CREATE TRIGGER IF NOT EXISTS panel_audit_no_update BEFORE UPDATE ON panel_audit
        BEGIN SELECT RAISE(ABORT,'panel audit is append-only'); END""",
    f"""CREATE TRIGGER IF NOT EXISTS panel_audit_no_delete BEFORE DELETE ON panel_audit
        WHEN OLD.at >= strftime('%Y-%m-%dT%H:%M:%S','now','-{AUDIT_DAYS} days')
        BEGIN SELECT RAISE(ABORT,'panel audit is append-only'); END""",
)


@dataclass(frozen=True)
class Actor:
    key_id: int
    name: str
    role: str

    @property
    def actor_id(self):
        """Negative, so it never equals a Telegram user id in KOFE_STAFF_IDS."""
        return -(1000 + self.key_id)

    @property
    def is_admin(self):
        return self.role == "admin"


NOBODY = Actor(0, "Неизвестный ключ", "none")


def new_key():
    return "kofe_" + secrets.token_urlsafe(32)


def digest(key):
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def client_ip(peer, real_ip):
    """Address for the bad-key limit.

    Behind nginx every peer is 127.0.0.1.  X-Real-IP is trusted only from a
    loopback peer, because our nginx location overwrites it with $remote_addr;
    X-Forwarded-For is never read, its left part is written by the client.
    `real_ip` is the list of X-Real-IP values (headers.get_all).
    """
    def parse(value):
        address = ipaddress.ip_address(value.strip())
        return getattr(address, "ipv4_mapped", None) or address

    try:
        address = parse(peer)
        if address.is_loopback:
            values = list(real_ip or ())
            if len(values) != 1:
                return "local"
            address = parse(values[0])
    except (ValueError, AttributeError):
        return "local"
    if address.version == 6:  # one subscriber owns a whole /64
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


class RateLimiter:
    """Token buckets in memory, bounded, safe for threads."""

    def __init__(self, rate, burst, max_keys=4096, clock=time.monotonic):
        self.rate, self.burst, self.max_keys, self.clock = rate, burst, max_keys, clock
        self.lock = threading.Lock()
        self.buckets = OrderedDict()

    def allow(self, key):
        with self.lock:
            now = self.clock()
            left, seen = self.buckets.pop(key, (self.burst, now))
            left = min(self.burst, left + max(0.0, now - seen) * self.rate)
            allowed = left >= 1
            self.buckets[key] = (left - 1 if allowed else left, now)
            while len(self.buckets) > self.max_keys:
                self.buckets.popitem(last=False)
            return allowed


class PanelAuth:
    """`bootstrap` is the SHA-256 of the first admin key, see _adopt()."""

    def __init__(self, path, bootstrap=None, clock=time.monotonic):
        self.path, self.clock = path, clock
        self.key_limit = RateLimiter(KEY_RATE, KEY_BURST, clock=clock)
        self.bad_limit = RateLimiter(BAD_RATE, BAD_BURST, clock=clock)
        self.lock = threading.Lock()
        self.touched = {}
        self.bad_audited = None
        self.purged = clock()
        with self._db() as db:
            for statement in SCHEMA:
                db.execute(statement)
        self.purge()
        # 'absent' | 'invalid' | 'adopted' | 'already_used'; safe to log.
        self.bootstrap_status = self._adopt(
            os.environ.get(BOOTSTRAP_ENV, "") if bootstrap is None else bootstrap)

    @contextlib.contextmanager
    def _db(self):
        db = panel_db.connect(self.path)
        try:
            yield db
        finally:
            db.close()

    @contextlib.contextmanager
    def _write(self):
        with self._db() as db, panel_db.transaction(db):
            yield db

    # --- first admin -----------------------------------------------------
    def _adopt(self, value):
        """Take the first admin key from its hash, once per hash.

        The bot itself writes the row, so no root-owned file appears in the
        state directory of a DynamicUser service.  A new hash also works later:
        it is the way back in when the only admin key is lost, and whoever can
        change the unit environment already controls the server.
        """
        value = value.strip().lower()
        if not value:
            return "absent"
        if not DIGEST.fullmatch(value):
            return "invalid"
        with self._write() as db:
            if db.execute("SELECT 1 FROM panel_key_bootstrap WHERE digest=?", (value,)).fetchone() or \
                    db.execute("SELECT 1 FROM panel_keys WHERE digest=?", (value,)).fetchone():
                return "already_used"
            now = panel_db.utc_now()
            key_id = self._insert_key(db, value, BOOTSTRAP_NAME, "admin", 0, now)
            db.execute("INSERT INTO panel_key_bootstrap VALUES(?,?,?)", (value, key_id, now))
            self._insert_audit(db, Actor(0, "Сервер", "none"), "bootstrapKey", f"key_{key_id}", "ok")
        return "adopted"

    # --- requests --------------------------------------------------------
    def authenticate(self, token):
        """Active key -> Actor, anything else -> None."""
        if not isinstance(token, str) or not KEY.fullmatch(token):
            return None
        wanted, found = digest(token), None
        with self._db() as db:
            for row in db.execute("SELECT key_id,digest,name,role FROM panel_keys WHERE revoked_at IS NULL"):
                if hmac.compare_digest(row["digest"], wanted):
                    found = Actor(row["key_id"], row["name"], row["role"])
            if found:
                self._touch(db, found.key_id)
        return found

    def authorize(self, header, ip):
        """Authorization header -> Actor, or PanelError unauthorized/rate_limited.

        The key is checked before the address limit: a forgotten panel with a
        revoked key in the same cafe network must not lock out the others.
        """
        match = BEARER.fullmatch(header) if isinstance(header, str) else None
        actor = self.authenticate(match[1]) if match else None
        if actor is None:
            if self.bad_limit.allow(ip):
                raise PanelError("unauthorized", "Нужен действующий ключ сотрудника.")
            self._audit_bad_keys()
            raise PanelError("rate_limited", "Слишком много попыток входа. Подождите минуту.")
        if not self.key_limit.allow(actor.key_id):
            raise PanelError("rate_limited", "Слишком много запросов. Подождите несколько секунд.")
        self._purge_if_due()
        return actor

    def _purge_if_due(self):
        now = self.clock()
        with self.lock:
            if now - self.purged < PURGE_SECONDS:
                return
            self.purged = now
        with contextlib.suppress(sqlite3.Error):  # tried again tomorrow; a request never fails for it
            self.purge()

    def _touch(self, db, key_id):
        now = self.clock()
        with self.lock:
            if now - self.touched.get(key_id, -TOUCH_SECONDS) < TOUCH_SECONDS:
                return
            self.touched[key_id] = now
        with contextlib.suppress(sqlite3.OperationalError):  # only a hint in the key list
            db.execute("UPDATE panel_keys SET last_used_at=? WHERE key_id=?", (panel_db.utc_now(), key_id))

    def _audit_bad_keys(self):
        now = self.clock()
        with self.lock:
            if self.bad_audited is not None and now - self.bad_audited < BAD_AUDIT_SECONDS:
                return
            self.bad_audited = now
        self.audit(NOBODY, "badKey", None, "rate_limited")

    # --- keys (admin) ----------------------------------------------------
    def _admin(self, actor, action, target=None):
        if not isinstance(actor, Actor) or not actor.is_admin:
            self.audit(actor if isinstance(actor, Actor) else NOBODY, action, target, "forbidden")
            raise PanelError("forbidden", "Это может только администратор.")

    @staticmethod
    def _insert_key(db, value, name, role, created_by, now):
        return db.execute("INSERT INTO panel_keys(digest,name,role,created_at,created_by) VALUES(?,?,?,?,?)",
                          (value, name, role, now, created_by)).lastrowid

    def issue(self, actor, name, role):
        """The only place that ever returns a key; it cannot be shown again."""
        self._admin(actor, "issueKey")
        name = " ".join(name.split()) if isinstance(name, str) else ""
        if not name or len(name) > MAX_NAME or not name.isprintable() or KEY.search(name):
            raise PanelError("validation", f"Укажите имя сотрудника, до {MAX_NAME} знаков.")
        if not isinstance(role, str) or role not in ROLES:
            raise PanelError("validation", "Роль — operator или admin.")
        key, now = new_key(), panel_db.utc_now()
        with self._write() as db:
            if db.execute("SELECT COUNT(*) FROM panel_keys WHERE revoked_at IS NULL").fetchone()[0] >= MAX_ACTIVE_KEYS:
                raise PanelError("conflict", "Слишком много действующих ключей. Отзовите лишние.")
            key_id = self._insert_key(db, digest(key), name, role, actor.key_id, now)
            self._insert_audit(db, actor, "issueKey", f"key_{key_id}", "ok")
        return {"key": key, "keyId": key_id, "name": name, "role": role, "createdAt": utc_iso(now)}

    def revoke(self, actor, key_id):
        """Acts on the next request of that key; repeating it changes nothing."""
        valid = type(key_id) is int and 0 < key_id < 2 ** 53
        self._admin(actor, "revokeKey", f"key_{key_id}" if valid else None)
        if not valid:
            raise PanelError("validation", "Неверный номер ключа.")
        with self._write() as db:
            row = db.execute("SELECT * FROM panel_keys WHERE key_id=?", (key_id,)).fetchone()
            if row is None:
                raise PanelError("not_found", "Такого ключа нет.")
            if row["revoked_at"] is None:
                admins = db.execute("SELECT COUNT(*) FROM panel_keys WHERE role='admin' AND revoked_at IS NULL").fetchone()[0]
                last = row["role"] == "admin" and admins <= 1
                if not last:
                    db.execute("UPDATE panel_keys SET revoked_at=?,revoked_by=? WHERE key_id=?",
                               (panel_db.utc_now(), actor.key_id, key_id))
                self._insert_audit(db, actor, "revokeKey", f"key_{key_id}", "conflict" if last else "ok")
                row = None if last else db.execute("SELECT * FROM panel_keys WHERE key_id=?", (key_id,)).fetchone()
        if row is None:
            raise PanelError("conflict", "Это последний администратор. Сначала выдайте ключ другому.")
        return self._public(row)

    @staticmethod
    def _public(row):
        return {"keyId": row["key_id"], "name": row["name"], "role": row["role"],
                "createdAt": utc_iso(row["created_at"]), "lastUsedAt": utc_iso(row["last_used_at"]),
                "revokedAt": utc_iso(row["revoked_at"])}

    def list(self, actor):
        self._admin(actor, "listKeys")
        with self._db() as db:
            return [self._public(row) for row in
                    db.execute("SELECT * FROM panel_keys ORDER BY revoked_at IS NOT NULL, key_id")]

    # --- journal ---------------------------------------------------------
    @staticmethod
    def _target(value):
        """Known identifiers only; a phone number keeps its last four digits."""
        if value is None or value == "":
            return ""
        value = str(value)
        if phone := GUEST_PHONE.fullmatch(value):
            return "wa_…" + phone[1][-4:]
        if chat := GUEST_TELEGRAM.fullmatch(value):
            return "tg_" + chat[1]
        return value if TARGET.fullmatch(value) else "other"

    @classmethod
    def _insert_audit(cls, db, actor, action, target, result):
        db.execute("INSERT INTO panel_audit(at,key_id,name,role,action,target,result) VALUES(?,?,?,?,?,?,?)",
                   (panel_db.utc_now(), actor.key_id, actor.name, actor.role,
                    action if isinstance(action, str) and ACTION.fullmatch(action) else "other",
                    cls._target(target),
                    result if isinstance(result, str) and RESULT.fullmatch(result) else "other"))

    def audit(self, actor, action, target=None, result="ok"):
        """issue() and revoke() write their own line; do not repeat them."""
        with self._write() as db:
            self._insert_audit(db, actor, action, target, result)

    def list_audit(self, actor, before=None, limit=50):
        self._admin(actor, "getAudit")
        if before is not None and (type(before) is not int or not 0 < before < 2 ** 53):
            raise PanelError("validation", "Неверная граница журнала.")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise PanelError("validation", "За раз можно получить от 1 до 100 записей.")
        with self._db() as db:
            rows = db.execute("SELECT * FROM panel_audit WHERE id<? ORDER BY id DESC LIMIT ?",
                              (before or 2 ** 53, limit + 1)).fetchall()
        return {"entries": [{"id": row["id"], "at": utc_iso(row["at"]), "keyId": row["key_id"] or None,
                             "staffName": row["name"], "action": row["action"], "target": row["target"] or None,
                             "result": row["result"]} for row in rows[:limit]],
                "hasMore": len(rows) > limit}

    def purge(self):
        """At start and once a day: guest data after GUEST_DAYS, journal lines
        after AUDIT_DAYS (the trigger keeps anything younger)."""
        with self._write() as db:
            db.execute("DELETE FROM panel_audit WHERE at < strftime('%Y-%m-%dT%H:%M:%S','now',?)",
                       (f"-{AUDIT_DAYS} days",))
            day = db.execute("SELECT date('now',?)", (f"-{GUEST_DAYS} days",)).fetchone()[0]
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table, old in GUEST_TABLES.items():
                if table in tables:
                    db.execute(f"DELETE FROM {table} WHERE {old}", {"day": day})
