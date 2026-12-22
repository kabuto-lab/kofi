"""Operator panel contract: roles, strict input, errors, ids and formats."""
from datetime import datetime, timedelta, timezone
import unittest

from core import panel_contract as c

REQUESTS = {
    "getOverview": {}, "setAutoreplies": {"enabled": True}, "decide": {"id": "order_4", "decision": "approved"},
    "undoDecision": {"receiptId": "r_1"}, "markReady": {"id": "order_4"}, "markIssued": {"id": "booking_2"},
    "getChats": {}, "getChatMessages": {"chatId": "tg_5"}, "setChatAutoreply": {"chatId": "wa_79990000001", "enabled": False},
    "sendOperatorReply": {"chatId": "tg_5", "text": "Добрый день", "clientMessageId": "abcdefgh"},
    "refreshSummary": {"chatId": "tg_5"}, "getAccount": {}, "reconnect": {}, "getWhatsappQr": {}, "getToday": {},
    "listKeys": {}, "issueKey": {"name": "Ирина", "role": "operator"}, "revokeKey": {"keyId": 2}, "getAudit": {}}


class ContractTests(unittest.TestCase):
    def refused(self, operation, payload, code="validation"):
        with self.assertRaises(c.PanelError) as caught:
            c.validate(operation, payload)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_every_operation_accepts_its_request_and_refuses_an_unknown_field(self):
        self.assertEqual(set(REQUESTS), set(c.OPERATIONS))
        for name, request in REQUESTS.items():
            with self.subTest(name):
                clean = c.validate(name, request)
                self.assertEqual({k: clean[k] for k in request}, request)
                self.refused(name, {**request, "role": "admin" if name != "issueKey" else "root"})
                self.refused(name, {**request, "extra": None})

    def test_every_required_field_is_required_and_typed(self):
        for name, request in REQUESTS.items():
            for key in c.OPERATIONS[name]["request"]["required"]:
                with self.subTest(operation=name, field=key):
                    self.refused(name, {k: v for k, v in request.items() if k != key})
                    for wrong in (None, [], {}, 1.5, ""):
                        self.refused(name, {**request, key: wrong})

    def test_only_the_listed_operations_need_admin(self):
        admin = {name for name, spec in c.OPERATIONS.items() if spec["role"] == "admin"}
        self.assertEqual(admin, {"setAutoreplies", "reconnect", "getWhatsappQr", "listKeys", "issueKey", "revokeKey", "getAudit"})
        for name in c.OPERATIONS:
            c.authorize(name, "admin")
            if name in admin:
                with self.assertRaises(c.PanelError) as caught:
                    c.authorize(name, "operator")
                self.assertEqual((caught.exception.code, caught.exception.http), ("forbidden", 403))
            else:
                c.authorize(name, "operator")
            for role in (None, "", "owner", "Admin"):
                with self.assertRaises(c.PanelError):
                    c.authorize(name, role)

    def test_unknown_operation_and_non_object_body(self):
        for name in ("reset", "", None, "__class__", ["getChats"]):
            self.refused(name, {}, "not_found")
            with self.assertRaises(c.PanelError):
                c.authorize(name, "admin")
        for body in (None, [], "{}", 1):
            self.refused("getChats", body)

    def test_input_limits(self):
        reply = REQUESTS["sendOperatorReply"]
        self.assertEqual(len(c.validate("sendOperatorReply", {**reply, "text": "я" * 3000})["text"]), 3000)
        for text in ("я" * 3001, "  \n ", "a\x00b", "\ud800"):
            self.refused("sendOperatorReply", {**reply, "text": text})
        for key in ("short", "a" * 65, "with space", "abcdefgh\n", "абвгдежз"):
            self.refused("sendOperatorReply", {**reply, "clientMessageId": key})
        for chat in ("tg_0", "tg_-5", "tg_5:demo:1", "5", "tg_5\n", "tg_٥", "tg_" + "9" * 19, "wa_" + "9" * 16, "wa_9000000000123456789", "wa_lid1234", "wa_lid" + "9" * 21, "wa_LID12345", "tg_lid12345"):
            self.refused("refreshSummary", {"chatId": chat})
        for limit in (0, 101, True, "5", 5.0):
            self.refused("getChatMessages", {"chatId": "tg_5", "limit": limit})
        self.assertEqual(c.validate("getChatMessages", {"chatId": "tg_5", "before": None, "limit": None}),
                         {"chatId": "tg_5", "limit": 50})
        for wrong in (1, "true", 0):
            self.refused("setAutoreplies", {"enabled": wrong})
        self.refused("markReady", {"id": "booking_2"})

    def test_reason_belongs_to_a_refusal_only(self):
        c.validate("decide", {"id": "order_4", "decision": "rejected", "reason": "no_item"})
        c.validate("decide", {"id": "order_4", "decision": "rejected"})
        self.refused("decide", {"id": "order_4", "decision": "approved", "reason": "no_item"})
        self.refused("decide", {"id": "order_4", "decision": "rejected", "reason": "дорого"})

    def test_a_problem_never_quotes_the_value(self):
        error = self.refused("refreshSummary", {"chatId": "+79990001122"})
        self.assertNotIn("7999", error.message)
        self.assertNotIn("секрет", self.refused("getChats", {"секрет": 1}).message)

    def test_errors_have_the_agreed_status_and_body(self):
        expected = {"unauthorized": 401, "forbidden": 403, "not_found": 404, "conflict": 409, "too_late": 409,
                    "validation": 422, "rate_limited": 429, "delivery_unknown": 502, "channel_unavailable": 503, "internal": 500}
        self.assertEqual({code: c.PanelError(code).http for code in c.ERRORS}, expected)
        self.assertEqual(c.PanelError("conflict", "Занято").body(), {"ok": False, "error": {"code": "conflict", "message": "Занято"}})
        with self.assertRaises(ValueError):
            c.PanelError("teapot")
        for spec in c.OPERATIONS.values():
            self.assertLessEqual(set(spec["errors"]), set(c.ERRORS))

    def test_response_check_sees_missing_extra_and_wrong_fields(self):
        message = {"id": "a1-in", "at": "2026-12-16T10:00:00.000Z", "from": "guest", "text": "Привет", "delivery": None}
        page = {"messages": [message], "hasMore": False}
        self.assertEqual(c.response_errors("getChatMessages", page), [])
        for broken in ({**message, "ref": 1}, {**message, "delivery": "ok"}, {**message, "at": "2026-12-16 10:00:00"},
                       {k: v for k, v in message.items() if k != "delivery"}):
            self.assertTrue(c.response_errors("getChatMessages", {"messages": [broken], "hasMore": False}))

    def test_time_has_one_sortable_format(self):
        moment = datetime(2026, 12, 16, 15, 0, 5, 123456, timezone(timedelta(hours=3)))
        self.assertEqual(c.utc_iso(moment), "2026-12-16T12:00:05.123Z")
        self.assertEqual(c.utc_iso("2026-12-16 12:00:05"), "2026-12-16T12:00:05.000Z")
        self.assertEqual(c.utc_iso("2026-12-16T15:00:05+03:00"), "2026-12-16T12:00:05.000Z")
        self.assertEqual(c.utc_iso("2026-12-16T12:00:05.120Z"), "2026-12-16T12:00:05.120Z")
        self.assertEqual(c.utc_iso(0), "1970-01-01T00:00:00.000Z")
        self.assertIsNone(c.utc_iso(None))

    def test_chat_and_decision_ids_round_trip_and_hide_test_dialogues(self):
        for customer, chat in (("telegram:900:55", "tg_55"), ("whatsapp:79990000001", "wa_79990000001"),
                               ("whatsapp:lid02345", "wa_lid02345"), ("whatsapp:lid" + "9" * 20, "wa_lid" + "9" * 20)):
            self.assertEqual(c.chat_id(customer), chat)
            self.assertEqual(c.customer_id(chat, 900), customer)
        for foreign in ("telegram:900:55:demo:7", "telegram:900:-55", "telegram:900:lid12345", "whatsapp:lid12345:demo:7", "whatsapp:lid", "vk:1", "", None, "whatsapp:7999\n"):
            self.assertIsNone(c.chat_id(foreign))
        with self.assertRaises(c.PanelError) as caught:
            c.customer_id("tg_55")
        self.assertEqual(caught.exception.code, "channel_unavailable")
        self.assertEqual(c.parse_decision_id(c.decision_id("booking", 12)), ("booking", 12))
        for wrong in ("order_0", "order_1x", "order", None, "ready_1"):
            with self.assertRaises(c.PanelError):
                c.parse_decision_id(wrong)

    def test_names_and_stable_colours(self):
        self.assertEqual(c.guest_name("telegram:900:123456789"), "Гость 6789")
        self.assertEqual(c.guest_name("telegram:900:1", "  Анна \n Мария "), "Анна Мария")
        self.assertEqual((c.phone("whatsapp:79990000001"), c.phone("telegram:900:1")), ("+79990000001", None))
        hidden = "whatsapp:lid123456789012345"
        self.assertEqual((c.phone(hidden), c.guest_name(hidden), c.guest_name(hidden, "Мария")), (None, "Гость 2345", "Мария"))
        self.assertEqual(c.hue("telegram:900:123456789"), "blue")  # must not change between releases
        self.assertEqual({c.hue(f"telegram:900:{n}") for n in range(1, 200)}, set(c.HUES))


if __name__ == "__main__":
    unittest.main()
