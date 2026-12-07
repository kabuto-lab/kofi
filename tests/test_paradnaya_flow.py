"""Independent acceptance probes: private inbound -> cart -> persisted order.

No model API or Telegram connection is used. Expectations were frozen before
the implementation owner corrected findings from this review.
"""

import copy
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.paradnaya import Operator
from core.telegram import Adapter


CATALOG = Path(__file__).resolve().parents[1] / "data" / "paradnaya.json"
ROOT = CATALOG.parent.parent


class FixedModel:
    def __init__(self, value):
        self.value = value

    def complete(self, messages):
        return copy.deepcopy(self.value)


class PrivateTransport:
    def __init__(self):
        self.calls = []

    def request(self, method, params, files=None):
        # A fake receipt, not an actual send or remote call.
        self.calls.append((method, copy.deepcopy(params), files))
        if method == "getMe":
            return {"id": 777, "is_bot": True, "username": "test_coffee_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method == "answerCallbackQuery":
            return True
        if method in {"sendMessage", "sendPhoto"}:
            return {"message_id": len(self.calls)}
        raise AssertionError("Unexpected fake transport method: " + method)


class ParadnayaFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.counter = 0
        self.env = patch.dict("os.environ", {"KOFE_EXPECTED_BOT_ID": "",
                                             "KOFE_EXPECTED_BOT_USERNAME": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.operator = None
        self.adapter = None
        self.restart()
        self.addCleanup(self.close)

    def close(self):
        if self.adapter is not None:
            self.adapter.journal.close()
            self.adapter = None
        if self.operator is not None:
            self.operator.close()
            self.operator = None

    def restart(self, model=False):
        self.close()
        self.operator = Operator(CATALOG, self.path / "orders.sqlite", llm=model, staff_ids=[99])
        self.transport = PrivateTransport()
        self.adapter = Adapter(self.operator, self.transport, self.path / "telegram.sqlite", ROOT)
        self.adapter.startup()

    @staticmethod
    def customer(chat_id=123):
        return f"telegram:777:{chat_id}"

    def inbound(self, text=None, data=None, chat_id=123):
        self.counter += 1
        update = {"update_id": self.counter}
        if data is not None:
            update["callback_query"] = {
                "id": "probe-" + str(self.counter), "data": data,
                "from": {"id": chat_id, "is_bot": False},
                "message": {"message_id": 10,
                            "chat": {"id": chat_id, "type": "private"},
                            "from": {"id": 777, "is_bot": True}}}
        else:
            update["message"] = {"message_id": self.counter,
                                 "chat": {"id": chat_id, "type": "private"},
                                 "from": {"id": chat_id, "is_bot": False}, "text": text}
        status = self.adapter.process(update)
        self.assertEqual(status, "sent", "Private inbound must produce a safe response")
        return next(params for method, params, _ in reversed(self.transport.calls)
                    if method == "sendMessage")

    def state(self, chat_id=123):
        return self.operator.store.get_session(self.customer(chat_id))

    def orders(self, chat_id=123):
        return self.operator.store.list_orders(self.customer(chat_id))

    @staticmethod
    def confirm_button(response):
        buttons = [button["callback_data"] for row in response["reply_markup"]["inline_keyboard"]
                   for button in row if button["callback_data"].startswith("p:confirm:")]
        if len(buttons) != 1:
            raise AssertionError("Expected one explicit confirm button")
        return buttons[0]

    def submit_simple_order(self):
        self.inbound(data="p:add:D04")
        quote = self.inbound(data="p:checkout")
        confirmation = self.confirm_button(quote)
        self.inbound(data=confirmation)
        return self.orders()[0], confirmation

    def test_customer_can_see_photo_and_submit_two_priced_drink_variants_once(self):
        self.inbound(text="/start")
        self.inbound(data="p:menu")
        self.inbound(data="p:photo:D04")
        uploads = [call for call in self.transport.calls if call[0] == "sendPhoto"]
        self.assertEqual(len(uploads), 1)
        self.assertGreater(len(uploads[0][2][0][2]), 1000)
        self.assertEqual(self.state()["cart"], [], "Looking at a photo must not order it")
        self.inbound(data="p:add:D04:oat_milk")
        self.inbound(text="/add D05 2 syrup:salted_caramel")
        quote = self.inbound(data="p:checkout")
        self.assertIn("1020 ₽", quote["text"])
        self.assertIn("подтверждения кофейней", quote["text"])
        key = self.confirm_button(quote)
        response = self.inbound(data=key)
        order = self.orders()[0]
        self.assertEqual(order["total_rub"], 1020)
        self.assertEqual(order["status"], "pending")
        self.assertIsNone(order["accepted_at"])
        self.assertIsNone(order["pickup_at"])
        self.assertIn("зарегистрирован", response["text"])
        self.assertIn("Ожидает подтверждения", response["text"])
        self.assertEqual(self.state()["cart"], [])
        self.inbound(data=key)
        self.restart()
        self.inbound(data=key)
        self.assertEqual([x["id"] for x in self.orders()], [order["id"]])

    def test_changing_basket_invalidates_old_confirmation_without_losing_new_cart(self):
        self.inbound(data="p:add:D04")
        key = self.confirm_button(self.inbound(data="p:checkout"))
        self.inbound(data="p:add:D05")
        before = self.state()["cart"]
        self.inbound(data=key)
        self.assertEqual(self.orders(), [])
        self.assertEqual(self.state()["cart"], before)

    def test_another_customer_cannot_redeem_key_or_view_order(self):
        self.inbound(data="p:add:D04")
        key = self.confirm_button(self.inbound(data="p:checkout"))
        self.inbound(data="p:add:D05", chat_id=321)
        self.inbound(data=key, chat_id=321)
        self.assertEqual(self.orders(321), [])
        self.assertEqual(self.state(321)["cart"][0]["code"], "D05")
        self.inbound(data=key)
        order = self.orders()[0]
        reply = self.inbound(data=f'p:order:{order["id"]}', chat_id=321)
        self.assertNotIn("Капучино", reply["text"])
        self.assertIn("недоступен", reply["text"])

    def test_yes_without_reviewed_order_never_submits(self):
        self.inbound(text="Да")
        self.assertEqual(self.orders(), [])
        self.inbound(data="p:add:D04")
        self.inbound(text="Да")
        self.assertEqual(self.orders(), [])
        self.assertEqual(len(self.state()["cart"]), 1)

    def test_id_shows_callers_numeric_id_without_granting_staff(self):
        reply = self.inbound(text="/ID", chat_id=321)
        self.assertIn("321", reply["text"])
        denial = self.inbound(text="/staff", chat_id=321)
        self.assertIn("не настроен", denial["text"])

    def test_plain_natural_order_can_be_built_when_model_is_unavailable(self):
        self.inbound(text="Добавьте два капучино на овсяном")
        cart = self.state()["cart"]
        self.assertEqual(len(cart), 1)
        self.assertEqual(cart[0]["quantity"], 2)
        self.assertEqual(cart[0]["unit_price_rub"], 340)

    def test_photo_request_is_consultation_and_never_adds_drink(self):
        self.inbound(text="Хочу фото капучино")
        self.assertEqual(self.state()["cart"], [])
        self.assertEqual(len([c for c in self.transport.calls if c[0] == "sendPhoto"]), 1)

    def test_price_composition_and_negated_request_never_modify_basket(self):
        for text in ["Сколько стоит капучино?", "Какой состав капучино?",
                     "Не добавляй капучино", "Не хочу латте", "Не показывай фото латте"]:
            previous=len([c for c in self.transport.calls if c[0] == "sendPhoto"])
            self.inbound(text=text)
            self.assertEqual(self.state()["cart"], [], text)
            photos=len([c for c in self.transport.calls if c[0] == "sendPhoto"])-previous
            self.assertEqual(photos,0 if text.startswith('Не ') else 1,text)
        self.assertEqual(self.orders(), [])

    def test_model_cannot_turn_composition_question_with_me_into_purchase(self):
        self.restart(FixedModel({"reply": "Состав: кофе и молоко.", "cart_action": {
            "kind": "add", "items": [{"code": "D04", "quantity": 1, "modifiers": []}]}}))
        self.inbound(text="Мне покажите состав капучино")
        self.assertEqual(self.state()["cart"], [])
        self.assertEqual(self.orders(), [])

    def test_model_cannot_write_status_or_invent_payment_and_barista_events(self):
        self.restart(FixedModel({"reply": "Оплачено, бариста готовит напиток.",
                                 "status": "ready", "order_id": 999, "cart_action": None}))
        reply = self.inbound(text="Где мой напиток?")
        self.assertNotIn("Оплачено", reply["text"])
        self.assertNotIn("бариста готовит", reply["text"])
        self.assertEqual(self.orders(), [])

    def test_photo_clause_never_becomes_an_unrequested_drink_in_mixed_message(self):
        self.inbound(text="Покажи фото латте и добавь капучино")
        codes = [line["code"] for line in self.state()["cart"]]
        self.assertNotIn("D05", codes, "Latte was requested as a photo, not an order")
        self.assertTrue(set(codes) <= {"D04"}, "Fallback may clarify, but cannot add unrelated drinks")

    def test_model_cannot_announce_ready_without_an_order_or_staff_event(self):
        self.restart(FixedModel({"reply": "Ваш напиток готов к выдаче.", "cart_action": None}))
        reply = self.inbound(text="Он уже готов?")
        self.assertNotIn("напиток готов к выдаче", reply["text"])
        self.assertEqual(self.orders(), [])

    def test_invalid_model_products_cannot_create_cart_or_order(self):
        self.restart(FixedModel({"reply": "Оформлено", "cart_action": {
            "kind": "add", "items": [{"code": "D99", "quantity": 1, "modifiers": []}]}}))
        self.inbound(text="Добавь напиток")
        self.assertEqual(self.state()["cart"], [])
        self.assertEqual(self.orders(), [])

    def test_staff_authorization_and_event_driven_statuses(self):
        order, _ = self.submit_simple_order()
        oid = order["id"]
        self.inbound(data=f"p:staff:{oid}:accepted", chat_id=321)
        self.assertEqual(self.orders()[0]["status"], "pending")
        self.inbound(data=f"p:staff:{oid}:ready", chat_id=99)
        self.assertEqual(self.orders()[0]["status"], "pending", "Staff must accept before ready")
        self.inbound(data=f"p:staff:{oid}:accepted", chat_id=99)
        accepted = self.orders()[0]
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual((datetime.fromisoformat(accepted["pickup_at"]) -
                          datetime.fromisoformat(accepted["accepted_at"])).total_seconds(), 900)
        self.inbound(data=f"p:order:{oid}")
        self.assertEqual(self.orders()[0]["status"], "accepted", "Reading must not advance status")
        self.inbound(data=f"p:staff:{oid}:preparing", chat_id=99)
        self.inbound(data=f"p:staff:{oid}:ready", chat_id=99)
        reply = self.inbound(data=f"p:order:{oid}")
        self.assertIn("Готов к выдаче", reply["text"])
        self.inbound(data=f"p:staff:{oid}:issued", chat_id=99)
        self.inbound(data=f"p:staff:{oid}:accepted", chat_id=99)
        self.assertEqual(self.orders()[0]["status"], "issued")


if __name__ == "__main__":
    unittest.main()
