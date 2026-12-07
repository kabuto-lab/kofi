"""Offline transport tests. No Telegram connection, token, or real message."""

import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error

from core.telegram import (Adapter, Journal, TelegramError, TelegramHTTP, main,
                           single_instance, split_text, StartupStopped,
                           STARTUP_MAX_ATTEMPTS, STARTUP_RETRY_DELAYS,
                           STARTUP_RPC_TIMEOUT, STARTUP_RPC_BUDGET_SECONDS, diagnostic)


def update(number=10, text="Привет", chat_type="private"):
    return {"update_id": number, "message": {"message_id": number,
            "chat": {"id": 123, "type": chat_type},
            "from": {"id": 123, "is_bot": False}, "text": text}}


class FakeTransport:
    def __init__(self):
        self.calls = []
        self.updates = []
        self.webhook = ""
        self.bot_id = 777
        self.send_count = 0
        self.fail_send = None

    def request(self, method, params, files=None):
        self.calls.append((method, dict(params), files))
        if method == "getMe":
            return {"id": self.bot_id, "is_bot": True}
        if method == "getWebhookInfo":
            return {"url": self.webhook}
        if method == "getUpdates":
            return self.updates
        self.send_count += 1
        if self.fail_send == self.send_count:
            raise TelegramError(method, uncertain=True)
        return {"message_id": self.send_count}


class FakeOperator:
    def __init__(self, response=None):
        self.catalog = SimpleNamespace(photos={})
        self.calls = []
        self.response = response or {"text": "Добрый день!", "photo_ids": [], "mode": "demo"}
        self.before_handle = lambda: None

    def handle(self, session, text):
        self.before_handle()
        self.calls.append((session, text))
        return self.response


class TestTelegram(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "telegram.sqlite3"
        self.transport = FakeTransport()
        self.operator = FakeOperator()
        self.adapter = Adapter(self.operator, self.transport, self.db, self.root)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.adapter.journal.close)
        self.adapter.startup()

    def row(self, number=10):
        return self.adapter.journal.db.execute(
            "SELECT state,outcome FROM updates WHERE update_id=?", (number,)).fetchone()

    def sends(self):
        return [call for call in self.transport.calls if call[0].startswith("send")]

    def test_offset_and_processing_are_durable_before_engine(self):
        def observed():
            with contextlib.closing(sqlite3.connect(self.db)) as connection:
                self.assertEqual(connection.execute(
                    "SELECT state FROM updates WHERE update_id=10").fetchone()[0], "processing")
                self.assertEqual(connection.execute(
                    "SELECT value FROM metadata WHERE key='offset'").fetchone()[0], "11")
        self.operator.before_handle = observed
        self.transport.updates = [update()]
        self.assertEqual(self.adapter.run_once(timeout=0), ["sent"])
        self.assertEqual(self.operator.calls, [("telegram:777:123", "Привет")])
        self.assertEqual(self.row()[0], "sent")
        self.assertEqual(self.adapter.run_once(timeout=0), ["duplicate"])
        self.assertEqual(len(self.operator.calls), 1)
        self.assertEqual(len(self.sends()), 1)
        polls = [call for call in self.transport.calls if call[0] == "getUpdates"]
        self.assertEqual([call[1]["offset"] for call in polls], [0, 11])
        self.assertEqual(polls[0][1]["allowed_updates"], ["message"])

    def test_restart_converts_processing_to_uncertain_without_replay(self):
        self.adapter.journal.claim(10, 123)
        self.adapter.journal.close()
        self.adapter = Adapter(self.operator, self.transport, self.db, self.root)
        self.addCleanup(self.adapter.journal.close)
        self.adapter.startup()
        self.assertEqual(self.row()[0], "uncertain")
        self.assertEqual(self.adapter.process(update()), "duplicate")
        self.assertEqual(self.adapter.journal.offset, 11)
        self.assertEqual(self.operator.calls, [])
        self.assertEqual(self.sends(), [])

    def test_unknown_send_is_not_retried_and_does_not_block_new_input(self):
        self.transport.fail_send = 1
        self.assertEqual(self.adapter.process(update()), "uncertain")
        self.assertEqual(self.adapter.process(update()), "duplicate")
        self.assertEqual(self.adapter.process(update(11, "Меню")), "sent")
        self.assertEqual(self.transport.send_count, 2)
        self.assertEqual(self.row()[0], "uncertain")
        self.assertEqual(self.adapter.journal.offset, 12)

    def test_partial_multichunk_send_has_uncertain_outcome_and_receipts(self):
        self.operator.response["text"] = "Я" * 5000
        self.transport.fail_send = 2
        self.assertEqual(self.adapter.process(update()), "uncertain")
        self.assertEqual(self.row()[0], "uncertain")
        self.assertEqual(json.loads(self.row()[1])["receipts"], [{"kind": "text", "message_id": 1}])
        self.assertEqual(self.adapter.process(update()), "duplicate")
        self.assertEqual(self.transport.send_count, 2)

    def test_private_text_only_and_start_payload(self):
        inputs = [update(1, chat_type="group"), {"update_id": 2, "callback_query": {}},
                  update(3), update(4), update(5)]
        inputs[2]["message"].pop("text")
        inputs[3]["message"]["from"]["is_bot"] = True
        inputs[4]["message"]["from"]["id"] = 999
        for value in inputs:
            self.assertEqual(self.adapter.process(value), "ignored")
        self.assertEqual(self.adapter.process(update(6, "/start@kofe_demo welcome")), "sent")
        self.assertEqual(self.operator.calls, [("telegram:777:123", "/start")])

    def test_local_catalog_photo_upload_and_no_remote_fetch(self):
        image = self.root / "assets" / "demo.png"
        image.parent.mkdir()
        image.write_bytes(b"local illustrative PNG fixture")
        self.operator.catalog.photos["interior"] = {"path": "assets/demo.png"}
        self.operator.response = {"text": "Фото вымышленной кофейни", "photo_ids": ["interior"], "mode": "demo"}
        self.assertEqual(self.adapter.process(update()), "sent")
        self.assertEqual([call[0] for call in self.sends()], ["sendMessage", "sendPhoto"])
        photo = self.sends()[1][2][0]
        self.assertEqual(photo, ("photo", "demo.png", image.read_bytes(), "image/png"))

    def test_bad_photo_ids_and_escape_reject_before_any_send(self):
        self.operator.response["photo_ids"] = ["untrusted-external-url"]
        self.assertEqual(self.adapter.process(update()), "failed")
        self.assertEqual(self.sends(), [])
        self.operator.catalog.photos["escape"] = {"path": "../outside.png"}
        self.operator.response["photo_ids"] = ["escape"]
        self.assertEqual(self.adapter.process(update(11)), "failed")
        self.assertEqual(self.sends(), [])
        self.operator.catalog.photos["absolute"] = {"path": str(self.root / "demo.png")}
        self.operator.response["photo_ids"] = ["absolute"]
        self.assertEqual(self.adapter.process(update(12)), "failed")
        self.assertEqual(self.sends(), [])

    def test_unknown_photo_send_is_durable_and_not_replayed(self):
        image = self.root / "demo.png"
        image.write_bytes(b"local fixture")
        self.operator.catalog.photos["demo"] = {"path": "demo.png"}
        self.operator.response = {"text": "", "photo_ids": ["demo"], "mode": "demo"}
        self.transport.fail_send = 1
        self.assertEqual(self.adapter.process(update()), "uncertain")
        self.assertEqual(self.adapter.process(update()), "duplicate")
        self.assertEqual([call[0] for call in self.sends()], ["sendPhoto"])
        self.assertEqual(self.row()[0], "uncertain")

    def test_bad_operator_result_and_exception_never_leak(self):
        secret = "SECRET_MODEL_TOKEN_MUST_NOT_BE_PERSISTED"
        def fail():
            raise RuntimeError(secret)
        self.operator.before_handle = fail
        self.assertEqual(self.adapter.process(update()), "failed")
        self.assertNotIn(secret, self.row()[1])
        self.operator.before_handle = lambda: None
        self.operator.response = {"text": None, "mode": "demo"}
        self.assertEqual(self.adapter.process(update(11)), "failed")
        self.assertEqual(self.sends(), [])

    def test_webhook_refused_without_mutation_or_drop(self):
        self.transport.webhook = "https://private.example/hook"
        self.transport.calls.clear()
        with self.assertRaisesRegex(ValueError, "Active webhook"):
            self.adapter.startup()
        self.assertEqual([call[0] for call in self.transport.calls], ["getMe", "getWebhookInfo"])
        self.assertEqual(self.adapter.journal.offset, 0)

    def test_state_cannot_move_to_another_bot(self):
        self.transport.bot_id = 888
        with self.assertRaisesRegex(ValueError, "different bot"):
            self.adapter.startup()
        self.assertEqual(self.sends(), [])

    def test_split_preserves_text_with_emoji_and_strict_limit(self):
        original = "Привет 🙂\n" * 1200
        parts = split_text(original)
        self.assertEqual("".join(parts), original)
        self.assertTrue(all(len(part.encode("utf-16-le")) // 2 < 4000 for part in parts))
        self.assertEqual(split_text(""), [])
        with self.assertRaises(UnicodeError):
            split_text("bad\ud800")


class TestHTTP(unittest.TestCase):
    TOKEN = "123456:" + "x" * 32  # Deliberately synthetic; no real credential.

    def test_http_errors_hide_url_token_headers_and_body(self):
        for failure, uncertain in [
                (urllib.error.URLError("https://api.telegram.org/bot" + self.TOKEN), True),
                (urllib.error.HTTPError("https://secret/" + self.TOKEN, 500, self.TOKEN, {}, None), True),
                (urllib.error.HTTPError("https://secret/" + self.TOKEN, 408, self.TOKEN, {}, None), True),
                (urllib.error.HTTPError("https://secret/" + self.TOKEN, 400, self.TOKEN, {}, None), False)]:
            client = TelegramHTTP(self.TOKEN)
            client._opener = SimpleNamespace(open=lambda *a, **k: (_ for _ in ()).throw(failure))
            with self.assertRaises(TelegramError) as caught:
                client.request("sendMessage", {"chat_id": 123, "text": "test"})
            self.assertEqual(caught.exception.uncertain, uncertain)
            self.assertNotIn(self.TOKEN, str(caught.exception))
            self.assertNotIn("https://", str(caught.exception))

    def test_json_api_rejection_and_malformed_success_are_safe(self):
        for payload, uncertain in [
                ({"ok": False, "error_code": 429, "description": self.TOKEN}, False),
                ({"ok": True}, True),
                ({"ok": "true", "result": {}}, True)]:
            client = TelegramHTTP(self.TOKEN)
            raw = json.dumps(payload).encode()
            client._opener = SimpleNamespace(open=lambda *a, **k: io.BytesIO(raw))
            with self.assertRaises(TelegramError) as caught:
                client.request("sendPhoto", {"chat_id": 123})
            self.assertEqual(caught.exception.uncertain, uncertain)
            self.assertNotIn(self.TOKEN, str(caught.exception))

    def test_multipart_uses_fixed_host_and_sends_local_bytes(self):
        requests = []
        response = io.BytesIO(b'{"ok":true,"result":{"message_id":1}}')
        client = TelegramHTTP(self.TOKEN)
        def open_request(request, **kwargs):
            requests.append(request)
            return response
        client._opener = SimpleNamespace(open=open_request)
        self.assertEqual(client.request("sendPhoto", {"chat_id": 123},
                                        [("photo", "demo.png", b"PNG_BYTES", "image/png")]),
                         {"message_id": 1})
        self.assertEqual(requests[0].full_url,
                         "https://api.telegram.org/bot" + self.TOKEN + "/sendPhoto")
        self.assertIn(b"PNG_BYTES", requests[0].data)
        self.assertIn(b'filename="demo.png"', requests[0].data)
        self.assertIn("multipart/form-data", requests[0].get_header("Content-type"))
        with self.assertRaises(ValueError):
            client.request("deleteWebhook", {})

    def test_cli_missing_token_is_safe_and_does_not_start(self):
        with patch.dict("os.environ", {}, clear=True), patch("builtins.print") as output:
            self.assertEqual(main([]), 1)
        self.assertNotIn("Traceback", str(output.call_args))

    def test_single_process_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "telegram.lock"
            with single_instance(lock):
                with self.assertRaises(OSError):
                    with single_instance(lock):
                        self.fail("second process lock was acquired")


class StartupTransport(FakeTransport):
    def __init__(self, failures=None):
        super().__init__()
        self.failures = {key: list(values) for key, values in (failures or {}).items()}

    def request(self, method, params, files=None):
        queue = self.failures.get(method, [])
        if queue:
            value = queue.pop(0)
            self.calls.append((method, dict(params), files))
            if isinstance(value, Exception):
                raise value
            return value
        return super().request(method, params, files)


class TestStartup(unittest.TestCase):
    TOKEN = TestHTTP.TOKEN

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.environ = patch.dict("os.environ", {"KOFE_TELEGRAM_TOKEN": self.TOKEN}, clear=True)
        self.environ.start()
        self.addCleanup(self.environ.stop)
        self.number = 0

    def adapter(self, transport):
        self.number += 1
        result = Adapter(FakeOperator(), transport, self.root / f"journal-{self.number}.sqlite3", self.root)
        self.addCleanup(result.journal.close)
        return result

    @staticmethod
    def diagnostics(text):
        return [json.loads(line[len("KOFE diagnostic "):]) for line in text.splitlines()
                if line.startswith("KOFE diagnostic ")]

    def test_one_transient_failure_of_either_readonly_rpc_recovers_without_polling(self):
        for method in ("getMe", "getWebhookInfo"):
            with self.subTest(method=method):
                transport = StartupTransport({method: [TelegramError(method, 503)]})
                adapter = self.adapter(transport)
                output = io.StringIO()
                with patch("core.telegram.time.sleep") as sleep, contextlib.redirect_stdout(output):
                    adapter.startup()
                self.assertEqual(adapter.bot_id, 777)
                self.assertEqual(sum(call[0] == method for call in transport.calls), 2)
                self.assertFalse(any(call[0] not in {"getMe", "getWebhookInfo"} for call in transport.calls))
                self.assertEqual(adapter.journal.offset, 0)
                sleep.assert_called_once_with(1)
                self.assertEqual(self.diagnostics(output.getvalue())[0], {
                    "event": "startup_retry", "phase": "startup_" + method,
                    "error_type": "TelegramError", "method": method, "code": 503,
                    "uncertain": False, "attempt": 1})

    def test_wrapped_network_error_recovers_with_actual_http_boundary(self):
        client = TelegramHTTP(self.TOKEN)
        values = [urllib.error.URLError("secret URL " + self.TOKEN),
                  {"ok": True, "result": {"id": 777, "is_bot": True}},
                  {"ok": True, "result": {"url": ""}}]
        calls = []
        def open_request(request, timeout):
            calls.append(timeout)
            value = values.pop(0)
            if isinstance(value, Exception):
                raise value
            return io.BytesIO(json.dumps(value).encode())
        client._opener = SimpleNamespace(open=open_request)
        output = io.StringIO()
        with patch("core.telegram.time.sleep"), contextlib.redirect_stdout(output):
            self.adapter(client).startup()
        self.assertEqual(calls, [5, 5, 5])
        self.assertNotIn(self.TOKEN, output.getvalue())
        self.assertIsNone(self.diagnostics(output.getvalue())[0]["code"])

    def test_transient_exhaustion_is_bounded_and_never_binds_or_polls(self):
        for code in (None, 408, 429, 500, 503, 599):
            with self.subTest(code=code):
                transport = StartupTransport({"getMe": [TelegramError("getMe", code)] * 4})
                adapter = self.adapter(transport)
                with patch("core.telegram.time.sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(TelegramError):
                        adapter.startup()
                self.assertEqual(len(transport.calls), STARTUP_MAX_ATTEMPTS)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])
                self.assertEqual(adapter.journal.db.execute("SELECT COUNT(*) FROM metadata").fetchone()[0], 0)
                self.assertIsNone(adapter.bot_id)

    def test_permanent_rejections_fail_immediately_without_backoff(self):
        for method in ("getMe", "getWebhookInfo"):
            for code in (400, 401, 403, 404, 409):
                with self.subTest(method=method, code=code):
                    transport = StartupTransport({method: [TelegramError(method, code)]})
                    adapter = self.adapter(transport)
                    with patch("core.telegram.time.sleep") as sleep:
                        with self.assertRaises(TelegramError):
                            adapter.startup()
                    self.assertEqual(sum(call[0] == method for call in transport.calls), 1)
                    sleep.assert_not_called()
                    self.assertEqual(adapter.journal.db.execute("SELECT COUNT(*) FROM metadata").fetchone()[0], 0)

    def test_identity_webhook_and_valid_json_shape_errors_do_not_retry(self):
        variants = [
            ({"getMe": [{"id": "777", "is_bot": True}]}, {}, "getMe"),
            ({}, {"KOFE_EXPECTED_BOT_ID": "888"}, "getMe"),
            ({}, {"KOFE_EXPECTED_BOT_USERNAME": "expected_bot"}, "getMe"),
            ({"getWebhookInfo": [{"url": "https://private.example/hook"}]}, {}, "getWebhookInfo"),
            ({"getWebhookInfo": [{}]}, {}, "getWebhookInfo"),
        ]
        for failures, environment, last in variants:
            with self.subTest(failures=failures, environment=environment):
                transport = StartupTransport(failures)
                adapter = self.adapter(transport)
                with patch.dict("os.environ", environment), patch("core.telegram.time.sleep") as sleep:
                    with self.assertRaises(ValueError):
                        adapter.startup()
                self.assertEqual(transport.calls[-1][0], last)
                self.assertEqual(len(transport.calls), 1 if last == "getMe" else 2)
                sleep.assert_not_called()
                self.assertEqual(adapter.journal.db.execute("SELECT COUNT(*) FROM metadata").fetchone()[0], 0)

    def test_stopping_during_backoff_prevents_next_rpc_and_bind(self):
        transport = StartupTransport({"getMe": [TelegramError("getMe", 503)]})
        adapter = self.adapter(transport)
        with patch("core.telegram.time.sleep", side_effect=lambda _: setattr(adapter, "stopping", True)), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(StartupStopped):
                adapter.startup()
        self.assertEqual([call[0] for call in transport.calls], ["getMe"])
        self.assertIsNone(adapter.bot_id)
        self.assertEqual(adapter.journal.db.execute("SELECT COUNT(*) FROM metadata").fetchone()[0], 0)

    def test_retry_boundary_rejects_mutation_and_unknown_send_stays_single(self):
        transport = StartupTransport()
        adapter = self.adapter(transport)
        with self.assertRaises(ValueError):
            adapter._startup_request("sendMessage")
        self.assertEqual(transport.calls, [])
        adapter.startup()
        transport.fail_send = 1
        with patch("core.telegram.time.sleep") as sleep:
            self.assertEqual(adapter.process(update()), "uncertain")
            self.assertEqual(adapter.process(update()), "duplicate")
        self.assertEqual([call[0] for call in transport.calls if call[0].startswith("send")], ["sendMessage"])
        sleep.assert_not_called()

    def test_http_timeout_is_reduced_only_for_startup_readonly_methods(self):
        client = TelegramHTTP(self.TOKEN)
        seen = []
        def open_request(request, timeout):
            seen.append((request.full_url.rsplit("/", 1)[-1], timeout))
            return io.BytesIO(b'{"ok":true,"result":{}}')
        client._opener = SimpleNamespace(open=open_request)
        for method, params in [("getMe", {}), ("getWebhookInfo", {}),
                               ("sendMessage", {}), ("sendPhoto", {}), ("getUpdates", {"timeout": 40})]:
            client.request(method, params)
        self.assertEqual(seen, [("getMe", 5), ("getWebhookInfo", 5),
                                ("sendMessage", 15), ("sendPhoto", 15), ("getUpdates", 50)])
        self.assertEqual(STARTUP_RPC_BUDGET_SECONDS, 36)
        self.assertEqual(STARTUP_RPC_BUDGET_SECONDS, 2 * (
            STARTUP_MAX_ATTEMPTS * STARTUP_RPC_TIMEOUT + sum(STARTUP_RETRY_DELAYS)))

    def test_main_records_exhausted_rpc_phase_and_safe_class_without_secret(self):
        output = io.StringIO()
        with patch("core.factory.create_operator", return_value=FakeOperator()), \
                patch("core.factory.operator_state_filename", return_value="fake.sqlite"), \
                patch.object(TelegramHTTP, "request", side_effect=TelegramError("getMe", 503)) as request, \
                patch("core.telegram.time.sleep"), contextlib.redirect_stdout(output):
            self.assertEqual(main(["--state-dir", str(self.root)]), 1)
        events = self.diagnostics(output.getvalue())
        self.assertEqual(len(events), 3)
        self.assertEqual(events[-1]["event"], "failure")
        self.assertEqual(events[-1]["phase"], "startup_getMe")
        self.assertEqual(events[-1]["error_type"], "TelegramError")
        self.assertEqual(events[-1]["method"], "getMe")
        self.assertEqual(events[-1]["code"], 503)
        self.assertEqual(request.call_count, 3)
        self.assertIn("KOFE Telegram stopped safely.", output.getvalue())
        self.assertNotIn(self.TOKEN, output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())

    def test_main_records_safe_sqlite_metadata_at_operator_init(self):
        secret = "SECRET_DATABASE_URL?token=" + self.TOKEN
        error = sqlite3.OperationalError(secret)
        error.sqlite_errorcode, error.sqlite_errorname = 14, "SQLITE_CANTOPEN"
        output = io.StringIO()
        with patch("core.factory.create_operator", side_effect=error), \
                patch("core.factory.operator_state_filename", return_value="fake.sqlite"), \
                contextlib.redirect_stdout(output):
            self.assertEqual(main(["--state-dir", str(self.root)]), 1)
        event = self.diagnostics(output.getvalue())[0]
        self.assertEqual(event["phase"], "operator_init")
        self.assertEqual(event["error_type"], "OperationalError")
        self.assertEqual(event["sqlite_errorcode"], 14)
        self.assertEqual(event["sqlite_errorname"], "SQLITE_CANTOPEN")
        self.assertNotIn(secret, output.getvalue())
        self.assertNotIn(self.TOKEN, output.getvalue())

    def test_diagnostics_drop_unrecognized_metadata_and_only_keep_numeric_errno(self):
        secret = "https://private.example/" + self.TOKEN
        error = TelegramError(secret, code=900)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            diagnostic("failure", secret, error)
            diagnostic("failure", "operator_init", OSError(13, secret, secret))
        events = self.diagnostics(output.getvalue())
        self.assertEqual(events[0]["phase"], "unknown")
        self.assertIsNone(events[0]["method"])
        self.assertIsNone(events[0]["code"])
        self.assertEqual(events[1]["errno"], 13)
        self.assertNotIn(secret, output.getvalue())
        self.assertNotIn(self.TOKEN, output.getvalue())

    def test_main_reports_unexpected_error_class_without_raw_message(self):
        secret = "SECRET_INTERNAL_DETAIL " + self.TOKEN
        output = io.StringIO()
        with patch("core.factory.create_operator", side_effect=RuntimeError(secret)), \
                patch("core.factory.operator_state_filename", return_value="fake.sqlite"), \
                contextlib.redirect_stdout(output):
            self.assertEqual(main(["--state-dir", str(self.root)]), 1)
        self.assertEqual(self.diagnostics(output.getvalue())[0]["error_type"], "RuntimeError")
        self.assertNotIn(secret, output.getvalue())

    def test_main_treats_controlled_startup_stop_as_clean_exit(self):
        output = io.StringIO()
        with patch("core.factory.create_operator", return_value=FakeOperator()), \
                patch("core.factory.operator_state_filename", return_value="fake.sqlite"), \
                patch.object(Adapter, "run", side_effect=StartupStopped()), contextlib.redirect_stdout(output):
            self.assertEqual(main(["--state-dir", str(self.root)]), 0)
        self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
