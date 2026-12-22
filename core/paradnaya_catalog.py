"""Data-owned catalogue and deterministic pricing for the Paradnaya domain."""
import copy
import json
from pathlib import Path


class ParadnayaCatalog:
    """The model may select IDs; only this class owns valid options and prices."""

    def __init__(self, path):
        self.path = Path(path).resolve()
        self.root = self.path.parent.parent
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        if self.data.get("schema_version") != "paradnaya/v1":
            raise ValueError("Unsupported Paradnaya catalogue schema")
        self.metadata = self.data["metadata"]
        self.items = {item["code"]: item for item in self.data["menu_items"]}
        self.photos = {photo["id"]: photo for photo in self.data["photo_assets"]}
        self.modifiers = self.data["modifiers"]
        if len(self.items) != len(self.data["menu_items"]):
            raise ValueError("Duplicate drink code")
        if len(self.photos) != len(self.data["photo_assets"]):
            raise ValueError("Duplicate photo ID")
        for item in self.items.values():
            if (type(item.get("base_price_rub")) is not int or item["base_price_rub"] < 0
                    or type(item.get("volume_ml")) is not int or item["volume_ml"] <= 0):
                raise ValueError("Invalid drink size or price")
            if item.get("photo_id") not in self.photos:
                raise ValueError("Missing drink photo")
            if not set(item["allowed_modifiers"]) <= set(self.modifiers):
                raise ValueError("Unknown allowed modifier")
        for modifier in self.modifiers.values():
            if type(modifier.get("price_rub")) is not int or modifier["price_rub"] < 0:
                raise ValueError("Invalid modifier price")
        for photo in self.photos.values():
            relative = Path(photo["path"])
            if relative.is_absolute() or not (self.root / relative).resolve().is_relative_to(self.root):
                raise ValueError("Invalid local photo path")

    def price_line(self, code, quantity=1, modifiers=None):
        """Validate requested choices and return a canonical, server-priced line.

        One listed drink size and one dose per distinct modifier are supported.
        Several syrup flavours can be combined; each additional 10 ml dose is
        charged independently. Natural sugars and possible cross-contact are
        deliberately not inferred away.
        """
        if not isinstance(code, str) or code not in self.items:
            raise ValueError("Unknown drink")
        # per line up to the whole-order limit (40 cups).
        if type(quantity) is not int or not 1 <= quantity <= 40:
            raise ValueError("Quantity must be an integer from 1 to 40")
        if modifiers is None:
            modifiers = []
        if (not isinstance(modifiers, list)
                or not all(isinstance(value, str) for value in modifiers)
                or len(modifiers) > 16 or len(modifiers) != len(set(modifiers))):
            raise ValueError("Invalid modifiers")
        item = self.items[code]
        if not set(modifiers) <= set(item["allowed_modifiers"]):
            raise ValueError("Modifier not supported for this drink")
        syrups = sorted(value for value in modifiers if value.startswith("syrup:"))
        if syrups and ("no_syrup" in modifiers or "no_added_sugar" in modifiers):
            raise ValueError("Syrup conflicts with the requested sugar restriction")
        modifiers = sorted(modifiers)
        price = item["base_price_rub"] + sum(self.modifiers[value]["price_rub"] for value in modifiers)
        ingredients = list(item["ingredients"])
        if "oat_milk" in modifiers:
            # Cream in the raf is never silently treated as milk.
            if "молоко" not in ingredients:
                raise ValueError("Milk replacement requires milk in the recipe")
            ingredients = ["овсяный напиток" if value == "молоко" else value for value in ingredients]
        if "no_syrup" in modifiers or "no_added_sugar" in modifiers:
            ingredients = [value for value in ingredients if "сироп" not in value]
        if "no_added_sugar" in modifiers:
            ingredients = [value for value in ingredients if value != "сахар"]
        if "extra_espresso" in modifiers:
            ingredients.append("дополнительный эспрессо")
        for syrup in syrups:
            ingredients.append(self.modifiers[syrup]["name"].lower())
        if "warm" in modifiers and code == "D20":
            ingredients = [value for value in ingredients if value != "лёд"]
        notes = []
        if "no_added_sugar" in modifiers:
            notes.append("Без добавленного сахара; естественные сахара ингредиентов могут сохраняться.")
        if "no_syrup" in modifiers:
            notes.append("Сироп исключён; базовая цена напитка не меняется.")
        if "oat_milk" in modifiers:
            notes.append("Замена молока не гарантирует отсутствия аллергенов или перекрёстного контакта.")
        if modifiers:
            notes.append("КБЖУ изменённой рецептуры не подтверждены.")
        return {"code": code, "name": item["name"], "volume_ml": item["volume_ml"],
                "quantity": quantity, "unit_price_rub": price, "modifiers": modifiers,
                "ingredients": ingredients, "notes": notes}

    def modifier_effects(self):
        """Pure ingredient differences from the actual single-modifier recipe."""
        result = {}
        for code, item in self.items.items():
            base = self.price_line(code)['ingredients']
            result[code] = {}
            for modifier in item['allowed_modifiers']:
                variant = self.price_line(code, modifiers=[modifier])['ingredients']
                result[code][modifier] = {
                    'removed': [x for x in base if x not in variant],
                    'added': [x for x in variant if x not in base]}
        return result

    def snapshot(self, query="", *, all_guidance=False):
        """Compact trusted facts, without executing the PDF's raw instructions."""
        query = query.casefold().replace("ё", "е") if isinstance(query, str) else ""
        guidance = []
        for topic in self.data.get("consultation_guidance", []):
            if all_guidance or any(word.casefold().replace("ё", "е") in query for word in topic["keywords"]):
                guidance.append({"id": topic["id"], "text": topic["text"]})
        menu = [{key: copy.deepcopy(item[key]) for key in (
            "code", "name", "volume_ml", "base_price_rub", "ingredients",
            "allowed_modifiers", "photo_id", "nutrition_approximate")}
                for item in self.items.values()]
        return {"business": copy.deepcopy(self.data["business"]),
                "policy": copy.deepcopy(self.data["policy"]),
                "menu_items": menu, "modifiers": copy.deepcopy(self.modifiers),
                "photo_ids": list(self.photos), "consultation_guidance": guidance if all_guidance else guidance[:6]}
