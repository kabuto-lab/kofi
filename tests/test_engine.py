import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import patch

from core.catalog import Catalog
from core.engine import Operator
from core.provider import ProviderError

ROOT = Path(__file__).resolve().parents[1]


class FakeModel:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.messages = []

    def complete(self, messages):
        self.messages.append(messages)
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.catalog = Catalog(ROOT / "data/catalog.json")
        self.operators = []

    def tearDown(self):
        for operator in self.operators:
            operator.close()
        self.temp.cleanup()

    def operator(self, model):
        op = Operator(ROOT / "data/catalog.json", Path(self.temp.name) / "state.db", llm=model)
        self.operators.append(op)
        return op

    def test_branch_is_preserved_until_named_alternative_accepted(self):
        model = FakeModel([
            {"reply": "Кофе выбрали", "proposed_branch_id": "kofe01"},
            {"reply": "Посмотрим «Рыжий плед»?", "proposed_branch_id": "kofe05", "offer": {"kind": "branch", "branch_id": "kofe05"}},
            {"reply": "Выбрали «Рыжий плед»", "proposed_branch_id": "kofe05"},
        ])
        op = self.operator(model)
        self.assertEqual(op.handle("a", "Тихое утро")['branch_id'], "kofe01")
        self.assertEqual(op.handle("a", "А если здесь нет круассана?")['branch_id'], "kofe01")
        self.assertEqual(op.handle("a", "да")['branch_id'], "kofe05")

    def test_photos_need_request_and_stay_in_selected_branch(self):
        model = FakeModel([
            {"reply": "Привет", "photo_ids": ["interior-daylight"]},
            {"reply": "Пример", "photo_ids": ["breakfast-croissant", "interior-daylight", "../../secret", "interior-daylight"]},
        ])
        op = self.operator(model)
        self.assertEqual(op.handle("a", "Тихое утро")["photo_ids"], [])
        self.assertEqual(op.handle("a", "покажи фото")["photo_ids"], ["interior-daylight"])

    def test_history_survives_restart_and_isolated_by_session(self):
        first = self.operator(FakeModel([{"reply": "Выбрали утро"}]))
        first.handle("a", "Тихое утро")
        first.close()
        self.operators.remove(first)
        second = self.operator(FakeModel([{"reply": "Адрес"}, {"reply": "Привет"}]))
        self.assertEqual(second.handle("a", "А адрес?")["branch_id"], "kofe01")
        self.assertIsNone(second.handle("b", "Привет")["branch_id"])

    def test_provider_failure_still_answers_schedule_and_does_not_fake_llm(self):
        op = self.operator(FakeModel([ProviderError("temporary")]))
        result = op.handle("a", "Часы работы Тихое утро?")
        self.assertEqual(result["mode"], "catalog_fallback")
        self.assertIn("Пн:", result["text"])
        self.assertNotIn("не знаю", result["text"])

    def test_overnight_hours_before_and_at_closing(self):
        tz = ZoneInfo("Europe/Moscow")
        self.assertTrue(self.catalog.open_at("kofe06", datetime(2026, 11, 21, 0, 59, tzinfo=tz)))
        self.assertFalse(self.catalog.open_at("kofe06", datetime(2026, 11, 21, 1, 0, tzinfo=tz)))

    def test_draft_totals_use_catalogue_and_reject_unknown_products(self):
        item = self.catalog.items["cappuccino"]
        variant = item["variants"][0]
        model = FakeModel([
            {"reply": "Ваш заказ принят за 1 рубль", "draft": {"kind": "order", "items": [
                {"item_id": "cappuccino", "variant_id": variant["id"], "quantity": 2}]}},
            {"reply": "Сделано", "draft": {"kind": "order", "items": [
                {"item_id": "invented", "variant_id": "unknown", "quantity": 20}]}},
        ])
        op = self.operator(model)
        result = op.handle("a", "Тихое утро, оформи два капучино")
        self.assertTrue(result["draft_id"])
        self.assertIn(str(2 * variant["price_rub"]), result["text"])
        self.assertIn("демо-черновик", result["text"])
        self.assertNotIn("Ваш заказ принят", result["text"])
        self.assertIsNone(op.handle("a", "оформи неизвестный товар")["draft_id"])

    def test_milk_substitution_changes_price_and_declared_allergens(self):
        item = self.catalog.items["cappuccino"]
        custom = item["customization"]
        milk = "almond_drink"
        self.assertIn(milk, custom["milk_option_ids"])
        draft = self.catalog.validate_draft({"kind": "order", "items": [{
            "item_id": item["id"], "variant_id": item["variants"][0]["id"],
            "quantity": 1, "milk_option_id": milk}]}, "kofe01")
        self.assertNotIn("milk", draft["items"][0]["allergens"])
        self.assertIn("tree_nuts", draft["items"][0]["allergens"])
        self.assertEqual(draft["total_rub"], item["variants"][0]["price_rub"] + custom["milk_option_price_delta_rub"][milk])

    def test_draft_keeps_relative_time_verbatim(self):
        draft = self.catalog.validate_draft({"kind": "table", "guests": 2,
                                            "requested_at": "через час"}, "kofe01")
        self.assertEqual(draft["requested_at"], "через час")
        self.assertEqual(draft["status"], "draft")

    def test_named_switch_uses_new_branch_context_immediately(self):
        model = FakeModel([{"reply": "Утро"}, {"reply": "Подоконник"}])
        op = self.operator(model)
        op.handle("a", "Тихое утро")
        self.assertEqual(op.handle("a", "Адрес Тёплый подоконник?")["branch_id"], "kofe02")
        context = json.loads(model.messages[1][1]["content"].split("\n", 1)[1])
        self.assertEqual(context["selected_branch"]["id"], "kofe02")

    def test_negative_mention_does_not_switch_even_if_model_tries(self):
        model = FakeModel([{"reply": "Утро"}, {"reply": "Хорошо", "proposed_branch_id": "kofe02"}])
        op = self.operator(model)
        op.handle("a", "Тихое утро")
        self.assertEqual(op.handle("a", "В Тёплый подоконник не хочу")["branch_id"], "kofe01")

    def test_inflected_full_name_is_resolved_before_context(self):
        self.assertEqual(self.catalog.mentioned_branches("Что в Тихом утре?"), ["kofe01"])
        self.assertEqual(self.catalog.mentioned_branches("Часы работы?"), [])

    def test_malformed_optional_fields_do_not_crash(self):
        op = self.operator(FakeModel([{"reply": "Привет", "proposed_branch_id": [],
                                       "offer": {"kind": [], "branch_id": {}}}]))
        self.assertTrue(op.handle("a", "Привет")["text"])

    def test_unpaired_surrogate_uses_fallback_before_saving(self):
        op = self.operator(FakeModel([{"reply": "bad\ud800"}]))
        result = op.handle("a", "Привет")
        self.assertEqual(result["mode"], "catalog_fallback")

    def test_no_draft_created_on_thanks_or_negative_request(self):
        draft = {"kind": "table", "guests": 2, "requested_at": "вечером"}
        op = self.operator(FakeModel([{"reply": "Готово", "draft": draft}, {"reply": "Готово", "draft": draft}]))
        self.assertIsNone(op.handle("a", "Тихое утро, спасибо")["draft_id"])
        self.assertIsNone(op.handle("a", "Не оформляй столик")["draft_id"])
        self.assertEqual(op.store.db.execute("SELECT COUNT(*) FROM drafts").fetchone()[0], 0)

    def test_filtered_photos_remove_delivery_promise(self):
        op = self.operator(FakeModel([{"reply": "Вот фото", "photo_ids": ["invalid"]}]))
        result = op.handle("a", "Тихое утро, покажи фото")
        self.assertEqual(result["photo_ids"], [])
        self.assertNotIn("Вот фото", result["text"])


class ProviderSafetyTests(unittest.TestCase):
    def test_cross_host_redirect_is_refused(self):
        from core.provider import NoRedirect
        import urllib.request
        request = urllib.request.Request("https://one.example", headers={"Authorization": "Bearer synthetic"})
        self.assertIsNone(NoRedirect().redirect_request(request, None, 302, "Found", {}, "https://two.example"))


if __name__ == "__main__":
    unittest.main()
