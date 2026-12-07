"""Regressions from the independent audit of 02.12.2026 (E1, E2, E3, E10, E11, E13, E16, E18).

Real Adapter/Operator, temporary SQLite, local fake Telegram HTTP and a scripted fake model.
"""
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from core.orders import OrderConflict, OrderStore
from core.paradnaya import Operator
from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_time import pickup_time
from core.telegram import Adapter, TelegramError

ROOT = Path(__file__).resolve().parents[1]
BOT = 9061642584
CHAT = 411
CUSTOMER = f"telegram:{BOT}:{CHAT}"


class FakeHTTP:
    def __init__(self):
        self.calls = []
        self.reject_photo = False

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params)))
        if method == "getMe":
            return {"id": BOT, "is_bot": True, "username": "synth_intel_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method == "sendPhoto" and self.reject_photo:
            raise TelegramError("sendPhoto", 400)
        return {"message_id": len(self.calls)}


class ScriptedModel:
    def __init__(self):
        self.reply = None

    def complete(self, messages):
        return copy.deepcopy(self.reply or {"reply": "Хорошо."})


def model(reply, *items, offer=None):
    action = {"kind": "add", "items": [{"code": c, "quantity": q, "modifiers": []} for c, q in items]} if items else None
    return {"reply": reply, "photo_ids": [], "cart_action": action, "offer": offer, "notes": None}


class AuditFixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.update_id = 0
        self.http = FakeHTTP()
        self.model = ScriptedModel()
        env = patch.dict("os.environ", {"KOFE_EXPECTED_BOT_ID": str(BOT),
                                        "KOFE_EXPECTED_BOT_USERNAME": "synth_intel_bot"})
        env.start()
        self.addCleanup(env.stop)
        self.operator = self.adapter = None
        self.addCleanup(self.close)

    def close(self):
        if self.adapter:
            self.adapter.journal.close()
        if self.operator:
            self.operator.close()
        self.adapter = self.operator = None

    def reset_case(self):
        # Close this subcase before replacing its paths and cleanup callbacks.
        self.close()
        self.doCleanups()
        self.setUp()

    def reopen(self, llm):
        self.close()
        self.operator = Operator(ROOT / "data/paradnaya.json", self.dir / "orders.sqlite", llm=llm, staff_ids=[])
        self.adapter = Adapter(self.operator, self.http, self.dir / "telegram.sqlite3", ROOT)
        self.adapter.startup()

    def say(self, text, llm=False, reply=None):
        self.model.reply = reply
        self.reopen(self.model if llm else False)
        self.update_id += 1
        update = {"update_id": self.update_id, "message": {
            "message_id": self.update_id, "chat": {"id": CHAT, "type": "private"},
            "from": {"id": CHAT, "is_bot": False}, "text": text}}
        start = len(self.http.calls)
        status = self.adapter.process(update)
        self.reopen(False)
        self.assertEqual(self.adapter.process(copy.deepcopy(update)), "duplicate")
        texts = [p["text"] for m, p in self.http.calls[start:] if m == "sendMessage"]
        return status, "\n".join(texts)

    def cart(self):
        return [(x["code"], x["quantity"]) for x in self.operator.store.get_session(CUSTOMER)["cart"]]

    def orders(self):
        return [(o["id"], o["status"]) for o in self.operator.store.list_orders(CUSTOMER)]

    # E1: a model claim is never sent without the matching cart change.
    def test_reference_follow_ups_apply_the_shown_or_last_drink(self):
        self.say("Какой у вас флэт уайт?")
        _, text = self.say("Давайте его", llm=True, reply=model("Добавила флэт уайт.", ("D06", 1)))
        self.assertEqual(self.cart(), [("D06", 1)])
        _, text = self.say("Ещё один", llm=True, reply=model("Добавила ещё один.", ("D06", 1)))
        self.assertEqual(self.cart(), [("D06", 2)])

    def test_unapplied_model_purchase_becomes_explicit_offer(self):
        # the positive clause "хочу капучино" is an explicit choice (acceptance C05);
        # the negated clause no longer vetoes it. The model's own claim is still never shown.
        _, text = self.say("Не хочу латте, хочу капучино", llm=True, reply=model("Добавила капучино.", ("D04", 1)))
        self.assertEqual(self.cart(), [("D04", 1)])
        self.assertNotIn("Добавила", text)
        self.say("Да")
        self.assertEqual(self.cart(), [("D04", 1)])
        # An unclear model purchase still becomes an explicit priced question.
        _, text = self.say("Что-нибудь молочное", llm=True, reply=model("Добавила латте.", ("D05", 1)))
        self.assertNotIn("Добавила", text)
        self.assertIn("Добавить в корзину?", text)
        self.assertEqual(self.cart(), [("D04", 1)])

    def test_reference_after_several_cards_never_uses_stale_focus(self):
        self.say("Какой у вас флэт уайт?")
        self.say("Чем латте отличается от капучино?")
        _, text = self.say("Давайте его", llm=True, reply=model("Добавила флэт уайт.", ("D06", 1)))
        self.assertEqual(self.cart(), [])
        self.assertIn("Какой из показанных напитков", text)
        self.assertIsNone(self.operator.store.get_session(CUSTOMER).get('offer'))
        self.say("Да")
        self.assertEqual(self.cart(), [])

    def test_claim_without_any_valid_action_is_replaced_by_actual_cart(self):
        _, text = self.say("Хочу что-нибудь", llm=True, reply=model("Добавила вам латте в корзину."))
        self.assertEqual(self.cart(), [])
        self.assertNotIn("Добавила", text)
        self.assertIn("Корзина пока пуста", text)

    def test_question_never_lets_a_model_purchase_through(self):
        self.say("Латте, пожалуйста")
        _, text = self.say("А что ещё есть?", llm=True, reply=model("Добавила ещё латте.", ("D05", 1)))
        self.assertEqual(self.cart(), [("D05", 1)])
        self.assertNotIn("Добавила", text)

    def test_negated_drink_is_not_added_without_model(self):
        self.say("Мне латте не нужен")
        self.assertEqual(self.cart(), [])

    # E10: a model offer is kept even when the basket already has a drink.
    def test_offer_with_non_empty_cart(self):
        self.say("Латте, пожалуйста")
        self.say("Хочу что-нибудь с карамелью", llm=True,
                 reply=model("Есть карамельный латте. Добавить?", offer={"code": "D08", "quantity": 1, "modifiers": []}))
        self.say("Да")
        self.assertEqual(self.cart(), [("D05", 1), ("D08", 1)])

    def test_model_offer_phrased_with_basket_is_not_treated_as_claim(self):
        self.say("Хочу что-нибудь с карамелью", llm=True,
                 reply=model("Есть карамельный латте. Добавить в корзину?", offer={"code": "D08", "quantity": 1, "modifiers": []}))
        self.say("Ок")
        self.assertEqual(self.cart(), [("D08", 1)])

    # E2/E13: natural consent and refusal of the reviewed order.
    def test_natural_consent_registers_exactly_one_order(self):
        for phrase in ["Да, оформляйте, пожалуйста", "Ок", "Да, всё верно", "Хорошо", "Отправляйте"]:
            with self.subTest(phrase=phrase):
                self.reset_case()
                self.say("Латте, пожалуйста")
                self.say("Оформите заказ")
                _, text = self.say(phrase)
                self.assertEqual(self.orders(), [(1, "pending")])
                self.assertIn("зарегистрирован", text)

    def test_refusal_or_cancel_word_at_checkout_never_registers(self):
        for phrase in ["Не оформляйте пока", "Нет", "Да, отмените"]:
            with self.subTest(phrase=phrase):
                self.reset_case()
                self.say("Латте, пожалуйста")
                self.say("Оформите заказ")
                _, text = self.say(phrase)
                self.assertEqual(self.orders(), [])
                self.assertIn("не отправляю", text)
                self.say("Да")
                self.assertEqual(self.orders(), [])
                self.assertEqual(self.cart(), [("D05", 1)])

    # E3/E2: cancellation phrasing.
    def test_cancel_my_order_and_natural_confirmation(self):
        for request, confirm in [("Отмените мой заказ", "Да, отмените, пожалуйста"),
                                 ("Отмените, пожалуйста, заказ", "Да, отменяйте")]:
            with self.subTest(request=request):
                self.reset_case()
                self.say("Латте, пожалуйста")
                self.say("Оформите заказ")
                self.say("Да")
                _, text = self.say(request)
                self.assertIn("Отменить весь заказ №1?", text)
                self.say(confirm)
                self.assertEqual(self.orders(), [(1, "cancelled")])

    def test_refusing_cancellation_keeps_order(self):
        self.say("Латте, пожалуйста")
        self.say("Оформите заказ")
        self.say("Да")
        _, text = self.say("Не отменяйте заказ")
        self.assertNotIn("Отменить весь заказ", text)
        self.say("Хочу отменить заказ")
        _, text = self.say("Нет, не отменяйте")
        self.assertIn("не отменяю", text)
        self.say("Да")
        self.assertEqual(self.orders(), [(1, "pending")])

    # E11: a past requested pickup time is never registered.
    def test_order_word_at_cancel_prompt_never_cancels(self):
        self.say("Латте, пожалуйста")
        self.say("Оформите заказ")
        self.say("Да")
        self.say("Хочу отменить заказ")
        _, text = self.say("Да, оформляйте, пожалуйста")
        self.assertEqual(self.orders(), [(1, "pending")])
        self.assertIn("Действие не выполнено", text)
        self.say("Нет")
        self.say("Да")
        self.assertEqual(self.orders(), [(1, "pending")])

    def test_explicit_cancellation_object_never_registers_order(self):
        self.say("Латте, пожалуйста")
        self.say("Оформите заказ")
        self.say("Подтверждаю отмену")
        self.assertEqual(self.orders(), [])
        self.say("Да")
        self.assertEqual(self.orders(), [])

    def test_explicit_order_object_never_confirms_cancellation(self):
        self.say("Латте, пожалуйста")
        self.say("Оформите заказ")
        self.say("Да")
        self.say("Хочу отменить заказ")
        self.say("Подтверждаю заказ")
        self.assertEqual(self.orders(), [(1, "pending")])

    def test_explicit_order_target_never_confirms_table_booking(self):
        self.say("Забронируйте столик завтра в 18:30 на 2")
        self.say("Подтверждаю заказ")
        self.assertEqual(self.operator.store.list_bookings(CUSTOMER), [])
        self.assertEqual(self.orders(), [])

    def test_cancel_word_at_offer_never_adds_drink(self):
        self.say("Хочу что-нибудь", llm=True,
                 reply=model("Есть латте. Добавить?", offer={"code": "D05", "quantity": 1, "modifiers": []}))
        _, text = self.say("Да, отмените")
        self.assertEqual(self.cart(), [])
        self.assertIn("Действие не выполнено", text)
        self.say("Нет")
        self.say("Да")
        self.assertEqual(self.cart(), [])

    def test_order_word_at_booking_cancel_prompt_never_cancels(self):
        self.say("Забронируйте столик завтра в 18:30 на 2")
        self.say("Да")
        self.say("Отмените заявку на столик")
        _, text = self.say("Да, оформляйте, пожалуйста")
        bookings = self.operator.store.list_bookings(CUSTOMER)
        self.assertEqual([(b['id'], b['status']) for b in bookings], [(1, 'pending')])
        self.assertIn("Действие не выполнено", text)

    def test_expired_pickup_time_blocks_confirmation(self):
        self.say("Латте, пожалуйста")
        self.say("Заберу через час")
        self.say("Оформите заказ")
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        with patch.object(OrderStore, "_now", return_value=later.isoformat(timespec="seconds")), \
                patch("core.paradnaya.datetime") as clock:
            clock.now.return_value = later
            clock.fromisoformat = datetime.fromisoformat
            _, text = self.say("Да")
        self.assertEqual(self.orders(), [])
        self.assertIn("уже прошло", text)
        self.assertIsNone(self.operator.store.get_session(CUSTOMER)["requested_pickup_at"])

    def test_store_rejects_past_pickup_even_for_a_valid_quote(self):
        store = OrderStore(self.dir / "direct.sqlite")
        self.addCleanup(store.close)
        line = ParadnayaCatalog(ROOT / "data/paradnaya.json").price_line("D05")
        state = store.save_session("a", {"cart": [line], "requested_pickup_at": "2026-12-01T10:00:00+00:00"})
        key = store.prepare_confirmation("a", state["version"], state["cart"], 310)
        with patch.object(OrderStore, "_now", return_value="2026-12-01T10:30:00+00:00"):
            with self.assertRaises(OrderConflict):
                store.create_order("a", key, state["version"], state["cart"], 310)

    def test_ambiguous_hour_means_nearest_future(self):
        zone = ZoneInfo("Europe/Moscow")
        evening = datetime(2026, 12, 2, 20, 30, tzinfo=zone)
        self.assertEqual(pickup_time("Заберу в 9", now=evening), "2026-12-02T21:00+03:00")
        self.assertEqual(pickup_time("Заберу в 9 утра", now=evening), "2026-12-03T09:00+03:00")
        self.assertEqual(pickup_time("Заберу завтра в 9", now=evening), "2026-12-03T09:00+03:00")
        self.assertEqual(pickup_time("Заберу в 9 вечера", now=datetime(2026, 12, 2, 8, 0, tzinfo=zone)), "2026-12-02T21:00+03:00")
        self.assertEqual(pickup_time("Заберу в 9", now=datetime(2026, 12, 2, 8, 0, tzinfo=zone)), "2026-12-02T09:00+03:00")

    # E16: an explicit photo rejection is reported to the customer and journaled as partial.
    def test_rejected_photo_sends_notice_and_is_partial(self):
        self.http.reject_photo = True
        status, text = self.say("Какой у вас флэт уайт?")
        self.assertEqual(status, "partial")
        self.assertIn("Фото сейчас не загрузилось", text)
        row = self.adapter.journal.audit.read(CHAT)[-1]
        self.assertEqual(row["status"], "partial")
        self.assertEqual([x["kind"] for x in row["delivered"]], ["text", "text"])

    def test_journal_records_handler_and_effects(self):
        self.say("Какой у вас флэт уайт?")
        self.say("Давайте его", llm=True, reply=model("Добавила.", ("D06", 1)))
        row = self.adapter.journal.audit.read(CHAT)[-1]
        # a reference to the single shown drink is resolved without the model (C11),
        # so the journal records the deterministic handler and its real effect.
        self.assertEqual(row["intended"]["trace"]["path"], "dialogue")
        self.assertIn("cart:add", row["intended"]["trace"]["effects"])
        self.say("Хочу что-нибудь молочное", llm=True, reply=model("Добавила.", ("D05", 1)))
        row = self.adapter.journal.audit.read(CHAT)[-1]
        self.assertEqual(row["intended"]["trace"]["path"], "conversation")
        self.assertEqual(row["intended"]["trace"]["model_action"], {"kind": "add", "codes": ["D05"]})

    # E18: the model context no longer contradicts table requests, payment and cancellation.
    def test_catalogue_facts_match_owner_decisions(self):
        catalog = ParadnayaCatalog(ROOT / "data/paradnaya.json")
        context = json.dumps(catalog.snapshot("Можно забронировать столик?"), ensure_ascii=False)
        self.assertNotIn("бронирования столиков нет", context)
        self.assertIn("наличными или банковской картой", catalog.data["policy"]["payment"])
        self.assertIn("5 минут", catalog.data["policy"]["changes"])


if __name__ == "__main__":
    unittest.main()
