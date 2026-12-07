"""Domain pack + state + bounded model response; no legacy dependencies."""
import json
import re
import uuid
from pathlib import Path

from .catalog import Catalog, normalized
from .provider import Provider, ProviderError
from .store import Store


class Operator:
    def __init__(self, catalog_path, state_path, llm=None):
        self.catalog = Catalog(catalog_path)
        self.store = Store(state_path)
        self.llm = llm if llm is not None else Provider.from_env()
        self.policy = (self.catalog.root / "prompts/operator.ru.txt").read_text(encoding="utf-8")

    def close(self):
        self.store.close()

    def handle(self, session_id, text):
        if not isinstance(text, str) or not text.strip():
            return {"text": "Напишите, какой кофе или кофейня вас интересует ☕", "photo_ids": [], "mode": "catalog"}
        text = text.strip()[:6000]
        try:
            text.encode("utf-8")
        except UnicodeError:
            return {"text": "Отправьте сообщение ещё раз обычным текстом ☕", "photo_ids": [], "mode": "catalog"}
        state = self.store.get(session_id)
        if text == "/reset":
            state = {"branch_id": None, "history": [], "offtopic_turns": 0}
            self.store.save(session_id, state)
            return {"text": "Начнём заново. Я Любовь, оператор демо-сети KOFE ☕ Какой кофе любите?", "photo_ids": [], "mode": "catalog"}
        mentioned = self.catalog.mentioned_branches(text)
        # Resolve a positive named choice BEFORE rendering facts/menu into model context.
        # Negative, conditional and comparison mentions are not a selection.
        named_choice = len(mentioned) == 1 and not re.search(
            r"\b(?:не|нет|если|или|вместо|сравни\w*|дороже|дешевле)\b", normalized(text))
        if named_choice:
            state["branch_id"] = mentioned[0]
        previous_offer = state.get("offer") or {}
        yes = normalized(text) in {"да", "давай", "давайте", "хорошо", "покажи", "покажите"}
        if yes and previous_offer.get("kind") == "branch" and previous_offer.get("branch_id") in self.catalog.branches:
            state["branch_id"] = previous_offer["branch_id"]
        photo_requested = bool(re.search(r"фото|фотограф|картинк|изображени", text.casefold())) or (yes and previous_offer.get("kind") == "photos")
        mode = "catalog"
        raw = None
        if self.llm:
            context = self.catalog.snapshot(state.get("branch_id"))
            context["referenced_branches"] = [self.catalog.branches[bid] for bid in mentioned
                                                if bid != state.get("branch_id")]
            messages = [{"role": "system", "content": self.policy},
                        {"role": "system", "content": "CATALOG_CONTEXT\n" + json.dumps(context, ensure_ascii=False)},
                        {"role": "system", "content": "DIALOG_STATE\n" + json.dumps({k: v for k, v in state.items() if k != "history"}, ensure_ascii=False)}]
            messages += state.get("history", [])[-16:]
            messages.append({"role": "user", "content": text})
            try:
                raw = self.llm.complete(messages)
                if not isinstance(raw, dict) or not isinstance(raw.get("reply"), str) or not raw["reply"].strip():
                    raise ProviderError("Invalid response")
                try:
                    json.dumps(raw, ensure_ascii=False).encode("utf-8")
                except (UnicodeError, TypeError):
                    raise ProviderError("Invalid response") from None
                mode = "llm"
            except ProviderError:
                raw = None
                mode = "catalog_fallback"
        if raw is None:
            raw = self._fallback(text, state, photo_requested)
            if mode == "catalog_fallback":
                raw["reply"] = "Сейчас отвечу по каталогу. " + raw["reply"]
        proposed = raw.get("proposed_branch_id")
        if isinstance(proposed, str) and proposed in self.catalog.branches:
            # Contextual declined/conditional mentions must not silently replace a selection.
            explicit = named_choice and proposed in mentioned
            accepted_offer = yes and previous_offer.get("kind") == "branch" and previous_offer.get("branch_id") == proposed
            if explicit or accepted_offer:
                state["branch_id"] = proposed
        branch_id = state.get("branch_id")
        photos = []
        if photo_requested:
            proposed_photos = raw.get("photo_ids")
            if not isinstance(proposed_photos, list):
                proposed_photos = []
            allowed = self.catalog.branches[branch_id]["photo_ids"] if branch_id else list(self.catalog.photos)
            for pid in proposed_photos:
                if isinstance(pid, str) and pid in allowed and pid not in photos:
                    photos.append(pid)
            photos = photos[:3]
        reply = raw["reply"].strip()[:12000]
        if photos:
            reply += "\n\nЭто сгенерированные примеры для демо, не фотографии конкретной кофейни."
        elif photo_requested and (raw.get("photo_ids") or re.search(
                r"вот.{0,30}фото|сейчас\s+(?:пришлю|отправлю|покажу)|прикреп", reply.casefold())):
            reply = "Есть общие сгенерированные примеры интерьера, кофе и завтрака. Показать их?"
            raw["offer"] = {"kind": "photos", "branch_id": branch_id} if branch_id else None
        draft = None
        if raw.get("draft"):
            intent = normalized(text)
            requested = bool(re.search(r"\b(?:оформ\w*|закаж\w*|заказ\w*|брон\w*|заброни\w*|столик\w*|подтвержда\w*)\b", intent))
            declined = bool(re.search(r"\bне\b|\bбез\s+брони\b|\bотмен\w*\b", intent))
            accepted_draft = yes and previous_offer.get("kind") == "draft"
            if (not requested and not accepted_draft) or declined:
                reply = "Хорошего дня ☕" if intent in {"спасибо", "пока", "стоп"} else "Черновик пока не оформлен. Сохранить его можно после выбора кофейни, позиций и размеров."
            else:
                try:
                    draft = self.catalog.validate_draft(raw["draft"], branch_id)
                    draft["id"] = uuid.uuid4().hex
                    # A validated summary is authoritative even if a model miscalculates its prose.
                    if draft["kind"] == "order":
                        summary = "; ".join(f"{x['name']} × {x['quantity']}" for x in draft["items"])
                        reply = f"Сохранила демо-черновик: {summary}. Итого {draft['total_rub']} ₽."
                    else:
                        reply = f"Сохранила демо-черновик столика на {draft['guests']} чел. Время: {draft['requested_at'] or 'ещё не выбрано'}."
                    reply += f" Кофейня «{self.catalog.branches[branch_id]['name']}». Это не принятый заказ или бронь: исполнение в демо не подключено."
                    state["last_draft_id"] = draft["id"]
                except (ValueError, TypeError, KeyError):
                    draft = None
                    reply = "Давайте уточним черновик: выберите кофейню, а для напитка — размер и количество. Сохраню только варианты из её меню."
        offer = raw.get("offer")
        state["offer"] = offer if isinstance(offer, dict) and isinstance(offer.get("kind"), str) and offer["kind"] in {"branch", "photos", "draft"} and isinstance(offer.get("branch_id"), str) and offer["branch_id"] in self.catalog.branches else None
        state["offtopic_turns"] = min(20, state.get("offtopic_turns", 0) + 1) if raw.get("offtopic") is True else 0
        history = state.get("history", []) + [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
        state["history"] = history[-20:]
        self.store.save(session_id, state, draft)
        return {"text": reply, "photo_ids": photos, "mode": mode, "branch_id": branch_id,
                "draft_id": draft["id"] if draft else None}

    def _fallback(self, text, state, photo_requested):
        bid = state.get("branch_id")
        branch = self.catalog.branches.get(bid)
        low = normalized(text)
        chunks, photos = [], []
        if low in {"start", "привет", "здравствуйте", "добрый день"}:
            chunks.append("Здравствуйте! Я Любовь, оператор демо-сети KOFE ☕ Все наши кофейни и адреса вымышленные.")
        if low in {"стоп", "спасибо", "пока", "до свидания"}:
            return {"reply": "Хорошего дня ☕", "photo_ids": []}
        if re.search(r"адрес|где |кофейн|точк|выбрать", low) and not branch:
            chunks.append("Наши 9 демо-кофеен: " + ", ".join(x["name"] for x in self.catalog.branches.values()) + ". Какую посмотрим?")
        if branch:
            if re.search(r"адрес|где|находит", low):
                chunks.append(branch["address"]["display"] + ".")
            if re.search(r"час|работ|открыт|закрыт|расписан|когда", low):
                labels = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
                schedule = []
                for label, spans in zip(labels, branch["weekly_hours"].values()):
                    schedule.append(label + ": " + ", ".join(s["open"] + "–" + s["close"] + (" следующего дня" if s["closes_next_day"] else "") for s in spans))
                chunks.append("«" + branch["name"] + "»: " + "; ".join(schedule) + ". Время московское.")
            if re.search(r"меню|цен|стоит|кофе|напит|завтрак|капуч|латте|эспресс", low):
                lines = []
                for item in self.catalog.items.values():
                    if bid in item["availability"]["branch_ids"]:
                        prices = ", ".join(f"{v['size']['value']} { {'ml':'мл','g':'г','piece':'шт.'}[v['size']['unit']] } — {v['price_rub']} ₽" for v in item["variants"])
                        stock = " (в демо закончился)" if bid in item["availability"]["out_of_stock_branch_ids"] else ""
                        lines.append(item["name"] + ": " + prices + stock)
                chunks.append("Меню «" + branch["name"] + "» (демо-цены и остатки):\n" + "\n".join(lines))
            if photo_requested:
                photos = branch["photo_ids"][:3]
                chunks.append("Вот несколько примеров для кофейного настроения ☕")
        elif photo_requested:
            photos = list(self.catalog.photos)[:3]
            chunks.append("Вот общие иллюстрации демо-сети ☕")
        if not chunks:
            chunks.append(("Выбрана «" + branch["name"] + "». " if branch else "Это демо-сеть из 9 кофеен. ") + "Посмотрим меню, адрес, часы работы или примеры фото?")
        return {"reply": "\n\n".join(chunks), "photo_ids": photos}
