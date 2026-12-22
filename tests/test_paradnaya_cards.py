"""Independent acceptance for drink cards requested after the evening audit.

Actual adapter/operator and temporary durable SQLite, fake model and HTTP only.
Customer messages are plain text; every turn reopens state and tests dedup.
"""

import copy
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from core.paradnaya import Operator
from core.telegram import Adapter


ROOT = Path(__file__).resolve().parents[1]
BOT = 1234567890


class RecommendationModel:
    def __init__(self):
        self.reply = "Помогу выбрать напиток."
        self.photos = []
        self.action = None

    def complete(self, messages):
        return {"reply": self.reply, "photo_ids": list(self.photos),
                "cart_action": copy.deepcopy(self.action), "offer": None, "notes": None}


class CardHTTP:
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
        raise AssertionError("Unexpected operation: " + method)


class DrinkCards(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.operator = None
        self.adapter = None
        self.model = RecommendationModel()
        self.counter = 0
        self.chat = 110
        self.transcript = []
        self.env = patch.dict("os.environ", {"KOFE_EXPECTED_BOT_ID": str(BOT),
                                             "KOFE_EXPECTED_BOT_USERNAME": "example_coffee_bot"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.temp.cleanup)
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
        self.http = CardHTTP()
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
        state = copy.deepcopy(self.state())
        audit = self.adapter.journal.audit.read(self.chat)[-1]
        self.assertEqual(audit["input_text"], text)
        self.assertEqual(audit["status"], "sent")
        self.assertEqual(audit["intended"]["text"], reply)
        self.assertEqual(audit["intended"]["photo_ids"], photos)
        self.assertEqual([x["photo_id"] for x in audit["delivered"] if x["kind"] == "photo"], photos)
        self.assertEqual("\n".join(x["text"] for x in audit["delivered"] if x["kind"] == "text"), reply)
        self.assertEqual([(x["code"], x["quantity"], x["unit_price_rub"])
                          for x in audit["state_after"]["cart"]],
                         [(x["code"], x["quantity"], x["unit_price_rub"]) for x in state["cart"]])
        self.assertEqual(self.adapter.process(update), "duplicate")
        self.assertEqual(self.http.calls, calls)
        self.assertEqual(self.state(), state)
        self.transcript.append({"input": text, "reply": reply, "photos": photos, "audit": audit})
        return reply, photos

    def state(self):
        return self.operator.store.get_session(self.customer)

    def cart(self):
        return self.state()["cart"]

    def orders(self):
        return self.operator.store.list_orders(self.customer)

    def assert_card(self, text, code):
        item = self.operator.catalog.items[code]
        self.assertIn(item["name"].casefold(), text.casefold())
        self.assertRegex(text.casefold(), r"(?<!\d)" + str(item["volume_ml"]) + r"\s*мл\b")
        self.assertRegex(text.casefold(), r"(?<!\d)" + str(item["base_price_rub"]) + r"\s*(?:₽|руб|р\b)")

    def test_explicit_drink_consultation_contains_grounded_card_and_photo_without_cart_change(self):
        for phrase, code in [("Какой у вас флэт уайт", "D06"),
                             ("Расскажите о латте", "D05"),
                             ("Сколько стоит капучино?", "D04"),
                             ("Какой состав рафа?", "D07")]:
            with self.subTest(phrase=phrase):
                self.new_customer()
                reply, photos = self.say(phrase)
                self.assertEqual(photos, [code])
                self.assert_card(reply, code)
                self.assertEqual(self.cart(), [])
                self.assertEqual(self.orders(), [])

    def test_want_to_know_is_consultation_not_a_purchase_even_with_model_add_action(self):
        self.model.action = {"kind": "add", "items": [{"code": "D05", "quantity": 1, "modifiers": []}]}
        for phrase, code in [("Хочу узнать о латте", "D05"),
                             ("Хочу информацию о flat white", "D06")]:
            with self.subTest(phrase=phrase):
                self.new_customer()
                reply, photos = self.say(phrase)
                self.assertEqual(photos, [code])
                self.assert_card(reply, code)
                self.assertEqual(self.cart(), [])
                self.assertEqual(self.orders(), [])

    def test_explicit_show_photo_contains_name_volume_and_price(self):
        for phrase, code in [("Покажи флэт уайта", "D06"),
                             ("Покажи фото карамельного латте", "D08"),
                             ("Покажи айс-матча-латте", "D17")]:
            with self.subTest(phrase=phrase):
                self.new_customer()
                reply, photos = self.say(phrase)
                self.assertEqual(photos, [code])
                self.assert_card(reply, code)
                self.assertEqual(self.cart(), [])

    def test_english_drink_names_resolve_to_correct_catalog_cards(self):
        for phrase, code in [("Расскажите про flat white", "D06"),
                             ("Сколько стоит latte?", "D05"),
                             ("Покажи фото flat white", "D06")]:
            with self.subTest(phrase=phrase):
                self.new_customer()
                reply, photos = self.say(phrase)
                self.assertEqual(photos, [code])
                self.assert_card(reply, code)
                self.assertEqual(self.cart(), [])

    def test_three_known_drinks_comparison_has_matching_cards_and_at_most_three_photos(self):
        reply, photos = self.say("Сравните латте, капучино и флэт уайт")
        self.assertEqual(photos, ["D05", "D04", "D06"])
        self.assertLessEqual(len(photos), 3)
        for code in photos:
            self.assert_card(reply, code)
        self.assertEqual(self.cart(), [])
        self.assertEqual(self.orders(), [])

    def test_model_recommendation_is_grounded_and_wrong_price_or_photo_is_not_published(self):
        self.model.reply = "Рекомендую латте за 9999 ₽."
        self.model.photos = ["D06"]
        reply, photos = self.say("Посоветуйте мягкий молочный напиток")
        self.assertEqual(photos, ["D05"])
        self.assert_card(reply, "D05")
        self.assertNotIn("9999", reply)
        self.assertEqual(self.cart(), [])
        self.assertEqual(self.orders(), [])

    def test_model_three_recommendations_have_the_same_named_drinks_and_photos(self):
        self.model.reply = "Можно выбрать латте, флэт уайт или ванильный раф."
        self.model.photos = ["D04"]
        reply, photos = self.say("Какие молочные напитки посоветуете?")
        self.assertEqual(photos, ["D05", "D06", "D07"])
        self.assertLessEqual(len(photos), 3)
        for code in photos:
            self.assert_card(reply, code)
        self.assertEqual(self.cart(), [])

    def test_unknown_named_photo_does_not_fall_back_to_previously_selected_drink(self):
        self.say("Хочу капучино")
        before = copy.deepcopy(self.cart())
        self.model.reply = "Вот фото капучино."
        self.model.photos = ["D04"]
        reply, photos = self.say("Покажи фото бамбла")
        self.assertEqual(photos, [])
        self.assertNotRegex(reply.casefold(), r"вот фото|фото капучино")
        self.assertEqual(self.cart(), before)

    def test_unknown_named_consultation_does_not_describe_or_show_old_focus(self):
        self.say("Хочу капучино")
        before = copy.deepcopy(self.cart())
        self.model.reply = "Уточните, какой напиток из меню вы имели в виду."
        reply, photos = self.say("Расскажите о бамбле")
        self.assertEqual(photos, [])
        self.assertNotIn("капучино", reply.casefold())
        self.assertEqual(self.cart(), before)

    def test_explicit_no_photo_is_respected_for_specific_drink_consultation(self):
        for phrase, code in [("Расскажите о латте, только без фото", "D05"),
                             ("Не присылай картинку, сколько стоит флэт уайт?", "D06"),
                             ("Какой состав рафа? Без фотографий, пожалуйста", "D07")]:
            with self.subTest(phrase=phrase):
                self.new_customer()
                reply, photos = self.say(phrase)
                self.assertEqual(photos, [])
                self.assert_card(reply, code)
                self.assertEqual(self.cart(), [])

    def test_explicit_no_photo_is_respected_for_model_recommendation(self):
        self.model.reply = "Рекомендую латте за 9999 ₽."
        self.model.photos = ["D05"]
        for phrase in ["Посоветуйте мягкий напиток, без фото",
                       "Не присылай картинку, посоветуй мягкий напиток"]:
            with self.subTest(phrase=phrase):
                self.new_customer()
                reply, photos = self.say(phrase)
                self.assertEqual(photos, [])
                self.assert_card(reply, "D05")
                self.assertNotIn("9999", reply)
                self.assertEqual(self.cart(), [])

    def test_cart_checkout_status_and_thanks_do_not_gain_photos_merely_for_drink_mentions(self):
        self.model.reply = "Пожалуйста! Рады, что латте понравился."
        self.model.photos = ["D05"]
        for text in ["Хочу латте", "Покажи корзину с латте", "Оформите заказ латте", "Да",
                     "Как там мой заказ с латте?", "Спасибо, латте был вкусный"]:
            with self.subTest(text=text):
                _, photos = self.say(text)
                self.assertEqual(photos, [])
        self.assertEqual(len(self.orders()), 1)
        self.assertEqual(self.orders()[0]["status"], "pending")
        self.assertEqual(self.orders()[0]["total_rub"], 310)
        self.assertEqual(self.cart(), [])

    def test_purchase_syrups_checkout_and_cancel_stay_actionable_without_automatic_cards(self):
        card, photos = self.say("Какой у вас флэт уайт")
        self.assert_card(card, "D06")
        self.assertEqual(photos, ["D06"])
        self.assertEqual(self.cart(), [])
        for text in ["Латте, пожалуйста", "Можно добавить кокосовый и карамельный сироп?",
                     "Заберу через час", "Оформите заказ"]:
            reply, photos = self.say(text)
            self.assertEqual(photos, [])
            self.assertNotRegex(reply.casefold(), r"какой напиток|выберите напиток|корзина (?:пока )?пуста")
        self.assertEqual(self.orders(), [])
        self.assertEqual([(x["code"], x["quantity"], x["unit_price_rub"]) for x in self.cart()], [("D05", 1, 370)])
        scheduled = self.state()["requested_pickup_at"]
        self.assertIsNotNone(scheduled)
        self.say("Да, оформляйте")
        original = copy.deepcopy(self.orders())
        self.assertEqual(len(original), 1)
        self.assertEqual((original[0]["status"], original[0]["total_rub"]), ("pending", 370))
        self.assertEqual(original[0]["requested_pickup_at"], scheduled)
        audit = self.adapter.journal.audit.read(self.chat)[-1]
        self.assertEqual(audit["state_after"]["last_order_status"], "pending")
        self.say("Хочу отменить заказ")
        self.assertEqual(self.orders(), original)
        self.say("Да, отменить")
        self.assertEqual([(x["id"], x["status"]) for x in self.orders()], [(original[0]["id"], "cancelled")])
        audit = self.adapter.journal.audit.read(self.chat)[-1]
        self.assertEqual(audit["state_after"]["last_order_status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
