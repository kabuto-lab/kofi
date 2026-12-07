"""Independent regressions from the owner's actual conversation screenshots.

Public dialogue behavior is the oracle; no pending-selection field names or
implementation-specific state are asserted. All model responses are local fakes.
"""

import copy
from datetime import datetime, timedelta
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from core.paradnaya import Operator


ROOT = Path(__file__).resolve().parents[1]
CUSTOMER = "telegram:9061642584:111"


class RepeatingModel:
    def __init__(self, value):
        self.value = value

    def complete(self, messages):
        return copy.deepcopy(self.value)


class ScreenshotRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = Path(self.tmp.name) / "state.sqlite"
        self.operator = None
        self.restart()
        self.addCleanup(self.close)

    def close(self):
        if self.operator is not None:
            self.operator.close()
            self.operator = None

    def restart(self, model=False):
        self.close()
        self.operator = Operator(ROOT / "data/paradnaya.json", self.state_path,
                                 llm=model, staff_ids=[900])

    def say(self, text):
        return self.operator.handle(CUSTOMER, text)

    def cart(self):
        return self.operator.store.get_session(CUSTOMER)["cart"]

    def orders(self):
        return self.operator.store.list_orders(CUSTOMER)

    def no_global_navigation(self, result):
        callbacks = [button.get("callback_data")
                     for row in result.get("reply_markup", {}).get("inline_keyboard", [])
                     for button in row]
        self.assertFalse(set(callbacks) & {"p:menu", "p:cart", "p:orders", "p:info"},
                         "Ordinary answers must not append the global navigation panel")

    def select_two_syrup_latte(self):
        self.say("Тогда латте")
        self.say("Добавьте кокосовый и карамельный сироп")
        return self.say("Оформите заказ")

    @staticmethod
    def confirmation_button(result):
        values = [button["callback_data"]
                  for row in result.get("reply_markup", {}).get("inline_keyboard", [])
                  for button in row if button.get("callback_data", "").startswith("p:confirm:")]
        if len(values) != 1:
            raise AssertionError("A reviewed order needs one explicit confirmation action")
        return values[0]

    def test_future_cold_coffee_question_answers_reheating_not_order_status(self):
        result = self.say("А если кофе остынет пока дойду до вас?")
        self.assertRegex(result["text"].lower(), r"подогре")
        self.assertNotRegex(result["text"].lower(), r"актуальный статус|мои[хм]? заказ|оформление.*корзин")
        self.assertEqual(self.orders(), [])
        self.no_global_navigation(result)

    def test_twenty_minute_lateness_preserves_order_and_offers_help_without_new_portion(self):
        self.operator.handle_callback(CUSTOMER, "p:add:D04")
        quote = self.operator.handle_callback(CUSTOMER, "p:checkout")
        self.operator.handle_callback(CUSTOMER, self.confirmation_button(quote))
        before = self.orders()
        result = self.say("Я опоздаю на 20 минут")
        self.assertRegex(result["text"].lower(), r"опоз|задерж|подогре|бариста")
        self.assertNotRegex(result["text"].lower(), r"приготовим новую|сделаем новую|бесплатн\w* новую порц")
        after = self.orders()
        self.assertEqual([x["id"] for x in after], [x["id"] for x in before])
        self.assertEqual(after[0]["status"], before[0]["status"])
        self.no_global_navigation(result)

    def test_straws_are_available_and_not_reported_as_unknown(self):
        result = self.say("А трубочки у вас есть?")
        self.assertRegex(result["text"].lower(), r"трубоч")
        self.assertRegex(result["text"].lower(), r"есть|можно|предостав|полож|дадим")
        self.assertNotRegex(result["text"].lower(), r"не знаю|не подтверж|неизвест|уточн")
        self.assertEqual(self.cart(), [])
        self.no_global_navigation(result)

    def test_selected_latte_and_two_syrups_reach_reviewed_370_ruble_order(self):
        quote = self.select_two_syrup_latte()
        self.assertNotIn("пуста", quote["text"].lower())
        self.assertIn("370 ₽", quote["text"])
        self.assertNotRegex(quote["text"].lower(), r"какой напиток|выберите напиток|что приготовим")
        lines = self.cart()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["code"], "D05")
        self.assertEqual(lines[0]["quantity"], 1)
        self.assertEqual(set(lines[0]["modifiers"]), {"syrup:coconut", "syrup:caramel"})
        self.assertEqual(lines[0]["unit_price_rub"], 370)
        self.confirmation_button(quote)
        self.assertEqual(self.orders(), [], "Reviewing the quote is not order confirmation")

    def test_explicit_confirmation_creates_real_numbered_pending_order_once_after_restart(self):
        quote = self.select_two_syrup_latte()
        key = self.confirmation_button(quote)
        result = self.say("Да")
        self.assertRegex(result["text"], r"Заказ №\d+")
        self.assertNotRegex(result["text"], r"\{\{|номер\}\}|№\s*номер")
        orders = self.orders()
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["status"], "pending")
        self.assertEqual(orders[0]["total_rub"], 370)
        oid = orders[0]["id"]
        self.restart()
        result = self.operator.handle_callback(CUSTOMER, key)
        self.assertIn(f"№{oid}", result["text"])
        self.assertEqual([x["id"] for x in self.orders()], [oid])

    def test_where_is_cart_returns_real_cart_or_actual_command_not_invented_icon(self):
        self.operator.handle_callback(CUSTOMER, "p:add:D04")
        result = self.say("Где найти корзину?")
        text = result["text"]
        self.assertTrue(("Капучино" in text and "280 ₽" in text) or "/cart" in text,
                        "Show the stored basket or give the actual command")
        self.assertNotRegex(text.lower(), r"иконк|значок|правом.*углу|левом.*углу|справа внизу")
        self.no_global_navigation(result)

    def test_selected_drink_survives_price_and_generic_photo_questions(self):
        self.say("Тогда латте")
        price = self.say("Сколько стоит?")
        self.assertIn("310 ₽", price["text"])
        before = copy.deepcopy(self.cart())
        photo = self.say("Можно фото?")
        self.assertEqual(photo["photo_ids"], ["D05"])
        self.assertIn("фото", photo["text"].lower())
        self.assertEqual(self.cart(), before, "A photo request must not add another selected drink")
        self.no_global_navigation(photo)

    def test_explicit_photo_overrides_prior_selection_and_never_uses_generic_photo(self):
        self.say("Тогда латте")
        before = copy.deepcopy(self.cart())
        result = self.say("Покажите фото капучино")
        self.assertEqual(result["photo_ids"], ["D04"])
        self.assertEqual(self.cart(), before)
        self.no_global_navigation(result)

    def test_fake_model_cannot_add_an_unrequested_product(self):
        self.restart(RepeatingModel({"reply": "Добавила капучино, всё оплачено.", "cart_action": {
            "kind": "add", "items": [{"code": "D04", "quantity": 1, "modifiers": []}]}}))
        result = self.say("Сколько стоит латте?")
        self.assertEqual(self.cart(), [])
        self.assertEqual(self.orders(), [])
        self.assertNotRegex(result["text"].lower(), r"добавила капучино|все оплачено")
        self.assertIn("310 ₽", result["text"], "Reject unsafe effect while retaining the useful known price")
        self.no_global_navigation(result)

    def test_known_reheat_question_stays_helpful_despite_fake_status_promise(self):
        self.restart(RepeatingModel({"reply": "Заказ №999 готов к выдаче и оплачен.", "cart_action": None}))
        result = self.say("А если кофе остынет пока дойду до вас?")
        self.assertRegex(result["text"].lower(), r"подогре")
        self.assertNotRegex(result["text"].lower(), r"№999|оплачен|готов к выдаче|актуальный статус")
        self.assertEqual(self.cart(), [])
        self.assertEqual(self.orders(), [])
        self.no_global_navigation(result)

    def test_owner_confirmed_cash_and_card_payment_onsite(self):
        result = self.say("Можно оплатить наличными или картой?")
        self.assertRegex(result["text"].lower(), r"наличн")
        self.assertRegex(result["text"].lower(), r"карт")
        self.assertRegex(result["text"].lower(), r"на месте|в кофейне|при получении")
        self.assertNotRegex(result["text"].lower(), r"уточн|не подтверж|неизвест")
        self.no_global_navigation(result)

    def test_drink_preorder_keeps_requested_time_through_real_order_confirmation(self):
        self.say("Тогда латте")
        self.say("Хочу забрать завтра в 18:30")
        quote = self.say("Оформите заказ")
        self.assertIn("18:30", quote["text"])
        self.assertIn("310 ₽", quote["text"])
        self.confirmation_button(quote)
        result = self.say("Да")
        self.assertRegex(result["text"], r"Заказ №\d+")
        self.assertIn("18:30", result["text"])
        order = self.orders()[0]
        self.assertEqual(order["status"], "pending")
        requested = datetime.fromisoformat(order["requested_pickup_at"]).astimezone(ZoneInfo("Europe/Moscow"))
        self.assertEqual(requested.strftime("%H:%M"), "18:30")
        self.assertEqual(requested.date(), datetime.now(ZoneInfo("Europe/Moscow")).date() + timedelta(days=1))

    def test_table_command_collects_only_one_missing_detail_per_turn(self):
        start = self.say("/book_table")
        self.assertRegex(start["text"].lower(), r"сколько|гостей|человек")
        self.assertNotRegex(start["text"].lower(), r"какое время|какую дату|когда прийд|когда прид")
        second = self.say("2")
        self.assertRegex(second["text"].lower(), r"когда|дат|врем")
        quote = self.say("Завтра в 18:30")
        self.assertIn("18:30", quote["text"])
        self.assertRegex(quote["text"], r"\b2\b")
        callbacks = [b["callback_data"] for row in quote.get("reply_markup", {}).get("inline_keyboard", []) for b in row]
        self.assertEqual(len([x for x in callbacks if x.startswith("p:bookconfirm:")]), 1)
        self.assertEqual(self.operator.store.list_bookings(CUSTOMER), [])

    def test_natural_table_request_is_scoped_pending_and_idempotent_after_restart(self):
        quote = self.say("Забронируйте столик завтра в 18:30 на 2")
        callbacks = [b["callback_data"] for row in quote.get("reply_markup", {}).get("inline_keyboard", []) for b in row]
        confirms = [x for x in callbacks if x.startswith("p:bookconfirm:")]
        self.assertEqual(len(confirms), 1)
        self.assertIn("18:30", quote["text"])
        key = confirms[0]
        self.operator.handle_callback("telegram:9061642584:222", key)
        self.assertEqual(self.operator.store.list_bookings("telegram:9061642584:222"), [])
        result = self.operator.handle_callback(CUSTOMER, key)
        self.assertRegex(result["text"], r"№\d+")
        bookings = self.operator.store.list_bookings(CUSTOMER)
        self.assertEqual(len(bookings), 1)
        self.assertEqual(bookings[0]["status"], "pending")
        starts = datetime.fromisoformat(bookings[0]["starts_at"]).astimezone(ZoneInfo("Europe/Moscow"))
        self.assertEqual(starts.strftime("%H:%M"), "18:30")
        self.assertEqual(starts.date(), datetime.now(ZoneInfo("Europe/Moscow")).date() + timedelta(days=1))
        bid = bookings[0]["id"]
        self.restart()
        result = self.operator.handle_callback(CUSTOMER, key)
        self.assertIn(f"№{bid}", result["text"])
        self.assertEqual([x["id"] for x in self.operator.store.list_bookings(CUSTOMER)], [bid])

    def test_cancel_requires_explicit_owner_scoped_confirmation_and_replays_once(self):
        self.operator.handle_callback(CUSTOMER, "p:add:D04")
        quote = self.operator.handle_callback(CUSTOMER, "p:checkout")
        self.operator.handle_callback(CUSTOMER, self.confirmation_button(quote))
        oid = self.orders()[0]["id"]
        cancel_quote = self.say("/cancel")
        callbacks = [b["callback_data"] for row in cancel_quote.get("reply_markup", {}).get("inline_keyboard", []) for b in row]
        confirms = [x for x in callbacks if x.startswith("p:cancel:")]
        self.assertEqual(len(confirms), 1)
        self.assertEqual(self.orders()[0]["status"], "pending", "Asking to cancel is not confirmation")
        key = confirms[0]
        self.operator.handle_callback("telegram:9061642584:222", key)
        self.assertEqual(self.orders()[0]["status"], "pending")
        self.operator.handle_callback(CUSTOMER, key)
        self.assertEqual(self.orders()[0]["status"], "cancelled")
        self.restart()
        self.operator.handle_callback(CUSTOMER, key)
        self.assertEqual([x["id"] for x in self.orders()], [oid])
        self.assertEqual(self.orders()[0]["status"], "cancelled")

    def test_ai_style_toggle_keeps_direct_answers_honest_in_both_modes(self):
        for mode in ["on", "off"]:
            self.say("/hide_ai " + mode)
            if mode == "on":
                opening = self.say("/start")
                self.assertNotRegex(opening["text"].lower(), r"\bбот\b|искусствен|цифров|\bии\b|автомат")
            result = self.say("Вы бот?")
            self.assertRegex(result["text"].lower(), r"бот|автомат|цифров|искусствен|нейро|программ")
            self.assertNotRegex(result["text"].lower(), r"я человек|живой человек|не бот|обычный сотрудник")

    def test_booking_cancellation_is_owner_scoped_explicit_and_idempotent(self):
        quote = self.say("Забронируйте столик завтра в 18:30 на 2")
        keys = [b["callback_data"] for row in quote["reply_markup"]["inline_keyboard"] for b in row
                if b["callback_data"].startswith("p:bookconfirm:")]
        self.assertEqual(len(keys), 1)
        self.operator.handle_callback(CUSTOMER, keys[0])
        bid = self.operator.store.list_bookings(CUSTOMER)[0]["id"]
        quote = self.say("Отмените заявку на столик")
        keys = [b["callback_data"] for row in quote["reply_markup"]["inline_keyboard"] for b in row
                if b["callback_data"].startswith("p:bookcancel:")]
        self.assertEqual(len(keys), 1)
        self.assertEqual(self.operator.store.list_bookings(CUSTOMER)[0]["status"], "pending")
        self.operator.handle_callback("telegram:9061642584:222", keys[0])
        self.assertEqual(self.operator.store.list_bookings(CUSTOMER)[0]["status"], "pending")
        self.operator.handle_callback(CUSTOMER, keys[0])
        self.assertEqual(self.operator.store.list_bookings(CUSTOMER)[0]["status"], "cancelled")
        self.restart()
        self.operator.handle_callback(CUSTOMER, keys[0])
        bookings = self.operator.store.list_bookings(CUSTOMER)
        self.assertEqual([x["id"] for x in bookings], [bid])
        self.assertEqual(bookings[0]["status"], "cancelled")

    def test_only_staff_can_view_and_accept_table_request_queue(self):
        quote = self.say("Забронируйте столик завтра в 18:30 на 2")
        key = next(b["callback_data"] for row in quote["reply_markup"]["inline_keyboard"] for b in row
                   if b["callback_data"].startswith("p:bookconfirm:"))
        self.operator.handle_callback(CUSTOMER, key)
        bid = self.operator.store.list_bookings(CUSTOMER)[0]["id"]
        denied = self.operator.handle("telegram:9061642584:222", "/staff")
        self.assertNotIn("Заявки на столик:", denied["text"])
        self.assertNotIn("p:staffbookingview:", str(denied.get("reply_markup", {})))
        staff = self.operator.handle("telegram:9061642584:900", "/staff")
        self.assertIn("Заявки на столик:", staff["text"])
        self.assertIn(f"p:staffbookingview:{bid}", str(staff.get("reply_markup", {})))
        self.operator.handle_callback("telegram:9061642584:222", f"p:staffbooking:{bid}:accepted")
        self.assertEqual(self.operator.store.list_bookings(CUSTOMER)[0]["status"], "pending")
        self.operator.handle_callback("telegram:9061642584:900", f"p:staffbooking:{bid}:accepted")
        self.assertEqual(self.operator.store.list_bookings(CUSTOMER)[0]["status"], "accepted")

    def test_direct_creation_phrase_reaches_real_quote_instead_of_empty_cart(self):
        quote = self.say("Оформите латте")
        self.assertIn("310 ₽", quote["text"])
        self.assertEqual(self.cart()[0]["code"], "D05")
        self.confirmation_button(quote)
        self.assertEqual(self.orders(), [])
        self.say("Да")
        self.assertEqual(len(self.orders()), 1)
        self.assertEqual(self.orders()[0]["status"], "pending")

    def test_booking_day_and_bare_clock_time_are_combined_without_losing_tomorrow(self):
        self.say("/book_table")
        self.say("2")
        day = self.say("Завтра")
        self.assertRegex(day["text"].lower(), r"врем|когда|дат")
        quote = self.say("18:30")
        self.assertIn("18:30", quote["text"])
        key = next(b["callback_data"] for row in quote["reply_markup"]["inline_keyboard"] for b in row
                   if b["callback_data"].startswith("p:bookconfirm:"))
        self.operator.handle_callback(CUSTOMER, key)
        starts = datetime.fromisoformat(self.operator.store.list_bookings(CUSTOMER)[0]["starts_at"]).astimezone(ZoneInfo("Europe/Moscow"))
        self.assertEqual(starts.strftime("%H:%M"), "18:30")
        self.assertEqual(starts.date(), datetime.now(ZoneInfo("Europe/Moscow")).date() + timedelta(days=1))

    def test_customer_cancel_confirmation_rechecks_first_five_minutes(self):
        with patch("core.orders.OrderStore._now", return_value="2026-12-01T10:00:00+00:00"):
            self.operator.handle_callback(CUSTOMER, "p:add:D04")
            quote = self.operator.handle_callback(CUSTOMER, "p:checkout")
            self.operator.handle_callback(CUSTOMER, self.confirmation_button(quote))
        with patch("core.orders.OrderStore._now", return_value="2026-12-01T10:04:59+00:00"):
            quote = self.say("/cancel")
            key = next(b["callback_data"] for row in quote["reply_markup"]["inline_keyboard"] for b in row
                       if b["callback_data"].startswith("p:cancel:"))
        with patch("core.orders.OrderStore._now", return_value="2026-12-01T10:05:01+00:00"):
            result = self.operator.handle_callback(CUSTOMER, key)
        self.assertEqual(self.orders()[0]["status"], "pending")
        self.assertRegex(result["text"].lower(), r"5 минут|пять минут|истек")

    def test_past_purchase_feedback_must_not_add_another_drink(self):
        self.say("Спасибо, латте был вкусный")
        self.assertEqual(self.cart(), [])
        self.assertEqual(self.orders(), [])

    def test_yes_cannot_add_a_different_drink_than_the_model_offer_displayed(self):
        self.restart(RepeatingModel({"reply": "Предлагаю латте 350 мл за 310 ₽. Добавить один?",
                                     "cart_action": None,
                                     "offer": {"code": "D04", "quantity": 1, "modifiers": []}}))
        self.say("Посоветуйте молочный кофе")
        self.say("Да")
        self.assertNotIn("D04", [line["code"] for line in self.cart()],
                         "Consent to displayed latte cannot add cappuccino")
        self.assertEqual(self.orders(), [])

    def test_consistent_concrete_model_offer_remains_useful_on_yes(self):
        self.restart(RepeatingModel({"reply": "Предлагаю латте 350 мл за 310 ₽. Добавить один?",
                                     "cart_action": None,
                                     "offer": {"code": "D05", "quantity": 1, "modifiers": []}}))
        self.say("Посоветуйте молочный кофе")
        self.assertEqual(self.cart(), [], "Offering is not consent")
        result = self.say("Да")
        self.assertEqual(len(self.cart()), 1)
        self.assertEqual(self.cart()[0]["code"], "D05")
        self.assertEqual(self.cart()[0]["quantity"], 1)
        self.assertIn("310 ₽", result["text"])
        self.assertEqual(self.orders(), [])


if __name__ == "__main__":
    unittest.main()
