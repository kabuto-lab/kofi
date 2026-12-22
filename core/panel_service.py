"""HTTP service of the operator panel; lives inside the bot process.

127.0.0.1 only (nginx adds TLS), standard library only.  The bot's thread is
never called and never waited for: a fixed set of worker threads answers the
panel, one thread carries out due decisions once a second and one per channel
sends their notices, so a hung WhatsApp delays neither decisions nor Telegram.
Every thread opens its own SQLite connections.  A second OrderStore on the live file is safe
(WAL, short BEGIN IMMEDIATE writes, schema already there); a second Journal of
Telegram is not, so nothing here opens one.

Answers and logs never contain exception texts, request bodies or keys.
"""
import contextlib
import importlib
import io
import json
import os
import queue
import re
import socket
import threading
import time
from functools import partial
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from . import panel_contract as contract
from . import panel_db
from .panel_contract import PanelError

HEALTH_PATH = "/kofe-operator/health"
DEFAULT_PORT = 18931
BODY_LIMIT = 64 * 1024
WORKERS = 8            # requests answered at the same time
BACKLOG = 16           # accepted connections waiting for a worker
READ_SECONDS = 5       # the whole request, not one recv
WRITE_SECONDS = 5
DRAIN_SECONDS = 0.5
POLL_SECONDS = 0.25    # how soon an idle thread notices stop()
TICK_SECONDS = 1.0
STOP_SECONDS = 4.0     # stop() promises 5 s in total
# getUpdates waits up to 40 s and a turn with the model about a minute.
POLL_FRESH_SECONDS = 120
# These may wait for a channel or the model; they never take all the workers.
SLOW = frozenset({"sendOperatorReply", "refreshSummary", "reconnect", "getWhatsappQr", "getAccount"})
SLOW_LIMIT = WORKERS // 2
# PanelAuth writes the journal line of these itself.
SELF_AUDITED = frozenset({"issueKey", "revokeKey"})
QR_AUDIT_SECONDS = 600
BRIDGE_DOWN = frozenset({"bridge_unavailable", "bridge_error", "channel_stopped"})
BRIDGE_SILENT = "Мост WhatsApp не отвечает. Попробуйте позже."
CHANNELS = tuple(contract.TYPES["Channel"]["enum"])
WHATSAPP = frozenset(contract.TYPES["WhatsappStatus"]["enum"])


def log(event, error=None, **facts):
    """Typed facts only: error class and code location, never its text."""
    value = {"event": event, **facts}
    if error is not None:
        value["error_type"] = type(error).__name__
        name = getattr(error, "sqlite_errorname", None)
        if isinstance(name, str):
            value["sqlite_errorname"] = name
        trace = error.__traceback__
        while trace is not None and trace.tb_next is not None:
            trace = trace.tb_next
        if trace is not None:
            value["where"] = f"{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}"
    with contextlib.suppress(Exception):
        print("KOFE panel " + json.dumps(value, sort_keys=True), flush=True)


def extension_origins(value):
    """KOFE_PANEL_EXTENSION_ORIGINS: exact chrome-extension origins, comma or space separated."""
    given = [item.rstrip("/") for item in re.split(r"[,\s]+", value or "") if item]
    valid = frozenset(item for item in given if re.fullmatch(r"chrome-extension://[a-p]{32}", item))
    if len(valid) != len(set(given)):
        log("invalid_extension_origin", count=len(set(given)) - len(valid))
    return valid


def release_version(catalog_path):
    """The running release, not the current symlink: it may already point elsewhere."""
    match = re.search(r"-(v[1-9][0-9]*)$", Path(catalog_path).resolve().parent.parent.name)
    return match[1] if match else "локальная"


# --- assembly: the only place that knows the neighbouring modules -----------

class _Notifier:
    """Decisions -> the guest, only through the handoff.

    send_notice puts the notice into the bot's history and withdraws an open
    summary: a «да» after «Заказ готов» must not confirm an older basket.
    """

    def __init__(self, handoff, senders):
        self.send_notice, self.senders = handoff.send_notice, senders

    def send(self, customer_id, text):
        return self.send_notice(customer_id, text, self.senders().get(contract.channel(customer_id)))


class Wiring:
    """Shared objects of the panel modules; session() builds those of one thread."""

    def __init__(self, adapter, operator, state_dir, catalog_path, services):
        from .factory import operator_state_filename
        load = lambda name: importlib.import_module("." + name, __package__)
        auth, chats, handoff = load("panel_auth"), load("panel_chats"), load("panel_handoff")
        self.channels, self.decisions_module = load("panel_channels"), load("panel_decisions")
        self.stats = load("panel_stats")
        self.adapter, self.services = adapter, tuple(services)
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / panel_db.FILENAME
        self.orders = self.state_dir / operator_state_filename(catalog_path)
        self.version = release_version(catalog_path)
        self.local = threading.local()
        self.auth = auth.PanelAuth(self.path)
        # Reads the key list for the store; never signs in and never acts.
        self.server = auth.Actor(0, "Сервер", "admin")
        self.handoff = handoff.Handoff(self.path)
        self.chats = chats.PanelChats(self.state_dir, catalog_path=catalog_path,
                                      model=chats.summary_model(getattr(operator, "llm", None)),
                                      pending=lambda: self.local.session.decisions.pending())
        self.client_ip = auth.client_ip

    def staff(self):
        """Keys are issued and revoked while the bot runs, so this is read every time."""
        return [-(1000 + key["keyId"]) for key in self.auth.list(self.server) if key["revokedAt"] is None]

    def name(self, customer_id):
        return contract.guest_name(customer_id, (self.handoff.contact(customer_id) or {}).get("name"))

    def senders(self):
        return self.channels.registry(self.adapter, self.services)

    def whatsapp(self):
        return next((service for service in self.services
                     if all(callable(getattr(service, name, None)) for name in ("status", "qr", "reconnect"))), None)

    def session(self):
        if getattr(self.local, "session", None) is None:
            self.local.session = Session(self)
        return self.local.session

    def close_session(self):
        session, self.local.session = getattr(self.local, "session", None), None
        if session is not None:
            session.close()


class Session:
    """The operations, with the SQLite connections of one thread."""

    def __init__(self, wiring):
        from .orders import OrderStore
        self.w = wiring
        self.store = OrderStore(wiring.orders)
        try:
            self.decisions = wiring.decisions_module.Decisions(
                wiring.path, self.store, _Notifier(wiring.handoff, wiring.senders), staff=wiring.staff, name=wiring.name)
        except BaseException:
            self.store.close()
            raise

    def close(self):
        for item in (self.decisions, self.store, self.w.handoff):
            with contextlib.suppress(Exception):
                item.close()

    def overview(self):
        decisions = self.decisions.pending()
        return {"autoreplies": self.w.handoff.autoreplies(), "counts": self.w.chats.counts(decisions),
                "decisions": decisions, "accepted": self.decisions.accepted()}

    def whatsapp_status(self):
        service = self.w.whatsapp()
        if service is None:
            wanted = os.environ.get("KOFE_WHATSAPP", "off").strip().lower() == "on"
            return {"status": "disconnected" if wanted else "off", "phone": None}
        try:
            value = service.status()
            status, phone = value.get("status"), value.get("phone")
        except Exception as error:
            log("whatsapp_status_failed", error)
            status, phone = "disconnected", None
        phone = re.sub(r"\D", "", str(phone or ""))
        return {"status": status if status in WHATSAPP else "disconnected", "phone": "+" + phone if phone else None}

    def account(self, actor):
        return {"name": "Парадная", "role": actor.role, "staffName": actor.name,
                "bot": {"status": "connected" if polling(self.w.adapter) else "error", "version": self.w.version},
                "whatsapp": self.whatsapp_status()}

    # One method per operation: (actor, checked request) -> data of the contract.
    def getOverview(self, actor, args):
        return self.overview()

    def setAutoreplies(self, actor, args):
        self.w.handoff.set_global(actor, args["enabled"])
        return self.overview()

    def decide(self, actor, args):
        return self.decisions.decide(actor, args["id"], args["decision"], args.get("reason"))

    def undoDecision(self, actor, args):
        self.decisions.undo(actor, args["receiptId"])
        return self.overview()

    def markReady(self, actor, args):
        self.decisions.ready(actor, args["id"])
        return self.overview()

    def markIssued(self, actor, args):
        self.decisions.issued(actor, args["id"])
        return self.overview()

    def getChats(self, actor, args):
        return self.w.chats.chats()

    def getChatMessages(self, actor, args):
        return self.w.chats.messages(args["chatId"], args.get("before"), args["limit"])

    def setChatAutoreply(self, actor, args):
        self.w.chats.chat(args["chatId"])  # not_found instead of a switch for nobody
        self.w.handoff.set_chat(actor, self.w.chats.customer(args["chatId"]), args["enabled"])
        return self.w.chats.chat(args["chatId"])

    def sendOperatorReply(self, actor, args):
        customer = self.w.chats.customer(args["chatId"])
        self.w.chats.chat(args["chatId"])  # only somebody who wrote to the cafe first
        sent = self.w.handoff.send_reply(actor, customer, args["text"], args["clientMessageId"],
                                         self.w.senders().get(contract.channel(customer)))
        if sent["delivery"] is None:
            raise PanelError("delivery_unknown", "Сообщение ещё отправляется. Проверьте чат.")
        if sent["delivery"] == "unknown":
            raise PanelError("delivery_unknown")
        return {"id": sent["id"], "at": contract.utc_iso(sent["at"]), "from": "operator",
                "operatorName": sent.get("operatorName") or actor.name, "text": sent["text"],
                "delivery": sent["delivery"]}

    def refreshSummary(self, actor, args):
        return self.w.chats.refresh_summary(args["chatId"])

    def getAccount(self, actor, args):
        return self.account(actor)

    def reconnect(self, actor, args):
        service = self.w.whatsapp()
        if service is None:
            raise PanelError("channel_unavailable", "WhatsApp на сервере не включён.")
        before = self.whatsapp_status()["status"]
        result = None if before == "blocked" else self.whatsapp_call(service.reconnect)
        if isinstance(result, dict) and result.get("reason") in BRIDGE_DOWN:
            raise PanelError("channel_unavailable", BRIDGE_SILENT)
        account = self.account(actor)
        if account["whatsapp"]["status"] == "blocked":
            raise PanelError("conflict", "WhatsApp заблокировал этот номер. Кнопкой это не снять, "
                                         "нужен администратор сервера.")
        return account

    def getWhatsappQr(self, actor, args):
        service, status = self.w.whatsapp(), self.whatsapp_status()["status"]
        value = None if service is None else self.whatsapp_call(service.qr)
        code = value.get("qr") if isinstance(value, dict) else value
        return {"status": status, "qr": code if isinstance(code, str) and code else None}

    @staticmethod
    def whatsapp_call(method):
        try:
            return method()
        except PanelError:
            raise
        except Exception as error:
            log("whatsapp_call_failed", error)
            raise PanelError("channel_unavailable", BRIDGE_SILENT) from None

    def getToday(self, actor, args):
        return self.w.stats.today(self.w.state_dir)

    def listKeys(self, actor, args):
        return self.w.auth.list(actor)

    def issueKey(self, actor, args):
        return self.w.auth.issue(actor, args["name"], args["role"])

    def revokeKey(self, actor, args):
        return self.w.auth.revoke(actor, args["keyId"])

    def getAudit(self, actor, args):
        return self.w.auth.list_audit(actor, args.get("before"), args["limit"])


def polling(adapter):
    """The bot really receives messages: its last finished step is recent."""
    if getattr(adapter, "bot_id", None) is None or getattr(adapter, "stopping", False):
        return False
    alive = getattr(adapter, "alive_at", None)
    return alive is not None and time.monotonic() - alive < POLL_FRESH_SECONDS


def audit_target(operation, args):
    if operation == "setAutoreplies":
        return "all"
    if operation in ("reconnect", "getWhatsappQr"):
        return "whatsapp"
    if "keyId" in args:
        return f"key_{args['keyId']}"
    return args.get("chatId") or args.get("id")


def audit_result(operation, args):
    """«ok» alone would hide what exactly was done."""
    if operation == "decide":
        return args["decision"]
    if operation in ("setAutoreplies", "setChatAutoreply"):
        return "on" if args["enabled"] else "off"
    return "ok"


# --- HTTP -------------------------------------------------------------------

class _Reader(io.RawIOBase):
    """One deadline for the whole request: a byte a second does not extend it."""

    def __init__(self, sock, seconds, stopping):
        self.sock, self.deadline, self.stopping = sock, time.monotonic() + seconds, stopping

    def readable(self):
        return True

    def readinto(self, buffer):
        while (left := self.deadline - time.monotonic()) > 0 and not self.stopping.is_set():
            self.sock.settimeout(min(left, POLL_SECONDS))
            with contextlib.suppress(TimeoutError):
                return self.sock.recv_into(buffer)
        raise TimeoutError


class _Writer(io.RawIOBase):
    def __init__(self, sock):
        self.sock = sock

    def writable(self):
        return True

    def write(self, data):
        self.sock.settimeout(WRITE_SECONDS)  # for the whole sendall
        self.sock.sendall(data)
        return len(data)


class _Request(BaseHTTPRequestHandler):
    """One request per connection; `server` is the PanelService."""

    protocol_version = "HTTP/1.1"

    def setup(self):
        self.connection = self.request
        self.rfile = io.BufferedReader(_Reader(self.connection, READ_SECONDS, self.server.stopping))
        self.wfile = _Writer(self.connection)
        self.origin = None

    def handle(self):
        self.close_connection = True
        self.handle_one_request()
        self.close_connection = True

    def finish(self):
        """Half-close, then swallow the rest: an unread body would reset the answer away."""
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + DRAIN_SECONDS
            while (left := deadline - time.monotonic()) > 0:
                self.connection.settimeout(left)
                if not self.connection.recv(65536):
                    break

    def log_message(self, *args):
        """The standard handler would print paths and client lines."""

    def send_error(self, code, message=None, explain=None):
        """Called by the base class for a malformed request or an unknown method."""
        self.fail(PanelError("validation"))

    def reply(self, status, value=None, headers=()):
        body = b"" if value is None else json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response_only(status)
        if value is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        for name, content in (("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                              ("Vary", "Origin"), ("Connection", "close"), *headers):
            self.send_header(name, content)
        if self.origin is not None:
            self.send_header("Access-Control-Allow-Origin", self.origin)
        self.end_headers()
        self.wfile.write(body)

    def fail(self, error):
        self.reply(error.http, error.body())

    def check_origin(self):
        """A browser page outside the list gets no CORS header and no answer."""
        given = self.headers.get_all("Origin") or []
        if not given:
            return True  # Not a browser; the key is still required.
        if len(given) == 1 and given[0] in self.server.origins:
            self.origin = given[0]
            return True
        self.fail(PanelError("forbidden", "Эта панель не подключена к серверу."))
        return False

    def do_GET(self):
        if self.path == HEALTH_PATH:
            self.reply(200, {"ok": True})
        else:
            self.fail(PanelError("not_found"))

    def do_OPTIONS(self):
        if not self.path.startswith(contract.API_PREFIX):
            self.fail(PanelError("not_found"))
        elif self.check_origin():
            self.reply(204, headers=(("Access-Control-Allow-Methods", "POST"),
                                     ("Access-Control-Allow-Headers", "Authorization, Content-Type"),
                                     ("Access-Control-Max-Age", "600")))

    def do_POST(self):
        if not self.path.startswith(contract.API_PREFIX):
            self.fail(PanelError("not_found"))
        elif self.check_origin():
            try:
                data = self.server.call(self.path[len(contract.API_PREFIX):], self)
            except PanelError as error:
                self.fail(error)
            else:
                self.reply(200, {"ok": True, "data": data})

    def body(self):
        """The JSON object of the request; the key is already checked."""
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1 \
                or not re.fullmatch(r"[0-9]{1,9}", lengths[0], re.ASCII):
            raise PanelError("validation")
        if int(lengths[0]) > BODY_LIMIT:
            raise PanelError("validation", "Запрос слишком большой.")
        if self.headers.get_content_type() != "application/json" \
                or (self.headers.get_content_charset() or "utf-8") != "utf-8":
            raise PanelError("validation", "Нужен JSON в UTF-8.")
        try:
            raw = self.rfile.read(int(lengths[0]))
        except (TimeoutError, ConnectionError):
            raise PanelError("validation", "Запрос не пришёл вовремя.") from None
        if len(raw) != int(lengths[0]):
            raise PanelError("validation")
        try:
            return json.loads(raw.decode("utf-8"), parse_constant=self.not_json)
        except (ValueError, RecursionError):
            raise PanelError("validation", "Нужен JSON в UTF-8.") from None

    @staticmethod
    def not_json(name):
        raise ValueError("NaN and Infinity are not JSON")


class PanelService:
    """What start_panel returns. `wiring` is replaced by a fake in the tests."""

    def __init__(self, wiring, *, port=DEFAULT_PORT, origins=frozenset()):
        self.wiring, self.origins, self.adapter = wiring, origins, wiring.adapter
        self.stopping = threading.Event()
        self.connections = queue.Queue(BACKLOG)
        self.slow = threading.BoundedSemaphore(SLOW_LIMIT)
        self.lock = threading.Lock()
        self.qr_views = {}
        self.threads = []
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # A restart must not wait for TIME_WAIT; on Windows the flag would
            # instead let another process take the port.
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR if os.name == "posix"
                                     else socket.SO_EXCLUSIVEADDRUSE, 1)
            self.listener.bind(("127.0.0.1", port))
            self.listener.listen(64)
            self.listener.settimeout(POLL_SECONDS)
            self.port = self.listener.getsockname()[1]
            # Daemon threads: a hung channel request never keeps the process alive.
            for name, run in (("kofe-panel-accept", self.accept), ("kofe-panel-tick", self.tick),
                              *((f"kofe-panel-{channel}", partial(self.deliver, channel)) for channel in CHANNELS),
                              *((f"kofe-panel-{n}", self.work) for n in range(WORKERS))):
                self.threads.append(threading.Thread(target=run, name=name, daemon=True))
            for thread in self.threads:
                thread.start()
        except BaseException:
            self.stopping.set()
            self.listener.close()
            raise

    # --- threads ---------------------------------------------------------
    def accept(self):
        while not self.stopping.is_set():
            try:
                sock, address = self.listener.accept()
            except TimeoutError:
                continue
            except OSError as error:
                if not self.stopping.is_set():
                    log("accept_failed", error)
                    self.stopping.wait(1)  # e.g. no free descriptors
                continue
            try:
                self.connections.put_nowait((sock, address))
            except queue.Full:
                self.refuse(sock)

    @staticmethod
    def refuse(sock):
        """All workers are busy and the queue is full."""
        error = PanelError("rate_limited")
        body = json.dumps(error.body(), ensure_ascii=False).encode("utf-8")
        with contextlib.suppress(OSError), sock:
            sock.settimeout(0.2)
            sock.sendall(f"HTTP/1.1 {error.http} Too Many Requests\r\nContent-Type: application/json; charset=utf-8\r\n"
                         f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
                         .encode("ascii") + body)

    def work(self):
        while not self.stopping.is_set():
            try:
                sock, address = self.connections.get(timeout=POLL_SECONDS)
            except queue.Empty:
                continue
            try:
                _Request(sock, address, self)
            except (TimeoutError, ConnectionError):
                pass  # The client went away or was too slow.
            except Exception as error:
                log("request_failed", error)
            finally:
                with contextlib.suppress(OSError):
                    sock.close()
        self.wiring.close_session()

    def tick(self):
        """Statuses only, no network."""
        self.repeat("tick_failed", lambda decisions: decisions.tick())

    def deliver(self, channel):
        """Notices of one channel, one after another; a request may hang here for long."""
        def send(decisions):
            while not self.stopping.is_set() and decisions.deliver(channel):
                pass
        self.repeat("deliver_failed", send, channel=channel)

    def repeat(self, event, step, **facts):
        failures = 0
        while not self.stopping.wait(TICK_SECONDS):
            # Before getMe the token is not yet proved to belong to our bot.
            if getattr(self.adapter, "bot_id", None) is None:
                continue
            try:
                step(self.wiring.session().decisions)
                failures = 0
            except Exception as error:
                if failures % 60 == 0:
                    log(event, error, **facts)
                failures += 1
                self.wiring.close_session()
        self.wiring.close_session()

    # --- one operation ---------------------------------------------------
    def call(self, operation, request):
        """Key, role, body, work, journal; the only exception out of here is PanelError."""
        known = operation if operation in contract.OPERATIONS else None
        slow = False
        try:
            address = self.wiring.client_ip(request.client_address[0], request.headers.get_all("X-Real-IP"))
            actor = self.wiring.auth.authorize(request.headers.get("Authorization"), address)
            try:
                contract.authorize(operation, actor.role)
            except PanelError as error:
                if error.code == "forbidden":
                    self.wiring.auth.audit(actor, operation, None, "forbidden")
                raise
            args = contract.validate(operation, request.body())
            if operation in SLOW:
                slow = self.slow.acquire(blocking=False)
                if not slow:
                    raise PanelError("rate_limited")
            return self.perform(operation, actor, args)
        except PanelError:
            raise
        except Exception as error:
            log("operation_failed", error, operation=known)
            self.wiring.close_session()  # The next request gets fresh connections.
            raise PanelError("internal") from None
        finally:
            if slow:
                self.slow.release()

    def perform(self, operation, actor, args):
        result = "internal"
        try:
            data = getattr(self.wiring.session(), operation)(actor, args)
            # Checked here, while a failure is still an honest error with a journal line.
            json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
            result = audit_result(operation, args)
            return data
        except PanelError as error:
            result = error.code
            raise
        finally:
            if contract.OPERATIONS[operation]["changes"] and operation not in SELF_AUDITED \
                    or operation == "getWhatsappQr" and self.first_qr_view(actor):
                try:
                    self.wiring.auth.audit(actor, operation, audit_target(operation, args), result)
                except Exception as error:
                    # The action is already done; saying "failed" would invite a repeat.
                    log("audit_failed", error, operation=operation)

    def first_qr_view(self, actor):
        """The panel asks every few seconds; one journal line per ten minutes is enough."""
        with self.lock:
            now = time.monotonic()
            if now - self.qr_views.get(actor.key_id, -QR_AUDIT_SECONDS) < QR_AUDIT_SECONDS:
                return False
            self.qr_views[actor.key_id] = now
            return True

    # --- stop ------------------------------------------------------------
    def stop(self):
        """Cut what is still being read, finish what is being done, within 5 s; safe to call twice."""
        deadline = time.monotonic() + STOP_SECONDS
        self.stopping.set()
        with contextlib.suppress(OSError):
            self.listener.close()
        for thread in self.threads:
            if thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))
        with contextlib.suppress(queue.Empty):
            while True:
                self.connections.get_nowait()[0].close()
        left = sum(thread.is_alive() for thread in self.threads)
        if left:
            log("stopped_with_unfinished", threads=left)


def start_panel(adapter, operator, state_dir, catalog_path, services):
    """Called by telegram.start_extensions when KOFE_OPERATOR_API=on."""
    port = int(os.environ.get("KOFE_PANEL_PORT", "").strip() or DEFAULT_PORT)
    if not 0 <= port <= 65535:
        raise ValueError("KOFE_PANEL_PORT is out of range")
    origins = extension_origins(os.environ.get("KOFE_PANEL_EXTENSION_ORIGINS"))
    wiring = Wiring(adapter, operator, state_dir, catalog_path, services)
    try:
        wiring.session()  # A broken module or database is a failed start, not a failed request.
    finally:
        wiring.close_session()
    service = PanelService(wiring, port=port, origins=origins)
    log("started", port=service.port, origins=len(origins), version=wiring.version,
        admin_key=wiring.auth.bootstrap_status)
    return service
