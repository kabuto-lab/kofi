"""Paradnaya prices and PDF assets, independently of model/network delivery."""
import hashlib
import json
from pathlib import Path
import unittest

from core.paradnaya_catalog import ParadnayaCatalog


ROOT = Path(__file__).resolve().parents[1]


class ParadnayaCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ParadnayaCatalog(ROOT / "data/paradnaya.json")

    def test_import_has_twenty_individually_matched_photos(self):
        self.assertEqual(set(self.catalog.items), {f"D{i:02}" for i in range(1, 21)})
        for code, item in self.catalog.items.items():
            self.assertEqual(item["photo_id"], code)
            photo = self.catalog.photos[code]
            path = ROOT / photo["path"]
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), photo["sha256"])
            self.assertEqual((photo["width"], photo["height"]), (1254, 1254))

    def test_document_price_examples_include_per_drink_surcharges(self):
        self.assertEqual(self.catalog.price_line("D04", 2)["unit_price_rub"] * 2, 560)
        oat = self.catalog.price_line("D04", modifiers=["oat_milk"])
        self.assertEqual(oat["unit_price_rub"], 340)
        self.assertIn("овсяный напиток", oat["ingredients"])
        self.assertNotIn("молоко", oat["ingredients"])
        caramel = self.catalog.price_line("D05", modifiers=["syrup:salted_caramel"])
        self.assertEqual(caramel["unit_price_rub"], 340)
        self.assertEqual(self.catalog.price_line("D04")["unit_price_rub"]
                         + self.catalog.price_line("D16")["unit_price_rub"], 610)

    def test_base_syrup_already_in_price_and_removal_no_discount(self):
        self.assertEqual(self.catalog.price_line("D07")["unit_price_rub"], 350)
        no_syrup = self.catalog.price_line("D07", modifiers=["no_syrup"])
        self.assertEqual(no_syrup["unit_price_rub"], 350)
        self.assertFalse(any("сироп" in value for value in no_syrup["ingredients"]))
        extra = self.catalog.price_line("D07", modifiers=["syrup:vanilla"])
        self.assertEqual(extra["unit_price_rub"], 380)

    def test_multiple_syrups_are_priced_per_dose_and_per_drink(self):
        line = self.catalog.price_line("D05", 2, ["syrup:coconut", "syrup:caramel"])
        self.assertEqual(line["unit_price_rub"], 370)
        self.assertEqual(line["unit_price_rub"] * line["quantity"], 740)
        self.assertEqual(line["modifiers"], ["syrup:caramel", "syrup:coconut"])
        self.assertIn("сироп: кокос, 10 мл", line["ingredients"])
        self.assertIn("сироп: карамель, 10 мл", line["ingredients"])
        reordered = self.catalog.price_line("D05", 2, ["syrup:caramel", "syrup:coconut"])
        self.assertEqual(line, reordered)

    def test_rejects_unknown_impossible_and_ambiguous_changes(self):
        invalid = [
            ("D99", 1, []), ("D04", True, []), ("D04", 0, []),
            ("D04", 41, []), ("D04", 1.5, []),
            ("D07", 1, ["oat_milk"]), ("D12", 1, ["extra_espresso"]),
            ("D04", 1, ["oat_milk", "oat_milk"]),
            ("D04", 1, ["syrup:vanilla", "syrup:vanilla"]),
            ("D04", 1, ["syrup:coconut", "syrup:unknown"]),
            ("D04", 1, ["syrup:vanilla", "no_added_sugar"]),
            ("D07", 1, ["no_syrup", "syrup:vanilla"]),
            ("D04", 1, {"oat_milk": True}), ("D04", 1, "oat_milk"),
            ("D04", 1, ["free_discount"]), ("D16", 1, ["warm"]),
        ]
        for code, qty, mods in invalid:
            with self.subTest(code=code, qty=qty, mods=mods):
                with self.assertRaises(ValueError):
                    self.catalog.price_line(code, qty, mods)

    def test_no_added_sugar_is_not_a_sugar_free_guarantee(self):
        line = self.catalog.price_line("D15", modifiers=["no_added_sugar", "warm"])
        self.assertNotIn("сахар", line["ingredients"])
        self.assertEqual(line["unit_price_rub"], 300)
        self.assertTrue(any("естественные сахара" in note for note in line["notes"]))
        self.assertTrue(any("КБЖУ" in note for note in line["notes"]))

    def test_snapshot_is_isolated_and_contains_curated_policy(self):
        snap = self.catalog.snapshot("парковка и кофе")
        self.assertEqual(len(snap["menu_items"]), 20)
        self.assertIn("parking", [value["id"] for value in snap["consultation_guidance"]])
        serialized = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn("ты являешься человеком", serialized)
        self.assertNotIn("Объявлять заказ готовым через 15 минут", serialized)
        self.assertIn("Таймер не переводит", serialized)
        self.assertEqual(snap["business"]["name"], "Парадная")
        snap["menu_items"][0]["ingredients"].clear()
        self.assertTrue(self.catalog.items["D01"]["ingredients"])

    def test_owner_service_facts_are_retrievable_without_lateness_promises(self):
        rules = self.catalog.data["business"]["service_rules"]
        self.assertTrue(rules["reheat_allowed"])
        self.assertEqual(rules["late_cooling_after_minutes"], 10)
        self.assertFalse(rules["late_replacement_provided"])
        self.assertFalse(rules["own_cup_allowed"])
        self.assertEqual(set(rules["packing_always_available"]),
                         {"straw", "napkin", "sugar", "stirrer", "lid", "holder"})
        for query in ["кофе остынет", "напиток остывший", "кофе остыл", "можно подогреть"]:
            with self.subTest(query=query):
                topics = self.catalog.snapshot(query)["consultation_guidance"]
                self.assertIn("reheat", [topic["id"] for topic in topics])
        for query in ["нужна трубочка", "дайте держатель"]:
            with self.subTest(query=query):
                topics = self.catalog.snapshot(query)["consultation_guidance"]
                self.assertIn("packing", [topic["id"] for topic in topics])
        late = self.catalog.snapshot("опоздаю на 15 минут")["consultation_guidance"]
        late_text = next(topic["text"] for topic in late if topic["id"] == "lateness")
        self.assertIn("10 минут", late_text)
        self.assertIn("новую порцию", late_text.lower())
        self.assertIn("не предоставляем", late_text)


if __name__ == "__main__":
    unittest.main()
