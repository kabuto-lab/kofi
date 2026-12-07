"""Inbound-only Telegram adapter; no sends occur on import.

Telegram Bot API is used only for updates addressed to this bot and replies to
private text messages and buttons on this bot's private messages. Stop with Ctrl+C.
Unknown delivery outcomes are durable
and never replayed automatically; inspect telegram.sqlite3 before manual action.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import mimetypes
import os
from pathlib import Path
import re
import signal
import sqlite3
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
    "startup_getMe", "identity", "startup_getWebhookInfo", "webhook", "bind_bot", "polling"})


def diagnostic(event, phase, error, *, attempt=None):
    """Only typed metadata goes to journal; never exception text or arguments."""
    name = type(error).__name__
    value = {
        "event": event if isinstance(event, str) and event in {"startup_retry", "failure"} else "failure",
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
               "answerCallbackQuery"}

    def __init__(self, token):
        if not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token):
            raise ValueError("KOFE_TELEGRAM_TOKEN is missing or invalid")
        self._token = token
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())

    def request(self, method, params, files=None):
        if method not in self.METHODS:
            raise ValueError("Unsupported Telegram method")
        mutating = method in {"sendMessage", "sendPhoto"}
        if files:
            boundary = "kofe" + uuid.uuid4().hex
            chunks = []
            for key, value in params.items():
                chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; "
                               f'name="{key}"\r\n\r\n{value}\r\n').encode("utf-8"))
            for key, filename, data, media_type in files:
                # Adapter supplies only these constants and a sanitized filename.
                if key != "photo" or not re.fullmatch(r"[A-Za-z0-9_.-]+", filename):
                    raise ValueError("Invalid photo upload")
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
        timeout = STARTUP_RPC_TIMEOUT if method in STARTUP_METHODS else max(
            15, int(params.get("timeout", 0)) + 10)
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
        self.phase = "adapter_init"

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
        if not valid_sender or not valid_input:
            self.journal.finish(update_id, "ignored", {"reason": "private_text_or_own_callback_only"})
            return "ignored"
        receipts = []
        attempted_send = False
        audit_started = False
        stage = "prepare"
        result = None
        session_id = f"telegram:{self.bot_id}:{chat_id}"
        active_operator = self.operator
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
            if self.modes is not None:
                self.modes.audit_customer = session_id
                active_operator = self.modes.operator(chat_id)
            self.journal.audit.before(update_id, summary())
            if self.modes is not None:
                active_operator, result = self.modes.handle(session_id, chat_id, data if is_callback else text,
                                                          callback=is_callback, request_id=update_id)
            elif is_callback:
                result = self.operator.handle_callback(session_id, data)
            else:
                if re.match(r"^/start(?:@[A-Za-z0-9_]+)?(?:\s|$)", text):
                    text = "/start"
                result = self.operator.handle(session_id, text)
            if not isinstance(result, dict) or not isinstance(result.get("mode"), str):
                raise ValueError("Invalid operator response")
            parts = split_text(result.get("text"))
            photo_ids = result.get("photo_ids", [])
            if (not isinstance(photo_ids, list) or len(photo_ids) > 10
                    or not all(isinstance(value, str) for value in photo_ids)):
                raise ValueError("Invalid operator photo IDs")
            self.journal.audit.plan(update_id, result, summary())
            photos = [self._photo(value) for value in photo_ids]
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
                self.journal.audit.receipt(update_id, receipts[-1], text=part)
            stage = "photo"
            for index, photo in enumerate(photos):
                self.journal.audit.attempt(update_id, "photo", index, photo_ids[index])
                attempted_send = True
                receipt = self.transport.request("sendPhoto", {"chat_id": chat_id}, files=[photo])
                if not isinstance(receipt, dict) or type(receipt.get("message_id")) is not int:
                    raise TelegramError("sendPhoto", uncertain=True)
                receipts.append({"kind": "photo", "message_id": receipt["message_id"]})
                self.journal.audit.receipt(update_id, receipts[-1], photo_id=photo_ids[index])
            self.journal.finish(update_id, "sent", {"mode": result["mode"], "receipts": receipts})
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
                        self.journal.audit.receipt(update_id, receipts[-1], text=notice)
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
        # Telegram normally orders updates; sorting also makes crash boundaries explicit.
        if any(not isinstance(u, dict) or type(u.get("update_id")) is not int for u in updates):
            raise ValueError("Invalid getUpdates batch")
        outcomes = []
        for update in sorted(updates, key=lambda u: u["update_id"]):
            if getattr(self, "stopping", False):
                break
            outcomes.append(self.process(update))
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


def main(argv=None):
    parser = argparse.ArgumentParser(description="KOFE private-message Telegram long polling")
    parser.add_argument("--catalog", default="data/paradnaya.json")
    parser.add_argument("--state-dir", default="runtime")
    args = parser.parse_args(argv)
    adapter = None
    operator = None
    test_operator = None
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
        if adapter is not None:
            adapter.journal.close()
        if operator is not None:
            with contextlib.suppress(Exception):
                operator.close()
        if test_operator is not None:
            with contextlib.suppress(Exception):
                test_operator.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
