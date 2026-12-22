"""Run dialogue scenarios through the real Telegram adapter, dialogue modes and operator.

Temporary SQLite, fake Telegram HTTP and a fake model (neutral / error / bad999 / false_removed).
No network, no real messages. Writes a transcript with replies, photos, cart, pickup time and orders.

Usage (from the repository root):
    python evals/run_scenarios.py [evals/golden/scenarios.json] [evals/out/scenarios-result.json]
"""
import copy, json, sys, tempfile, os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("KOFE_UNDERSTANDING", "legacy")  # the fake replies below use the old one-call format
os.environ["KOFE_EXPECTED_BOT_ID"] = "1234567890"
os.environ["KOFE_EXPECTED_BOT_USERNAME"] = "example_coffee_bot"
from core.paradnaya import Operator  # noqa: E402
from core.provider import ProviderError  # noqa: E402
from core.telegram import Adapter  # noqa: E402

BOT = 1234567890


class Model:
    def __init__(self, kind):
        self.kind, self.calls = kind, []

    def complete(self, messages):
        self.calls.append(copy.deepcopy(messages))
        if self.kind == "error":
            raise ProviderError("offline")
        if self.kind == "bad999":
            return {"reply": "Пять латте — 999 ₽. Вот фото латте.", "photo_ids": ["D05"],
                    "cart_action": None, "notes": None, "offer": None}
        if self.kind == "false_removed":
            return {"reply": "Убрала карамель.", "photo_ids": [], "cart_action": None,
                    "notes": None, "offer": None}
        return {"reply": "Подскажу с выбором.", "photo_ids": [], "cart_action": None,
                "notes": None, "offer": None}


class HTTP:
    def __init__(self):
        self.calls = []

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params), files))
        if method == "getMe":
            return {"id": BOT, "is_bot": True, "username": "example_coffee_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        return {"message_id": len(self.calls)}


def run(case):
    tmp = tempfile.TemporaryDirectory()
    d = Path(tmp.name)
    model = Model(case.get("model", "neutral"))
    chat = 501
    customer = f"telegram:{BOT}:{chat}"
    counter = [0]
    turns = []
    live = Operator(ROOT / "data/paradnaya.json", d / "paradnaya.sqlite", llm=model, staff_ids=[])
    sandbox = Operator(ROOT / "data/paradnaya.json", d / "paradnaya-test.sqlite", llm=model, staff_ids=[])
    http = HTTP()
    adapter = Adapter(live, http, d / "telegram.sqlite", ROOT, test_operator=sandbox)
    adapter.startup()

    def send(update_body):
        counter[0] += 1
        start = len(http.calls)
        update = dict(update_body, update_id=counter[0])
        outcome = adapter.process(update)
        calls = http.calls[start:]
        text = "\n".join(p.get("text", "") for m, p, _ in calls if m == "sendMessage")
        photos = [Path(f[1]).stem for m, _, fs in calls if m == "sendPhoto" for f in (fs or [])]
        captions = [p.get("caption", "") for m, p, _ in calls if m == "sendPhoto"]
        buttons = [b.get("callback_data") for m, p, _ in calls for row in
                   (p.get("reply_markup") or {}).get("inline_keyboard", []) for b in row]
        return outcome, text, photos, captions, buttons

    # Enter order mode through the real welcome callback.
    send({"message": {"message_id": 1, "chat": {"id": chat, "type": "private"},
                      "from": {"id": chat, "is_bot": False}, "text": "/start"}})
    send({"callback_query": {"id": "cb1", "data": "mode:order", "from": {"id": chat, "is_bot": False},
                             "message": {"message_id": 2, "chat": {"id": chat, "type": "private"},
                                         "from": {"id": BOT, "is_bot": True}}}})
    for setup in case.get("setup_inputs", []):
        send({"message": {"message_id": counter[0] + 10, "chat": {"id": chat, "type": "private"},
                          "from": {"id": chat, "is_bot": False}, "text": setup}})
    for text in case["inputs"]:
        before = live.store.get_session(customer)
        outcome, reply, photos, captions, buttons = send(
            {"message": {"message_id": counter[0] + 10, "chat": {"id": chat, "type": "private"},
                         "from": {"id": chat, "is_bot": False}, "text": text}})
        after = live.store.get_session(customer)
        turns.append({"input": text, "outcome": outcome, "reply": reply, "photos": photos,
                      "captions": captions, "buttons": buttons,
                      "cart": [[x["code"], x["quantity"], x["modifiers"], x["unit_price_rub"]] for x in after["cart"]],
                      "pickup": after.get("requested_pickup_at"), "last_action": after.get("last_action"),
                      "offer": after.get("offer"), "notes": after.get("notes"),
                      "cart_changed": before["cart"] != after["cart"]})
    orders = [{"id": o["id"], "status": o["status"], "total": o["total_rub"], "notes": o.get("notes"),
               "lines": [[x["code"], x["quantity"], x["modifiers"]] for x in o["lines"]]}
              for o in live.store.list_orders(customer)]
    adapter.journal.close(); live.close(); sandbox.close(); tmp.cleanup()
    return {"id": case["id"], "model": case.get("model", "neutral"), "turns": turns, "orders": orders,
            "model_calls": len(model.calls)}


if __name__ == "__main__":
    source = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "evals/golden/scenarios.json"
    target = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "evals/out/scenarios-result.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    cases = json.load(open(source, encoding="utf-8"))
    out = []
    for case in cases:
        try:
            out.append(run(case))
        except Exception as e:  # report, do not hide
            out.append({"id": case["id"], "error": repr(e)})
    json.dump(out, open(target, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"{len(out)} scenarios -> {target}")
