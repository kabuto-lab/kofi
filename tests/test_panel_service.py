"""HTTP service of the operator panel: real sockets on a free local port.

TransportTests use stubs in place of the neighbouring modules; AssemblyTests
start the service with the real ones (skipped while a module is missing).
"""
import contextlib
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core import panel_contract as contract
from core import panel_service
from core.panel_contract import PanelError

ROOT = Path(__file__).resolve().parents[1]
API = contract.API_PREFIX
ORIGIN = "chrome-extension://" + "abcdefghijklmnop" * 2
OTHER_ORIGIN = "chrome-extension://" + "p" * 32
REQUESTS = {
    "getOverview": {}, "setAutoreplies": {"enabled": False}, "decide": {"id": "order_1", "decision": "approved"},
    "undoDecision": {"receiptId": "r_1"}, "markReady": {"id": "order_1"}, "markIssued": {"id": "booking_2"},
    "getChats": {}, "getChatMessages": {"chatId": "tg_5001"}, "setChatAutoreply": {"chatId": "tg_5001", "enabled": True},
    "sendOperatorReply": {"chatId": "tg_5001", "text": "Минуту", "clientMessageId": "client-0001"},
    "refreshSummary": {"chatId": "tg_5001"}, "getAccount": {}, "reconnect": {}, "getWhatsappQr": {}, "getToday": {},
    "listKeys": {}, "issueKey": {"name": "Павел", "role": "operator"}, "revokeKey": {"keyId": 2}, "getAudit": {}}


def ask(port, method="POST", path=API + "getOverview", body=b"{}", headers=None, timeout=10):
    link = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        link.request(method, path, body=body, headers=headers or {})
        answer = link.getresponse()
        return answer.status, answer.read(), answer.headers
    finally:
        link.close()


def raw(port, data, timeout=10):
    """Exactly these bytes; everything the server says until it closes."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        parts = []
        with contextlib.suppress(ConnectionError):
            sock.sendall(data)
            while part := sock.recv(65536):
                parts.append(part)
        return b"".join(parts)


def key_headers(key, **extra):
    return {"Authorization": "Bearer " + key, "Content-Type": "application/json", **extra}


def quiet_stdout(test):
    out = io.StringIO()
    redirect = contextlib.redirect_stdout(out)
    redirect.__enter__()
    test.addCleanup(redirect.__exit__, None, None, None)
    return out


def use(test, patcher):
    patcher.start()
    test.addCleanup(patcher.stop)


# --- stubs ------------------------------------------------------------------

class StubAuth:
    def __init__(self):
        self.actors = {"operator-key": SimpleNamespace(key_id=2, name="Павел", role="operator"),
                       "admin-key": SimpleNamespace(key_id=1, name="Ирина", role="admin")}
        self.journal, self.broken = [], False

    def authorize(self, header, address):
        actor = self.actors.get((header or "").removeprefix("Bearer "))
        if actor is None:
            raise PanelError("unauthorized")
        return actor

    def audit(self, actor, action, target=None, result="ok"):
        if self.broken:
            raise sqlite3.OperationalError("disk I/O error, secret-in-error")
        self.journal.append((actor.name, action, target, result))


class StubSession:
    """Any operation answers with its name; `hooks` replace single ones."""

    def __init__(self, wiring):
        self.wiring = wiring
        self.decisions = SimpleNamespace(tick=wiring.tick, deliver=wiring.deliver)

    def __getattr__(self, operation):
        if operation not in contract.OPERATIONS:
            raise AttributeError(operation)

        def run(actor, args):
            self.wiring.calls.append((operation, actor.name, args))
            hook = self.wiring.hooks.get(operation)
            return hook(actor, args) if hook else {"operation": operation}
        return run


class StubWiring:
    def __init__(self):
        self.adapter = SimpleNamespace(bot_id=777)
        self.auth, self.calls, self.hooks, self.opened = StubAuth(), [], {}, 0
        self.ticks, self.tick_error = 0, None
        self.delivered, self.notices = [], {}
        self.local = threading.local()

    @staticmethod
    def client_ip(peer, values):
        return peer

    def tick(self):
        self.ticks += 1
        if self.tick_error:
            raise self.tick_error

    def deliver(self, channel):
        self.delivered.append(channel)
        return self.notices[channel]() if channel in self.notices else False

    def session(self):
        if getattr(self.local, "session", None) is None:
            self.opened += 1
            self.local.session = StubSession(self)
        return self.local.session

    def close_session(self):
        self.local.session = None


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.out = quiet_stdout(self)

    def start(self, **constants):
        # No ticks unless a test asks: they would open a session of their own.
        for name, value in {"TICK_SECONDS": 60, **constants}.items():
            use(self, patch.object(panel_service, name, value))
        self.wiring = StubWiring()
        service = panel_service.PanelService(self.wiring, port=0, origins=frozenset({ORIGIN}))
        self.addCleanup(service.stop)
        self.port = service.port
        return service

    def call(self, operation, payload=None, *, key="admin-key", **extra):
        body = json.dumps(REQUESTS[operation] if payload is None else payload).encode()
        status, answer, headers = ask(self.port, path=API + operation, body=body, headers=key_headers(key, **extra))
        return status, json.loads(answer), headers

    def code(self, status, answer):
        self.assertFalse(answer["ok"])
        self.assertEqual(set(answer), {"ok", "error"})
        self.assertEqual(set(answer["error"]), {"code", "message"})
        self.assertEqual(status, contract.ERRORS[answer["error"]["code"]][0])
        return answer["error"]["code"]

    def test_every_operation_reaches_its_method_with_checked_arguments(self):
        self.start()
        self.assertEqual(set(REQUESTS), set(contract.OPERATIONS))
        for operation, payload in REQUESTS.items():
            with self.subTest(operation):
                status, answer, headers = self.call(operation)
                self.assertEqual((status, answer), (200, {"ok": True, "data": {"operation": operation}}))
                self.assertEqual(self.wiring.calls[-1][2], contract.validate(operation, payload))
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
                self.assertNotIn("Server", headers)

    def test_real_session_has_a_method_for_every_operation(self):
        for operation in contract.OPERATIONS:
            self.assertTrue(callable(getattr(panel_service.Session, operation, None)), operation)

    def test_health_has_no_data_and_needs_no_key(self):
        self.start()
        status, body, headers = ask(self.port, "GET", panel_service.HEALTH_PATH, body=None)
        self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_paths_and_methods_outside_the_contract(self):
        self.start()
        for method, path in (("GET", "/"), ("GET", API + "getOverview"), ("POST", "/kofe-operator/health"),
                             ("POST", API + "reset"), ("POST", API + "__init__"), ("POST", API + "overview"),
                             ("POST", API), ("POST", API + "getOverview?x=1"), ("OPTIONS", "/")):
            with self.subTest(f"{method} {path}"):
                status, body, _ = ask(self.port, method, path, headers=key_headers("admin-key"))
                self.assertEqual(self.code(status, json.loads(body)), "not_found")
        status, body, _ = ask(self.port, "DELETE", API + "getOverview", headers=key_headers("admin-key"))
        self.assertEqual(self.code(status, json.loads(body)), "validation")
        self.assertEqual(self.wiring.calls, [])

    def test_key_and_role(self):
        self.start()
        for headers in ({}, key_headers("wrong"), {"Authorization": "Basic YWRtaW4="}):
            status, body, _ = ask(self.port, path=API + "reset", headers=headers)
            self.assertEqual(self.code(status, json.loads(body)), "unauthorized")
        for operation, known in contract.OPERATIONS.items():
            status, answer, _ = self.call(operation, key="operator-key")
            if known["role"] == "admin":
                self.assertEqual(self.code(status, answer), "forbidden")
                self.assertEqual(self.wiring.auth.journal[-1], ("Павел", operation, None, "forbidden"))
            else:
                self.assertEqual(status, 200)
        self.assertFalse({name for name, _, _ in self.wiring.calls}
                         & {name for name, known in contract.OPERATIONS.items() if known["role"] == "admin"})

    def test_journal_says_what_was_done(self):
        self.start()
        for operation in REQUESTS:
            self.call(operation)
        self.assertEqual([line[1:] for line in self.wiring.auth.journal], [
            ("setAutoreplies", "all", "off"), ("decide", "order_1", "approved"), ("undoDecision", None, "ok"),
            ("markReady", "order_1", "ok"), ("markIssued", "booking_2", "ok"), ("setChatAutoreply", "tg_5001", "on"),
            ("sendOperatorReply", "tg_5001", "ok"), ("refreshSummary", "tg_5001", "ok"), ("reconnect", "whatsapp", "ok"),
            ("getWhatsappQr", "whatsapp", "ok")])
        # issueKey and revokeKey are written by PanelAuth together with the key.
        self.wiring.auth.journal.clear()
        self.call("decide", {"id": "order_1", "decision": "rejected"})
        self.call("getWhatsappQr")  # asked every few seconds, written once in ten minutes
        self.assertEqual([line[1:] for line in self.wiring.auth.journal], [("decide", "order_1", "rejected")])

    def test_error_codes_of_the_modules(self):
        self.start()
        for code in contract.ERRORS:
            def refuse(actor, args, code=code):
                raise PanelError(code, "Понятный текст")
            self.wiring.hooks["decide"] = refuse
            status, answer, _ = self.call("decide")
            self.assertEqual(self.code(status, answer), code)
            self.assertEqual(answer["error"]["message"], "Понятный текст")
            self.assertEqual(self.wiring.auth.journal[-1], ("Ирина", "decide", "order_1", code))

    def test_unexpected_failure_shows_nothing_and_reopens_the_connections(self):
        self.start(WORKERS=1)

        def broken(actor, args):
            raise sqlite3.DatabaseError("secret-path /var/lib/kofe +79990000001")
        def timed_out(actor, args):  # inside an operation, not on the client's socket
            raise TimeoutError
        self.wiring.hooks.update(getChats=broken, listKeys=timed_out, getToday=lambda actor, args: {"bad": float("nan")},
                                 getAccount=lambda actor, args: {"bad": "\ud800"})
        self.call("getOverview")
        for operation in ("getChats", "getToday", "getAccount", "listKeys"):
            opened = self.wiring.opened
            status, answer, _ = self.call(operation)
            self.assertEqual(self.code(status, answer), "internal")
            self.assertNotIn("secret", json.dumps(answer))
            self.assertEqual(self.call("getOverview")[0], 200)
            self.assertEqual(self.wiring.opened, opened + 1)
        logged = self.out.getvalue()
        self.assertIn('"error_type": "DatabaseError"', logged)
        self.assertIn('"operation": "getChats"', logged)
        self.assertNotIn("secret", logged)
        self.assertNotIn("7999", logged)

    def test_lost_journal_line_does_not_turn_a_done_action_into_a_failure(self):
        self.start()
        self.wiring.auth.broken = True
        self.assertEqual(self.call("markReady")[0], 200)
        self.assertIn("audit_failed", self.out.getvalue())
        self.assertNotIn("secret", self.out.getvalue())

    def test_logs_never_contain_keys_bodies_or_paths(self):
        self.start()
        self.call("sendOperatorReply", {"chatId": "wa_79990000001", "text": "личный-текст", "clientMessageId": "client-0002"})
        self.call("sendOperatorReply", {"text": "личный-текст"})
        ask(self.port, path=API + "private-path", headers=key_headers("admin-key"))
        raw(self.port, b"garbage private-text\r\n\r\n")
        self.assertEqual(self.out.getvalue(), "")

    def test_cors_only_for_the_listed_extension(self):
        self.start()
        wanted = {"Origin": ORIGIN, "Access-Control-Request-Method": "POST",
                  "Access-Control-Request-Headers": "authorization,content-type"}
        status, body, headers = ask(self.port, "OPTIONS", API + "decide", body=None, headers=wanted)
        self.assertEqual((status, body), (204, b""))
        self.assertEqual(headers["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(headers["Access-Control-Allow-Methods"], "POST")
        self.assertEqual(headers["Access-Control-Allow-Headers"].lower(), "authorization, content-type")
        self.assertIsNone(headers["Access-Control-Allow-Credentials"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        # The panel must be able to read an error as well as data.
        for key, expected in (("admin-key", 200), ("wrong", 401)):
            status, _, headers = self.call("getOverview", key=key, Origin=ORIGIN)
            self.assertEqual((status, headers["Access-Control-Allow-Origin"], headers["Vary"]), (expected, ORIGIN, "Origin"))
        calls = len(self.wiring.calls)
        for origin in (OTHER_ORIGIN, "https://example.org", "null", ORIGIN + ".example.org", ORIGIN.upper()):
            for method in ("OPTIONS", "POST"):
                status, body, headers = ask(self.port, method, API + "getOverview",
                                            headers=key_headers("admin-key", Origin=origin))
                self.assertEqual(self.code(status, json.loads(body)), "forbidden")
                self.assertIsNone(headers["Access-Control-Allow-Origin"])
        self.assertEqual(len(self.wiring.calls), calls)
        self.assertIsNone(self.call("getOverview")[2]["Access-Control-Allow-Origin"])

    def test_broken_bodies(self):
        self.start()
        good = b'{"enabled": true}'
        bodies = {"not json": b"{", "empty": b"", "array": b"[]", "cp1251": '{"enabled": "да"}'.encode("cp1251"),
                  "utf-16": '{"enabled": true}'.encode("utf-16"), "bom": b"\xef\xbb\xbf" + good, "nan": b'{"enabled": NaN}',
                  "deep": b"[" * 60000, "long number": b'{"enabled": ' + b"9" * 5000 + b"}",
                  "unknown field": b'{"enabled": true, "extra": 1}', "type": b'{"enabled": 1}',
                  "large": b'{"enabled": true, "x": "' + b"x" * panel_service.BODY_LIMIT + b'"}',
                  "very large": b"x" * 3_000_000}
        for name, body in bodies.items():
            with self.subTest(name):
                status, answer, _ = ask(self.port, path=API + "setAutoreplies", body=body, headers=key_headers("admin-key"))
                self.assertEqual(self.code(status, json.loads(answer)), "validation")
        for kind in ("text/plain", "application/x-www-form-urlencoded", "application/json; charset=cp1251"):
            headers = {**key_headers("admin-key"), "Content-Type": kind}
            status, answer, _ = ask(self.port, path=API + "setAutoreplies", body=good, headers=headers)
            self.assertEqual(self.code(status, json.loads(answer)), "validation")
        self.assertEqual((self.wiring.calls, self.wiring.auth.journal), ([], []))
        padded = good + b" " * (panel_service.BODY_LIMIT - len(good))
        self.assertEqual(ask(self.port, path=API + "setAutoreplies", body=padded, headers=key_headers("admin-key"))[0], 200)

    def test_broken_framing(self):
        self.start()
        head = f"POST {API}setAutoreplies HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer admin-key\r\n" \
               "Content-Type: application/json\r\n"
        for extra in ("", "Content-Length: -5\r\n", "Content-Length: 2\r\nContent-Length: 17\r\n", "Content-Length: 1e1\r\n",
                      "Content-Length: 99999999999999999999\r\n", "Transfer-Encoding: chunked\r\n"):
            with self.subTest(extra):
                answer = raw(self.port, (head + extra + "\r\n").encode() + b'{"enabled": true}')
                self.assertTrue(answer.startswith(b"HTTP/1.1 422 "), answer[:60])
        for line in (b"\x16\x03\x01\x02\x00\x01\x00\xff\r\n\r\n", b"GET\r\n\r\n", b"A" * 70000 + b"\r\n\r\n",
                     b"POST / HTTP/9.9\r\n\r\n", b"GET / HTTP/1.1\r\n" + b"X: y\r\n" * 500 + b"\r\n"):
            raw(self.port, line)
        self.assertEqual(self.wiring.calls, [])
        self.assertEqual(self.call("getOverview")[0], 200)

    def test_one_request_per_connection(self):
        self.start()
        one = (f"POST {API}getOverview HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer admin-key\r\n"
               "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}").encode()
        answer = raw(self.port, one + one)
        self.assertEqual(answer.count(b"HTTP/1.1 200"), 1)
        self.assertIn(b"Connection: close", answer)
        self.assertEqual(len(self.wiring.calls), 1)

    def test_slow_clients_are_cut_and_do_not_block_others(self):
        self.start(READ_SECONDS=0.6, WORKERS=3)
        started = time.monotonic()
        head = (f"POST {API}getOverview HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer admin-key\r\n"
                "Content-Type: application/json\r\nContent-Length: 100\r\n").encode()
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as silent, \
                socket.create_connection(("127.0.0.1", self.port), timeout=5) as trickle:
            trickle.sendall(head + b"\r\n{")
            self.assertEqual(self.call("getOverview")[0], 200)
            self.assertLess(time.monotonic() - started, 0.5)
            with contextlib.suppress(OSError):  # one byte at a time does not extend the deadline
                for _ in range(30):
                    time.sleep(0.05)
                    trickle.sendall(b" ")
            with contextlib.suppress(ConnectionError):
                self.assertEqual(silent.recv(100), b"")
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(self.call("getOverview")[0], 200)
        self.assertEqual(len(self.wiring.calls), 2)

    def test_parallel_requests(self):
        self.start()
        results = []

        def many():
            for _ in range(10):
                results.append(self.call("getOverview")[0])
        threads = [threading.Thread(target=many) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(results, [200] * 60)
        self.assertLessEqual(self.wiring.opened, panel_service.WORKERS)  # one set of connections per thread

    def test_slow_operations_never_take_all_workers(self):
        self.start()
        gate, entered = threading.Event(), threading.Semaphore(0)

        def wait(actor, args):
            entered.release()
            gate.wait(10)
            return {}
        self.wiring.hooks["refreshSummary"] = wait
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.call("refreshSummary")[0]))
                   for _ in range(panel_service.SLOW_LIMIT)]
        for thread in threads:
            thread.start()
        for _ in threads:
            self.assertTrue(entered.acquire(timeout=5))
        status, answer, _ = self.call("sendOperatorReply")
        self.assertEqual(self.code(status, answer), "rate_limited")
        self.assertNotIn("sendOperatorReply", [name for name, _, _ in self.wiring.calls])
        self.assertEqual(self.call("getOverview")[0], 200)
        gate.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual(results, [200] * panel_service.SLOW_LIMIT)
        self.assertEqual(self.call("refreshSummary")[0], 200)

    def test_overload_is_refused_at_once(self):
        service = self.start(WORKERS=1, BACKLOG=1)
        gate, entered = threading.Event(), threading.Event()
        self.wiring.hooks["getChats"] = lambda actor, args: (entered.set(), gate.wait(10), {})[2]
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.call("getChats")[0])) for _ in range(2)]
        threads[0].start()
        self.assertTrue(entered.wait(5))
        threads[1].start()
        for _ in range(100):
            if service.connections.full():
                break
            time.sleep(0.02)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            self.assertTrue(sock.recv(4096).startswith(b"HTTP/1.1 429 "))
        gate.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual(results, [200, 200])

    def test_stop_cuts_readers_and_lets_a_running_request_finish(self):
        service = self.start()
        entered = threading.Event()
        self.wiring.hooks["getChats"] = lambda actor, args: (entered.set(), time.sleep(0.8), {"done": True})[2]
        results = []
        thread = threading.Thread(target=lambda: results.append(self.call("getChats")[:2]))
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as idle:
            idle.sendall(b"POST ")
            thread.start()
            self.assertTrue(entered.wait(5))
            started = time.monotonic()
            service.stop()
            self.assertLess(time.monotonic() - started, 3)
            with contextlib.suppress(ConnectionError):
                self.assertEqual(idle.recv(10), b"")
        thread.join(5)
        self.assertEqual(results, [(200, {"ok": True, "data": {"done": True}})])
        self.assertFalse([item for item in service.threads if item.is_alive()])
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=0.5).close()
        service.stop()

    def test_stop_does_not_wait_for_a_hung_request(self):
        self.assertLess(panel_service.STOP_SECONDS, 5)
        service = self.start(STOP_SECONDS=1)
        gate, entered = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        self.wiring.hooks["refreshSummary"] = lambda actor, args: (entered.set(), gate.wait(30), {})[2]

        def client():
            with contextlib.suppress(Exception):
                self.call("refreshSummary")
        threading.Thread(target=client, daemon=True).start()
        self.assertTrue(entered.wait(5))
        started = time.monotonic()
        service.stop()
        self.assertLess(time.monotonic() - started, 2)
        self.assertIn("stopped_with_unfinished", self.out.getvalue())

    def test_ticks_survive_failures_and_wait_for_the_bot(self):
        use(self, patch.object(panel_service, "TICK_SECONDS", 0.02))
        wiring = StubWiring()
        wiring.adapter.bot_id = None
        service = panel_service.PanelService(wiring, port=0)
        self.addCleanup(service.stop)
        time.sleep(0.2)
        self.assertEqual((wiring.ticks, wiring.delivered), (0, []))
        wiring.tick_error = sqlite3.OperationalError("secret")
        wiring.adapter.bot_id = 777
        time.sleep(0.4)
        failed = wiring.ticks
        self.assertGreater(failed, 3)
        self.assertEqual(self.out.getvalue().count("tick_failed"), 1)  # not a line a second
        self.assertNotIn("secret", self.out.getvalue())
        wiring.tick_error = None
        time.sleep(0.2)
        self.assertGreater(wiring.ticks, failed)

    def test_hung_channel_delays_neither_decisions_nor_the_other_channel_nor_stop(self):
        use(self, patch.object(panel_service, "TICK_SECONDS", 0.02))
        use(self, patch.object(panel_service, "STOP_SECONDS", 1))
        wiring, hung, gate, left = StubWiring(), threading.Event(), threading.Event(), [True] * 5 + [False] * 10000
        self.addCleanup(gate.set)
        wiring.notices["whatsapp"] = lambda: (hung.set(), gate.wait(30), True)[2]
        wiring.notices["telegram"] = lambda: left.pop(0)
        service = panel_service.PanelService(wiring, port=0)
        self.addCleanup(service.stop)
        self.assertTrue(hung.wait(5))
        ticks, sent = wiring.ticks, wiring.delivered.count("telegram")
        time.sleep(0.4)
        self.assertGreater(wiring.ticks, ticks + 3)
        self.assertGreater(wiring.delivered.count("telegram"), sent + 3)
        self.assertEqual(wiring.delivered.count("whatsapp"), 1)
        started = time.monotonic()
        service.stop()
        self.assertLess(time.monotonic() - started, 2)
        gate.set()  # the request returned after the stop: no further notice is begun
        time.sleep(0.2)
        self.assertEqual(wiring.delivered.count("whatsapp"), 1)

    def test_failing_delivery_is_retried_and_logged_once(self):
        use(self, patch.object(panel_service, "TICK_SECONDS", 0.02))
        wiring = StubWiring()

        def broken():
            raise sqlite3.OperationalError("secret")
        wiring.notices["telegram"] = broken
        service = panel_service.PanelService(wiring, port=0)
        self.addCleanup(service.stop)
        time.sleep(0.4)
        self.assertGreater(wiring.delivered.count("telegram"), 3)
        self.assertEqual(self.out.getvalue().count("deliver_failed"), 1)
        self.assertIn('"channel": "telegram"', self.out.getvalue())
        self.assertNotIn("secret", self.out.getvalue())

    def test_busy_port_is_a_failed_start_without_threads(self):
        self.start()
        before = threading.active_count()
        with self.assertRaises(OSError):
            panel_service.PanelService(StubWiring(), port=self.port)
        self.assertEqual(threading.active_count(), before)

    def test_listens_on_loopback_only(self):
        service = self.start()
        self.assertEqual(service.listener.getsockname()[0], "127.0.0.1")

    def test_settings(self):
        self.assertEqual(panel_service.extension_origins(None), frozenset())
        self.assertEqual(panel_service.extension_origins(f"{ORIGIN}/, {OTHER_ORIGIN}"), {ORIGIN, OTHER_ORIGIN})
        self.assertEqual(panel_service.extension_origins(f"* https://example.org {ORIGIN}x {ORIGIN}"), {ORIGIN})
        self.assertIn('"count": 3', self.out.getvalue())
        with tempfile.TemporaryDirectory() as folder:
            for name, version in (("kofe-paradnaya-20261130-v32", "v32"), ("KOFE", "локальная"), ("ws-v", "локальная")):
                catalog = Path(folder) / name / "data" / "paradnaya.json"
                self.assertEqual(panel_service.release_version(catalog), version)

    def test_bot_state_follows_the_last_finished_step(self):
        now = time.monotonic()
        for adapter, expected in ((SimpleNamespace(bot_id=1, alive_at=now), True),
                                  (SimpleNamespace(bot_id=1, alive_at=now - 500), False),
                                  (SimpleNamespace(bot_id=1, alive_at=None), False),
                                  (SimpleNamespace(bot_id=None, alive_at=now), False),
                                  (SimpleNamespace(bot_id=1, alive_at=now, stopping=True), False),
                                  (SimpleNamespace(bot_id=1), False)):
            self.assertIs(panel_service.polling(adapter), expected)


# --- the real modules -------------------------------------------------------

NEEDED = ("panel_auth", "panel_channels", "panel_chats", "panel_decisions", "panel_handoff", "panel_stats")
MISSING = [name for name in NEEDED if not (ROOT / "core" / (name + ".py")).is_file()]
BOT, GUEST, OTHER_GUEST = 777, 5001, 5002
LINE = {"code": "D05", "name": "Латте", "quantity": 2, "unit_price_rub": 300, "modifiers": []}


class FakeTelegram:
    METHODS = frozenset({"getMe", "getWebhookInfo", "getUpdates", "sendMessage", "sendPhoto", "sendMediaGroup",
                         "answerCallbackQuery", "sendChatAction"})

    def __init__(self):
        self.sent, self.error = [], None
        self.lock = threading.Lock()

    def request(self, method, params, files=None):
        if method == "getMe":
            return {"id": BOT, "is_bot": True, "username": "test_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method == "getUpdates":
            return []
        if method != "sendMessage":
            return True
        if self.error is not None:
            raise self.error
        with self.lock:
            self.sent.append((params["chat_id"], params["text"]))
            return {"message_id": len(self.sent), "date": int(time.time())}

    def to(self, chat):
        return [text for number, text in list(self.sent) if number == chat]


class FakeWhatsapp:
    def __init__(self):
        self.value, self.error, self.asked = {"status": "connecting", "phone": None, "reason": None}, None, 0

    def status(self):
        if self.error:
            raise self.error
        return self.value

    def qr(self):
        return {"status": self.value["status"], "qr": "2@TEST-QR"}

    def reconnect(self):
        if self.error:
            raise self.error
        self.asked += 1
        if self.value["reason"] is None:
            self.value = {"status": "connected", "phone": "79990000099", "reason": None}
        return self.value


@unittest.skipIf(MISSING, "ещё нет модулей: " + ", ".join(MISSING))
class AssemblyTests(unittest.TestCase):
    def setUp(self):
        from core.paradnaya import Operator
        from core.telegram import Adapter
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        self.out = quiet_stdout(self)
        self.admin = "kofe_" + secrets.token_urlsafe(32)
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("KOFE_")}
        env.update(KOFE_OPERATOR_API="on", KOFE_PANEL_PORT="0", KOFE_PANEL_EXTENSION_ORIGINS=ORIGIN,
                   KOFE_PANEL_ADMIN_KEY_SHA256=hashlib.sha256(self.admin.encode()).hexdigest())
        use(self, patch.dict(os.environ, env, clear=True))
        use(self, patch("core.panel_service.TICK_SECONDS", 0.05))
        use(self, patch("core.panel_decisions.UNDO_SECONDS", 0.5))
        self.catalog = ROOT / "data" / "paradnaya.json"
        self.telegram = FakeTelegram()
        self.operator = Operator(self.catalog, self.state / "paradnaya.sqlite")
        self.addCleanup(self.operator.close)
        self.adapter = Adapter(self.operator, self.telegram, self.state / "telegram.sqlite3", ROOT)
        self.addCleanup(self.adapter.journal.close)
        self.addCleanup(lambda: self.adapter.handoff and self.adapter.handoff.close())
        self.whatsapp = FakeWhatsapp()
        self.service = panel_service.start_panel(adapter=self.adapter, operator=self.operator, state_dir=self.state,
                                                 catalog_path=self.catalog, services=[self.whatsapp])
        self.addCleanup(self.service.stop)
        self.adapter.startup()
        self.update_id = 100

    def say(self, text, chat=GUEST, name="Анна"):
        self.update_id += 1
        return self.adapter.process({"update_id": self.update_id, "message": {
            "message_id": self.update_id, "chat": {"id": chat, "type": "private"}, "text": text, "date": int(time.time()),
            "from": {"id": chat, "is_bot": False, "first_name": name}}})

    def order(self, chat=GUEST):
        customer, store = f"telegram:{BOT}:{chat}", self.operator.store
        state = store.get_session(customer)
        state["cart"] = [dict(LINE)]
        version = store.save_session(customer, state)["version"]
        key = store.prepare_confirmation(customer, version, [dict(LINE)], 600, force_new=True)
        return store.create_order(customer, key, version, [dict(LINE)], 600)["id"]

    def booking(self, chat=GUEST):
        customer, store = f"telegram:{BOT}:{chat}", self.operator.store
        starts = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 86400))
        return store.create_booking(customer, store.prepare_booking(customer, 2, starts))["id"]

    def call(self, operation, payload=None, *, key=None, timeout=10):
        status, body, _ = ask(self.service.port, path=API + operation, body=json.dumps(payload or {}).encode(),
                              headers=key_headers(key or self.admin), timeout=timeout)
        return status, json.loads(body)

    def ok(self, operation, payload=None, **options):
        """A success whose data fits the contract exactly."""
        status, answer = self.call(operation, payload, **options)
        self.assertEqual((status, answer["ok"]), (200, True), (answer, self.out.getvalue()))
        self.assertEqual(contract.response_errors(operation, answer["data"]), [])
        return answer["data"]

    def refused(self, code, operation, payload=None, **options):
        status, answer = self.call(operation, payload, **options)
        self.assertEqual((status, answer.get("error", {}).get("code")), (contract.ERRORS[code][0], code), answer)

    def eventually(self, check, seconds=5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.02)
        self.fail("не дождались: " + self.out.getvalue())

    def status_of(self, number):
        return self.operator.store.db.execute("SELECT status FROM cafe_orders WHERE id=?", (number,)).fetchone()[0]

    def test_orders_and_tables(self):
        self.say("/start")
        first, second, table = self.order(), self.order(), self.booking()
        overview = self.ok("getOverview")
        self.assertEqual({item["id"] for item in overview["decisions"]},
                         {f"order_{first}", f"order_{second}", f"booking_{table}"})
        self.assertEqual(overview["counts"]["needsDecision"], 3)
        self.assertEqual({item["clientName"] for item in overview["decisions"]}, {"Анна"})

        receipt = self.ok("decide", {"id": f"order_{second}", "decision": "rejected", "reason": "no_item"})
        self.ok("undoDecision", {"receiptId": receipt["receiptId"]})
        receipt = self.ok("decide", {"id": f"order_{first}", "decision": "approved"})
        self.eventually(lambda: "принят" in self.telegram.to(GUEST)[-1])
        self.assertEqual((self.status_of(first), self.status_of(second)), ("accepted", "pending"))
        self.refused("too_late", "undoDecision", {"receiptId": receipt["receiptId"]})
        self.assertEqual([item["id"] for item in self.ok("getOverview")["accepted"]], [f"order_{first}"])
        self.ok("markReady", {"id": f"order_{first}"})
        self.eventually(lambda: "готов" in self.telegram.to(GUEST)[-1])
        self.ok("markIssued", {"id": f"order_{first}"})
        self.assertEqual(self.status_of(first), "issued")
        self.refused("conflict", "markReady", {"id": f"order_{first}"})
        self.refused("not_found", "markReady", {"id": "order_999"})
        self.ok("getToday")

    def test_unreadable_database_is_a_failure_and_not_an_empty_day(self):
        (self.state / "whatsapp.sqlite3").write_bytes(b"not a database" * 500)
        for operation in ("getToday", "getChats"):
            self.refused("internal", operation)
        self.assertIn("DatabaseError", self.out.getvalue())
        self.assertNotIn("not a database", self.out.getvalue())

    def test_notice_is_recorded_by_the_handoff(self):
        """A bare send would leave it out of the history and keep an older summary open."""
        number = self.order()
        self.ok("decide", {"id": f"order_{number}", "decision": "approved"})
        self.eventually(lambda: self.telegram.to(GUEST))
        saved = self.service.wiring.handoff.messages(f"telegram:{BOT}:{GUEST}")
        self.addCleanup(self.service.wiring.handoff.close)
        self.assertEqual([message["text"] for message in saved], self.telegram.to(GUEST))

    def test_chats_and_replies(self):
        self.say("/start")
        chat = f"tg_{GUEST}"
        self.assertEqual([item["id"] for item in self.ok("getChats")], [chat])
        reply = {"chatId": chat, "text": "Минуту", "clientMessageId": "client-0001"}
        self.refused("conflict", "sendOperatorReply", reply)
        self.assertFalse(self.ok("setChatAutoreply", {"chatId": chat, "enabled": False})["autoreply"])
        self.refused("not_found", "setChatAutoreply", {"chatId": "tg_999999", "enabled": False})
        self.refused("not_found", "sendOperatorReply", {**reply, "chatId": "tg_999999"})
        message, again = self.ok("sendOperatorReply", reply), self.ok("sendOperatorReply", reply)
        self.assertEqual((message, self.telegram.to(GUEST).count("Минуту")), (again, 1))
        self.assertIn(message, self.ok("getChatMessages", {"chatId": chat, "limit": 100})["messages"])
        self.assertEqual(self.say("Вы тут?"), "paused")
        self.ok("setChatAutoreply", {"chatId": chat, "enabled": True})
        self.assertFalse(self.ok("setAutoreplies", {"enabled": False})["autoreplies"])
        self.assertTrue(self.ok("setAutoreplies", {"enabled": True})["autoreplies"])
        self.ok("refreshSummary", {"chatId": chat})

    def test_account_whatsapp_keys_and_journal(self):
        self.say("/start")
        account = self.ok("getAccount")
        # «локальная» here, vNN when the stage runs the suite from the release folder
        release = panel_service.release_version(Path(__file__).resolve().parents[1] / "data/paradnaya.json")
        self.assertEqual(account["bot"], {"status": "connected", "version": release})
        self.assertEqual(account["whatsapp"], {"status": "connecting", "phone": None})
        self.assertEqual(self.ok("getWhatsappQr"), {"status": "connecting", "qr": "2@TEST-QR"})
        self.assertEqual(self.ok("reconnect")["whatsapp"], {"status": "connected", "phone": "+79990000099"})
        self.whatsapp.error = RuntimeError("secret")
        self.refused("channel_unavailable", "reconnect")
        self.assertEqual(self.ok("getAccount")["whatsapp"]["status"], "disconnected")
        self.ok("setAutoreplies", {"enabled": True})
        self.refused("not_found", "markReady", {"id": "order_999"})

        issued = self.ok("issueKey", {"name": "Павел", "role": "operator"})
        self.assertEqual(len(self.ok("listKeys")), 2)
        self.refused("forbidden", "getAudit", key=issued["key"])
        self.ok("revokeKey", {"keyId": issued["keyId"]})
        self.refused("unauthorized", "getOverview", key=issued["key"])
        key = f"key_{issued['keyId']}"
        journal = [(line["action"], line["target"], line["result"])
                   for line in reversed(self.ok("getAudit", {"limit": 100})["entries"])]
        self.assertEqual(journal[1:], [
            ("getWhatsappQr", "whatsapp", "ok"), ("reconnect", "whatsapp", "ok"),
            ("reconnect", "whatsapp", "channel_unavailable"), ("setAutoreplies", "all", "on"), ("markReady", "order_999", "not_found"), ("issueKey", key, "ok"),
            ("getAudit", None, "forbidden"), ("revokeKey", key, "ok")])  # journal[0]: the first admin key
        for private in (self.admin, issued["key"], "secret", "Анна", "79990000099"):
            self.assertNotIn(private, self.out.getvalue())

    def test_whatsapp_states_of_the_bridge(self):
        for status in ("connected", "connecting", "disconnected", "blocked"):
            self.whatsapp.value = {"status": status, "phone": None, "reason": "any"}
            self.assertEqual(self.ok("getAccount")["whatsapp"], {"status": status, "phone": None})
            self.assertEqual(self.ok("getWhatsappQr")["status"], status)
        status, answer = self.call("reconnect")  # still blocked: the button does not even ask the bridge
        self.assertEqual((status, answer["error"]["code"], self.whatsapp.asked), (409, "conflict", 0))
        self.assertIn("заблокировал", answer["error"]["message"])
        self.whatsapp.value = {"status": "disconnected", "phone": None, "reason": "bridge_unavailable"}
        self.refused("channel_unavailable", "reconnect")
        self.whatsapp.value = {"status": "something-new", "phone": None, "reason": None}
        self.assertEqual(self.ok("getAccount")["whatsapp"]["status"], "disconnected")

    def test_whatsapp_is_off_without_its_service(self):
        self.service.wiring.services = ()
        self.assertEqual(self.ok("getAccount")["whatsapp"], {"status": "off", "phone": None})
        self.assertEqual(self.ok("getWhatsappQr"), {"status": "off", "qr": None})
        self.refused("channel_unavailable", "reconnect")
        with patch.dict(os.environ, KOFE_WHATSAPP="on"):  # wanted, but it did not start
            self.assertEqual(self.ok("getAccount")["whatsapp"]["status"], "disconnected")

    def test_unknown_outcome_of_a_reply(self):
        from core.telegram import TelegramError
        self.say("/start")
        self.ok("setChatAutoreply", {"chatId": f"tg_{GUEST}", "enabled": False})
        reply = {"chatId": f"tg_{GUEST}", "text": "Минуту", "clientMessageId": "client-0001"}
        self.telegram.error = TelegramError("sendMessage", uncertain=True)
        self.refused("delivery_unknown", "sendOperatorReply", reply)
        self.telegram.error = None
        self.refused("delivery_unknown", "sendOperatorReply", reply)  # the same id is never sent again
        self.assertNotIn("Минуту", self.telegram.to(GUEST))
        self.telegram.error = TelegramError("sendMessage", 403)
        self.assertEqual(self.ok("sendOperatorReply", {**reply, "clientMessageId": "client-0002"})["delivery"], "failed")

    def test_keys_change_while_the_service_runs(self):
        number = self.order()
        issued = self.ok("issueKey", {"name": "Павел", "role": "operator"})
        self.ok("decide", {"id": f"order_{number}", "decision": "approved"}, key=issued["key"])
        self.eventually(lambda: self.status_of(number) == "accepted")
        actor = self.operator.store.db.execute(
            "SELECT actor_id FROM order_events WHERE order_id=? AND status='accepted'", (number,)).fetchone()[0]
        self.assertEqual(actor, str(-(1000 + issued["keyId"])))
        self.assertEqual(self.operator.staff_ids, frozenset())  # KOFE_STAFF_IDS is untouched

    def test_two_baristas_press_at_the_same_time(self):
        number, results = self.order(), []
        keys = [self.ok("issueKey", {"name": f"Смена {n}", "role": "operator"})["key"] for n in range(4)]
        barrier = threading.Barrier(4)

        def press(key, decision):
            barrier.wait(5)
            results.append(self.call("decide", {"id": f"order_{number}", "decision": decision}, key=key)[0])
        threads = [threading.Thread(target=press, args=(key, "approved" if n % 2 else "rejected"))
                   for n, key in enumerate(keys)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(results), [200, 200, 409, 409])
        self.eventually(lambda: self.telegram.to(GUEST))
        time.sleep(0.2)
        self.assertEqual(len(self.telegram.to(GUEST)), 1)
        self.assertEqual(self.operator.store.db.execute(
            "SELECT COUNT(*) FROM order_events WHERE order_id=?", (number,)).fetchone()[0], 2)

    def test_a_slow_panel_never_holds_the_bot(self):
        """A guest's turn while a barista's reply hangs in the channel and two panels poll."""
        self.say("/start")
        self.say("/start", chat=OTHER_GUEST, name="Иван")
        self.ok("setChatAutoreply", {"chatId": f"tg_{GUEST}", "enabled": False})
        stop, statuses, hung = threading.Event(), [], threading.Event()

        def poll():
            while not stop.is_set():
                statuses.extend(self.call(name)[0] for name in ("getOverview", "getChats"))
                time.sleep(0.4)
        real = self.telegram.request

        def slow(method, params, files=None):
            if method == "sendMessage" and params["text"] == "Минуту":
                hung.set()
                stop.wait(20)
            return real(method, params, files)
        self.telegram.request = slow
        threads = [threading.Thread(target=self.call, kwargs={"timeout": 30}, args=("sendOperatorReply", {
            "chatId": f"tg_{GUEST}", "text": "Минуту", "clientMessageId": "client-0001"})),
                   *(threading.Thread(target=poll) for _ in range(2))]
        for thread in threads:
            thread.start()
        try:
            self.assertTrue(hung.wait(5))
            for _ in range(15):
                started = time.monotonic()
                self.assertEqual(self.say("/start", chat=OTHER_GUEST, name="Иван"), "sent")
                self.assertLess(time.monotonic() - started, 2)
        finally:
            stop.set()
            for thread in threads:
                thread.join(15)
        self.assertEqual(set(statuses), {200})

    def test_hung_whatsapp_notice_does_not_delay_telegram(self):
        entered, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        self.whatsapp.sender = SimpleNamespace(send_text=lambda customer, text: (
            entered.set(), gate.wait(30), {"status": "sent", "message_id": 1})[2])
        store, guest = self.operator.store, "whatsapp:79990000001"
        version = store.save_session(guest, {**store.get_session(guest), "cart": [dict(LINE)]})["version"]
        key = store.prepare_confirmation(guest, version, [dict(LINE)], 600)
        first = store.create_order(guest, key, version, [dict(LINE)], 600)["id"]
        self.ok("decide", {"id": f"order_{first}", "decision": "approved"})
        self.assertTrue(entered.wait(5))
        second = self.order()
        self.ok("decide", {"id": f"order_{second}", "decision": "approved"})
        self.eventually(lambda: self.telegram.to(GUEST), seconds=4)
        self.assertEqual((self.status_of(first), self.status_of(second)), ("accepted", "accepted"))
        started = time.monotonic()
        self.service.stop()
        self.assertLess(time.monotonic() - started, 5)

    def test_second_store_on_the_live_file(self):
        """Opening OrderStore again and again while the bot writes loses and changes nothing."""
        from core.orders import OrderStore
        number, stop, errors = self.order(), threading.Event(), []
        before = [tuple(row) for row in self.operator.store.db.execute("SELECT * FROM cafe_orders")]

        def reopen():
            try:
                while not stop.is_set():
                    OrderStore(self.state / "paradnaya.sqlite").close()
            except Exception as error:
                errors.append(type(error).__name__)
        threads = [threading.Thread(target=reopen) for _ in range(3)]
        for thread in threads:
            thread.start()
        customer = f"telegram:{BOT}:{OTHER_GUEST}"
        try:
            for value in range(50):
                state = self.operator.store.get_session(customer)
                state["notes"] = str(value)
                self.operator.store.save_session(customer, state, expected_version=state["version"])
        finally:
            stop.set()
            for thread in threads:
                thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(self.operator.store.get_session(customer)["notes"], "49")
        self.assertEqual([tuple(row) for row in self.operator.store.db.execute("SELECT * FROM cafe_orders")], before)
        self.assertEqual(self.status_of(number), "pending")

    def test_bot_state_is_the_real_polling(self):
        self.adapter.alive_at = None
        self.assertEqual(self.ok("getAccount")["bot"]["status"], "error")
        self.adapter.run_once(timeout=0)
        self.assertEqual(self.ok("getAccount")["bot"]["status"], "connected")
        self.adapter.alive_at -= panel_service.POLL_FRESH_SECONDS + 1
        self.assertEqual(self.ok("getAccount")["bot"]["status"], "error")

    def test_sigterm_stops_the_bot_together_with_the_panel(self):
        """telegram.main() itself; the handler is called directly, not by a signal."""
        from core import telegram
        self.service.stop()
        handlers, answers = {}, []

        class Transport(FakeTelegram):
            def request(self, method, params, files=None):
                if method == "getUpdates":
                    service = next(thread._target.__self__ for thread in threading.enumerate()
                                   if thread.name == "kofe-panel-accept")
                    answers.append((service.port, ask(service.port, "GET", panel_service.HEALTH_PATH, None)[0]))
                    handlers[telegram.signal.SIGTERM](telegram.signal.SIGTERM, None)
                return super().request(method, params, files)
        with patch.object(telegram, "TelegramHTTP", lambda token: Transport()), \
                patch.object(telegram.signal, "signal", handlers.__setitem__):
            started = time.monotonic()
            code = telegram.main(["--catalog", str(self.catalog), "--state-dir", str(self.state / "main")])
        self.assertEqual((code, [status for _, status in answers]), (0, [200]))
        self.assertLess(time.monotonic() - started, 15)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", answers[0][0]), timeout=0.5).close()


if __name__ == "__main__":
    unittest.main()
