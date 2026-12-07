"""Contract checks for KOFE's fictional, draft-only demonstration catalog.

These checks validate the authored data. They do not verify real opening hours,
stock, allergens, reservations, payments, or any external business system.
"""

import json
import re
import unittest
from datetime import date
from pathlib import Path


CATALOG_PATH = Path(__file__).resolve().parents[1] / "data" / "catalog.json"
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
TIME_RE = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d\Z")
IDENTIFIER_RE = re.compile(r"[a-z][a-z0-9_-]*\Z")
MINUTES_PER_DAY = 24 * 60
MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY
GENERIC_ALIAS_WORDS = {
    "адрес", "вечер", "веранда", "время", "где", "график", "двор", "день",
    "дом", "доставка", "завтра", "завтрак", "заказ", "закрыто", "кафе",
    "кофе", "кофейня", "kofe", "меню", "ночь", "открыто", "работа",
    "работы", "режим", "рядом", "сегодня", "сквер", "стол", "столик",
    "точка", "утро", "утром", "цена", "цены", "час", "часы",
}


def _minutes(value):
    hour, minute = map(int, value.split(":"))
    return hour * 60 + minute


class TestCatalog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with CATALOG_PATH.open(encoding="utf-8") as catalog_file:
            cls.catalog = json.load(catalog_file)
        cls.branches = cls.catalog["branches"]
        cls.items = cls.catalog["menu_items"]
        cls.ingredients = cls.catalog["ingredients"]
        cls.allergens = cls.catalog["allergens"]

    def assert_unique_ids(self, entries, label):
        identifiers = [entry["id"] for entry in entries]
        self.assertEqual(len(identifiers), len(set(identifiers)), label)
        for identifier in identifiers:
            self.assertRegex(identifier, IDENTIFIER_RE, label)
        return set(identifiers)

    def assert_unique_references(self, references, known, label):
        self.assertIsInstance(references, list, label)
        self.assertEqual(len(references), len(set(references)), label)
        self.assertTrue(set(references) <= known, label)

    def test_fictional_identity_and_metadata_are_explicit(self):
        self.assertEqual(self.catalog["schema_version"], 1)
        metadata = self.catalog["metadata"]
        self.assertIs(metadata["fictional"], True)
        self.assertEqual(metadata["brand"], "KOFE")
        self.assertEqual(metadata["display_brand"], "КОФЕ")
        self.assertEqual(metadata["city"], "Кофейск")
        self.assertIs(metadata["city_is_fictional"], True)
        self.assertEqual(metadata["currency"], "RUB")
        self.assertEqual(metadata["timezone"], "Europe/Moscow")
        self.assertTrue(metadata["fiction_notice"].strip())
        self.assertEqual(metadata["photo_policy"], "shared_demo_assets_not_branch_documentation")
        self.assertEqual(date.fromisoformat(metadata["generated_date"]).isoformat(),
                         metadata["generated_date"])
        if "hours_policy" in metadata:
            self.assertEqual(metadata["hours_policy"]["timezone"], "Europe/Moscow")
            self.assertEqual(metadata["hours_policy"]["interval_day"], "opening_day")
            self.assertEqual(metadata["hours_policy"]["overnight"],
                             "closes_next_day_required")

    def test_nine_published_branches_have_distinct_demo_details(self):
        self.assertEqual(len(self.branches), 9)
        branch_ids = self.assert_unique_ids(self.branches, "branch IDs")
        self.assertEqual(branch_ids, {f"kofe{number:02d}" for number in range(1, 10)})
        self.assertEqual(len({branch["name"] for branch in self.branches}), 9)
        self.assertEqual(len({branch["address"]["display"] for branch in self.branches}), 9)
        asset_ids = self.assert_unique_ids(self.catalog["photo_assets"], "photo asset IDs")
        self.assertEqual(asset_ids, {"interior-daylight", "coffee-flatwhite", "breakfast-croissant"})
        for asset in self.catalog["photo_assets"]:
            self.assertIs(asset["fictional"], True)
            self.assertEqual(asset["path"], f"assets/images/{asset['id']}.png")
        all_aliases = []
        for branch in self.branches:
            with self.subTest(branch=branch["id"]):
                self.assertIs(branch["published"], True)
                self.assertTrue(branch["name"].strip())
                self.assertTrue(branch["aliases"])
                for alias in branch["aliases"]:
                    self.assertIsInstance(alias, str)
                    self.assertTrue(alias.strip())
                    self.assertNotIn(alias.casefold(), {"кофе", "kofe", "кофейня"})
                    all_aliases.append(alias.casefold())
                address = branch["address"]
                self.assertEqual(address["city"], "Кофейск")
                self.assertIs(address["fictional"], True)
                for field in ("street", "building", "display"):
                    self.assertIsInstance(address[field], str)
                    self.assertTrue(address[field].strip(), field)
                self.assertIn("Кофейск", address["display"])
                self.assertNotIn("coordinates", address)
                self.assertNotIn("latitude", address)
                self.assertNotIn("longitude", address)
                capacity = branch["seating_capacity"]
                self.assertIs(type(capacity), int)
                self.assertGreater(capacity, 0)
                self.assertGreaterEqual(len(branch["features"]), 2)
                self.assertEqual(len(branch["features"]), len(set(branch["features"])))
                self.assertTrue(all(isinstance(feature, str) and feature.strip()
                                    for feature in branch["features"]))
                self.assertTrue(branch["photo_ids"])
                self.assert_unique_references(branch["photo_ids"], asset_ids, "shared demo photo IDs")
        self.assertEqual(len(all_aliases), len(set(all_aliases)), "aliases must identify one branch")

    def test_aliases_do_not_shadow_common_request_words(self):
        # A request such as "Часы работы Тихое утро?" must not select another
        # branch merely because a short alias is a normal request word.
        for branch in self.branches:
            for alias in branch["aliases"]:
                with self.subTest(branch=branch["id"], alias=alias):
                    normalized = " ".join(alias.casefold().replace("ё", "е").split())
                    self.assertNotIn(normalized, GENERIC_ALIAS_WORDS,
                                     "aliases must name a branch, not a common request intent")

    def test_requests_remain_drafts_in_every_branch(self):
        for branch in self.branches:
            with self.subTest(branch=branch["id"]):
                services = branch["services"]
                self.assertIs(type(services["dine_in"]), bool)
                self.assertIs(type(services["takeaway"]), bool)
                for request in ("order_request", "table_request"):
                    self.assertIs(services[request]["enabled"], True)
                    self.assertIs(services[request]["draft_only"], True)

    def test_weekly_hours_are_unambiguous_and_do_not_overlap(self):
        for branch in self.branches:
            with self.subTest(branch=branch["id"]):
                schedule = branch["weekly_hours"]
                self.assertEqual(set(schedule), set(DAYS))
                spans = []
                for day_index, day in enumerate(DAYS):
                    intervals = schedule[day]
                    self.assertIsInstance(intervals, list)
                    self.assertTrue(intervals, f"{day}: explicit daily intervals required")
                    for interval in intervals:
                        self.assertRegex(interval["open"], TIME_RE)
                        self.assertRegex(interval["close"], TIME_RE)
                        self.assertIs(type(interval["closes_next_day"]), bool)
                        opening = _minutes(interval["open"])
                        closing = _minutes(interval["close"])
                        overnight = interval["closes_next_day"]
                        if overnight:
                            self.assertLessEqual(closing, opening,
                                                 "overnight duration must be at most 24 hours")
                            closing += MINUTES_PER_DAY
                        else:
                            self.assertGreater(closing, opening,
                                               "midnight crossing requires closes_next_day:true")
                        start = day_index * MINUTES_PER_DAY + opening
                        end = day_index * MINUTES_PER_DAY + closing
                        self.assertGreater(end, start)
                        self.assertLessEqual(end - start, MINUTES_PER_DAY)
                        spans.append((start, end, day))
                # Check Sunday-to-Monday as well as overlaps within the same day.
                for first_index, first in enumerate(spans):
                    for second_index, second in enumerate(spans):
                        for week_shift in (-MINUTES_PER_WEEK, 0, MINUTES_PER_WEEK):
                            if first_index == second_index and week_shift == 0:
                                continue
                            overlap = (max(first[0], second[0] + week_shift)
                                       < min(first[1], second[1] + week_shift))
                            self.assertFalse(overlap, f"overlapping hours: {first} / {second}")

    def test_menu_variants_have_prices_sizes_and_unique_ids(self):
        self.assertGreaterEqual(len(self.items), 24)
        self.assertLessEqual(len(self.items), 32)
        self.assert_unique_ids(self.items, "menu item IDs")
        self.assertGreaterEqual(len({item["category"] for item in self.items}), 4)
        variant_ids = []
        for item in self.items:
            with self.subTest(item=item["id"]):
                self.assertTrue(item["name"].strip())
                self.assertTrue(item["category"].strip())
                self.assertTrue(item["variants"])
                for variant in item["variants"]:
                    variant_ids.append(variant["id"])
                    self.assertRegex(variant["id"], IDENTIFIER_RE)
                    self.assertIs(type(variant["price_rub"]), int)
                    self.assertGreater(variant["price_rub"], 0)
                    size = variant["size"]
                    self.assertIn(type(size["value"]), (int, float))
                    self.assertGreater(size["value"], 0)
                    self.assertIn(size["unit"], ("ml", "g", "piece"))
        self.assertEqual(len(variant_ids), len(set(variant_ids)), "variant IDs must be globally unique")

    def test_ingredients_allergens_and_customization_references_exist(self):
        ingredient_ids = self.assert_unique_ids(self.ingredients, "ingredient IDs")
        allergen_ids = self.assert_unique_ids(self.allergens, "allergen IDs")
        self.assertTrue(ingredient_ids)
        self.assertTrue(allergen_ids)
        ingredient_by_id = {ingredient["id"]: ingredient for ingredient in self.ingredients}
        for entry in self.ingredients + self.allergens:
            self.assertTrue(entry["name"].strip())
        for ingredient in self.ingredients:
            self.assert_unique_references(ingredient["allergens"], allergen_ids,
                                          f"ingredient {ingredient['id']} allergens")
        for item in self.items:
            with self.subTest(item=item["id"]):
                self.assertTrue(item["ingredients"])
                self.assert_unique_references(item["ingredients"], ingredient_ids, "item ingredients")
                self.assert_unique_references(item["allergens"], allergen_ids, "item allergens")
                declared_ingredient_allergens = set()
                for ingredient_id in item["ingredients"]:
                    declared_ingredient_allergens.update(
                        ingredient_by_id[ingredient_id]["allergens"])
                self.assertEqual(declared_ingredient_allergens, set(item["allergens"]),
                                 "base item allergens must match its ingredient declarations")
                customization = item["customization"]
                for field in ("milk_option_ids", "optional_ingredient_ids"):
                    self.assert_unique_references(customization[field], ingredient_ids, field)
                if "milk_replaces_ingredient_id" in customization:
                    self.assertIn(customization["milk_replaces_ingredient_id"], item["ingredients"])
                for field, option_field in (
                        ("milk_option_price_delta_rub", "milk_option_ids"),
                        ("optional_ingredient_price_delta_rub", "optional_ingredient_ids")):
                    if field in customization:
                        self.assertIsInstance(customization[field], dict)
                        self.assertTrue(set(customization[field]) <= set(customization[option_field]))
                        for price_delta in customization[field].values():
                            self.assertIs(type(price_delta), int)
                            self.assertGreaterEqual(price_delta, 0)

    def test_availability_and_three_branch_specialties_use_known_ids(self):
        branch_ids = {branch["id"] for branch in self.branches}
        item_by_id = {item["id"]: item for item in self.items}
        for item in self.items:
            with self.subTest(item=item["id"]):
                availability = item["availability"]
                self.assertTrue(availability["branch_ids"])
                self.assert_unique_references(availability["branch_ids"], branch_ids,
                                              "available branch IDs")
                self.assert_unique_references(availability["out_of_stock_branch_ids"],
                                              set(availability["branch_ids"]),
                                              "out-of-stock must be a subset of carried branches")
        for branch in self.branches:
            with self.subTest(branch=branch["id"]):
                specialties = branch["specialty_item_ids"]
                self.assertEqual(len(specialties), 3)
                self.assert_unique_references(specialties, set(item_by_id), "branch specialties")
                for item_id in specialties:
                    self.assertIn(branch["id"], item_by_id[item_id]["availability"]["branch_ids"],
                                  f"specialty {item_id} must be carried by this branch")


if __name__ == "__main__":
    unittest.main()
