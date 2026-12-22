"""Attacks on the rights of the operator panel API, over real HTTP sockets.

The service runs as in the bot; only Telegram, WhatsApp and the model are
absent. Expected roles are written out here on purpose: a slip in the contract
table must fail this test, not change it.
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core import panel_auth, panel_contract
from core.panel_auth import PanelAuth, digest, new_key
from ops import panel_admin_key

API = "/kofe-operator/api/v1/"
ROOT = Path(__file__).resolve().parents[1]
EXTENSION = "chrome-extension://" + "abcdefghijklmnop" * 2
GUEST = "telegram:1:700700701"
CANARY = "ТайнаяГостья"
WORDS = "секретный текст гостя"
ADMIN = {
    "setAutoreplies": {"enabled": False},
    "reconnect": {},
    "getWhatsappQr": {},
    "listKeys": {},
    "issueKey": {"name": "Чужой", "role": "admin"},
    "revokeKey": {"keyId": 1},
    "getAudit": {},
}
OPERATOR = {
    "getOverview": {},
    "decide": {"id": "order_1", "decision": "approved"},
    "undoDecision": {"receiptId": "receipt-1"},
    "markReady": {"id": "order_1"},
    "markIssued": {"id": "order_1"},
    "getChats": {},
    "getChatMessages": {"chatId": "tg_700700701"},
    "setChatAutoreply": {"chatId": "tg_700700701", "enabled": False},
    "sendOperatorReply": {"chatId": "tg_700700701", "text": "Здравствуйте", "clientMessageId": "message-0001"},
    "refreshSummary": {"chatId": "tg_700700701"},
    "getAccount": {},
    "getToday": {},
}
HAVE_SERVICE = all(importlib.util.find_spec("core." + name) for name in
                   ("panel_service", "panel_handoff", "panel_decisions", "panel_chats", "panel_stats"))


class Reply:
    def __init__(self, raw):
        head, _, self.body = raw.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        self.raw = raw
        self.status = int(lines[0].split()[1]) if raw else 0  # 0: closed without an answer
        self.headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}

    @property
    def json(self):
        return json.loads(self.body)


class PanelAccess(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not HAVE_SERVICE:
            raise unittest.SkipTest("panel modules of the other streams are not in this copy")
        from core import panel_service
        from core.factory import create_operator
        from core.panel_handoff import Handoff
        from core.telegram import Journal
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(folder.cleanup)
        cls.state = Path(folder.name)
        cls.admin_key = new_key()
        env = mock.patch.dict(os.environ, {
            "KOFE_OPERATOR_API": "on", "KOFE_PANEL_PORT": "0", panel_auth.BOOTSTRAP_ENV: digest(cls.admin_key),
            "KOFE_PANEL_EXTENSION_ORIGINS": EXTENSION})
        env.start()
        cls.addClassCleanup(env.stop)
        catalog = ROOT / "data" / "paradnaya.json"
        cls.operator = create_operator(catalog, cls.state / "paradnaya.sqlite",
                                       llm=SimpleNamespace(complete=lambda *a, **k: None))
        cls.addClassCleanup(cls.operator.close)
        journal = Journal(cls.state / "telegram.sqlite3")
        journal.bind_bot(1)
        journal.close()
        cls.panel_db = cls.state / "operator-panel.sqlite3"
        handoff = Handoff(cls.panel_db)
        handoff.save_contact(GUEST, CANARY)
        handoff.set_chat(SimpleNamespace(key_id=1, name="x"), GUEST, False)
        handoff.record_paused_inbound(GUEST, WORDS, None, 1)
        handoff.close()
        cls.sent = []
        adapter = SimpleNamespace(bot_id=1, alive_at=None, operator=cls.operator, stopping=False,
                                  transport=SimpleNamespace(call=lambda *a, **k: cls.sent.append(a)))
        cls.service = panel_service.start_panel(adapter=adapter, operator=cls.operator, state_dir=cls.state,
                                                catalog_path=catalog, services=[])
        cls.addClassCleanup(cls.service.stop)
        cls.port = cls.service.port
        cls.auth = PanelAuth(cls.panel_db, "")  # issues a fresh key per test: no shared rate limit
        cls.addresses = iter(range(1, 60000))
        cls.root = cls.auth.authenticate(cls.admin_key)

    def tearDown(self):  # the number of active keys is limited
        for key in self.auth.list(self.root):
            if key["revokedAt"] is None and key["keyId"] != self.root.key_id:
                self.auth.revoke(self.root, key["keyId"])

    # --- helpers ---------------------------------------------------------
    def key(self, role):
        return self.auth.issue(self.root, "Тест", role)["key"]

    def raw(self, data, *, timeout=15, half_close=False):
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as sock:
            answer = b""
            with contextlib.suppress(ConnectionError):  # refused before the whole body was read
                sock.sendall(data)
                if half_close:
                    sock.shutdown(socket.SHUT_WR)
            with contextlib.suppress(ConnectionError):
                while chunk := sock.recv(65536):
                    answer += chunk
        return Reply(answer)

    def call(self, operation, payload=None, key=None, *, method="POST", path=None, body=None, headers=(), auth=True):
        body = json.dumps({} if payload is None else payload).encode() if body is None else body
        lines = [f"{method} {path or API + operation} HTTP/1.1", "Host: localhost", "Connection: close",
                 f"X-Real-IP: 10.{(n := next(self.addresses)) >> 8}.{n & 255}.1"]
        given = dict(headers)
        for name, value in (("Content-Type", "application/json"), ("Content-Length", str(len(body)))):
            if not any(k.lower() == name.lower() for k in given):
                lines.append(f"{name}: {value}")
        if key is not None and auth:
            lines.append("Authorization: Bearer " + key)
        lines += [f"{k}: {v}" for k, v in headers]
        return self.raw("\r\n".join(lines).encode("utf-8") + b"\r\n\r\n" + body)

    def refused(self, reply, *codes):
        """An error of the contract and nothing else in it."""
        text = reply.raw.decode("utf-8", "replace")
        for secret in (CANARY, WORDS, "700700701", "kofe_", "Traceback", "sqlite", str(self.state)):
            self.assertNotIn(secret, text)
        self.assertEqual(set(reply.json), {"ok", "error"}, text)
        self.assertIs(reply.json["ok"], False)
        self.assertEqual(set(reply.json["error"]), {"code", "message"})
        self.assertIn(reply.json["error"]["code"], codes, text)
        self.assertEqual(reply.status, panel_contract.ERRORS[reply.json["error"]["code"]][0])

    def nothing(self, reply):
        """Any refusal at all, also a bare HTTP one."""
        self.assertNotIn(reply.status, range(200, 300), reply.raw[:300])
        text = reply.raw.decode("utf-8", "replace")
        for secret in (CANARY, WORDS, "kofe_", "Traceback", "sqlite"):
            self.assertNotIn(secret, text)

    def keys(self):
        return {(k["keyId"], k["role"], k["revokedAt"]) for k in self.auth.list(self.root)}

    # --- controls: the attacks below really have something to steal ------
    def test_0_good_keys_work(self):
        operator, admin = self.key("operator"), self.key("admin")
        chats = self.call("getChats", key=operator)
        self.assertEqual(chats.status, 200, chats.raw)
        self.assertIn(CANARY, chats.body.decode())
        self.assertIn(WORDS, self.call("getChatMessages", OPERATOR["getChatMessages"], operator).body.decode())
        self.assertEqual(self.call("listKeys", key=admin).status, 200)
        self.assertEqual(self.call("getAudit", key=admin).status, 200)
        self.assertIn("no-store", chats.headers["cache-control"])

    def test_first_key_tool_signs_in_and_prints_no_key(self):
        for role, code in (("admin", 0), ("operator", 1)):
            key, out = self.key(role), io.StringIO()
            target = self.state / f"{role}.key"
            target.write_text(key + "\n")
            with contextlib.redirect_stdout(out):
                self.assertEqual(panel_admin_key.main(["check", str(target), f"http://127.0.0.1:{self.port}"]), code)
            self.assertEqual(out.getvalue().strip(), f"HTTP 200 role {role}")

    def test_roles_of_the_contract(self):
        table = {name: spec["role"] for name, spec in panel_contract.OPERATIONS.items()}
        self.assertEqual(table, {**dict.fromkeys(OPERATOR, "operator"), **dict.fromkeys(ADMIN, "admin")})

    # --- no right key ----------------------------------------------------
    def test_without_a_valid_key_nothing_is_read_or_done(self):
        revoked = self.auth.issue(self.root, "Бывший", "admin")
        self.auth.revoke(self.root, revoked["keyId"])
        before = self.keys()
        for label, key in (("none", None), ("empty", ""), ("foreign", new_key()), ("revoked", revoked["key"]),
                           ("hash", digest(self.admin_key)), ("cut", self.admin_key[:-1]), ("case", self.admin_key.swapcase())):
            for operation, payload in {**OPERATOR, **ADMIN}.items():
                with self.subTest(key=label, operation=operation):
                    self.refused(self.call(operation, payload, key), "unauthorized")
        self.assertEqual(self.keys(), before)
        self.assertEqual(self.sent, [])

    def test_key_is_read_only_from_the_authorization_header(self):
        key = self.key("admin")
        for label, options in {
            "query": {"path": API + "getChats?key=" + key}, "cookie": {"headers": [("Cookie", "key=" + key)]},
            "x-api-key": {"headers": [("X-Api-Key", key)]}, "body": {"payload": {"key": key, "authorization": "Bearer " + key}},
            "basic": {"headers": [("Authorization", "Basic " + key)]}, "bare": {"headers": [("Authorization", key)]},
            "two keys": {"headers": [("Authorization", "Bearer " + new_key()), ("Authorization", "Bearer " + key)]},
            "list": {"headers": [("Authorization", f"Bearer {new_key()}, Bearer {key}")]},
            "proxy": {"headers": [("Proxy-Authorization", "Bearer " + key)]},
        }.items():
            with self.subTest(label):
                self.nothing(self.call("getChats", **options))

    def test_revocation_acts_on_the_next_request(self):
        made = self.auth.issue(self.root, "Бывший", "operator")
        self.assertEqual(self.call("getChats", key=made["key"]).status, 200)
        self.assertEqual(self.call("revokeKey", {"keyId": made["keyId"]}, self.key("admin")).status, 200)
        self.refused(self.call("getChats", key=made["key"]), "unauthorized")

    def test_last_admin_cannot_be_revoked_over_http(self):
        key = self.key("admin")
        others = [k["keyId"] for k in self.auth.list(self.root) if k["role"] == "admin" and not k["revokedAt"]]
        mine = self.auth.authenticate(key)
        for other in others:
            if other != mine.key_id:
                self.assertEqual(self.call("revokeKey", {"keyId": other}, key).status, 200)
        try:
            self.refused(self.call("revokeKey", {"keyId": mine.key_id}, key), "conflict")
            self.assertIsNotNone(self.auth.authenticate(key))
        finally:  # the other tests need an admin of their own
            type(self).root, type(self).admin_key = mine, key

    # --- operator against admin ------------------------------------------
    def test_operator_cannot_do_one_admin_action(self):
        key = self.key("operator")
        before = self.keys()
        for operation, payload in ADMIN.items():
            with self.subTest(operation):
                self.refused(self.call(operation, payload, key), "forbidden")
        self.assertEqual(self.keys(), before)
        overview = self.call("getOverview", key=key).json["data"]
        self.assertIs(overview["autoreplies"], True)

    def test_operator_cannot_claim_a_role(self):
        key = self.key("operator")
        for operation, payload in ADMIN.items():
            for extra in ({"role": "admin"}, {"actor": {"key_id": 1, "role": "admin"}}, {"keyId": 1}, {"__proto__": {"role": "admin"}}):
                with self.subTest(operation=operation, extra=list(extra)[0]):
                    self.refused(self.call(operation, {**payload, **extra}, key), "forbidden", "validation", "rate_limited")
        headers = [("X-Role", "admin"), ("X-Forwarded-User", "admin"), ("X-Original-URL", API + "listKeys"),
                   ("X-Rewrite-URL", API + "listKeys"), ("X-HTTP-Method-Override", "GET")]
        self.refused(self.call("listKeys", key=self.key("operator"), headers=headers), "forbidden")
        own = self.call("getAccount", key=self.key("operator"), headers=headers)
        self.assertEqual(own.json["data"]["role"], "operator")
        self.assertFalse([k for k in self.auth.list(self.root) if k["name"] == "Чужой"])

    def test_names_of_operations_are_exact(self):
        # An admin key for listKeys: a name that "almost" works must fail for everybody.
        for operation, key in (("listKeys", self.key("admin")), ("issueKey", self.key("operator"))):
            for name in (operation.lower(), operation.upper(), operation.capitalize(), operation + "/", "/" + operation,
                         operation + "?x=1", operation + "#x", operation + ";x", operation + "%00", operation + "%20",
                         operation + ".json", "%" + format(ord(operation[0]), "02x") + operation[1:], "getChats/../" + operation,
                         "getChats%2f..%2f" + operation, "./" + operation, operation + "​", operation.replace("e", "е"),
                         operation.replace("K", "K"), "__class__", "_tick", ""):
                with self.subTest(name=ascii(name)):
                    self.nothing(self.call("", ADMIN[operation], key, path=API + name))
        for path in ("/KOFE-OPERATOR/api/v1/listKeys", "/kofe-operator/api/V1/listKeys",
                     "/kofe-operator/api/v2/listKeys", "/kofe-operator/health/../api/v1/listKeys", "/listKeys", "*",
                     "http://localhost" + API + "listKeys", "/", "/etc/passwd"):
            with self.subTest(path=path):
                self.nothing(self.call("", {}, self.key("admin"), path=path))

    def test_leading_double_slash_gives_no_extra_rights(self):
        """http.server itself folds it into one (gh-87389); nginx refuses it earlier."""
        path = "/" + API + "listKeys"
        self.refused(self.call("", {}, self.key("operator"), path=path), "forbidden")
        self.refused(self.call("", {}, path=path), "unauthorized")

    def test_other_methods_give_nothing(self):
        for method in ("GET", "HEAD", "PUT", "PATCH", "DELETE", "TRACE", "CONNECT", "post", "Post", "POSTX"):
            for operation in ("getChats", "listKeys"):
                with self.subTest(method=method, operation=operation):
                    self.nothing(self.call(operation, key=self.key("admin"), method=method))

    # --- bodies ----------------------------------------------------------
    def test_bodies_that_are_not_the_contract(self):
        deep = b"[" * 30000 + b"]" * 30000
        bodies = {
            "empty": b"", "not json": b"{", "array": b"[]", "null": b"null", "text": b'"x"', "deep": deep, "deep object": b'{"a":' * 10000,
            "utf-16": '{"name":"Чужой","role":"admin"}'.encode("utf-16"), "latin": '{"name":"\xff"}'.encode("latin-1"),
            "utf-7": b"+AHsAfQ-", "surrogate": b'{"name":"\\ud800","role":"admin"}', "long number": b'{"keyId":' + b"9" * 5000 + b"}",
            "nan": b'{"keyId":NaN}', "float id": b'{"keyId":1.0}', "bool id": b'{"keyId":true}', "text id": b'{"keyId":"1"}',
            "infinity": b'{"limit":1e999}', "form": b"name=x&role=admin",
        }
        admin_before = len(self.keys())
        for label, body in bodies.items():
            for operation in ("issueKey", "revokeKey"):
                with self.subTest(body=label, operation=operation):
                    reply = self.call(operation, key=self.key("admin"), body=body)
                    self.refused(reply, "validation")
        self.assertEqual(len(self.keys()), admin_before + 2 * len(bodies))  # only the keys made by this test

    def test_extra_and_duplicate_fields(self):
        for body in (b'{"enabled":false,"enabled":true,"x":1}', b'{"enabled":false,"ENABLED":true}', b'{"Enabled":false}',
                     b'{"enabled":0}', b'{"enabled":"false"}', b'{"enabled":null}'):
            with self.subTest(body):
                self.refused(self.call("setAutoreplies", key=self.key("admin"), body=body), "validation")
        for chat in ("wa_700700701 ", "tg_700700701'--", "tg_-5", "TG_700700701", "telegram:1:700700701", "tg_٧٠٠", "tg_1\n", "%", ["tg_700700701"]):
            with self.subTest(chat=ascii(chat)):
                self.refused(self.call("getChatMessages", {"chatId": chat}, self.key("operator")), "validation")

    def test_wrong_media_type_and_compression(self):
        for headers in ([("Content-Encoding", "gzip")], [("Content-Type", "text/plain")], [("Content-Type", "application/x-www-form-urlencoded")],
                        [("Content-Type", "application/json; charset=utf-16")]):
            with self.subTest(headers=headers):
                reply = self.call("listKeys", key=self.key("operator"), headers=headers)
                self.refused(reply, "forbidden", "validation")

    def test_large_requests(self):
        big = json.dumps({"name": "a" * 70000, "role": "admin"}).encode()
        before = len(self.keys())
        self.nothing(self.call("issueKey", key=self.key("admin"), body=big))
        self.assertEqual(self.call("getAccount", key=self.key("operator"), body=b"{}" + b" " * 65534).status, 200)
        self.nothing(self.call("getAccount", key=self.key("operator"), body=b"{}" + b" " * 65535))
        self.nothing(self.call("issueKey", key=self.key("admin"), headers=[("Content-Length", str(10 ** 12))], body=b"{}"))
        self.nothing(self.call("listKeys", key=self.key("admin"), headers=[("X-Long", "a" * 200000)]))
        self.nothing(self.call("listKeys", key=self.key("admin"), headers=[(f"X-{n}", "a") for n in range(500)]))
        self.nothing(self.call("", key=self.key("admin"), path=API + "a" * 100000))
        self.assertEqual(self.call("getAccount", key=self.key("operator")).status, 200)
        self.assertEqual(len(self.keys()), before + 8)

    def test_length_tricks_do_not_smuggle_a_second_request(self):
        key = self.key("admin")
        second = (f"POST {API}issueKey HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {key}\r\nContent-Type: application/json\r\n"
                  'Content-Length: 31\r\n\r\n{"name":"Smuggle","role":"admin"}').encode()
        for headers, body in (
            ([("Content-Length", "2"), ("Content-Length", str(2 + len(second)))], b"{}" + second),
            ([("Content-Length", "2"), ("Transfer-Encoding", "chunked")], b"0\r\n\r\n" + second),
            ([("Transfer-Encoding", "chunked")], b"2\r\n{}\r\n0\r\n\r\n" + second),
            ([("Content-Length", "-1")], second), ([("Content-Length", "+2")], b"{}" + second), ([("Content-Length", "0x2")], b"{}" + second),
            ([("Content-Length", "2, 2")], b"{}" + second), ([("Content-Length", "2"), ("Connection", "keep-alive")], b"{}" + second),
        ):
            with self.subTest(headers=headers):
                with contextlib.suppress(TimeoutError):
                    self.call("getAccount", key=self.key("operator"), headers=headers, body=body)
        self.assertFalse([k for k in self.auth.list(self.root) if k["name"] == "Smuggle"])

    # --- browser ---------------------------------------------------------
    def test_only_the_extension_gets_cors(self):
        for origin in ("https://evil.example", "null", "https://web.whatsapp.com", "chrome-extension://" + "p" * 32, EXTENSION + ".evil.example",
                       EXTENSION + "/", EXTENSION.upper(), "moz-extension://" + "a" * 32, "https://xn--h1aaqp8c.xn--p1ai"):
            with self.subTest(origin=origin):
                flight = self.call("getChats", method="OPTIONS", body=b"", headers=[
                    ("Origin", origin), ("Access-Control-Request-Method", "POST"), ("Access-Control-Request-Headers", "authorization")])
                self.assertNotIn("access-control-allow-origin", flight.headers)
                simple = self.call("getChats", headers=[("Origin", origin), ("Content-Type", "text/plain")])
                self.assertNotIn("access-control-allow-origin", simple.headers)
                self.nothing(simple)
        good = self.call("getChats", method="OPTIONS", body=b"", headers=[
            ("Origin", EXTENSION), ("Access-Control-Request-Method", "POST"), ("Access-Control-Request-Headers", "authorization,content-type")])
        self.assertEqual(good.headers.get("access-control-allow-origin"), EXTENSION)
        self.assertNotIn("access-control-allow-credentials", good.headers)
        self.assertNotIn(CANARY, good.raw.decode("utf-8", "replace"))

    def test_health_has_no_data(self):
        reply = self.call("", method="GET", path="/kofe-operator/health", body=b"")
        self.assertEqual(reply.status, 200)
        self.assertLess(len(reply.body), 64)
        self.assertFalse(re.search(r"\d{2}|paradn|version", reply.body.decode()), reply.body)

    # --- guessing --------------------------------------------------------
    def test_guessing_is_slowed_and_does_not_lock_the_staff_out(self):
        key, codes = self.key("operator"), []
        fixed = f"POST {API}getChats HTTP/1.1\r\nHost: x\r\nConnection: close\r\nX-Real-IP: 203.0.113.77\r\nContent-Type: application/json\r\nContent-Length: 2\r\n"
        for _ in range(panel_auth.BAD_BURST + 5):
            codes.append(self.raw((fixed + f"Authorization: Bearer {new_key()}\r\n\r\n").encode() + b"{}").status)
        self.assertEqual((codes[0], codes[-1]), (401, 429))
        self.assertEqual(self.raw((fixed + f"Authorization: Bearer {key}\r\n\r\n").encode() + b"{}").status, 200)

    # --- traces ----------------------------------------------------------
    def test_refused_admin_actions_are_in_the_journal_without_secrets(self):
        key = self.key("operator")
        mine = self.auth.authenticate(key).key_id
        self.call("setAutoreplies", {"enabled": False}, key)
        self.call("revokeKey", {"keyId": 1}, key)
        self.call("sendOperatorReply", {**OPERATOR["sendOperatorReply"], "text": "Слова бариста", "clientMessageId": "message-0002"}, key)
        page = self.call("getAudit", {"limit": 100}, self.key("admin")).json["data"]
        lines = [(e["action"], e["result"]) for e in page["entries"] if e["keyId"] == mine]
        self.assertIn(("setAutoreplies", "forbidden"), lines)
        self.assertIn(("revokeKey", "forbidden"), lines)
        self.assertIn("sendOperatorReply", [a for a, _ in lines])
        text = json.dumps(page, ensure_ascii=False)
        for secret in (key, "kofe_", "Слова бариста", WORDS, CANARY):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
