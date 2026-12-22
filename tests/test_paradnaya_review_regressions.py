"""Fresh review regressions: natural turns, temporary state, no external calls."""
import copy
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from core.paradnaya import Operator


ROOT = Path(__file__).resolve().parents[1]


class Model:
    def complete(self, messages):
        return {"reply": "Добавила ещё один латте.", "photo_ids": [],
                "cart_action": {"kind": "add", "items": [
                    {"code": "D05", "quantity": 1, "modifiers": []}]}}


class DialogueReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.op = Operator(ROOT / "data/paradnaya.json", Path(self.tmp.name) / "orders.sqlite",
                           staff_ids=[])
        self.op.llm = None
        self.addCleanup(self.op.close)
        self.customer = "review"

    def say(self, text):
        return self.op.handle(self.customer, text)

    def state(self):
        return self.op.store.get_session(self.customer)

    def cart(self):
        return [(x["code"], x["quantity"], x["modifiers"]) for x in self.state()["cart"]]

    def order(self):
        self.say("Возьму латте")
        self.say("Оформите заказ")
        self.say("Да")
        return self.op.store.list_orders(self.customer)[0]

    def booking(self):
        self.say("Забронируйте столик завтра в 18:30 на 2")
        self.say("Да")
        return self.op.store.list_bookings(self.customer)[0]

    def test_purchase_verb_applies_to_conjoined_drinks(self):
        self.say("Хочу два латте и три капучино")
        self.assertEqual(self.cart(), [("D05", 2, []), ("D04", 3, [])])

    def test_quantity_words_share_the_full_catalogue_quantity_range(self):
        for word, count in (("шесть", 6), ("двадцать", 20)):
            with self.subTest(word=word):
                self.say("Очистить корзину")
                self.say("Хочу " + word + " латте")
                self.assertEqual(self.cart(), [("D05", count, [])])

    def test_spoken_minutes_never_become_cup_count(self):
        self.say("Хочу латте через двадцать минут")
        self.assertEqual(self.cart(), [("D05", 1, [])])

    def test_conjunction_inside_syrups_stays_with_its_drink(self):
        self.say("Хочу латте с кокосом и карамелью и капучино")
        self.assertEqual(self.cart(), [("D05", 1, ["syrup:caramel", "syrup:coconut"]),
                                       ("D04", 1, [])])

    def test_compound_unknown_syrup_does_not_add_plain_drinks(self):
        result = self.say("Хочу латте и капучино с сиропом")
        self.assertEqual(self.cart(), [])
        self.assertIn("сироп", result["text"])
        self.assertIn("?", result["text"])

    def test_compound_unknown_flavour_cannot_hide_beside_known_flavour(self):
        for flavours in ("кокосовым и клубничным", "клубничным и кокосовым"):
            with self.subTest(flavours=flavours):
                self.say("Хочу латте с " + flavours + " сиропом и капучино")
                self.assertEqual(self.cart(), [])

    def test_comparison_and_preferences_never_purchase_drinks(self):
        for text in ("Хочу сравнить латте и капучино", "Хочу понять разницу между латте и капучино",
                     "Мне нравятся латте и капучино"):
            with self.subTest(text=text):
                self.say(text)
                self.assertEqual(self.cart(), [])

    def test_distinct_show_and_price_clauses_are_not_purchases(self):
        result = self.say("Хочу латте, покажи капучино и раф")
        self.assertEqual(self.cart(), [("D05", 1, [])])
        self.assertEqual(result["photo_ids"], ["D04", "D07"])

    def test_postfix_refusal_never_inherits_purchase_intent(self):
        for text in ("Хочу латте, а капучино не надо", "Хочу латте и капучино не добавляй",
                     "Хочу латте. Капучино не надо"):
            with self.subTest(text=text):
                self.say("Очистить корзину")
                self.say(text)
                self.assertEqual(self.cart(), [("D05", 1, [])])

    def test_invalid_replacement_preserves_cart(self):
        self.say("Возьму латте")
        before = copy.deepcopy(self.state()["cart"])
        self.say("Не латте, а эспрессо на овсяном молоке")
        self.assertEqual(self.state()["cart"], before)

    def test_replacement_that_overflows_same_recipe_preserves_cart(self):
        self.say("Возьму 20 латте")
        self.say("Возьму 20 капучино")
        before = copy.deepcopy(self.state()["cart"])
        # one line may hold the whole order, 40 cups, so the merged replacement is legal now; the overflow is
        # the 41st cup.
        self.say("Не латте, а капучино")
        self.assertEqual(self.cart(), [("D04", 40, [])])
        before = copy.deepcopy(self.state()["cart"])
        self.say("Возьму ещё капучино")
        self.assertEqual(self.state()["cart"], before)

    def test_shown_modified_recipe_is_preserved_by_take_this(self):
        self.say("Возьму латте")
        self.say("Добавьте кокосовый и карамельный сироп")
        self.say("Расскажите о латте")
        self.say("Беру такой")
        self.assertEqual(self.cart(), [("D05", 2, ["syrup:caramel", "syrup:coconut"])])

    def test_model_repeat_keeps_the_selected_recipe(self):
        self.op.llm = Model()
        self.say("Возьму латте")
        self.say("Добавьте кокосовый и карамельный сироп")
        self.say("Ещё один")
        self.assertEqual(self.cart(), [("D05", 2, ["syrup:caramel", "syrup:coconut"])])

    def test_product_flavour_is_not_an_extra_syrup(self):
        self.say("Хочу карамельный латте")
        self.assertEqual(self.cart(), [("D08", 1, [])])

    def test_empty_checkout_never_recovers_cleared_or_removed_drinks(self):
        for clear in ("Очистить корзину", "/remove 1"):
            with self.subTest(clear=clear):
                self.say("Возьму латте")
                self.say(clear)
                result = self.say("Оформите заказ")
                self.assertEqual(self.cart(), [])
                self.assertIn("пуста", result["text"])

    def test_model_action_turn_is_in_history_exactly_once(self):
        self.op.llm = Model()
        self.say("Возьму латте")
        result = self.say("Ещё один")
        history = self.state()["history"]
        self.assertEqual([x["content"] for x in history if x["role"] == "user"],
                         ["Возьму латте", "Ещё один"])
        # the code cart block is stored as one label line.
        self.assertEqual(history[-1]["content"], result["text"].split("\n")[0] + "\n[показана сводка: 2 напитка, 620 ₽]")
        self.assertIn("Итого: 620 ₽.", result["text"])

    def test_recount_cannot_exceed_global_cart_limit(self):
        for msg in ("Возьму 20 латте", "Возьму 15 капучино", "Возьму эспрессо"):
            self.say(msg)
        before = copy.deepcopy(self.state()["cart"])
        self.say("Мне 10")
        self.assertEqual(self.state()["cart"], before)

    def test_numeric_order_choice_opens_cancel_confirmation_only(self):
        self.order()
        second = self.order()
        self.say("Хочу отменить заказ")
        result = self.say(str(second["id"]))
        self.assertIn(f'Отменить весь заказ №{second["id"]}', result["text"])
        self.assertTrue(all(x["status"] == "pending" for x in self.op.store.list_orders(self.customer)))
        self.say("Да, отмените")
        self.assertEqual(self.op.store.get_order(self.customer, second["id"])["status"], "cancelled")

    def test_numeric_booking_choice_opens_cancel_confirmation_only(self):
        self.booking()
        second = self.booking()
        self.say("Хочу отменить заявку на столик")
        result = self.say(str(second["id"]))
        self.assertIn(f'Отменить заявку на столик №{second["id"]}', result["text"])
        self.say("Да, отмените")
        self.assertEqual(self.op.store.get_booking(self.customer, second["id"])["status"], "cancelled")

    def test_refused_order_quote_cannot_be_submitted_by_old_button(self):
        self.say("Возьму латте")
        result = self.say("Оформите заказ")
        button = result["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.say("Нет, не оформляйте")
        self.op.handle_callback(self.customer, button)
        self.assertEqual(self.op.store.list_orders(self.customer), [])
        self.assertEqual(self.cart(), [("D05", 1, [])])
        self.say("Оформите заказ")
        self.say("Да")
        self.assertEqual(len(self.op.store.list_orders(self.customer)), 1)

    def test_refused_booking_quote_cannot_be_submitted_by_old_button(self):
        result = self.say("Забронируйте столик завтра в 18:30 на 2")
        button = result["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.say("Нет, не бронируйте")
        self.op.handle_callback(self.customer, button)
        self.assertEqual(self.op.store.list_bookings(self.customer), [])
        self.booking()
        self.assertEqual(len(self.op.store.list_bookings(self.customer)), 1)

    def test_refused_order_cancellation_cannot_be_replayed_by_old_button(self):
        order = self.order()
        result = self.say("Хочу отменить заказ")
        button = result["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.say("Нет, не отменяйте")
        self.op.handle_callback(self.customer, button)
        self.assertEqual(self.op.store.get_order(self.customer, order["id"])["status"], "pending")
        self.say("Хочу отменить заказ")
        self.say("Да, отмените")
        self.assertEqual(self.op.store.get_order(self.customer, order["id"])["status"], "cancelled")

    def test_refused_booking_cancellation_cannot_be_replayed_by_old_button(self):
        booking = self.booking()
        result = self.say("Хочу отменить заявку на столик")
        button = result["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.say("Нет, не отменяйте")
        self.op.handle_callback(self.customer, button)
        self.assertEqual(self.op.store.get_booking(self.customer, booking["id"])["status"], "pending")
        self.say("Хочу отменить заявку на столик")
        self.say("Да, отмените")
        self.assertEqual(self.op.store.get_booking(self.customer, booking["id"])["status"], "cancelled")

    def test_booking_date_correction_keeps_clock_and_invalidates_old_quote(self):
        result = self.say("Забронируйте столик завтра в 18:30 на 2")
        old_button = result["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        target = datetime.now(ZoneInfo("Europe/Moscow")) + timedelta(days=3)
        self.say("Нет, лучше " + target.strftime("%d.%m.%Y"))
        self.op.handle_callback(self.customer, old_button)
        self.assertEqual(self.op.store.list_bookings(self.customer), [])
        # A stale click interrupts text consent, so review the corrected request again.
        self.say("На " + target.strftime("%d.%m.%Y") + " в 18:30")
        self.say("Да")
        booking = self.op.store.list_bookings(self.customer)[0]
        when = datetime.fromisoformat(booking["starts_at"]).astimezone(ZoneInfo("Europe/Moscow"))
        self.assertEqual((when.date(), when.hour, when.minute), (target.date(), 18, 30))
