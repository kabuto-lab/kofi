"""A barista in the guest's conversation: pause flags, paused messages, replies,
notices of the cafe about an order or a table.

Everything here is kept in operator-panel.sqlite3. The session of a guest is
changed only by sync_into_session, which the thread of that channel calls before
the next turn: it adds the messages to the bot's history and withdraws every
waiting consent, so a «да» after the barista's words or after a notice never
confirms an old summary.

The session itself stores which rows it has already taken (state['handoff']), in
the same write as the history: a crash can neither lose nor double a message.
One Handoff may be used from several threads: each thread has its own connection.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import re
import sqlite3
import threading
import uuid

from .dialogue_audit import scrub
from .panel_db import connect, transaction, utc_now

try:
    from .panel_contract import PanelError
except ImportError:
    class PanelError(Exception):
        """The same shape as panel_contract.PanelError until that module is there."""

        def __init__(self, code, message=None):
            self.code = code
            self.message = message or code
            super().__init__(self.message)

RUN = uuid.uuid4().hex          # this process; an unfinished send of another run is unknown
SENDING_MAX_SECONDS = 120       # no channel request lasts longer
RETENTION_DAYS = 30             # as dialogue_audit
MAX_REPLY = 3000
EVERYONE = '*'
PHONE_NAME = 'С телефона кофейни'  # the author of a reply written past the panel
# Shown to the model before the barista's words. A whole bracketed line is a code
# label for the prompt and for render._previous_reply; it is never in 'labels'.
OPERATOR_MARK = '[ответ сотрудника кофейни; не подтверждает меню, цены и статусы]'
# The same for the cafe's own notice about an order or a table ('Заказ №5 готов').
NOTICE_MARK = '[уведомление кофейни о статусе; не вопрос гостю]'
# Set when the panel could not start: nobody could answer or switch the bot on
# again, so stored pauses are ignored (consent is still withdrawn).
PANEL_DOWN = threading.Event()

# whatsapp:lid<digits> is a guest whose phone number is hidden.
_CUSTOMER = re.compile(r'(?:telegram:[1-9]\d{0,19}:[1-9]\d{0,19}|whatsapp:(?:[1-9]\d{4,19}|lid\d{5,20}))', re.ASCII)
_CLIENT_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
# Short answers the bot was waiting for; meaningless after the barista's words.
_STALE_KEYS = ('step_view', 'open_change', 'code_quote_key', 'pending_time_target',
               'cancel_selection', 'last_guest_text')

_SCHEMA = """
    CREATE TABLE IF NOT EXISTS handoff_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS handoff_flags (
        scope TEXT PRIMARY KEY,
        enabled INTEGER NOT NULL,
        pauses INTEGER NOT NULL DEFAULT 0,
        actor_key INTEGER,
        actor_name TEXT,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS handoff_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id TEXT NOT NULL,
        sender TEXT NOT NULL CHECK(sender IN ('guest','operator','cafe')),
        kind TEXT NOT NULL DEFAULT 'text',
        text TEXT NOT NULL,
        ref INTEGER,
        sent_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        actor_key INTEGER,
        actor_name TEXT,
        client_message_id TEXT UNIQUE,
        status TEXT NOT NULL CHECK(status IN ('received','sending','sent','failed','unknown')),
        run TEXT,
        message_id INTEGER,
        finished_at TEXT
    );
    CREATE INDEX IF NOT EXISTS handoff_messages_customer ON handoff_messages(customer_id, id);
    CREATE UNIQUE INDEX IF NOT EXISTS handoff_messages_inbound
        ON handoff_messages(customer_id, ref) WHERE sender='guest' AND ref IS NOT NULL;
    CREATE TABLE IF NOT EXISTS panel_contacts (
        customer_id TEXT PRIMARY KEY,
        channel TEXT NOT NULL,
        name TEXT,
        username TEXT,
        phone TEXT,
        updated_at TEXT NOT NULL
    );
"""


def _customer(customer_id):
    """Only a real guest of a channel; training dialogues (:demo:) are refused."""
    if not isinstance(customer_id, str) or not _CUSTOMER.fullmatch(customer_id):
        raise PanelError('not_found')
    return customer_id


def _line(value, limit=64):
    if not isinstance(value, str):
        return None
    text = ''.join(char if char.isprintable() else ' ' for char in value)
    return ' '.join(text.encode('utf-8', 'ignore').decode('utf-8').split())[:limit] or None


def withdraw_consent(operator, customer_id):
    """Withdraw everything that waits for a «да» or a button; the cart stays.

    -> the session, not saved yet, or None for an operator without orders.
    Uses the operator's own withdrawal of quotes, cancellations and requests."""
    revoke = getattr(operator, '_revoke_pending', None)
    if not callable(revoke):
        return None
    from .paradnaya_state import drop_side
    revoke(customer_id, keep_selection=True)
    state = operator.store.get_session(customer_id)
    if isinstance(state.get('dialogue_state'), dict):
        state = drop_side(state)
        state['dialogue_state']['pending_action'] = None
    for key in _STALE_KEYS:
        state.pop(key, None)
    return state


class Handoff:
    def __init__(self, path):
        self.path = path
        self._local = threading.local()

    @property
    def db(self):
        db = getattr(self._local, 'db', None)
        if db is None:
            db = connect(self.path)
            try:
                db.executescript(_SCHEMA)
                # A new panel database numbers its rows from 1 again; sessions
                # compare this id and do not skip them as already taken.
                find = "SELECT value FROM handoff_meta WHERE key='store'"
                if db.execute(find).fetchone() is None:
                    db.execute("INSERT OR IGNORE INTO handoff_meta VALUES('store',?)", (uuid.uuid4().hex,))
                store = db.execute(find).fetchone()[0]
            except BaseException:
                db.close()
                raise
            self._local.db, self._local.store = db, store
        return db

    def close(self):
        """Close the connection of the calling thread."""
        db = getattr(self._local, 'db', None)
        self._local.db = None
        if db is not None:
            db.close()

    # ------------------------------------------------------------------ pause
    def is_paused(self, customer_id):
        if PANEL_DOWN.is_set():
            return False
        return self.db.execute('SELECT 1 FROM handoff_flags WHERE scope IN (?,?) AND enabled=0 LIMIT 1',
                               (EVERYONE, customer_id)).fetchone() is not None

    def autoreplies(self):
        """The common switch: True while the bot may answer."""
        return self._enabled(EVERYONE)

    def chat_autoreply(self, customer_id):
        """The switch of this chat alone, without the common one."""
        return self._enabled(customer_id)

    def paused_chats(self):
        return [row['scope'] for row in self.db.execute(
            'SELECT scope FROM handoff_flags WHERE enabled=0 AND scope<>? ORDER BY scope', (EVERYONE,))]

    def _enabled(self, scope):
        row = self.db.execute('SELECT enabled FROM handoff_flags WHERE scope=?', (scope,)).fetchone()
        return row is None or bool(row['enabled'])

    def set_global(self, actor, enabled):
        """enabled=False: the bot is silent in every chat. -> the new value."""
        return self._set(EVERYONE, actor, enabled)

    def set_chat(self, actor, customer_id, enabled):
        """enabled=False: the bot is silent in this chat. -> the new value."""
        return self._set(_customer(customer_id), actor, enabled)

    def _set(self, scope, actor, enabled):
        if type(enabled) is not bool:
            raise PanelError('validation')
        db = self.db
        with transaction(db):
            if self._enabled(scope) != enabled:
                db.execute("""INSERT INTO handoff_flags(scope,enabled,pauses,actor_key,actor_name,updated_at)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(scope) DO UPDATE SET enabled=excluded.enabled,
                    pauses=handoff_flags.pauses+excluded.pauses, actor_key=excluded.actor_key,
                    actor_name=excluded.actor_name, updated_at=excluded.updated_at""",
                           (scope, int(enabled), int(not enabled), actor.key_id, _line(actor.name), utc_now()))
        return enabled

    # --------------------------------------------------------------- messages
    def record_paused_inbound(self, customer_id, text, sent_at, ref, *, kind='text'):
        """Keep a guest's message (kind='button': a pressed button) of a paused chat.

        sent_at: epoch seconds or None; ref: update id, the same id never adds a row."""
        db, now = self.db, utc_now()
        at = now
        if type(sent_at) is int and sent_at > 0:
            try:
                at = datetime.fromtimestamp(sent_at, timezone.utc).isoformat(timespec='milliseconds')
            except (ValueError, OverflowError, OSError):
                pass
        text = scrub(text, 12000).encode('utf-8', 'replace').decode('utf-8')
        with transaction(db):
            self._prune(db)
            db.execute("""INSERT OR IGNORE INTO handoff_messages(customer_id,sender,kind,text,ref,sent_at,created_at,status)
                VALUES(?,'guest',?,?,?,?,?,'received')""", (_customer(customer_id), kind, text, ref, at, now))

    def record_phone_reply(self, customer_id, text, sent_at, ref):
        """The cafe answered this guest from its own phone, past the panel: kept, shown
        and given to the bot exactly as a delivered reply of the barista.

        sent_at: epoch seconds or None; ref: update id in the channel journal (the statistics
        match the two by it), the same id never adds a row."""
        db, now = self.db, utc_now()
        at = now
        if type(sent_at) is int and sent_at > 0:
            with contextlib.suppress(ValueError, OverflowError, OSError):
                at = datetime.fromtimestamp(sent_at, timezone.utc).isoformat(timespec='milliseconds')
        text = scrub(text, 12000).encode('utf-8', 'replace').decode('utf-8')
        customer_id = _customer(customer_id)
        with transaction(db):
            self._prune(db)
            # ':' is not allowed in the panel's own client ids: these can never meet.
            db.execute("""INSERT OR IGNORE INTO handoff_messages(customer_id,sender,text,ref,sent_at,created_at,
                actor_name,client_message_id,status,finished_at) VALUES(?,'operator',?,?,?,?,?,?,'sent',?)""",
                       (customer_id, text, ref, at, now, PHONE_NAME, f'phone:{customer_id}:{ref}', at))

    @staticmethod
    def _prune(db):
        limit = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat(timespec='milliseconds')
        db.execute('DELETE FROM handoff_messages WHERE created_at<?', (limit,))

    def send_reply(self, actor, customer_id, text, client_message_id, sender):
        """Send the barista's own words once. -> the message as messages() gives it.

        The row is durable before the request. The same client_message_id returns
        the first result and never sends again, whatever the outcome was."""
        customer_id = _customer(customer_id)
        if (not isinstance(text, str) or not text.strip() or len(text) > MAX_REPLY
                or not isinstance(client_message_id, str) or not _CLIENT_ID.fullmatch(client_message_id)):
            raise PanelError('validation')
        try:
            text.encode('utf-8')
        except UnicodeError:
            raise PanelError('validation') from None
        db = self.db
        with transaction(db):
            row = db.execute('SELECT * FROM handoff_messages WHERE client_message_id=?', (client_message_id,)).fetchone()
            if row is not None:
                if row['customer_id'] != customer_id or row['text'] != text:
                    raise PanelError('conflict')
                return self._message(row)
            if sender is None:
                raise PanelError('channel_unavailable')
            if not self.is_paused(customer_id):
                raise PanelError('conflict')
            self._prune(db)
            now = utc_now()
            number = db.execute("""INSERT INTO handoff_messages(customer_id,sender,text,sent_at,created_at,
                actor_key,actor_name,client_message_id,status,run) VALUES(?,'operator',?,?,?,?,?,?,'sending',?)""",
                                (customer_id, text, now, now, actor.key_id, _line(actor.name),
                                 client_message_id, RUN)).lastrowid
        status, _ = self._deliver(db, number, customer_id, text, sender)
        return dict(self._message(db.execute('SELECT * FROM handoff_messages WHERE id=?', (number,)).fetchone()),
                    delivery=status)

    def send_notice(self, customer_id, text, sender):
        """Tell the guest the status of an order or a table, once, also on a pause.

        -> {'status': 'sent'|'failed'|'unknown', 'message_id'}. The row is durable
        before the only request; what could not be recorded is not sent ('failed').
        The caller never repeats a notice: this method does not know a repetition."""
        try:
            customer_id = _customer(customer_id)
            if sender is None or not isinstance(text, str) or not text.strip():
                raise PanelError('validation')
            text.encode('utf-8')
            db = self.db
            with transaction(db):
                self._prune(db)
                now = utc_now()
                number = db.execute("""INSERT INTO handoff_messages(customer_id,sender,text,sent_at,created_at,
                    status,run) VALUES(?,'cafe',?,?,?,'sending',?)""", (customer_id, text, now, now, RUN)).lastrowid
        except (PanelError, UnicodeError, OSError, sqlite3.Error):
            return {'status': 'failed', 'message_id': None}  # Nothing has left yet.
        status, message_id = self._deliver(db, number, customer_id, text, sender)
        return {'status': status, 'message_id': message_id}

    @staticmethod
    def _deliver(db, number, customer_id, text, sender):
        """The only request for a row that is already 'sending'. -> status, message id"""
        status, message_id = 'unknown', None
        try:
            outcome = sender.send_text(customer_id, text)
            if outcome['status'] in {'sent', 'failed'}:
                status = outcome['status']
            if type(outcome.get('message_id')) is int:
                message_id = outcome['message_id']
        except Exception:
            status = 'unknown'  # The request may have reached the guest.
        try:
            db.execute('UPDATE handoff_messages SET status=?,message_id=?,finished_at=? WHERE id=?',
                       (status, message_id, utc_now(), number))
        except sqlite3.Error:
            status = 'unknown'  # What cannot be proved later is not promised now.
        return status, message_id

    @staticmethod
    def _status(row):
        """'sending' of another run, or an endless one, has an unknown outcome."""
        if row['status'] != 'sending':
            return row['status']
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row['created_at'])
        return 'sending' if row['run'] == RUN and age < timedelta(seconds=SENDING_MAX_SECONDS) else 'unknown'

    @classmethod
    def _message(cls, row):
        status = cls._status(row)
        value = {'id': 'o%d' % row['id'], 'at': row['sent_at'], 'text': row['text'],
                 'from': 'bot' if row['sender'] == 'cafe' else row['sender'],
                 'delivery': status if status in {'sent', 'failed', 'unknown'} else None,
                 'kind': row['kind'], 'ref': row['ref']}
        if row['sender'] == 'operator':
            value['operatorName'] = row['actor_name']
        return value

    def messages(self, customer_id, before=None, limit=100):
        """Paused guest messages, barista replies and notices of the cafe (from
        'bot', with a delivery), oldest first, the last `limit` ones before the id `before` ('o12' or 12). ref is the update id of a guest
        message: the same message is also in dialogue_audit of the channel journal."""
        if isinstance(before, str):
            before = int(before[1:]) if re.fullmatch(r'o\d{1,18}', before) else 0
        rows = self.db.execute("""SELECT * FROM handoff_messages WHERE customer_id=? AND (? IS NULL OR id<?)
            ORDER BY id DESC LIMIT ?""", (customer_id, before, before, max(1, min(int(limit), 1000)))).fetchall()
        return [self._message(row) for row in reversed(rows)]

    # --------------------------------------------------------------- contacts
    def save_contact(self, customer_id, name, username=None, phone=None):
        """The name shown in the panel only; written when it changed."""
        value = (_line(name), _line(username), _line(phone, 20))
        db = self.db
        row = db.execute('SELECT name,username,phone FROM panel_contacts WHERE customer_id=?', (customer_id,)).fetchone()
        if any(value) and (row is None or tuple(row) != value):
            db.execute("""INSERT INTO panel_contacts(customer_id,channel,name,username,phone,updated_at)
                VALUES(?,?,?,?,?,?) ON CONFLICT(customer_id) DO UPDATE SET name=excluded.name,
                username=excluded.username,phone=excluded.phone,updated_at=excluded.updated_at""",
                       (_customer(customer_id), customer_id.split(':', 1)[0], *value, utc_now()))

    def contact(self, customer_id):
        row = self.db.execute('SELECT * FROM panel_contacts WHERE customer_id=?', (customer_id,)).fetchone()
        return dict(row) if row else None

    # ---------------------------------------------------------------- session
    def sync_into_session(self, operator, customer_id, *, history=True, create=True):
        """Before a turn, in the thread that owns `operator`: take the new messages.

        -> True when something happened since the last turn (a pause, a paused
        message, a reply of the barista or a notice in any state): then every waiting consent
        is withdrawn before the guest's message is handled. Delivered words go to
        the history, never into the code labels. history=False (a training
        session) only withdraws; create=False leaves a missing session alone."""
        if not callable(getattr(operator, '_revoke_pending', None)):
            return False
        base, db, store = customer_id.split(':demo:', 1)[0], self.db, operator.store
        pauses = {row['scope']: row['pauses'] for row in db.execute(
            'SELECT scope,pauses FROM handoff_flags WHERE scope IN (?,?)', (EVERYONE, base))}
        pauses = [pauses.get(EVERYONE, 0), pauses.get(base, 0)]
        mark = store.get_session(customer_id).get('handoff')
        if not isinstance(mark, dict) or mark.get('store') != self._local.store:
            mark = {'seen': 0, 'open': [], 'pauses': [0, 0]}
        open_ids = mark['open'] or [0]
        rows = db.execute("""SELECT * FROM handoff_messages WHERE customer_id=? AND (id>? OR id IN (%s)) ORDER BY id"""
                          % ','.join('?' * len(open_ids)), (base, mark['seen'], *open_ids)).fetchall()
        if not rows and pauses == mark['pauses']:
            return False
        if not create and store._row_session(customer_id) is None:
            return False
        from .paradnaya_understanding import history_entry, remember
        state = withdraw_consent(operator, customer_id)
        statuses = {row['id']: self._status(row) for row in rows}
        if history:
            entries = []
            for row in rows:
                if row['sender'] == 'guest':
                    if row['kind'] == 'text':
                        entries.append(history_entry('user', row['text'], row['ref']))
                elif statuses[row['id']] == 'sent':
                    # An unknown or failed reply is not speech the guest has read.
                    words = row['text'].replace('[', '(').replace(']', ')')  # no forged code label
                    cafe = row['sender'] == 'cafe'
                    entries.append(history_entry('assistant', (NOTICE_MARK if cafe else OPERATOR_MARK) + '\n' + words,
                                                 'o%d' % row['id'], row['sender']))
            state['history'], boundary = remember(state.get('history'), state.get('conversation_boundary'), entries)
            if boundary is not None:
                state['conversation_boundary'] = boundary
        state['handoff'] = {'store': self._local.store, 'pauses': pauses,
                            'seen': max([mark['seen'], *statuses]),
                            'open': [key for key, value in statuses.items() if value == 'sending']}
        store.save_session(customer_id, state, expected_version=state['version'])
        return True
