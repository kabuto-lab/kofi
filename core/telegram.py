"""Inbound-only Telegram adapter; no sends occur on import.

Telegram Bot API is used only for updates addressed to this bot and replies to
private text messages and buttons on this bot's private messages. Stop with Ctrl+C.
Unknown delivery outcomes are durable
and never replayed automatically; inspect telegram.sqlite3 before manual action.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import mimetypes
import os
from pathlib import Path
import re
import signal
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid

from .dialogue_audit import DialogueAudit, state_summary


STARTUP_METHODS = frozenset({"getMe", "getWebhookInfo"})
STARTUP_MAX_ATTEMPTS = 3
STARTUP_RETRY_DELAYS = (1, 2)
STARTUP_RPC_TIMEOUT = 5
# Both read-only RPCs can each use all attempts and backoffs. The release
# readiness deadline must exceed this budget plus local initialization time.
STARTUP_RPC_BUDGET_SECONDS = 2 * (
    STARTUP_MAX_ATTEMPTS * STARTUP_RPC_TIMEOUT + sum(STARTUP_RETRY_DELAYS))
DIAGNOSTIC_PHASES = frozenset({
    "transport_init", "instance_lock", "operator_init", "sandbox_init", "adapter_init", "run",
    "startup_getMe", "identity", "startup_getWebhookInfo", "webhook", "bind_bot", "polling",
    "typing", "whatsapp", "panel_service", "panel_handoff"})
# The "typing…" chat action is cosmetic: a short RPC, repeated while the model
# works (Telegram shows it for about 5 s), bounded, and stopped by any failure.
TYPING_RPC_TIMEOUT = 3
TYPING_REPEAT_SECONDS = 4
TYPING_MAX_REPEATS = 30
# two or more photos go as ONE Telegram album (sendMediaGroup), never as a run of separate photos. The caption
# of the first photo is plain text (no parse_mode); Telegram limits it to 1024 units.
ALBUM_LIMIT = 6
CAPTION_LIMIT = 1024
ALBUM_RPC_TIMEOUT = 60
MORE_MARK = "есть ещё"
ALBUM_FALLBACK_REASON = "album_rejected_single_photo_fallback"


def diagnostic(event, phase, error, *, attempt=None):
    """Only typed metadata goes to journal; never exception text or arguments."""
    name = type(error).__name__
    value = {
        "event": (event if isinstance(event, str) and event in {"startup_retry", "failure", "typing_failed",
                                                                  "extension_failure"}
                  else "failure"),
        "phase": phase if isinstance(phase, str) and phase in DIAGNOSTIC_PHASES else "unknown",
        "error_type": name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name) else "Exception",
        "method": None, "code": None, "uncertain": False,
    }
    if isinstance(error, TelegramError):
        value["method"] = error.method if isinstance(error.method, str) and error.method in TelegramHTTP.METHODS else None
        value["code"] = error.code if type(error.code) is int and 100 <= error.code <= 599 else None
        value["uncertain"] = error.uncertain is True
    if isinstance(error, sqlite3.Error):
        code = getattr(error, "sqlite_errorcode", None)
        sqlite_name = getattr(error, "sqlite_errorname", None)
        if type(code) is int and 0 <= code <= 0x7FFFFFFF:
            value["sqlite_errorcode"] = code
        if isinstance(sqlite_name, str) and sqlite_name in {
                key for key in vars(sqlite3) if key.startswith("SQLITE_")}:
            value["sqlite_errorname"] = sqlite_name
    if isinstance(error, OSError) and type(error.errno) is int and 0 <= error.errno <= 4096:
        value["errno"] = error.errno
    if type(attempt) is int and 1 <= attempt <= STARTUP_MAX_ATTEMPTS:
        value["attempt"] = attempt
    print("KOFE diagnostic " + json.dumps(value, sort_keys=True), flush=True)


class StartupStopped(Exception):
    """Controlled SIGTERM during startup, without another network attempt."""


class TelegramError(Exception):
    """Safe error: never contains a response body, URL, token, or headers."""

    def __init__(self, method, code=None, uncertain=False):
        self.method = method
        self.uncertain = uncertain
        self.code = code
        suffix = f" (HTTP/API {code})" if isinstance(code, int) else ""
        super().__init__(f"Telegram {method} failed{suffix}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TelegramHTTP:
    """Fixed-host stdlib HTTP, without environment proxies or redirects."""

    METHODS = {"getMe", "getWebhookInfo", "getUpdates", "sendMessage", "sendPhoto",
               "sendMediaGroup", "answerCallbackQuery", "sendChatAction"}
    MUTATING = frozenset({"sendMessage", "sendPhoto", "sendMediaGroup"})

    def __init__(self, token):
        if not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token):
            raise ValueError("KOFE_TELEGRAM_TOKEN is missing or invalid")
        self._token = token
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())

    def request(self, method, params, files=None):
        if method not in self.METHODS:
            raise ValueError("Unsupported Telegram method")
        mutating = method in self.MUTATING
        if files:
            if method not in {"sendPhoto", "sendMediaGroup"}:
                raise ValueError("Invalid photo upload")
            boundary = "kofe" + uuid.uuid4().hex
            chunks = []
            for key, value in params.items():
                chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; "
                               f'name="{key}"\r\n\r\n{value}\r\n').encode("utf-8"))
            seen = set()
            for key, filename, data, media_type in files:
                # Adapter supplies only these constants and a sanitized filename:
                # "photo" for sendPhoto, "photo0".."photo9" (attach://) for an album.
                valid_key = (key == "photo" if method == "sendPhoto"
                             else isinstance(key, str) and re.fullmatch(r"photo[0-9]", key) is not None)
                if not valid_key or key in seen or not re.fullmatch(r"[A-Za-z0-9_.-]+", filename):
                    raise ValueError("Invalid photo upload")
                seen.add(key)
                chunks.extend([
                    (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{key}"; filename="{filename}"\r\n'
                     f"Content-Type: {media_type}\r\n\r\n").encode("ascii"),
                    data, b"\r\n"])
            chunks.append(f"--{boundary}--\r\n".encode("ascii"))
            body = b"".join(chunks)
            content_type = f"multipart/form-data; boundary={boundary}"
        else:
            body = json.dumps(params, ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/{method}",
            data=body, headers={"Content-Type": content_type}, method="POST")
        timeout = (STARTUP_RPC_TIMEOUT if method in STARTUP_METHODS
                   else TYPING_RPC_TIMEOUT if method == "sendChatAction"
                   else ALBUM_RPC_TIMEOUT if method == "sendMediaGroup"
                   else max(15, int(params.get("timeout", 0)) + 10))
        try:
            with self._opener.open(request, timeout=timeout) as response:
                raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise TelegramError(method, uncertain=mutating)
                value = json.loads(raw)
        except urllib.error.HTTPError as error:
            # Explicit 4xx rejection is known; transport/5xx may have delivered.
            raise TelegramError(method, error.code,
                                mutating and (error.code == 408 or error.code >= 500)) from None
        except (OSError, ValueError, urllib.error.URLError):
            raise TelegramError(method, uncertain=mutating) from None
        if not isinstance(value, dict) or type(value.get("ok")) is not bool:
            raise TelegramError(method, uncertain=mutating)
        if not value["ok"]:
            code = value.get("error_code")
            code = code if type(code) is int else None
            raise TelegramError(method, code, mutating and (code is None or code == 408 or code >= 500))
        if "result" not in value:
            raise TelegramError(method, uncertain=mutating)
        return value["result"]


# Text the customer did not author as this reply: forwards (current and legacy
# fields), automatic channel forwards, inline-bot insertions, on-behalf-of-chat.
RELAYED_MESSAGE_FIELDS = (
    "forward_origin", "forward_from", "forward_from_chat", "forward_from_message_id",
    "forward_signature", "forward_sender_name", "forward_date", "is_automatic_forward",
    "via_bot", "sender_chat")
RELAYED_NOT_CONSENT = ("Пересланное или вставленное сообщение не считается ответом. "
                       "Чтобы подтвердить, напишите «Да» сами или нажмите кнопку.")
CONSENT_STEPS = frozenset({"quote", "cancel_quote", "booking_quote", "cancel_booking_quote",
                           "offer_add", "offer_recipe"})
CONSENT_KEYS = ("offer", "quote_key", "cancel_key", "booking_key", "cancel_booking_key", "consent_hold")


def relayed_message(message):
    return any(message.get(field) is not None for field in RELAYED_MESSAGE_FIELDS)


def awaiting_consent(operator, customer):
    """Whether a consent/refusal question may be open; unknown state fails closed."""
    try:
        state = operator.store.get_session(customer)
    except Exception:
        return True
    if not isinstance(state, dict):
        return True
    dialogue = state.get("dialogue_state")
    if isinstance(dialogue, dict) and dialogue.get("pending_action") is not None:
        return True
    return state.get("last_action") in CONSENT_STEPS or any(state.get(key) for key in CONSENT_KEYS)


def typing_enabled():
    """KOFE_TYPING=off disables the chat action; read on every turn, default on."""
    return os.environ.get("KOFE_TYPING", "on").strip().lower() not in {"off", "0", "false", "no"}


class TypingIndicator:
    """Shows "typing…" from the first model call of one turn until the reply.

    Never a delivery: it writes nothing to the journal or dialogue_audit and
    does not touch ACK, receipts, dedup or the update offset.  The first
    model call starts one daemon thread that sends the chat action at once
    (in parallel with the model, so it adds no model latency) and repeats it
    while the model still works.  The thread uses the transport alone (no
    SQLite, no operator state) and is stopped and joined before the adapter
    sends anything, so every chat action precedes the reply.  Any failure is
    logged once and ends typing for this turn; repeats are bounded.
    """

    def __init__(self, transport, chat_id, models):
        self.transport = transport
        self.chat_id = chat_id
        self.models = models
        self.sent = 0
        self.failed = False
        self._started = False
        self._stop = threading.Event()
        self._thread = None
        self._patched = []

    def _send(self):
        try:
            self.transport.request("sendChatAction", {"chat_id": self.chat_id, "action": "typing"})
            self.sent += 1
            return True
        except Exception as error:
            self.failed = True
            with contextlib.suppress(Exception):
                diagnostic("typing_failed", "typing", error)
            return False

    def _run(self):
        # The first action is sent even if the model already answered: the
        # join below keeps it before the reply, and one action per turn
        # makes the indicator deterministic.
        if not self._send():
            return
        for _ in range(TYPING_MAX_REPEATS):
            if self._stop.wait(TYPING_REPEAT_SECONDS) or not self._send():
                return

    def model_started(self):
        # Cosmetic only: nothing here may fail or delay the model call itself.
        if self._started or self._stop.is_set():
            return
        self._started = True
        with contextlib.suppress(Exception):
            thread = threading.Thread(target=self._run, name="kofe-typing", daemon=True)
            thread.start()
            self._thread = thread

    def __enter__(self):
        seen = set()
        for model in self.models:
            if (model is None or isinstance(model, bool) or id(model) in seen
                    or not callable(getattr(model, "complete", None))):
                continue
            seen.add(id(model))
            try:
                own = vars(model)
            except TypeError:
                continue
            had_own, previous, original = "complete" in own, own.get("complete"), model.complete

            def complete(*args, _original=original, **kwargs):
                self.model_started()
                return _original(*args, **kwargs)
            try:
                own["complete"] = complete
            except Exception:
                continue
            self._patched.append((own, had_own, previous))
        return self

    def __exit__(self, *exc):
        self._stop.set()
        for own, had_own, previous in reversed(self._patched):
            with contextlib.suppress(Exception):
                if had_own:
                    own["complete"] = previous
                else:
                    own.pop("complete", None)
        self._patched = []
        if self._thread is not None:
            # A chat action still in flight is bounded by its short RPC timeout.
            self._thread.join(TYPING_RPC_TIMEOUT + 1)
        return False


def _utf16_units(text):
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def fit_caption(text, limit=CAPTION_LIMIT):
    """Plain caption within Telegram's limit, cutting whole lines first.

    Never sent with parse_mode, so the catalog/model text needs no escaping.
    """
    if text is None:
        return None
    if not isinstance(text, str):
        raise ValueError("Caption must be a string")
    text.encode("utf-8")  # Reject unpaired surrogates before any external send.
    lines = [line.rstrip() for line in text.strip().splitlines()]
    lines = [line for line in lines if line]
    while lines and _utf16_units("\n".join(lines)) > limit:
        if len(lines) == 1:
            kept, units = [], 0
            for char in lines[0]:
                width = 2 if ord(char) > 0xFFFF else 1
                if units + width > limit - 1:
                    break
                kept.append(char)
                units += width
            lines = ["".join(kept).rstrip() + "…"]
            break
        # Keep a "есть ещё" tail when possible: it tells the guest the list goes on.
        drop = len(lines) - 2 if MORE_MARK in lines[-1].casefold() and len(lines) > 2 else len(lines) - 1
        lines.pop(drop)
    return "\n".join(lines) or None


def _accepted_kwargs(function, names):
    """Optional keyword arguments a delivery callback declares, nothing else."""
    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return set()
    if any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters):
        return set(names)
    return {item.name for item in parameters if item.name in names
            and item.kind in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)}


def split_text(text, limit=3999):
    """Preserve all text, keeping even UTF-16 lengths below Telegram's limit."""
    if not isinstance(text, str):
        raise ValueError("Operator text must be a string")
    text.encode("utf-8")  # Reject unpaired surrogates before any external send.
    if limit < 2 or limit >= 4000:
        raise ValueError("Invalid text chunk limit")
    chunks, current, units = [], [], 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > limit:
            chunks.append("".join(current))
            current, units = [], 0
        current.append(char)
        units += width
    if current:
        chunks.append("".join(current))
    return chunks


def validated_keyboard(value):
    """Allow only bounded callback buttons; no URLs, web apps or hidden actions."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"inline_keyboard"}:
        raise ValueError("Invalid inline keyboard")
    rows = value["inline_keyboard"]
    if not isinstance(rows, list) or len(rows) > 25:
        raise ValueError("Invalid inline keyboard rows")
    total = 0
    for row in rows:
        if not isinstance(row, list) or not 1 <= len(row) <= 8:
            raise ValueError("Invalid inline keyboard row")
        for button in row:
            if not isinstance(button, dict) or set(button) != {"text", "callback_data"}:
                raise ValueError("Invalid inline keyboard button")
            label, data = button["text"], button["callback_data"]
            if (not isinstance(label, str) or not label.strip()
                    or not 1 <= len(label.encode("utf-8")) <= 256
                    or not isinstance(data, str)
                    or not 1 <= len(data.encode("utf-8")) <= 64):
                raise ValueError("Invalid inline keyboard text or callback")
            total += 1
    if total > 100:
        raise ValueError("Too many inline keyboard buttons")
    # Return a fresh JSON-owned value, rather than a mutable model object.
    return json.loads(json.dumps(value, ensure_ascii=False))


class Journal:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(str(path), timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS updates (
                update_id INTEGER PRIMARY KEY, chat_id INTEGER,
                state TEXT NOT NULL CHECK(state IN ('processing','sent','ignored','failed','uncertain')),
                outcome TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        """)
        with contextlib.suppress(OSError):
            path.chmod(0o600)
        # A prior process may have changed engine state or sent a partial reply.
        with self.db:
            self.db.execute("UPDATE updates SET state='uncertain', outcome=?, "
                            "updated_at=CURRENT_TIMESTAMP WHERE state='processing'",
                            (json.dumps({"reason": "interrupted_processing_no_automatic_retry"}),))
        self.audit = DialogueAudit(self.db)

    def close(self):
        self.db.close()

    @property
    def offset(self):
        row = self.db.execute("SELECT value FROM metadata WHERE key='offset'").fetchone()
        return int(row[0]) if row else 0

    def bind_bot(self, bot_id):
        with self.db:
            row = self.db.execute("SELECT value FROM metadata WHERE key='bot_id'").fetchone()
            if row and row[0] != str(bot_id):
                raise ValueError("Telegram state belongs to a different bot")
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('bot_id',?)", (str(bot_id),))

    def claim(self, update_id, chat_id):
        # The input is journaled before acknowledging it to getUpdates or handling.
        with self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO updates(update_id,chat_id,state) "
                                  "VALUES (?,?,'processing')", (update_id, chat_id))
            next_offset = max(self.offset, update_id + 1)
            self.db.execute("INSERT INTO metadata VALUES ('offset',?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(next_offset),))
            return cur.rowcount == 1

    def finish(self, update_id, state, outcome, *, after=None, audit_status=None):
        with self.db:
            self.db.execute("UPDATE updates SET state=?,outcome=?,updated_at=CURRENT_TIMESTAMP "
                            "WHERE update_id=? AND state='processing'",
                            (state, json.dumps(outcome, ensure_ascii=False), update_id))
            self.audit.finish(update_id, audit_status or state, outcome.get("reason", ""), after)


class Adapter:
    # Another channel (no buttons) overrides this text.
    relayed_notice_text = RELAYED_NOT_CONSENT

    def __init__(self, operator, transport, state_path, project_root, *, test_operator=None):
        self.operator = operator
        self.transport = transport
        self.journal = Journal(state_path)
        self.modes = None
        if test_operator is not None:
            from .dialogue_modes import DialogueModes
            self.modes = DialogueModes(operator, test_operator, self.journal)
        self.project_root = Path(project_root).resolve()
        self.bot_id = None
        self.alive_at = None  # monotonic time of the last finished step; read by the panel
        self.phase = "adapter_init"
        # Operator panel (KOFE_OPERATOR_API=on): pause flags and barista replies.
        # None: not a single line of the handoff runs.
        self.handoff = None
        self._handoff_lost = set()
        if os.environ.get("KOFE_OPERATOR_API", "off").strip().lower() == "on":
            try:
                from .panel_db import FILENAME
                from .panel_handoff import Handoff
                self.handoff = Handoff(Path(state_path).parent / FILENAME)
            except Exception as error:
                diagnostic("extension_failure", "panel_handoff", error)

    def customer_scope(self, chat_id):
        """Customer key of this channel; another channel's adapter overrides it."""
        return f"telegram:{self.bot_id}:{chat_id}"

    def _startup_request(self, method):
        # This retry boundary can never receive a sending or polling method.
        if method not in STARTUP_METHODS:
            raise ValueError("Only read-only startup requests may retry")
        self.phase = "startup_" + method
        for attempt in range(1, STARTUP_MAX_ATTEMPTS + 1):
            if getattr(self, "stopping", False):
                raise StartupStopped()
            try:
                return self.transport.request(method, {})
            except TelegramError as error:
                transient = error.code is None or error.code in {408, 429} or (
                    type(error.code) is int and 500 <= error.code <= 599)
                if not transient or attempt == STARTUP_MAX_ATTEMPTS:
                    raise
                if getattr(self, "stopping", False):
                    raise StartupStopped() from None
                diagnostic("startup_retry", self.phase, error, attempt=attempt)
                time.sleep(STARTUP_RETRY_DELAYS[attempt - 1])

    def startup(self):
        me = self._startup_request("getMe")
        self.phase = "identity"
        if not isinstance(me, dict) or type(me.get("id")) is not int or me.get("is_bot") is not True:
            raise ValueError("getMe did not identify a bot")
        expected_id = os.environ.get("KOFE_EXPECTED_BOT_ID", "").strip()
        expected_username = os.environ.get("KOFE_EXPECTED_BOT_USERNAME", "").strip().lstrip("@")
        if expected_id and (not expected_id.isdecimal() or me["id"] != int(expected_id)):
            raise ValueError("Telegram bot does not match expected ID")
        if expected_username and (not re.fullmatch(r"[A-Za-z0-9_]+", expected_username)
                                  or str(me.get("username", "")).casefold() != expected_username.casefold()):
            raise ValueError("Telegram bot does not match expected username")
        webhook = self._startup_request("getWebhookInfo")
        self.phase = "webhook"
        if not isinstance(webhook, dict) or not isinstance(webhook.get("url"), str):
            raise ValueError("Invalid webhook status")
        if webhook["url"]:
            raise ValueError("Active webhook: long polling refused; webhook was not changed")
        if getattr(self, "stopping", False):
            raise StartupStopped()
        self.phase = "bind_bot"
        self.journal.bind_bot(me["id"])
        self.bot_id = me["id"]
        self.alive_at = time.monotonic()

    def _photo(self, photo_id):
        if not isinstance(photo_id, str):
            raise ValueError("Photo ID must be a string")
        asset = self.operator.catalog.photos.get(photo_id)
        value = asset.get("path") if isinstance(asset, dict) else getattr(asset, "path", None)
        if not isinstance(value, str) or not value or Path(value).is_absolute():
            raise ValueError("Unknown or invalid photo ID")
        path = (self.project_root / value).resolve(strict=True)
        if not path.is_relative_to(self.project_root) or not path.is_file():
            raise ValueError("Photo must be a local project asset")
        if path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            raise ValueError("Unsupported photo format")
        if path.stat().st_size > 10_000_000:
            raise ValueError("Photo exceeds upload limit")
        data = path.read_bytes()
        if len(data) > 10_000_000:
            raise ValueError("Photo exceeds upload limit")
        filename = re.sub(r"[^A-Za-z0-9_.-]", "_", path.name)
        return ("photo", filename, data, mimetypes.guess_type(filename)[0] or "application/octet-stream")

    def _photo_title(self, photo_id):
        """Catalog caption of a photo asset (name/volume, never a price)."""
        asset = self.operator.catalog.photos.get(photo_id)
        value = asset.get("caption") if isinstance(asset, dict) else getattr(asset, "caption", None)
        if not isinstance(value, str) or not value.strip():
            return None
        return " ".join(value.split())[:120]

    def _album_caption(self, result, photo_ids):
        """Caption for the first photo: result['album_caption'] plus «есть ещё».

        The caption lines ("Название — цена ₽") come from the rendered result;
        the transport only adds names of photos it will not send (album limit)
        and result['album_more'], and never invents prices.
        """
        caption = result.get("album_caption")
        if caption is not None and not isinstance(caption, str):
            raise ValueError("Invalid album caption")
        more = result.get("album_more", [])
        if more is None:
            more = []
        if (not isinstance(more, list) or len(more) > 50
                or not all(isinstance(value, str) for value in more)):
            raise ValueError("Invalid album_more")
        caption = (caption or "").strip()
        names = [" ".join(value.split())[:120] for value in more if value.strip()]
        names += [self._photo_title(value) for value in photo_ids[ALBUM_LIMIT:]]
        names = list(dict.fromkeys(name for name in names if name))
        if names and MORE_MARK not in caption.casefold():
            line = MORE_MARK + ": " + ", ".join(names)
            caption = caption + "\n" + line if caption else line[:1].upper() + line[1:]
        return fit_caption(caption) if caption else None

    def _fallback_caption(self, caption, album_ids):
        """One photo instead of a rejected album: the others become a text list."""
        if caption:
            return caption
        names = [self._photo_title(value) for value in album_ids[1:]]
        names = [name for name in names if name]
        return fit_caption("Ещё: " + ", ".join(names)) if names else None

    def _album_support(self):
        """'album' | 'fallback' | 'legacy' for this transport.

        TelegramHTTP declares sendMediaGroup, so production always sends an
        album.  A transport that lists METHODS without it cannot send albums:
        one photo plus the list (never N photos).  Only offline test fakes with
        no METHODS at all keep the former one-photo-per-request shape, so their
        recorded calls stay comparable; production never takes that branch.
        """
        methods = getattr(self.transport, "METHODS", None)
        if methods is None:
            return "legacy"
        return "album" if "sendMediaGroup" in methods else "fallback"

    def _typing(self, chat_id, is_callback, text):
        """Typing only around a model call; never for commands or without support.

        Transports that do not list sendChatAction in METHODS (test fakes) are
        skipped silently, so the indicator cannot change their recorded calls.
        """
        if (not typing_enabled() or "sendChatAction" not in getattr(self.transport, "METHODS", ())
                or (not is_callback and text.lstrip().startswith("/"))):
            return contextlib.nullcontext()
        models = [self.operator] if self.modes is None else [self.modes.live, self.modes.sandbox]
        models = [getattr(op, "llm", None) for op in models]
        if self.modes is not None:
            models.append(getattr(self.modes, "client_model", None))
        return TypingIndicator(self.transport, chat_id, models)

    def _consent_visible(self, operator, customer, chat, update_id, expected=None):
        """Only the receipt of this pending action can authorize its consent.

        UI/client-generation turns may carry an unchanged last_action, but are
        never authority for a host quote. The store's ACK already binds the
        current private pending identity to its last confirmed text message.
        Audit supplies the overall delivery outcome for that exact receipt.
        """
        scope = self.customer_scope(chat)
        if customer != scope and not customer.startswith(scope + ':demo:'):
            return False
        state = operator.store.get_session(customer)
        expected = expected or state.get('last_action')
        kinds = {'offer_add': 'offer_add', 'quote': 'checkout_quote',
                 'cancel_quote': 'cancel_quote', 'booking_quote': 'booking_quote',
                 'cancel_booking_quote': 'cancel_booking_quote', 'offer_recipe': 'recipe_offer'}
        if expected not in kinds:
            return False
        pending = state.get('dialogue_state', {}).get('pending_action')
        if not isinstance(pending, dict) or pending.get('kind') != kinds[expected]:
            return False
        ack = pending.get('delivered_ack')
        message_id = ack.get('message_id') if isinstance(ack, dict) else None
        if type(message_id) is not int or message_id <= 0:
            return False
        rows = self.journal.db.execute(
            'SELECT status,reason,state_after,delivered FROM dialogue_audit '
            'WHERE chat_id=? AND update_id<? ORDER BY update_id DESC', (chat, update_id))
        for status, reason, after, delivered in rows:
            receipts = json.loads(delivered or '[]')
            if not any(isinstance(item, dict) and item.get('kind') == 'text'
                       and item.get('message_id') == message_id for item in receipts):
                continue
            if not (status == 'sent' or (status == 'partial' and reason == 'photo_rejected_notice_sent')):
                return False
            snapshot = json.loads(after or '{}')
            structural = snapshot.get('structural', {})
            shown = structural.get('pending')
            return (snapshot.get('last_action') == expected and isinstance(shown, dict)
                    and shown.get('kind') == pending['kind']
                    and shown.get('revision') == pending.get('revision')
                    and structural.get('generation') == pending.get('generation')
                    and shown.get('delivered') is True)
        return False

    def _handoff_sessions(self, chat_id, session_id):
        """(operator, customer, options) of every session of this chat that may hold
        a waiting consent. A barista's words belong to the live one only: a training
        session just loses its consent and is created only while it is in use."""
        if self.modes is None:
            return [(self.operator, session_id, {})]
        options = {"history": False, "create": self.modes.mode(chat_id) == "test"}
        result = [(self.modes.live, session_id, {}), (self.modes.sandbox, session_id, options)]
        context = self.modes.context(chat_id)
        if self.modes.owned(context, session_id):
            result.append((self.modes.sandbox, context["customer"], options))
        return result

    def _operator_gate(self, update_id, chat_id, session_id, message, sender, query):
        """None: the bot answers this update as usual, with the barista's words in
        its history and no consent left from before them. Otherwise the final state
        of an update the bot must not answer. Never raises for a panel failure."""
        from .panel_handoff import withdraw_consent
        handoff, paused = self.handoff, None
        try:
            paused = handoff.is_paused(session_id)
            handoff.save_contact(session_id, sender.get("first_name"), sender.get("username"), sender.get("phone"))
        except Exception as error:
            diagnostic("extension_failure", "panel_handoff", error)
        if paused:
            reason = "operator_paused"
            training = False
            try:
                training = self.modes is not None and self.modes.mode(chat_id) == "test"
                if training:
                    # As every training turn: marked in the journal, not shown to the barista
                    # and not a part of the live conversation.
                    self.journal.audit.before(update_id, {"dialogue_mode": "test"})
                elif query is None:
                    handoff.record_paused_inbound(session_id, message["text"], message.get("date"), update_id)
                else:
                    rows = (message.get("reply_markup") or {}).get("inline_keyboard") or []
                    label = next((b["text"] for row in rows for b in row
                                  if b.get("callback_data") == query["data"]), "")
                    handoff.record_paused_inbound(session_id, label, None, update_id, kind="button")
            except Exception as error:
                if not training:
                    reason = "operator_paused_not_recorded"
                diagnostic("extension_failure", "panel_handoff", error)
            if query is not None:
                # Only dismisses the button spinner; the button itself does nothing.
                with contextlib.suppress(Exception):
                    self.transport.request("answerCallbackQuery", {"callback_query_id": query["id"]})
        try:
            if paused is None:
                raise RuntimeError("Pause state is unavailable")
            for operator, customer, options in self._handoff_sessions(chat_id, session_id):
                handoff.sync_into_session(operator, customer, **options)
            self._handoff_lost.discard(session_id)
        except Exception as error:
            diagnostic("extension_failure", "panel_handoff", error)
            # The next bot turn repeats a sync lost on a pause. Without the panel
            # database nobody can reply either: one withdrawal covers the outage.
            if not paused and not (paused is None and session_id in self._handoff_lost):
                try:
                    for operator, customer, options in self._handoff_sessions(chat_id, session_id):
                        if options.get("create", True) or operator.store._row_session(customer) is not None:
                            state = withdraw_consent(operator, customer)
                            if state is not None:
                                operator.store.save_session(customer, state, expected_version=state["version"])
                    if paused is None:
                        self._handoff_lost.add(session_id)
                except Exception as failure:
                    # An old summary might still be confirmable: do not handle the text.
                    diagnostic("extension_failure", "panel_handoff", failure)
                    self.journal.finish(update_id, "failed", {"reason": "operator_handoff_unavailable"})
                    return "failed"
        if paused:
            self.journal.finish(update_id, "ignored", {"reason": reason})
            return "paused"
        return None

    def process(self, update):
        if self.bot_id is None:
            raise RuntimeError("startup must complete before handling updates")
        if not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] < 0:
            raise ValueError("Invalid Telegram update ID")
        update_id = update["update_id"]
        query = update.get("callback_query")
        is_callback = isinstance(query, dict)
        message = query.get("message") if is_callback else update.get("message")
        message = message if isinstance(message, dict) else {}
        chat = message.get("chat")
        chat = chat if isinstance(chat, dict) else {}
        chat_id = chat.get("id") if type(chat.get("id")) is int else None
        if not self.journal.claim(update_id, chat_id):
            return "duplicate"
        sender = query.get("from") if is_callback else message.get("from")
        sender = sender if isinstance(sender, dict) else {}
        text = message.get("text")
        valid_sender = (chat.get("type") == "private" and chat_id is not None and chat_id > 0
                        and type(sender.get("id")) is int and sender["id"] == chat_id
                        and sender.get("is_bot") is False)
        if is_callback:
            origin = message.get("from")
            origin = origin if isinstance(origin, dict) else {}
            data, query_id = query.get("data"), query.get("id")
            valid_input = (callable(getattr(self.operator, "handle_callback", None))
                           and type(origin.get("id")) is int and origin["id"] == self.bot_id
                           and origin.get("is_bot") is True
                           and isinstance(query_id, str) and 1 <= len(query_id) <= 256
                           and isinstance(data, str))
            if valid_input:
                try:
                    valid_input = 1 <= len(data.encode("utf-8")) <= 64
                except UnicodeError:
                    valid_input = False
        else:
            valid_input = isinstance(text, str) and bool(text.strip())
        relayed = not is_callback and relayed_message(message)
        reply = message.get("reply_to_message") if not is_callback else None
        reply_from = reply.get("from") if isinstance(reply, dict) else None
        reply_to = (reply["message_id"] if isinstance(reply_from, dict) and reply_from.get("id") == self.bot_id
                    and type(reply.get("message_id")) is int and reply["message_id"] > 0 else None)
        # a reply to another chat's message (external_reply; its quote comes without reply_to_message) or to a
        # story is never an answer to our step.
        elsewhere = not is_callback and (
            message.get("external_reply") is not None or message.get("reply_to_story") is not None
            or (message.get("quote") is not None and reply is None))
        for bound in ([self.operator] if self.modes is None else [self.modes.live, self.modes.sandbox]):
            if bound is not None:
                bound.current_turn_relayed = relayed
                bound.current_turn_reply_to = reply_to
                bound.current_turn_reply_elsewhere = elsewhere
        relayed_notice = False
        if not valid_sender or not valid_input:
            self.journal.finish(update_id, "ignored", {"reason": "private_text_or_own_callback_only"})
            return "ignored"
        receipts = []
        attempted_send = False
        audit_started = False
        stage = "prepare"
        result = None
        visible_texts = []
        text_complete = False
        session_id = self.customer_scope(chat_id)
        active_operator = self.operator
        memory_snapshots = {}
        demo_question = None
        host_delivery = None
        host_memory_notices = []
        planned_photo_ids = []
        delivered_photo_ids = []
        def remember_delivery():
            customer = (self.modes.audit_customer or session_id) if self.modes is not None else session_id
            remember = getattr(active_operator,'reconcile_delivery',None)
            if remember is not None and not relayed_notice:
                # Delivery recording must never retry a committed external send.
                try:
                    # Client-generation/menu/stale-button UI is not a host turn.
                    if self.modes is not None and self.modes.mode(chat_id) == 'test' and host_delivery is None:
                        return
                    logical_input = text if not is_callback else None
                    remembered_texts = visible_texts
                    if host_delivery is not None:
                        logical_input = host_delivery['input_text']
                        # split_text preserves the exact character stream. For a
                        # partial delivery keep only confirmed host characters,
                        # never either surrounding UI or the generated next input.
                        end = len(result['text']) if text_complete else len(''.join(visible_texts))
                        start = host_delivery['text_start']
                        delivered = host_delivery['text'][:max(0, end - start)]
                        remembered_texts = ([delivered] if delivered else []) + host_memory_notices
                    elif is_callback and customer!=session_id and demo_question:
                        current=active_operator.store.get_session(customer).get('history',[])
                        if len(current)>=2 and current[-2].get('content')==demo_question:
                            logical_input=demo_question
                    extra = {}
                    if planned_photo_ids:
                        # Photos count as shown only by a confirmed receipt (album,
                        # single photo or its fallback); unknown is never legalized.
                        accepted = _accepted_kwargs(remember, {'photos_delivered', 'delivered_photo_ids'})
                        if 'photos_delivered' in accepted:
                            extra['photos_delivered'] = bool(delivered_photo_ids)
                        if 'delivered_photo_ids' in accepted:
                            extra['delivered_photo_ids'] = list(delivered_photo_ids)
                    remember(customer,remembered_texts,input_text=logical_input,callback=is_callback,
                             reply_delivered=text_complete,
                             before_state=memory_snapshots.get((id(active_operator),customer),{'history':[]}),
                             **extra)
                except Exception:
                    # A lost memory write is observable, but cannot trigger a
                    # second external send or hide an unknown delivery result.
                    with contextlib.suppress(Exception):
                        self.journal.audit.memory_failed(update_id)
        def summary():
            selected = self.modes.operator(chat_id) if self.modes is not None else active_operator
            customer = (self.modes.audit_customer or session_id) if self.modes is not None else session_id
            value = state_summary(selected, customer)
            if self.modes is not None:value['dialogue_mode'] = self.modes.mode(chat_id)
            return value
        try:
            # Persist the original inbound text before any engine state changes.
            self.journal.audit.begin(update_id, chat_id, data if is_callback else text,
                                     callback=is_callback, message_id=message.get("message_id"))
            audit_started = True
            if self.handoff is not None:
                held = self._operator_gate(update_id, chat_id, session_id, message, sender, query if is_callback else None)
                if held is not None:
                    return held
            if self.modes is not None:
                self.modes.audit_customer = session_id
                active_operator = self.modes.operator(chat_id)
            operators=[self.operator] if self.modes is None else [self.modes.live,self.modes.sandbox]
            customers=[session_id]
            if self.modes is not None:
                context=self.modes.context(chat_id)
                if isinstance(context,dict) and isinstance(context.get('customer'),str):
                    customers.append(context['customer'])
                    pending=context.get('pending')
                    if isinstance(pending,dict):demo_question=pending.get('question')
            # When the guest wrote this text: Telegram's message.date (epoch
            # seconds, Telegram clock). A callback carries no tap time (its
            # message.date is the bot message), so it is None, as is a missing
            # or malformed date. Operator may compare it with the pending
            # action's delivered_ack.acknowledged_at (consent before summary).
            sent_at = (message.get("date") if not is_callback and type(message.get("date")) is int
                       and message["date"] > 0 else None)
            for operator in operators:
                # Bind provenance in code; model/history cannot nominate a turn.
                operator.current_turn_id = update_id
                operator.current_turn_sent_at = sent_at
                operator._turn_sent_at = sent_at
                if getattr(operator,'understanding','legacy')!='legacy':
                    operator.delivery_guard=(lambda customer,expected=None,op=operator,chat=chat_id,uid=update_id:
                        self._consent_visible(op,customer,chat,uid,expected))
                    for customer in customers:
                        previous=operator.store.get_session(customer)
                        memory_snapshots[(id(operator),customer)]={k:previous[k] for k in
                            ('history','conversation_boundary','conversation_generation') if k in previous}
            self.journal.audit.before(update_id, summary())
            if relayed and any(awaiting_consent(op, c) for op in operators for c in customers):
                # A forwarded/inline-bot/on-behalf text is never this customer's
                # consent or refusal: neither code nor model sees it while a
                # question is open, and the pending action stays untouched.
                relayed_notice = True
                result = {"text": self.relayed_notice_text, "mode": "relayed_not_consent", "photo_ids": [],
                          "trace": {"path": "relayed_not_consent"}}
            elif self.modes is not None:
                with self._typing(chat_id, is_callback, text):
                    active_operator, result = self.modes.handle(session_id, chat_id, data if is_callback else text,
                                                              callback=is_callback, request_id=update_id)
            elif is_callback:
                with self._typing(chat_id, is_callback, text):
                    result = self.operator.handle_callback(session_id, data)
            else:
                if re.match(r"^/start(?:@[A-Za-z0-9_]+)?(?:\s|$)", text):
                    text = "/start"
                with self._typing(chat_id, is_callback, text):
                    result = self.operator.handle(session_id, text)
            if not isinstance(result, dict) or not isinstance(result.get("mode"), str):
                raise ValueError("Invalid operator response")
            if '_host_delivery' in result:
                candidate = result['_host_delivery']
                customer = self.modes.audit_customer if self.modes is not None else None
                if (self.modes is None or active_operator is not self.modes.sandbox
                        or self.modes.mode(chat_id) != 'test' or not isinstance(customer, str)
                        or not (customer == session_id or customer.startswith(session_id + ':demo:'))
                        or not isinstance(candidate, dict) or set(candidate) != {'input_text', 'text', 'text_start'}
                        or type(candidate['text_start']) is not int or candidate['text_start'] < 0
                        or not isinstance(candidate['text'], str) or not isinstance(result.get('text'), str)):
                    raise ValueError('Invalid host delivery projection')
                expected_input = demo_question if is_callback and data.startswith('demo:ask:') else None if is_callback else text
                if (candidate['input_text'] != expected_input
                        or result['text'][candidate['text_start']:candidate['text_start'] + len(candidate['text'])] != candidate['text']):
                    raise ValueError('Host delivery projection does not match displayed response')
                host_delivery = candidate
            parts = split_text(result.get("text"))
            photo_ids = result.get("photo_ids", [])
            if (not isinstance(photo_ids, list) or len(photo_ids) > 10
                    or not all(isinstance(value, str) for value in photo_ids)):
                raise ValueError("Invalid operator photo IDs")
            self.journal.audit.plan(update_id, result, summary())
            photos = [self._photo(value) for value in photo_ids]
            album_ids = photo_ids[:ALBUM_LIMIT]
            caption = self._album_caption(result, photo_ids) if photo_ids else None
            planned_photo_ids.extend(album_ids)
            keyboard = validated_keyboard(result.get("reply_markup"))
            if keyboard is not None and not parts:
                raise ValueError("Inline keyboard needs a text reply")
            # Validate the complete reply before the first side effect.
            if is_callback:
                # This acknowledgement only dismisses the button spinner. Its failure
                # must never replay a committed basket or order mutation.
                with contextlib.suppress(Exception):
                    self.transport.request("answerCallbackQuery", {"callback_query_id": query_id})
            stage = "text"
            text_dates = []
            for index, part in enumerate(parts):
                self.journal.audit.attempt(update_id, "text", index)
                attempted_send = True
                params = {"chat_id": chat_id, "text": part}
                if keyboard is not None and index == len(parts) - 1:
                    params["reply_markup"] = keyboard
                receipt = self.transport.request("sendMessage", params)
                if not isinstance(receipt, dict) or type(receipt.get("message_id")) is not int:
                    raise TelegramError("sendMessage", uncertain=True)
                receipts.append({"kind": "text", "message_id": receipt["message_id"]})
                # Telegram's own time of this message, if returned.
                if type(receipt.get("date")) is int and receipt["date"] > 0:
                    text_dates.append(receipt["date"])
                visible_texts.append(part)
                self.journal.audit.receipt(update_id, receipts[-1], text=part)
            text_complete = True
            pending_id = result.get('_pending_action_id')
            acknowledge = getattr(getattr(active_operator, 'store', None), 'ack_pending_delivery', None)
            if isinstance(pending_id, str) and pending_id and callable(acknowledge):
                customer = (self.modes.audit_customer or session_id) if self.modes is not None else session_id
                message_ids = [item['message_id'] for item in receipts if item.get('kind') == 'text']
                if message_ids:
                    # The exact action displayed by this response is ACKed only
                    # after every text chunk arrived.  Existing durable turn
                    # guard still refuses an uncertain overall delivery.
                    delivered = {'update_id': update_id, 'message_ids': message_ids}
                    if text_dates:
                        # Delivery time on Telegram's clock (the clock of the guest's
                        # message.date); the store keeps max(server time, this).
                        delivered['date'] = max(text_dates)
                    acknowledge(customer, pending_id, delivered)
            stage = "photo"
            outcome = {"mode": result["mode"], "receipts": receipts}
            single = None
            support = self._album_support() if len(album_ids) > 1 else "album"
            if len(album_ids) == 1:
                single = (album_ids[0], photos[0], caption)
            elif support == "legacy":
                for index, photo in enumerate(photos):
                    self.journal.audit.attempt(update_id, "photo", index, photo_ids[index])
                    attempted_send = True
                    receipt = self.transport.request("sendPhoto", {"chat_id": chat_id}, files=[photo])
                    if not isinstance(receipt, dict) or type(receipt.get("message_id")) is not int:
                        raise TelegramError("sendPhoto", uncertain=True)
                    receipts.append({"kind": "photo", "message_id": receipt["message_id"]})
                    self.journal.audit.receipt(update_id, receipts[-1], photo_id=photo_ids[index])
                    delivered_photo_ids.append(photo_ids[index])
            elif support == "fallback":
                single = (album_ids[0], photos[0], self._fallback_caption(caption, album_ids))
                outcome["reason"] = ALBUM_FALLBACK_REASON
            elif album_ids:
                # The text (with any buttons: an album cannot carry them) went
                # first; the album is one logical delivery with every message ID.
                self.journal.audit.attempt(update_id, "album", 0, ",".join(album_ids))
                attempted_send = True
                media = [{"type": "photo", "media": f"attach://photo{index}"}
                         for index in range(len(album_ids))]
                if caption:
                    media[0]["caption"] = caption
                files = [(f"photo{index}",) + tuple(photo[1:])
                         for index, photo in enumerate(photos[:len(album_ids)])]
                try:
                    receipt = self.transport.request(
                        "sendMediaGroup",
                        {"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)},
                        files=files)
                except TelegramError as error:
                    if error.uncertain:
                        raise  # Unknown album: never legalized, never resent.
                    # Explicit rejection: nothing arrived. One photo with the
                    # list of the others, never N separate photos.
                    single = (album_ids[0], photos[0], self._fallback_caption(caption, album_ids))
                    outcome["reason"] = ALBUM_FALLBACK_REASON
                else:
                    if (not isinstance(receipt, list) or len(receipt) != len(album_ids)
                            or not all(isinstance(item, dict) and type(item.get("message_id")) is int
                                       for item in receipt)):
                        raise TelegramError("sendMediaGroup", uncertain=True)
                    receipts.append({"kind": "album", "message_ids": [item["message_id"] for item in receipt],
                                     "photo_ids": list(album_ids)})
                    self.journal.audit.receipt(update_id, receipts[-1])
                    delivered_photo_ids.extend(album_ids)
            if single is not None:
                photo_id, photo, photo_caption = single
                self.journal.audit.attempt(update_id, "photo", 0, photo_id)
                attempted_send = True
                params = {"chat_id": chat_id}
                if photo_caption:
                    params["caption"] = photo_caption
                receipt = self.transport.request("sendPhoto", params, files=[photo])
                if not isinstance(receipt, dict) or type(receipt.get("message_id")) is not int:
                    raise TelegramError("sendPhoto", uncertain=True)
                receipts.append({"kind": "photo", "message_id": receipt["message_id"]})
                self.journal.audit.receipt(update_id, receipts[-1], photo_id=photo_id)
                delivered_photo_ids.append(photo_id)
            remember_delivery()
            self.journal.finish(update_id, "sent", outcome, after=summary())
            return "sent"
        except Exception as error:
            # Telegram explicitly rejected a photo after the text arrived: nothing is unknown,
            # so tell the customer instead of leaving a "here is the photo" without a photo.
            if (stage == "photo" and receipts and isinstance(error, TelegramError)
                    and not error.uncertain and audit_started):
                notice = "Фото сейчас не загрузилось. Можно попросить его ещё раз."
                try:
                    self.journal.audit.attempt(update_id, "text", len(receipts))
                    receipt = self.transport.request("sendMessage", {"chat_id": chat_id, "text": notice})
                    if isinstance(receipt, dict) and type(receipt.get("message_id")) is int:
                        receipts.append({"kind": "text", "message_id": receipt["message_id"]})
                        visible_texts.append(notice)
                        host_memory_notices.append(notice)
                        self.journal.audit.receipt(update_id, receipts[-1], text=notice)
                        remember_delivery()
                        self.journal.finish(update_id, "sent",
                                            {"mode": result["mode"], "receipts": receipts,
                                             "reason": "photo_rejected_notice_sent"},
                                            after=summary(),
                                            audit_status="partial")
                        return "partial"
                    raise TelegramError("sendMessage", uncertain=True)
                except Exception as notice_error:
                    # The notice is another delivery attempt. Its unknown outcome
                    # must not be hidden by the preceding known photo rejection.
                    error = notice_error
            # Do not store exception text: libraries or the model may include secrets.
            uncertain = attempted_send and (
                not isinstance(error, TelegramError) or error.uncertain)
            partial = bool(receipts) and not uncertain
            state = "uncertain" if uncertain else "failed"
            after = None
            remember_delivery()
            if audit_started:
                # The engine may have committed even if validation or delivery failed.
                after = summary()
            self.journal.finish(update_id, state,
                                {"reason": "delivery_outcome_unknown_no_automatic_retry" if uncertain
                                 else "partial_delivery_rejected_no_automatic_retry" if partial
                                 else "processing_or_delivery_rejected", "receipts": receipts}, after=after,
                                audit_status="partial" if partial else None)
            return "partial" if partial else state

    def run_once(self, timeout=30):
        if self.bot_id is None:
            raise RuntimeError("startup must complete before polling")
        updates = self.transport.request("getUpdates", {
            "offset": self.journal.offset, "timeout": timeout, "limit": 100,
            "allowed_updates": (["message", "callback_query"]
                                if callable(getattr(self.operator, "handle_callback", None))
                                else ["message"])})
        if not isinstance(updates, list):
            raise ValueError("Invalid getUpdates result")
        self.alive_at = time.monotonic()
        # Telegram normally orders updates; sorting also makes crash boundaries explicit.
        if any(not isinstance(u, dict) or type(u.get("update_id")) is not int for u in updates):
            raise ValueError("Invalid getUpdates batch")
        outcomes = []
        for update in sorted(updates, key=lambda u: u["update_id"]):
            if getattr(self, "stopping", False):
                break
            outcomes.append(self.process(update))
            self.alive_at = time.monotonic()
        return outcomes

    def run(self):
        self.startup()
        print(f"KOFE Telegram ready bot_id={self.bot_id}", flush=True)
        self.phase = "polling"
        while not getattr(self, "stopping", False):
            try:
                self.run_once()
            except TelegramError as error:
                if error.code in {401, 403, 409}:
                    raise
                time.sleep(3)  # Read-only polling may retry; outbound sends never do.


@contextlib.contextmanager
def single_instance(path):
    """Hold an OS lock for the lifetime of one polling process."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = path.open("a+b")
    try:
        with contextlib.suppress(OSError):
            path.chmod(0o600)
        if os.name == "nt":
            import msvcrt
            if path.stat().st_size == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        lock.close()


def start_extensions(adapter, operator, state_dir, catalog_path):
    """Optional in-process services (operator panel, WhatsApp); both off by default.

    Their failure is reported and never stops the Telegram bot.
    """
    started = []
    for flag, module, function in (("KOFE_WHATSAPP", "whatsapp", "start_whatsapp"),
                                   ("KOFE_OPERATOR_API", "panel_service", "start_panel")):
        if os.environ.get(flag, "off").strip().lower() != "on":
            continue
        try:
            import importlib
            start = getattr(importlib.import_module("." + module, __package__), function)
            started.append(start(adapter=adapter, operator=operator, state_dir=state_dir,
                                 catalog_path=catalog_path, services=list(started)))
        except Exception as error:
            diagnostic("extension_failure", module, error)
            if module == "panel_service":
                # Nobody could switch the bot on again: it answers as without a panel.
                with contextlib.suppress(Exception):
                    from .panel_handoff import PANEL_DOWN
                    PANEL_DOWN.set()
    return started


def main(argv=None):
    parser = argparse.ArgumentParser(description="KOFE private-message Telegram long polling")
    parser.add_argument("--catalog", default="data/paradnaya.json")
    parser.add_argument("--state-dir", default="runtime")
    args = parser.parse_args(argv)
    adapter = None
    operator = None
    test_operator = None
    extensions = []
    phase = "transport_init"
    try:
        transport = TelegramHTTP(os.environ.get("KOFE_TELEGRAM_TOKEN"))
        catalog_path = Path(args.catalog).resolve()
        state_dir = Path(args.state_dir).resolve()
        phase = "instance_lock"
        with single_instance(state_dir / "telegram.lock"):
            from .factory import create_operator, operator_state_filename
            phase = "operator_init"
            operator = create_operator(catalog_path, state_dir / operator_state_filename(catalog_path))
            from .paradnaya import Operator as ParadnayaOperator
            if isinstance(operator, ParadnayaOperator):
                phase = "sandbox_init"
                test_path = state_dir / 'paradnaya-test.sqlite'
                test_operator = ParadnayaOperator(catalog_path, test_path, llm=operator.llm, staff_ids=[])
                test_path.chmod(0o600)
            phase = "adapter_init"
            adapter = Adapter(operator, transport, state_dir / "telegram.sqlite3",
                              catalog_path.parent.parent, test_operator=test_operator)
            # Finish the claimed turn before a controlled service stop.
            signal.signal(signal.SIGTERM, lambda *_: setattr(adapter, "stopping", True))
            extensions = start_extensions(adapter, operator, state_dir, catalog_path)
            phase = "run"
            adapter.run()
    except (KeyboardInterrupt, StartupStopped):
        return 0
    except Exception as error:
        # Never print raw exceptions/tracebacks from HTTP, model, or filesystem.
        diagnostic("failure", adapter.phase if phase == "run" and adapter is not None else phase, error)
        print("KOFE Telegram stopped safely. Check configuration and private update journal.")
        return 1
    finally:
        for service in reversed(extensions):
            with contextlib.suppress(Exception):
                service.stop()
        if adapter is not None:
            adapter.journal.close()
            if adapter.handoff is not None:
                with contextlib.suppress(Exception):
                    adapter.handoff.close()
        if operator is not None:
            with contextlib.suppress(Exception):
                operator.close()
        if test_operator is not None:
            with contextlib.suppress(Exception):
                test_operator.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
