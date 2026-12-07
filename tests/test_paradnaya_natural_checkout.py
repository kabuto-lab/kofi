"""Owner acceptance: ordinary text only, across real adapter and durable SQLite.

Every turn reopens the operator/journal and is replayed with the same Telegram
update ID. No slash command or callback is used by these customer journeys.
"""

import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.paradnaya import Operator
from core.telegram import Adapter


ROOT = Path(__file__).resolve().parents[1]
BOT = 9061642584
CHAT = 111
CUSTOMER = f"telegram:{BOT}:{CHAT}"


class LocalTelegram:
    def __init__(self):
        self.calls = []

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params), files))
        if method == "getMe":
            return {"id": BOT, "is_bot": True, "username": "synth_intel_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method == "sendMessage":
            return {"message_id": len(self.calls)}
        raise AssertionError("This text-only journey must not invoke " + method)


class NaturalCheckout(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.counter = 0
        self.transcript = []
        self.operator = None
        self.adapter = None
        self.environment = patch.dict("os.environ", {"KOFE_EXPECTED_BOT_ID": str(BOT),
                                                     "KOFE_EXPECTED_BOT_USERNAME": "synth_intel_bot"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.addCleanup(self.close)

    def close(self):
        if self.adapter is not None:
            self.adapter.journal.close()
            self.adapter = None
        if self.operator is not None:
            self.operator.close()
            self.operator = None

    def reopen(self):
        self.close()
        self.operator = Operator(ROOT / "data/paradnaya.json", self.directory / "orders.sqlite",
                                 llm=False, staff_ids=[])
        self.transport = LocalTelegram()
        self.adapter = Adapter(self.operator, self.transport, self.directory / "telegram.sqlite", ROOT)
        self.adapter.startup()

    def say(self, text):
        self.assertFalse(text.startswith("/"), "The customer journey must use ordinary language")
        self.reopen()
        self.counter += 1
        value = {"update_id": self.counter, "message": {
            "message_id": self.counter,
            "chat": {"id": CHAT, "type": "private"},
            "from": {"id": CHAT, "is_bot": False}, "text": text}}
        self.assertEqual(self.adapter.process(value), "sent")
        sends = [p for method, p, _ in self.transport.calls if method == "sendMessage"]
        self.assertTrue(sends, "Every ordinary message needs a user-visible reply")
        response = "\n".join(p["text"] for p in sends)
        state = copy.deepcopy(self.operator.store.get_session(CUSTOMER))
        orders = copy.deepcopy(self.operator.store.list_orders(CUSTOMER))
        count = len(self.transport.calls)
        self.assertEqual(self.adapter.process(value), "duplicate")
        self.assertEqual(len(self.transport.calls), count, "A replayed update must not send again")
        self.assertEqual(self.operator.store.get_session(CUSTOMER), state)
        self.assertEqual(self.operator.store.list_orders(CUSTOMER), orders)
        self.transcript.append({"customer": text, "reply": response})
        return response

    def cart(self):
        return self.operator.store.get_session(CUSTOMER)["cart"]

    def orders(self):
        return self.operator.store.list_orders(CUSTOMER)

    def no_repeated_selection_or_empty_cart(self, text):
        self.assertNotRegex(text.lower(), r"какой напиток|выберите напиток|что приготовим|сначала выберите|назовите напиток|корзина (?:пока )?пуста")
        self.assertNotRegex(text.lower(), r"/(?:add|cart|checkout|menu)|нажмите|на кнопк")

    def one_latte_with_two_syrups(self):
        cart = self.cart()
        self.assertEqual(len(cart), 1)
        self.assertEqual(cart[0]["code"], "D05")
        self.assertEqual(cart[0]["quantity"], 1)
        self.assertEqual(set(cart[0]["modifiers"]), {"syrup:coconut", "syrup:caramel"})
        self.assertEqual(cart[0]["unit_price_rub"], 370)

    def complete_journey(self, phrases):
        select, syrups, checkout, confirm, cancel, cancel_confirm = phrases
        first = self.say(select)
        self.no_repeated_selection_or_empty_cart(first)
        self.assertEqual(self.orders(), [])
        modified = self.say(syrups)
        self.no_repeated_selection_or_empty_cart(modified)
        self.one_latte_with_two_syrups()
        self.assertIn("370 ₽", modified)
        self.assertEqual(self.orders(), [])
        quote = self.say(checkout)
        self.no_repeated_selection_or_empty_cart(quote)
        self.one_latte_with_two_syrups()
        self.assertIn("370 ₽", quote)
        self.assertEqual(self.orders(), [], "Checkout is a review, not confirmation")
        receipt = self.say(confirm)
        orders = self.orders()
        self.assertEqual(len(orders), 1)
        oid = orders[0]["id"]
        self.assertEqual(orders[0]["status"], "pending")
        self.assertEqual(orders[0]["total_rub"], 370)
        self.assertIn(f"№{oid}", receipt)
        self.assertNotIn("{{", receipt)
        self.say(confirm)  # A new update repeating the confirmation must not make order two.
        self.assertEqual([x["id"] for x in self.orders()], [oid])
        cancel_quote = self.say(cancel)
        self.assertIn(f"№{oid}", cancel_quote)
        self.assertEqual(self.orders()[0]["status"], "pending", "Cancel request still needs consent")
        cancelled = self.say(cancel_confirm)
        self.assertIn(f"№{oid}", cancelled)
        self.assertEqual(self.orders()[0]["status"], "cancelled")
        self.assertEqual([x["id"] for x in self.orders()], [oid])
        self.say(cancel_confirm)
        self.assertEqual([x["id"] for x in self.orders()], [oid])
        self.assertEqual(self.orders()[0]["status"], "cancelled")

    def test_direct_ordinary_text_checkout_and_cancel(self):
        self.complete_journey(["Хочу латте", "Добавьте кокосовый и карамельный сироп", "Оформите заказ",
                               "Да", "Отмените заказ", "Да"])

    def test_short_ordinary_text_checkout_and_cancel(self):
        self.complete_journey(["Тогда латте", "Добавь два сиропа: кокос и карамель", "Оформляем",
                               "Все верно", "Отмените заказ", "Подтверждаю отмену"])

    def test_polite_ordinary_text_checkout_and_cancel(self):
        self.complete_journey(["Латте, пожалуйста", "Можно добавить кокосовый и карамельный сироп?", "Давайте оформим",
                               "Да, оформляйте", "Хочу отменить его", "Да, отменить"])

    def test_terse_ordinary_text_checkout_and_cancel(self):
        self.complete_journey(["Латте", "Сиропы: кокос и карамель", "Оформить",
                               "Да", "Отменить заказ", "Да"])

    def test_syrup_price_and_availability_questions_do_not_mutate_selected_drink(self):
        self.say("Латте, пожалуйста")
        before = copy.deepcopy(self.cart())
        self.assertEqual(before[0]["unit_price_rub"], 310)
        for question in ["Сколько стоят кокосовый и карамельный сиропы?",
                         "Есть ли кокосовый и карамельный сиропы?",
                         "Можно ли добавить сироп?"]:
            self.say(question)
            self.assertEqual(self.cart(), before, question)
            self.assertEqual(self.orders(), [])
        self.say("Можно добавить кокосовый и карамельный сироп?")
        self.one_latte_with_two_syrups()
        self.assertEqual(self.orders(), [])


if __name__ == "__main__":
    unittest.main()
