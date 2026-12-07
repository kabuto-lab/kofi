"""Data-owned catalogue, hours and request validation."""
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


def normalized(text):
    return re.sub(r"[^\w]+", " ", text.casefold().replace("ё", "е")).strip()


class Catalog:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.root = self.path.parent.parent
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        if self.data.get("schema_version") != 1:
            raise ValueError("Unsupported catalog schema")
        self.metadata = self.data["metadata"]
        self.branches = {x["id"]: x for x in self.data["branches"] if x["published"]}
        self.items = {x["id"]: x for x in self.data["menu_items"]}
        self.photos = {x["id"]: x for x in self.data["photo_assets"]}
        self.ingredients = {x["id"]: x for x in self.data["ingredients"]}
        self.allergens = {x["id"]: x for x in self.data["allergens"]}
        self.zone = ZoneInfo(self.metadata["timezone"])

    def mentioned_branches(self, text):
        haystack = " " + normalized(text) + " "
        words = normalized(text).split()
        matches = []
        for bid, branch in self.branches.items():
            aliases = [branch["name"], *branch["aliases"]]
            exact = any(" " + normalized(alias) + " " in haystack for alias in aliases)
            # Full multiword names also work in Russian cases, e.g. «в Тихом утре».
            name_words = [w for w in normalized(branch["name"]).split() if len(w) >= 3]
            stems = [w[:max(3, len(w) - 2)] for w in name_words]
            inflected = len(stems) >= 2 and any(
                all(word.startswith(stem) for word, stem in zip(words[start:start + len(stems)], stems))
                for start in range(len(words) - len(stems) + 1))
            if exact or inflected:
                matches.append(bid)
        return matches

    def open_at(self, branch_id, when=None):
        when = (when or datetime.now(self.zone)).astimezone(self.zone)
        branch = self.branches[branch_id]
        days = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        # Previous opening day matters after midnight.
        for offset in (-1, 0):
            day = (when + timedelta(days=offset)).date()
            for span in branch["weekly_hours"][days[day.weekday()]]:
                start = datetime.combine(day, datetime.strptime(span["open"], "%H:%M").time(), self.zone)
                end = datetime.combine(day, datetime.strptime(span["close"], "%H:%M").time(), self.zone)
                if span["closes_next_day"]:
                    end += timedelta(days=1)
                if start <= when < end:
                    return True
        return False

    def snapshot(self, branch_id=None):
        """Expose selected branch facts and menu, never legacy domain data."""
        menu = []
        for item in self.items.values():
            av = item["availability"]
            if branch_id and branch_id not in av["branch_ids"]:
                continue
            copy = dict(item)
            if branch_id:
                copy["availability"] = {"demo_available": branch_id not in av["out_of_stock_branch_ids"]}
            menu.append(copy)
        branch = self.branches.get(branch_id)
        return {
            "metadata": self.metadata,
            "branch_directory": [{"id": x["id"], "name": x["name"]} for x in self.branches.values()],
            "selected_branch": branch,
            "branches": [] if branch else list(self.branches.values()),
            "open_now": self.open_at(branch_id) if branch else None,
            "local_time": datetime.now(self.zone).isoformat(timespec="minutes"),
            "menu_items": menu,
            "ingredients": list(self.ingredients.values()),
            "allergens": list(self.allergens.values()),
            "photo_assets": list(self.photos.values()),
        }

    def validate_draft(self, raw, branch_id):
        """Price from IDs; reject invented variants, stock and customization."""
        if not isinstance(raw, dict) or branch_id not in self.branches:
            raise ValueError("Select a branch before preparing a draft")
        kind = raw.get("kind")
        result = {"kind": kind, "branch_id": branch_id, "status": "draft",
                  "external_fulfillment": False}
        requested_at = raw.get("requested_at", "")
        if not isinstance(requested_at, str) or len(requested_at) > 180:
            raise ValueError("Invalid requested time")
        result["requested_at"] = requested_at
        if kind == "table":
            guests = raw.get("guests")
            if type(guests) is not int or not 1 <= guests <= self.branches[branch_id]["seating_capacity"]:
                raise ValueError("Invalid guests")
            result["guests"] = guests
            return result
        if kind != "order" or not isinstance(raw.get("items"), list) or not 1 <= len(raw["items"]) <= 20:
            raise ValueError("Invalid order items")
        result["items"], result["total_rub"] = [], 0
        for line in raw["items"]:
            if not isinstance(line, dict):
                raise ValueError("Invalid line")
            item = self.items.get(line.get("item_id"))
            qty = line.get("quantity")
            if item is None or type(qty) is not int or not 1 <= qty <= 20:
                raise ValueError("Invalid product or quantity")
            av = item["availability"]
            if branch_id not in av["branch_ids"] or branch_id in av["out_of_stock_branch_ids"]:
                raise ValueError("Product unavailable in selected branch")
            variant = next((v for v in item["variants"] if v["id"] == line.get("variant_id")), None)
            if not variant:
                raise ValueError("Invalid variant")
            custom = item["customization"]
            milk = line.get("milk_option_id") or None
            options = line.get("optional_ingredient_ids", [])
            if not isinstance(options, list) or any(not isinstance(x, str) for x in options):
                raise ValueError("Invalid options")
            if len(options) != len(set(options)) or not set(options) <= set(custom["optional_ingredient_ids"]):
                raise ValueError("Unknown options")
            ingredients = set(item["ingredients"])
            price = variant["price_rub"]
            if milk:
                if milk not in custom["milk_option_ids"]:
                    raise ValueError("Unknown milk option")
                ingredients.discard(custom.get("milk_replaces_ingredient_id"))
                ingredients.add(milk)
                price += custom.get("milk_option_price_delta_rub", {}).get(milk, 0)
            ingredients.update(options)
            price += sum(custom.get("optional_ingredient_price_delta_rub", {}).get(x, 0) for x in options)
            allergens = sorted({a for iid in ingredients for a in self.ingredients[iid]["allergens"]})
            result["items"].append({"item_id": item["id"], "variant_id": variant["id"],
                                    "name": item["name"], "quantity": qty,
                                    "unit_price_rub": price, "milk_option_id": milk,
                                    "optional_ingredient_ids": options, "allergens": allergens})
            result["total_rub"] += price * qty
        return result
