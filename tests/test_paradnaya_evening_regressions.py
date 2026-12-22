"""Independent regressions from the 01 December evening conversation.

Actual Telegram adapter/operator, durable temporary SQLite, fake HTTP/model only.
Every turn reopens state and replays its update. No slash commands or real sends.
"""

import copy
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.paradnaya import Operator
from core.telegram import Adapter, TelegramError


ROOT = Path(__file__).resolve().parents[1]
BOT = 1234567890


class ModelReply:
    def __init__(self):
        self.reply = "Помогу выбрать напиток."
        self.photos = []
        self.action = None
        self.calls = []

    def complete(self, messages):
        self.calls.append(copy.deepcopy(messages))
        return {"reply": self.reply, "photo_ids": list(self.photos),
                "cart_action": copy.deepcopy(self.action), "notes": None, "offer": None}


class LocalHTTP:
    def __init__(self):
        self.calls = []

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params), files))
        if method == "getMe":
            return {"id": BOT, "is_bot": True, "username": "example_coffee_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method in {"sendMessage", "sendPhoto", "answerCallbackQuery"}:
            return {"message_id": len(self.calls)}
        raise AssertionError("Unexpected external operation: " + method)


class EveningRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.operator = None
        self.adapter = None
        self.chat = 110
        self.counter = 0
        self.model = ModelReply()
        self.transcript = []
        self.env = patch.dict("os.environ", {"KOFE_EXPECTED_BOT_ID": str(BOT),
                                             "KOFE_EXPECTED_BOT_USERNAME": "example_coffee_bot"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.close)
        self.new_customer()

    @property
    def customer(self):
        return f"telegram:{BOT}:{self.chat}"

    def close(self):
        if self.adapter is not None:
            self.adapter.journal.close()
            self.adapter = None
        if self.operator is not None:
            self.operator.close()
            self.operator = None

    def new_customer(self):
        self.close()
        self.chat += 1

    def reopen(self):
        self.close()
        self.operator = Operator(ROOT / "data/paradnaya.json", self.directory / "orders.sqlite",
                                 llm=self.model, staff_ids=[])
        self.http = LocalHTTP()
        self.adapter = Adapter(self.operator, self.http, self.directory / "telegram.sqlite", ROOT)
        self.adapter.startup()

    def say(self, text):
        self.assertFalse(text.startswith("/"))
        self.reopen()
        self.counter += 1
        update = {"update_id": self.counter, "message": {
            "message_id": self.counter, "chat": {"id": self.chat, "type": "private"},
            "from": {"id": self.chat, "is_bot": False}, "text": text}}
        self.assertEqual(self.adapter.process(update), "sent")
        calls = list(self.http.calls)
        reply = "\n".join(params["text"] for method, params, _ in calls if method == "sendMessage")
        photos = [Path(file[1]).stem for method, _, files in calls if method == "sendPhoto"
                  for file in files]
        before = copy.deepcopy(self.state())
        self.assertEqual(self.adapter.process(update), "duplicate")
        self.assertEqual(self.http.calls, calls)
        self.assertEqual(self.state(), before)
        self.transcript.append({"input": text, "reply": reply, "photos": photos})
        return reply, photos

    def state(self):
        return self.operator.store.get_session(self.customer)

    def cart(self):
        return self.state()["cart"]

    def orders(self):
        return self.operator.store.list_orders(self.customer)

    def select_caps(self):
        self.say("два капучино")
        self.assertEqual([(x["code"], x["quantity"]) for x in self.cart()], [("D04", 2)])
        return copy.deepcopy(self.cart())

    def test_show_without_word_photo_sends_actual_requested_attachment(self):
        for text in ["покажу флэт уайт", "Покажи флэт уайт", "Покажи  флэт уайта."]:
            with self.subTest(text=text):
                self.new_customer()
                before = self.select_caps()
                self.model.reply = "Вот фото флэт уайта."
                self.model.photos = ["D06"]
                _, photos = self.say(text)
                self.assertEqual(photos, ["D06"])
                self.assertEqual(self.cart(), before)

    def test_declined_names_select_the_requested_drink_not_old_focus(self):
        for text, code in [("Покажи фото флэт уайта", "D06"),
                           ("Покажи фото капучино", "D04"),
                           ("Покажи фото рафа", "D07"),
                           ("Покажи фото чёрного чая", "D12"),
                           ("Покажи фото зелёного чая", "D13"),
                           ("Покажи фото карамельного латте", "D08")]:
            with self.subTest(text=text):
                self.new_customer()
                before = self.select_caps()
                _, photos = self.say(text)
                self.assertEqual(photos, [code])
                self.assertEqual(self.cart(), before)

    def test_longest_cold_drink_names_are_not_short_hot_drinks(self):
        for text, code in [("Покажи фото айс-латте", "D16"),
                           ("Покажи фото айс-матча-латте", "D17"),
                           ("Покажи фото эспрессо-тоника", "D18"),
                           ("Покажи фото облепихового чая с имбирём", "D14")]:
            with self.subTest(text=text):
                self.new_customer()
                before = self.select_caps()
                _, photos = self.say(text)
                self.assertEqual(photos, [code])
                self.assertEqual(self.cart(), before)

    def test_unknown_explicit_photo_name_never_reuses_previous_drink(self):
        self.select_caps()
        before = copy.deepcopy(self.cart())
        self.model.reply = "Вот фото капучино."
        self.model.photos = ["D04"]
        reply, photos = self.say("Покажи фото бамбла")
        self.assertEqual(photos, [], "An unknown named drink must not silently become the old focus")
        self.assertNotRegex(reply.casefold(), r"вот фото|фото капучино")
        self.assertEqual(self.cart(), before)

    def test_generic_tea_photo_clarifies_instead_of_old_caps_photo(self):
        self.select_caps()
        _, photos = self.say("Покажи фото чая")
        self.assertEqual(photos, [], "Several teas exist; tea cannot mean the old cappuccino")

    def test_negative_show_does_not_send_or_add_even_if_model_claims_it(self):
        self.select_caps()
        before = copy.deepcopy(self.cart())
        self.model.reply = "Хорошо, фото не показываю."
        self.model.photos = ["D06"]
        self.model.action = {"kind": "add", "items": [{"code": "D06", "quantity": 1, "modifiers": []}]}
        for text in ["Не показывай флэт уайт", "Не надо фото флэт уайта", "Не присылай фото рафа"]:
            with self.subTest(text=text):
                _, photos = self.say(text)
                self.assertEqual(photos, [])
                self.assertEqual(self.cart(), before)
                self.assertEqual(self.orders(), [])

    def test_price_and_composition_queries_do_not_add_a_drink(self):
        self.select_caps()
        before = copy.deepcopy(self.cart())
        self.model.reply = "Флэт уайт: эспрессо и молоко, 200 мл, 300 ₽."
        self.model.action = {"kind": "add", "items": [{"code": "D06", "quantity": 1, "modifiers": []}]}
        for text in ["Какой у вас флэт уайт", "Сколько стоит флэт уайт?", "Какой состав флэт уайта?"]:
            with self.subTest(text=text):
                _, photos = self.say(text)
                # Owner now requests a photo with each specific drink consultation.
                self.assertEqual(photos, ["D06"])
                self.assertEqual(self.cart(), before)
                self.assertEqual(self.orders(), [])

    def assert_future_minutes(self, value, before, minutes):
        self.assertIsNotNone(value, "Requested time must be materialized in durable state")
        delta = (datetime.fromisoformat(value) - before).total_seconds()
        self.assertGreaterEqual(delta, minutes * 60 - 70)
        self.assertLessEqual(delta, minutes * 60 + 15)

    def test_natural_relative_pickup_times_persist_without_status_placeholder(self):
        for text, minutes in [("приду через час", 60), ("приду через 60 минут", 60),
                              ("заберу через полчаса", 30), ("заберу через полтора часа", 90)]:
            with self.subTest(text=text):
                self.new_customer()
                before_cart = self.select_caps()
                self.model.reply = "Заказ будет готов к вашему приходу."
                now = datetime.now(timezone.utc)
                reply, _ = self.say(text)
                self.assertNotIn("Оформление и актуальный статус", reply)
                self.assert_future_minutes(self.state()["requested_pickup_at"], now, minutes)
                self.assertEqual(self.cart(), before_cart)
                self.assertEqual(self.orders(), [])
                self.reopen()
                self.assert_future_minutes(self.state()["requested_pickup_at"], now, minutes)

    def test_relative_time_in_table_form_is_booking_time_not_drink_pickup(self):
        self.say("Хочу столик на двоих")
        self.assertEqual(self.state().get("booking_form", {}).get("guests"), 2)
        now = datetime.now(timezone.utc)
        reply, _ = self.say("через час")
        self.assert_future_minutes(self.state().get("booking_form", {}).get("starts_at"), now, 60)
        self.assertIsNone(self.state()["requested_pickup_at"])
        self.assertNotRegex(reply.casefold(), r"какой напиток|выберите напиток|корзина пуста")
        self.assertEqual(self.operator.store.list_bookings(self.customer), [])
        self.say("Да")
        bookings = self.operator.store.list_bookings(self.customer)
        self.assertEqual(len(bookings), 1)
        self.assertEqual(bookings[0]["guests"], 2)
        self.assertEqual(bookings[0]["status"], "pending")
        self.assert_future_minutes(bookings[0]["starts_at"], now, 60)
        self.assertEqual(self.orders(), [])

    def test_time_quantity_is_not_mistaken_for_number_of_lattes(self):
        now = datetime.now(timezone.utc)
        reply, _ = self.say("Хочу латте через два часа")
        self.assertEqual([(x["code"], x["quantity"]) for x in self.cart()], [("D05", 1)])
        self.assert_future_minutes(self.state()["requested_pickup_at"], now, 120)
        self.assertNotRegex(reply.casefold(), r"какой напиток|выберите напиток")
        self.assertEqual(self.orders(), [])

    def test_time_in_price_question_or_negative_request_does_not_change_cart_or_schedule(self):
        self.select_caps()
        self.say("Заберу через час")
        before_cart = copy.deepcopy(self.cart())
        before_pickup = self.state()["requested_pickup_at"]
        for text in ["Сколько стоит латте через два часа?", "Какой состав латте через час?",
                     "Не надо латте через полчаса", "Не приду через два часа"]:
            with self.subTest(text=text):
                self.say(text)
                self.assertEqual(self.cart(), before_cart)
                self.assertEqual(self.state()["requested_pickup_at"], before_pickup)
                self.assertEqual(self.orders(), [])

    def prepare_pending_table(self):
        self.say("Хочу столик на двоих завтра в 18:30")
        self.say("Да")
        bookings = self.operator.store.list_bookings(self.customer)
        self.assertEqual(len(bookings), 1)
        self.assertEqual(bookings[0]["status"], "pending")
        return copy.deepcopy(bookings[0])

    def test_arrival_after_registered_order_does_not_ask_for_drink_or_change_pending_order(self):
        self.select_caps()
        self.say("Оформите заказ")
        self.say("Да")
        original = copy.deepcopy(self.orders())
        self.assertEqual(len(original), 1)
        self.assertEqual(original[0]["status"], "pending")
        now = datetime.now(timezone.utc)
        reply, _ = self.say("Приду через час")
        self.assertEqual(self.orders(), original)
        self.assertEqual(self.cart(), [])
        self.assertNotRegex(reply.casefold(), r"какой напиток|выберите напиток|что приготовить|заказ принят|готов к выдаче")
        self.assertIn(f"№{original[0]['id']}", reply)
        notice = self.state().get("arrival_notice", {})
        self.assertEqual((notice.get("kind"), notice.get("id")), ("order", original[0]["id"]))
        self.assert_future_minutes(notice.get("at"), now, 60)
        self.assertIsNone(self.state()["requested_pickup_at"])

    def test_arrival_after_pending_table_does_not_create_new_booking_or_confirm_seating(self):
        original = self.prepare_pending_table()
        now = datetime.now(timezone.utc)
        reply, _ = self.say("Приду через час")
        self.assertEqual(self.operator.store.list_bookings(self.customer), [original])
        self.assertEqual(self.orders(), [])
        self.assertEqual(self.cart(), [])
        self.assertIsNone(self.state()["requested_pickup_at"])
        self.assertNotRegex(reply.casefold(), r"какой напиток|выберите напиток|место забронировано|столик подтвержд[её]н")
        self.assertIn(f"№{original['id']}", reply)
        notice = self.state().get("arrival_notice", {})
        self.assertEqual((notice.get("kind"), notice.get("id")), ("booking", original["id"]))
        self.assert_future_minutes(notice.get("at"), now, 60)

    def test_time_with_cart_and_pending_table_clarifies_target_and_preserves_other_scope(self):
        for answer in ["Напитки", "К столику"]:
            with self.subTest(answer=answer):
                self.new_customer()
                booking = self.prepare_pending_table()
                before_cart = self.select_caps()
                now = datetime.now(timezone.utc)
                reply, _ = self.say("Приду через час")
                self.assertIn("напитки", reply.casefold())
                self.assertIn("столик", reply.casefold())
                self.assertEqual(self.cart(), before_cart)
                self.assertIsNone(self.state()["requested_pickup_at"])
                self.assertEqual(self.operator.store.list_bookings(self.customer), [booking])
                self.say(answer)
                self.assertEqual(self.cart(), before_cart)
                self.assertEqual(self.operator.store.list_bookings(self.customer), [booking])
                self.assertEqual(self.orders(), [])
                if answer == "Напитки":
                    self.assert_future_minutes(self.state()["requested_pickup_at"], now, 60)
                else:
                    self.assertIsNone(self.state()["requested_pickup_at"])
                    self.assertEqual(self.state().get("arrival_notice", {}).get("kind"), "booking")

    def test_delay_notice_does_not_rewrite_preorder(self):
        self.select_caps()
        self.say("Заберу через 1 час")
        before = self.state()["requested_pickup_at"]
        reply, _ = self.say("Задержусь за заказом на 20 минут")
        self.assertEqual(self.state()["requested_pickup_at"], before)
        self.assertRegex(reply.casefold(), "осты|подогре")
        self.assertNotRegex(reply.casefold(), "готов к выдаче|заказ принят")

    def test_latte_two_syrups_checkout_cancel_survives_every_turn_restart(self):
        for text in ["Латте, пожалуйста", "Можно добавить кокосовый и карамельный сироп?", "Оформите заказ"]:
            reply, photos = self.say(text)
            self.assertEqual(photos, [])
            self.assertNotRegex(reply.casefold(), r"какой напиток|выберите напиток|корзина (?:пока )?пуста")
        self.assertEqual(self.orders(), [])
        self.assertEqual([(x["code"], x["quantity"], x["unit_price_rub"]) for x in self.cart()], [("D05", 1, 370)])
        self.assertEqual(set(self.cart()[0]["modifiers"]), {"syrup:coconut", "syrup:caramel"})
        self.say("Да, оформляйте")
        orders = self.orders()
        self.assertEqual(len(orders), 1)
        oid = orders[0]["id"]
        self.assertEqual((orders[0]["status"], orders[0]["total_rub"]), ("pending", 370))
        self.say("Да, оформляйте")
        self.assertEqual([x["id"] for x in self.orders()], [oid])
        reply, _ = self.say("Хочу отменить заказ")
        self.assertIn(f"№{oid}", reply)
        self.assertEqual(self.orders()[0]["status"], "pending")
        self.say("Да, отменить")
        self.assertEqual([(x["id"], x["status"]) for x in self.orders()], [(oid, "cancelled")])
        self.say("Да, отменить")
        self.assertEqual([(x["id"], x["status"]) for x in self.orders()], [(oid, "cancelled")])

    def test_audit_keeps_all_deterministic_turns_beyond_six_pairs(self):
        inputs = ["Латте, пожалуйста"] + ["покажи меню"] * 14
        for text in inputs:
            self.say(text)
        self.reopen()
        rows = self.adapter.journal.audit.read(self.chat)
        self.assertEqual([x["input_text"] for x in rows], inputs)
        self.assertEqual(len(rows), 15)
        self.assertTrue(all(x["input_kind"] == "message" and x["status"] == "sent" for x in rows))
        for row in rows:
            self.assertTrue(row["created_at"])
            self.assertTrue(row["intended"]["text"])
            self.assertEqual(row["intended"]["photo_ids"], [])
            self.assertEqual([x["kind"] for x in row["delivered"]], ["text"])
            self.assertEqual(row["delivered"][0]["text"], row["intended"]["text"])
            self.assertEqual(row["state_after"]["cart"][0]["code"], "D05")
        self.assertEqual(rows[0]["state_before"]["cart"], [])
        self.chat += 1
        self.assertEqual(self.adapter.journal.audit.read(self.chat), [], "Another chat cannot read this chat")

    def test_audit_photo_plan_matches_actual_photo_and_text_only_has_no_false_photo_receipt(self):
        self.select_caps()
        self.say("Покажи флэт уайт")
        row = self.adapter.journal.audit.read(self.chat)[-1]
        self.assertEqual(row["intended"]["photo_ids"], ["D06"])
        self.assertEqual([x["kind"] for x in row["attempted"]], ["text", "photo"])
        self.assertEqual([x["kind"] for x in row["delivered"]], ["text", "photo"])
        self.assertEqual(row["delivered"][1]["photo_id"], "D06")
        self.say("Сколько стоит латте? Без фото, пожалуйста.")
        row = self.adapter.journal.audit.read(self.chat)[-1]
        self.assertEqual(row["intended"]["photo_ids"], [])
        self.assertEqual([x["kind"] for x in row["attempted"]], ["text"])
        self.assertEqual([x["kind"] for x in row["delivered"]], ["text"])
        self.assertNotRegex(row["delivered"][0]["text"].casefold(), "вот фото")

    def test_audit_partial_photo_failure_is_uncertain_with_only_confirmed_text_receipt(self):
        self.select_caps()
        self.reopen()
        self.counter += 1
        update = {"update_id": self.counter, "message": {
            "message_id": self.counter, "chat": {"id": self.chat, "type": "private"},
            "from": {"id": self.chat, "is_bot": False}, "text": "Покажи фото флэт уайта"}}
        request = self.http.request

        def partial(method, params, files=None):
            if method == "sendPhoto":
                self.http.calls.append((method, copy.deepcopy(params), files))
                raise TelegramError("sendPhoto", uncertain=True)
            return request(method, params, files)

        with patch.object(self.http, "request", side_effect=partial):
            self.assertEqual(self.adapter.process(update), "uncertain")
        row = self.adapter.journal.audit.read(self.chat)[-1]
        self.assertEqual(row["status"], "uncertain")
        self.assertEqual(row["intended"]["photo_ids"], ["D06"])
        self.assertEqual([x["kind"] for x in row["attempted"]], ["text", "photo"])
        self.assertEqual([x["kind"] for x in row["delivered"]], ["text"])
        self.assertIn("no_automatic_retry", row["reason"])
        self.reopen()
        calls = list(self.http.calls)
        self.assertEqual(self.adapter.process(update), "duplicate")
        self.assertEqual(self.http.calls, calls)
        self.assertEqual(self.adapter.journal.audit.read(self.chat)[-1], row)

    def test_audit_redacts_configured_secrets_in_input_and_model_reply(self):
        secret = "fake-audit-secret-that-is-never-a-real-key"
        self.model.reply = "Получено: " + secret
        with patch.dict("os.environ", {"KOFE_LLM_API_KEY": secret}):
            self.say("Проверка " + secret)
        row = self.adapter.journal.audit.read(self.chat)[-1]
        self.assertNotIn(secret, row["input_text"])
        self.assertNotIn(secret, row["intended"]["text"])
        self.assertNotIn(secret, row["delivered"][0]["text"])
        self.assertIn("[REDACTED]", row["input_text"])

    def test_audit_process_interruption_during_photo_is_uncertain_on_reopen_and_not_retried(self):
        self.select_caps()
        self.reopen()
        self.counter += 1
        update = {"update_id": self.counter, "message": {
            "message_id": self.counter, "chat": {"id": self.chat, "type": "private"},
            "from": {"id": self.chat, "is_bot": False}, "text": "Покажи флэт уайт"}}
        request = self.http.request

        def interrupted(method, params, files=None):
            if method == "sendPhoto":
                raise KeyboardInterrupt("simulated process stop during upload")
            return request(method, params, files)

        with patch.object(self.http, "request", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.adapter.process(update)
        self.reopen()
        row = self.adapter.journal.audit.read(self.chat)[-1]
        self.assertEqual(row["status"], "uncertain")
        self.assertIn("no_automatic_retry", row["reason"])
        self.assertEqual(row["intended"]["photo_ids"], ["D06"])
        self.assertEqual([x["kind"] for x in row["attempted"]], ["text", "photo"])
        self.assertEqual([x["kind"] for x in row["delivered"]], ["text"])
        calls = list(self.http.calls)
        self.assertEqual(self.adapter.process(update), "duplicate")
        self.assertEqual(self.http.calls, calls)


if __name__ == "__main__":
    unittest.main()
