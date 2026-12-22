"""Telegram albums (sendMediaGroup) on fake HTTP only.

No network, token, model call or real Telegram message. the operator's short 'double_send' text
result is delivered by the ordinary path.
"""

import copy
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.telegram import (ALBUM_FALLBACK_REASON, ALBUM_LIMIT, CAPTION_LIMIT, Adapter,
                           TelegramError, TelegramHTTP, fit_caption)


ROOT = Path(__file__).resolve().parents[1]
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
CODES = [f"D{n:02d}" for n in range(1, 11)]
NAMES = {code: f"Напиток {code}" for code in CODES}


def update(number, text="Что у вас за кофе?"):
    return {"update_id": number, "message": {"message_id": number,
            "chat": {"id": 123, "type": "private"},
            "from": {"id": 123, "is_bot": False}, "text": text}}


class AlbumHTTP:
    """Fake transport that declares sendMediaGroup like TelegramHTTP."""

    METHODS = {"getMe", "getWebhookInfo", "getUpdates", "sendMessage", "sendPhoto",
               "sendMediaGroup", "answerCallbackQuery"}

    def __init__(self):
        self.calls = []
        self.failures = {}  # method -> exception or "invalid"
        self.next_id = 100
        self.log = None

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params), files))
        if self.log is not None:
            self.log.append(method)
        if method == "getMe":
            return {"id": 777, "is_bot": True}
        if method == "getWebhookInfo":
            return {"url": ""}
        failure = self.failures.pop(method, None)
        if isinstance(failure, Exception):
            raise failure
        if method == "sendMediaGroup":
            media = json.loads(params["media"])
            ids = []
            for _ in media:
                self.next_id += 1
                ids.append(self.next_id)
            if failure == "invalid":
                return {"message_id": ids[0]}
            if failure == "short":
                return [{"message_id": ids[0]}]
            return [{"message_id": value} for value in ids]
        self.next_id += 1
        if failure == "invalid":
            return {}
        return {"message_id": self.next_id}

    def sends(self):
        return [call for call in self.calls if call[0].startswith("send")]


class Store:
    def __init__(self, log):
        self.log = log
        self.acks = []

    def ack_pending_delivery(self, customer, pending_id, ack):
        self.log.append("ack")
        self.acks.append((customer, pending_id, copy.deepcopy(ack)))


class AlbumOperator:
    def __init__(self, root, log):
        self.catalog = SimpleNamespace(photos={
            code: {"path": f"assets/{code}.png", "caption": NAMES[code]} for code in CODES})
        self.response = {"text": "Вот наш кофе.", "photo_ids": [], "mode": "paradnaya_llm"}
        self.store = Store(log)
        self.reconciled = []

    def handle(self, session, text):
        return copy.deepcopy(self.response)

    def reconcile_delivery(self, customer, visible_texts, *, input_text=None, callback=False,
                           reply_delivered=True, before_state=None, photos_delivered=None,
                           delivered_photo_ids=None):
        self.reconciled.append({"texts": list(visible_texts), "reply_delivered": reply_delivered,
                                "photos_delivered": photos_delivered,
                                "delivered_photo_ids": delivered_photo_ids})


class AlbumBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "assets").mkdir()
        for code in CODES:
            (self.root / "assets" / f"{code}.png").write_bytes(PNG + code.encode())
        self.log = []
        self.http = AlbumHTTP()
        self.http.log = self.log
        self.operator = AlbumOperator(self.root, self.log)
        self.adapter = Adapter(self.operator, self.http, self.root / "telegram.sqlite3", self.root)
        self.addCleanup(self.adapter.journal.close)
        self.adapter.startup()
        self.number = 0

    def reply(self, photo_ids, **extra):
        self.operator.response = {"text": "Вот наш кофе.", "photo_ids": list(photo_ids),
                                  "mode": "paradnaya_llm", **extra}
        self.number += 1
        return self.adapter.process(update(self.number))

    def audit(self):
        return self.adapter.journal.audit.read(123)[-1]

    def outcome(self):
        state, outcome = self.adapter.journal.db.execute(
            "SELECT state,outcome FROM updates WHERE update_id=?", (self.number,)).fetchone()
        return state, json.loads(outcome)

    def albums(self):
        return [call for call in self.http.calls if call[0] == "sendMediaGroup"]

    def photos(self):
        return [call for call in self.http.calls if call[0] == "sendPhoto"]


class AlbumDelivery(AlbumBase):
    def test_two_to_six_photos_are_one_album_after_the_text(self):
        for count in range(2, ALBUM_LIMIT + 1):
            with self.subTest(count=count):
                self.http.calls.clear()
                codes = CODES[:count]
                caption = "\n".join(f"{NAMES[c]} — {200 + i} ₽" for i, c in enumerate(codes))
                self.assertEqual(self.reply(codes, album_caption=caption), "sent")
                sends = self.http.sends()
                self.assertEqual([call[0] for call in sends], ["sendMessage", "sendMediaGroup"])
                self.assertEqual(self.photos(), [])
                method, params, files = sends[1]
                media = json.loads(params["media"])
                self.assertEqual(len(media), count)
                self.assertEqual([m["media"] for m in media],
                                 [f"attach://photo{i}" for i in range(count)])
                self.assertTrue(all(m["type"] == "photo" for m in media))
                self.assertEqual(media[0]["caption"], caption)
                self.assertTrue(all("caption" not in m for m in media[1:]))
                self.assertTrue(all("parse_mode" not in m for m in media))
                self.assertNotIn("parse_mode", params)
                self.assertEqual([f[0] for f in files], [f"photo{i}" for i in range(count)])
                self.assertEqual([f[2] for f in files],
                                 [PNG + code.encode() for code in codes])

    def test_buttons_go_on_the_text_message_before_the_album(self):
        keyboard = {"inline_keyboard": [[{"text": "Меню", "callback_data": "p:menu"}]]}
        self.assertEqual(self.reply(CODES[:3], album_caption="Список", reply_markup=keyboard), "sent")
        text, album = self.http.sends()
        self.assertEqual(text[0], "sendMessage")
        self.assertEqual(text[1]["reply_markup"], keyboard)
        self.assertNotIn("reply_markup", album[1])

    def test_album_is_one_delivered_and_one_attempted_record(self):
        self.assertEqual(self.reply(CODES[:4], album_caption="Список"), "sent")
        audit = self.audit()
        self.assertEqual(audit["status"], "sent")
        kinds = [item["kind"] for item in audit["delivered"]]
        self.assertEqual(kinds, ["text", "album"])
        album = audit["delivered"][1]
        self.assertEqual(album["photo_ids"], CODES[:4])
        self.assertEqual(len(album["message_ids"]), 4)
        self.assertEqual(len(set(album["message_ids"])), 4)
        self.assertEqual([item["kind"] for item in audit["attempted"]], ["text", "album"])
        state, outcome = self.outcome()
        self.assertEqual(state, "sent")
        self.assertEqual([r["kind"] for r in outcome["receipts"]], ["text", "album"])
        self.assertEqual(outcome["receipts"][1]["message_ids"], album["message_ids"])
        self.assertEqual(self.operator.reconciled[-1]["photos_delivered"], True)
        self.assertEqual(self.operator.reconciled[-1]["delivered_photo_ids"], CODES[:4])
        # Telegram dedup: the same update never sends a second album.
        self.assertEqual(self.adapter.process(update(self.number)), "duplicate")
        self.assertEqual(len(self.albums()), 1)

    def test_more_than_six_photos_album_of_six_and_more_line(self):
        caption = "\n".join(f"{NAMES[c]} — 250 ₽" for c in CODES[:6])
        self.assertEqual(self.reply(CODES[:8], album_caption=caption), "sent")
        (album,) = self.albums()
        media = json.loads(album[1]["media"])
        self.assertEqual(len(media), ALBUM_LIMIT)
        self.assertEqual(len(album[2]), ALBUM_LIMIT)
        self.assertTrue(media[0]["caption"].startswith(caption))
        self.assertTrue(media[0]["caption"].endswith("есть ещё: Напиток D07, Напиток D08"))
        self.assertEqual(self.photos(), [])
        self.assertEqual(self.audit()["delivered"][1]["photo_ids"], CODES[:6])

    def test_album_more_from_result_and_existing_more_line_is_not_doubled(self):
        self.assertEqual(self.reply(CODES[:2], album_caption="A — 1 ₽\nB — 2 ₽",
                                    album_more=["Какао", "Чай"]), "sent")
        caption = json.loads(self.albums()[-1][1]["media"])[0]["caption"]
        self.assertEqual(caption, "A — 1 ₽\nB — 2 ₽\nесть ещё: Какао, Чай")
        self.assertEqual(self.reply(CODES[:2], album_caption="A — 1 ₽\nесть ещё: Чай",
                                    album_more=["Чай"]), "sent")
        caption = json.loads(self.albums()[-1][1]["media"])[0]["caption"]
        self.assertEqual(caption.count("есть ещё"), 1)

    def test_album_without_caption_has_no_caption_field(self):
        self.assertEqual(self.reply(CODES[:2]), "sent")
        media = json.loads(self.albums()[-1][1]["media"])
        self.assertTrue(all("caption" not in m for m in media))

    def test_long_caption_fits_telegram_limit(self):
        lines = [f"Позиция {i} — {i * 10} ₽ ☕" + "x" * 80 for i in range(30)]
        self.assertEqual(self.reply(CODES[:8], album_caption="\n".join(lines)), "sent")
        caption = json.loads(self.albums()[-1][1]["media"])[0]["caption"]
        self.assertLessEqual(len(caption.encode("utf-16-le")) // 2, CAPTION_LIMIT)
        self.assertIn("есть ещё: Напиток D07, Напиток D08", caption)
        self.assertTrue(caption.startswith(lines[0]))

    def test_invalid_caption_fields_fail_before_any_send(self):
        for extra in ({"album_caption": 5}, {"album_more": "Чай"}, {"album_more": [1]}):
            with self.subTest(extra=extra):
                self.http.calls.clear()
                self.assertEqual(self.reply(CODES[:2], **extra), "failed")
                self.assertEqual(self.http.sends(), [])

    def test_single_photo_is_send_photo_with_caption_after_text(self):
        self.assertEqual(self.reply(CODES[:1], album_caption="Напиток D01 — 250 ₽"), "sent")
        self.assertEqual([c[0] for c in self.http.sends()], ["sendMessage", "sendPhoto"])
        params, files = self.photos()[0][1:]
        self.assertEqual(params["caption"], "Напиток D01 — 250 ₽")
        self.assertEqual(files[0][0], "photo")
        self.assertEqual(self.albums(), [])
        self.assertEqual([i["kind"] for i in self.audit()["delivered"]], ["text", "photo"])

    def test_single_photo_without_caption_keeps_former_params(self):
        self.assertEqual(self.reply(CODES[:1]), "sent")
        self.assertEqual(self.photos()[0][1], {"chat_id": 123})


class AlbumFailures(AlbumBase):
    def test_explicit_album_error_sends_one_fallback_photo_with_list(self):
        self.http.failures["sendMediaGroup"] = TelegramError("sendMediaGroup", 400, False)
        self.assertEqual(self.reply(CODES[:5]), "sent")
        self.assertEqual([c[0] for c in self.http.sends()],
                         ["sendMessage", "sendMediaGroup", "sendPhoto"])
        params, files = self.photos()[0][1:]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0][2], PNG + b"D01")
        self.assertEqual(params["caption"],
                         "Ещё: Напиток D02, Напиток D03, Напиток D04, Напиток D05")
        audit = self.audit()
        self.assertEqual(audit["status"], "sent")
        self.assertEqual(audit["reason"], ALBUM_FALLBACK_REASON)
        self.assertEqual([i["kind"] for i in audit["delivered"]], ["text", "photo"])
        self.assertEqual(self.operator.reconciled[-1]["delivered_photo_ids"], ["D01"])

    def test_explicit_album_error_fallback_uses_album_caption(self):
        self.http.failures["sendMediaGroup"] = TelegramError("sendMediaGroup", 400, False)
        self.assertEqual(self.reply(CODES[:7], album_caption="A — 1 ₽\nB — 2 ₽"), "sent")
        caption = self.photos()[0][1]["caption"]
        self.assertEqual(caption, "A — 1 ₽\nB — 2 ₽\nесть ещё: Напиток D07")
        self.assertEqual(len(self.photos()), 1)

    def test_rejected_fallback_photo_gets_the_known_notice(self):
        self.http.failures["sendMediaGroup"] = TelegramError("sendMediaGroup", 400, False)
        self.http.failures["sendPhoto"] = TelegramError("sendPhoto", 400, False)
        self.assertEqual(self.reply(CODES[:3]), "partial")
        self.assertEqual([c[0] for c in self.http.sends()],
                         ["sendMessage", "sendMediaGroup", "sendPhoto", "sendMessage"])
        self.assertIn("Фото сейчас не загрузилось", self.http.sends()[-1][1]["text"])
        self.assertEqual(self.operator.reconciled[-1]["photos_delivered"], False)

    def test_unknown_album_is_not_legalized_or_retried(self):
        self.http.failures["sendMediaGroup"] = TelegramError("sendMediaGroup", uncertain=True)
        self.assertEqual(self.reply(CODES[:4], album_caption="Список"), "uncertain")
        self.assertEqual([c[0] for c in self.http.sends()], ["sendMessage", "sendMediaGroup"])
        audit = self.audit()
        self.assertEqual(audit["status"], "uncertain")
        self.assertEqual([i["kind"] for i in audit["delivered"]], ["text"])
        state, outcome = self.outcome()
        self.assertEqual(state, "uncertain")
        self.assertEqual(outcome["reason"], "delivery_outcome_unknown_no_automatic_retry")
        self.assertEqual(self.operator.reconciled[-1]["photos_delivered"], False)
        self.assertEqual(self.operator.reconciled[-1]["delivered_photo_ids"], [])
        self.assertEqual(self.adapter.process(update(self.number)), "duplicate")
        self.assertEqual(len(self.albums()), 1)
        self.assertEqual(self.photos(), [])

    def test_invalid_or_short_album_receipt_is_unknown(self):
        for failure in ("invalid", "short"):
            with self.subTest(failure=failure):
                self.http.calls.clear()
                self.http.failures["sendMediaGroup"] = failure
                self.assertEqual(self.reply(CODES[:3]), "uncertain")
                self.assertEqual(self.photos(), [])
                self.assertEqual([i["kind"] for i in self.audit()["delivered"]], ["text"])

    def test_non_telegram_album_exception_is_unknown_without_fallback(self):
        self.http.failures["sendMediaGroup"] = OSError("socket reset")
        self.assertEqual(self.reply(CODES[:3]), "uncertain")
        self.assertEqual(self.photos(), [])

    def test_ack_follows_complete_text_and_precedes_album(self):
        self.http.failures["sendMediaGroup"] = TelegramError("sendMediaGroup", uncertain=True)
        self.assertEqual(self.reply(CODES[:3], _pending_action_id="pa-1"), "uncertain")
        self.assertEqual(self.log[-3:], ["sendMessage", "ack", "sendMediaGroup"])
        customer, pending, ack = self.operator.store.acks[-1]
        text_id = self.audit()["delivered"][0]["message_id"]
        self.assertEqual(ack, {"update_id": self.number, "message_ids": [text_id]})

    def test_no_ack_when_text_is_unknown(self):
        self.http.failures["sendMessage"] = TelegramError("sendMessage", uncertain=True)
        self.assertEqual(self.reply(CODES[:3], _pending_action_id="pa-2"), "uncertain")
        self.assertEqual(self.operator.store.acks, [])
        self.assertEqual(self.albums(), [])

    def test_transport_without_album_method_sends_one_photo_not_n(self):
        self.http.METHODS = AlbumHTTP.METHODS - {"sendMediaGroup"}
        self.assertEqual(self.reply(CODES[:4]), "sent")
        self.assertEqual([c[0] for c in self.http.sends()], ["sendMessage", "sendPhoto"])
        self.assertEqual(self.audit()["reason"], ALBUM_FALLBACK_REASON)


class DoubleSendDelivery(AlbumBase):
    """Regression cases."""

    def test_short_double_send_reply_is_delivered_like_any_text(self):
        self.assertEqual(self.reply(CODES[:2], album_caption="Список"), "sent")
        short = "Вижу, сообщение пришло дважды — ответила выше 🙂"
        self.operator.response = {"text": short, "photo_ids": [], "mode": "paradnaya_llm",
                                  "trace": {"path": "double_send"}}
        self.number += 1
        self.assertEqual(self.adapter.process(update(self.number)), "sent")
        last = self.http.sends()[-1]
        self.assertEqual(last[0], "sendMessage")
        self.assertEqual(last[1], {"chat_id": 123, "text": short})
        self.assertEqual(len(self.albums()), 1)
        audit = self.audit()
        self.assertEqual(audit["status"], "sent")
        self.assertEqual(audit["intended"]["trace"]["path"], "double_send")
        self.assertEqual([i["kind"] for i in audit["delivered"]], ["text"])
        self.assertEqual(self.operator.store.acks, [])
        self.assertEqual(self.operator.reconciled[-1]["texts"], [short])
        self.assertIsNone(self.operator.reconciled[-1]["photos_delivered"])
        self.assertEqual(self.adapter.journal.offset, self.number + 1)
        self.assertEqual(self.adapter.process(update(self.number)), "duplicate")


class AlbumHTTPTransport(unittest.TestCase):
    TOKEN = "123456:" + "A" * 35

    def client(self, payload):
        client = TelegramHTTP(self.TOKEN)
        seen = []

        def open_request(request, timeout):
            seen.append((request, timeout))
            return io.BytesIO(json.dumps(payload).encode())
        client._opener = SimpleNamespace(open=open_request)
        return client, seen

    def test_send_media_group_is_multipart_attach_upload(self):
        client, seen = self.client({"ok": True, "result": [{"message_id": 1}, {"message_id": 2}]})
        media = json.dumps([{"type": "photo", "media": "attach://photo0", "caption": "Латте — 300 ₽"},
                            {"type": "photo", "media": "attach://photo1"}], ensure_ascii=False)
        result = client.request("sendMediaGroup", {"chat_id": 123, "media": media},
                                [("photo0", "a.png", b"AAA", "image/png"),
                                 ("photo1", "b.png", b"BBB", "image/png")])
        self.assertEqual(result, [{"message_id": 1}, {"message_id": 2}])
        request, timeout = seen[0]
        self.assertTrue(request.full_url.endswith("/sendMediaGroup"))
        self.assertIn("multipart/form-data", request.get_header("Content-type"))
        self.assertIn(b'name="photo0"; filename="a.png"', request.data)
        self.assertIn(b'name="photo1"; filename="b.png"', request.data)
        self.assertIn("Латте — 300 ₽".encode(), request.data)
        self.assertGreaterEqual(timeout, 60)
        self.assertIn("sendMediaGroup", TelegramHTTP.METHODS)
        self.assertIn("sendMediaGroup", TelegramHTTP.MUTATING)

    def test_upload_keys_are_fixed_per_method(self):
        client, seen = self.client({"ok": True, "result": {}})
        bad = [("sendMediaGroup", [("photo", "a.png", b"A", "image/png")]),
               ("sendMediaGroup", [("photo0", "a.png", b"A", "image/png"),
                                   ("photo0", "b.png", b"B", "image/png")]),
               ("sendMediaGroup", [("photo10", "a.png", b"A", "image/png")]),
               ("sendMediaGroup", [("photo0", "../a.png", b"A", "image/png")]),
               ("sendPhoto", [("photo0", "a.png", b"A", "image/png")]),
               ("sendMessage", [("photo", "a.png", b"A", "image/png")])]
        for method, files in bad:
            with self.subTest(method=method, files=files):
                with self.assertRaises(ValueError):
                    client.request(method, {"chat_id": 1}, files)
        self.assertEqual(seen, [])

    def test_album_errors_are_uncertain_like_other_sends(self):
        for payload, uncertain in [({"ok": False, "error_code": 400}, False),
                                   ({"ok": False, "error_code": 500}, True),
                                   ({"ok": False}, True), ({"ok": True}, True)]:
            with self.subTest(payload=payload):
                client, _ = self.client(payload)
                with self.assertRaises(TelegramError) as caught:
                    client.request("sendMediaGroup", {"chat_id": 1, "media": "[]"})
                self.assertEqual(caught.exception.uncertain, uncertain)
                self.assertNotIn(self.TOKEN, str(caught.exception))


class Captions(unittest.TestCase):
    def test_fit_caption_limits_and_keeps_more_line(self):
        self.assertIsNone(fit_caption(None))
        self.assertIsNone(fit_caption("  \n "))
        self.assertEqual(fit_caption(" A \n\nB "), "A\nB")
        lines = ["😀" * 505, "строка", "есть ещё: Чай"]  # 1010+7+14 > 1024
        value = fit_caption("\n".join(lines))
        self.assertLessEqual(len(value.encode("utf-16-le")) // 2, CAPTION_LIMIT)
        self.assertEqual(value, "😀" * 505 + "\nесть ещё: Чай")
        value = fit_caption("я" * 2000)
        self.assertEqual(len(value), CAPTION_LIMIT)
        self.assertTrue(value.endswith("…"))
        with self.assertRaises(ValueError):
            fit_caption(5)


class RealOperatorAlbum(unittest.TestCase):
    """Real Paradnaya operator and catalog photos; album delivery and memory."""

    def test_three_drink_comparison_is_one_album(self):
        from core.paradnaya import Operator

        class Model:
            def complete(self, messages):
                return {"reply": "Сравним.", "photo_ids": ["D05", "D04", "D06"],
                        "cart_action": None, "offer": None, "notes": None}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        with patch.dict("os.environ", {"KOFE_EXPECTED_BOT_ID": "", "KOFE_EXPECTED_BOT_USERNAME": ""}):
            operator = Operator(ROOT / "data/paradnaya.json", directory / "orders.sqlite",
                                llm=Model(), staff_ids=[])
            self.addCleanup(operator.close)
            http = AlbumHTTP()
            adapter = Adapter(operator, http, directory / "telegram.sqlite", ROOT)
            self.addCleanup(adapter.journal.close)
            adapter.startup()
            self.assertEqual(adapter.process(update(1, "Сравните латте, капучино и флэт уайт")), "sent")
        sends = [c[0] for c in http.sends()]
        photo_ids = adapter.journal.audit.read(123)[-1]["intended"]["photo_ids"]
        if len(photo_ids) >= 2:
            self.assertEqual(sends.count("sendMediaGroup"), 1)
            self.assertNotIn("sendPhoto", sends)
            self.assertEqual(sends[0], "sendMessage")
            album = adapter.journal.audit.read(123)[-1]["delivered"][-1]
            self.assertEqual(album["kind"], "album")
            self.assertEqual(album["photo_ids"], photo_ids[:ALBUM_LIMIT])
        else:
            self.assertLessEqual(sends.count("sendPhoto"), 1)
            self.assertNotIn("sendMediaGroup", sends)
        self.assertEqual(operator.store.get_session(f"telegram:777:123").get("cart", []), [])


if __name__ == "__main__":
    unittest.main()
