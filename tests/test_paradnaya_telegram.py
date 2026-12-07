"""Private callback and keyboard tests using an entirely local fake transport."""

import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.factory import catalog_kind, operator_state_filename
from core.telegram import Adapter, TelegramError, validated_keyboard


def callback(number=1, data="menu"):
    return {"update_id": number, "callback_query": {
        "id": "query-" + str(number), "from": {"id": 123, "is_bot": False},
        "data": data, "message": {
            "message_id": 9, "chat": {"id": 123, "type": "private"},
            "from": {"id": 777, "is_bot": True}}}}


class Transport:
    def __init__(self):
        self.calls = []
        self.ack_failure = False
        self.send_failure = False
        self.updates = []

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params), files))
        if method == "getMe":
            return {"id": 777, "is_bot": True, "username": "test_coffee_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method == "getUpdates":
            return self.updates
        if method == "answerCallbackQuery":
            if self.ack_failure:
                raise TelegramError(method, 400)
            return True
        if self.send_failure:
            raise TelegramError(method, uncertain=True)
        return {"message_id": len(self.calls)}


class Operator:
    def __init__(self):
        self.catalog = SimpleNamespace(photos={})
        self.calls = []
        self.response = {"mode": "paradnaya", "text": "Корзина", "photo_ids": [],
                         "reply_markup": {"inline_keyboard": [[
                             {"text": "Оформить", "callback_data": "checkout"}]]}}

    def handle(self, session, text):
        self.calls.append(("text", session, text))
        return self.response

    def handle_callback(self, session, data):
        self.calls.append(("callback", session, data))
        return self.response


class TestParadnayaTelegram(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.operator, self.transport = Operator(), Transport()
        self.env = patch.dict("os.environ", {"KOFE_EXPECTED_BOT_ID": "",
                                             "KOFE_EXPECTED_BOT_USERNAME": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.adapter = Adapter(self.operator, self.transport, self.root / "journal.sqlite", self.root)
        self.addCleanup(self.adapter.journal.close)
        self.adapter.startup()

    def sends(self):
        return [c for c in self.transport.calls if c[0].startswith("send")]

    def test_private_callback_ack_dispatch_and_keyboard(self):
        self.assertEqual(self.adapter.process(callback(data="confirm:abc")), "sent")
        self.assertEqual(self.operator.calls, [("callback", "telegram:777:123", "confirm:abc")])
        self.assertEqual(self.sends()[0][1]["reply_markup"], self.operator.response["reply_markup"])
        acks = [c for c in self.transport.calls if c[0] == "answerCallbackQuery"]
        self.assertEqual(acks[0][1], {"callback_query_id": "query-1"})

    def test_duplicate_update_never_mutates_or_sends_again(self):
        self.assertEqual(self.adapter.process(callback()), "sent")
        self.assertEqual(self.adapter.process(callback()), "duplicate")
        self.assertEqual(len(self.operator.calls), 1)
        self.assertEqual(len(self.sends()), 1)

    def test_foreign_chat_sender_and_origin_bot_are_rejected(self):
        inputs = []
        for field in ["sender", "origin", "group", "bot_sender", "bool_sender", "inline"]:
            value = callback(len(inputs) + 1)
            q = value["callback_query"]
            if field == "sender": q["from"]["id"] = 456
            if field == "origin": q["message"]["from"]["id"] = 888
            if field == "group": q["message"]["chat"]["type"] = "group"
            if field == "bot_sender": q["from"]["is_bot"] = True
            if field == "bool_sender": q["from"]["id"] = True
            if field == "inline": q.pop("message")
            inputs.append(value)
        for value in inputs:
            self.assertEqual(self.adapter.process(value), "ignored")
        self.assertEqual(self.operator.calls, [])
        self.assertEqual(self.sends(), [])

    def test_callback_utf8_byte_limit_and_invalid_surrogate(self):
        self.assertEqual(self.adapter.process(callback(1, "Я" * 33)), "ignored")
        self.assertEqual(self.adapter.process(callback(2, "bad\ud800")), "ignored")
        self.assertEqual(self.adapter.process(callback(3, "Я" * 32)), "sent")
        self.assertEqual(len(self.operator.calls), 1)

    def test_ack_failure_does_not_repeat_or_lose_order_response(self):
        self.transport.ack_failure = True
        self.assertEqual(self.adapter.process(callback()), "sent")
        self.assertEqual(self.adapter.process(callback()), "duplicate")
        self.assertEqual(len(self.operator.calls), 1)
        self.assertEqual(len(self.sends()), 1)

    def test_uncertain_reply_after_callback_is_not_replayed(self):
        self.transport.send_failure = True
        self.assertEqual(self.adapter.process(callback()), "uncertain")
        self.assertEqual(self.adapter.process(callback()), "duplicate")
        self.assertEqual(len(self.operator.calls), 1)

    def test_keyboard_attaches_only_to_final_text_part(self):
        self.operator.response["text"] = "A" * 5000
        self.assertEqual(self.adapter.process(callback()), "sent")
        sends = self.sends()
        self.assertEqual(len(sends), 2)
        self.assertNotIn("reply_markup", sends[0][1])
        self.assertIn("reply_markup", sends[1][1])

    def test_bad_keyboard_rejected_before_ack_or_message(self):
        self.operator.response["reply_markup"] = {"inline_keyboard": [[
            {"text": "Ссылка", "url": "https://invalid.example"}]]}
        self.assertEqual(self.adapter.process(callback()), "failed")
        self.assertEqual(self.sends(), [])
        self.assertFalse(any(c[0] == "answerCallbackQuery" for c in self.transport.calls))

    def test_oversize_button_rejected(self):
        self.operator.response["reply_markup"]["inline_keyboard"][0][0]["callback_data"] = "Я" * 33
        self.assertEqual(self.adapter.process(callback()), "failed")
        self.assertEqual(self.sends(), [])

    def test_poller_requests_callbacks_for_capable_operator(self):
        self.transport.updates = [callback()]
        self.assertEqual(self.adapter.run_once(0), ["sent"])
        poll = next(c for c in self.transport.calls if c[0] == "getUpdates")
        self.assertEqual(poll[1]["allowed_updates"], ["message", "callback_query"])

    def test_expected_bot_checks_before_binding_or_polling(self):
        for fields, pattern in [({"KOFE_EXPECTED_BOT_ID": "888"}, "expected ID"),
                                ({"KOFE_EXPECTED_BOT_ID": "not-an-id"}, "expected ID"),
                                ({"KOFE_EXPECTED_BOT_USERNAME": "foreign_bot"}, "expected username")]:
            with patch.dict("os.environ", fields):
                with self.assertRaisesRegex(ValueError, pattern):
                    self.adapter.startup()
        with patch.dict("os.environ", {"KOFE_EXPECTED_BOT_ID": "777",
                                       "KOFE_EXPECTED_BOT_USERNAME": "@TEST_COFFEE_BOT"}):
            self.adapter.startup()
        self.assertEqual(self.sends(), [])


class TestDomainFactory(unittest.TestCase):
    def test_schema_selects_separate_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"
            path.write_text(json.dumps({"schema_version": "paradnaya/v1"}), encoding="utf-8")
            self.assertEqual(catalog_kind(path), "paradnaya")
            self.assertEqual(operator_state_filename(path), "paradnaya.sqlite")
            path.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
            self.assertEqual(catalog_kind(path), "legacy")
            self.assertEqual(operator_state_filename(path), "operator.sqlite")
            path.write_text(json.dumps({"schema_version": "unknown"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                catalog_kind(path)

    def test_keyboard_cannot_hide_unapproved_side_effects(self):
        with self.assertRaises(ValueError):
            validated_keyboard({"inline_keyboard": [[{"text": "Run", "callback_data": "x", "web_app": {}}]]})


if __name__ == "__main__":
    unittest.main()
