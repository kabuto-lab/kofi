"""Durable audit evidence with temporary databases and a fake Telegram server."""
import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.dialogue_audit import DialogueAudit, scrub
from core.paradnaya import Operator
from core.telegram import Adapter, Journal, TelegramError


ROOT = Path(__file__).resolve().parents[1]
BOT = 1234567890


def incoming(number, text, chat=111):
    return {"update_id": number, "message": {"message_id": number, "chat": {"id": chat, "type": "private"},
            "from": {"id": chat, "is_bot": False}, "text": text}}


class Transport:
    def __init__(self):
        self.calls = []
        self.fail_photo = False
        self.interrupt_photo = False

    def request(self, method, params, files=None):
        self.calls.append((method, dict(params)))
        if method == "getMe":
            return {"id": BOT, "is_bot": True, "username": "example_coffee_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method == "sendPhoto" and self.interrupt_photo:
            raise KeyboardInterrupt()
        if method == "sendPhoto" and self.fail_photo:
            raise TelegramError(method, uncertain=True)
        return {"message_id": len(self.calls)}


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {"KOFE_EXPECTED_BOT_ID": str(BOT), "KOFE_EXPECTED_BOT_USERNAME": "example_coffee_bot"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.operator = Operator(ROOT / "data/paradnaya.json", self.path / "orders.sqlite", llm=False, staff_ids=[])
        self.addCleanup(self.operator.close)
        self.transport = Transport()
        self.adapter = Adapter(self.operator, self.transport, self.path / "telegram.sqlite3", ROOT)
        self.addCleanup(lambda: self.adapter.journal.close())
        self.adapter.startup()

    def rows(self, chat=111):
        return self.adapter.journal.audit.read(chat)

    def test_inbound_is_committed_before_engine_and_original_start_is_preserved(self):
        original = self.operator.handle

        def observed(customer, text):
            with closing(sqlite3.connect(self.path / "telegram.sqlite3")) as connection:
                row = connection.execute("SELECT input_text,status FROM dialogue_audit WHERE update_id=1").fetchone()
                self.assertEqual(row, ("/start welcome", "processing"))
            self.assertEqual(text, "/start")
            return original(customer, text)

        with patch.object(self.operator, "handle", side_effect=observed):
            self.assertEqual(self.adapter.process(incoming(1, "/start welcome")), "sent")
        row = self.rows()[0]
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["delivered"][0]["text"], row["intended"]["text"])

    def test_every_deterministic_checkout_and_cancel_turn_has_state_and_delivery(self):
        phrases = ["Хочу латте", "Добавь кокосовый и карамельный сироп", "Оформите заказ", "Да", "Отмените заказ", "Да"]
        for n, phrase in enumerate(phrases, 1):
            self.assertEqual(self.adapter.process(incoming(n, phrase)), "sent")
        rows = self.rows()
        self.assertEqual([x["input_text"] for x in rows], phrases)
        self.assertTrue(all(x["status"] == "sent" and x["delivered"] for x in rows))
        self.assertEqual(rows[1]["state_after"]["total_rub"], 370)
        self.assertEqual(rows[3]["state_after"]["last_order_status"], "pending")
        self.assertEqual(rows[-1]["state_after"]["last_order_status"], "cancelled")
        forbidden = ("quote_key", "confirmation_key", "cancel_key", "history", "notes")
        for row in rows:
            for key in forbidden:
                self.assertNotIn(key, row["state_before"])
                self.assertNotIn(key, row["state_after"])
        self.assertEqual(self.adapter.process(incoming(6, "Да")), "duplicate")
        self.assertEqual(len(self.rows()), 6)

    def test_photo_receipt_is_separate_from_text_and_plan(self):
        self.assertEqual(self.adapter.process(incoming(1, "Покажи фото латте")), "sent")
        row = self.rows()[0]
        self.assertEqual(row["intended"]["photo_ids"], ["D05"])
        self.assertEqual([x["kind"] for x in row["delivered"]], ["text", "photo"])
        self.assertEqual(row["delivered"][-1]["photo_id"], "D05")

    def test_failed_photo_preserves_successful_text_and_unknown_attempt_without_retry(self):
        self.transport.fail_photo = True
        self.assertEqual(self.adapter.process(incoming(1, "Покажи фото латте")), "uncertain")
        row = self.rows()[0]
        self.assertEqual([x["kind"] for x in row["delivered"]], ["text"])
        self.assertEqual([x["kind"] for x in row["attempted"]], ["text", "photo"])
        self.assertEqual(row["status"], "uncertain")
        calls = len(self.transport.calls)
        self.assertEqual(self.adapter.process(incoming(1, "Покажи фото латте")), "duplicate")
        self.assertEqual(len(self.transport.calls), calls)

    def test_process_interruption_keeps_each_completed_receipt_after_reopen(self):
        self.transport.interrupt_photo = True
        with self.assertRaises(KeyboardInterrupt):
            self.adapter.process(incoming(1, "Покажи фото латте"))
        with closing(sqlite3.connect(self.path / "telegram.sqlite3")) as db:
            self.assertEqual(len(json.loads(db.execute("SELECT delivered FROM dialogue_audit").fetchone()[0])), 1)
        self.adapter.journal.close()
        self.adapter = Adapter(self.operator, self.transport, self.path / "telegram.sqlite3", ROOT)
        self.adapter.startup()
        row = self.rows()[0]
        self.assertEqual(row["status"], "uncertain")
        self.assertEqual(row["reason"], "interrupted_processing_no_automatic_retry")
        self.assertEqual(row["delivered"][0]["kind"], "text")
        self.assertEqual(self.adapter.process(incoming(1, "Покажи фото латте")), "duplicate")

    def test_journal_failure_before_engine_fails_closed(self):
        with patch.object(self.adapter.journal.audit, "begin", side_effect=sqlite3.OperationalError("not stored")), patch.object(self.operator, "handle") as engine:
            self.assertEqual(self.adapter.process(incoming(1, "латте")), "failed")
            engine.assert_not_called()
        self.assertEqual([m for m, _ in self.transport.calls if m.startswith("send")], [])

    def test_callback_tokens_and_invalid_inputs_are_not_retained(self):
        token = "secretconfirmtoken"
        value = {"update_id": 1, "callback_query": {"id": "query", "from": {"id": 111, "is_bot": False},
            "data": "p:confirm:" + token, "message": {"message_id": 99, "from": {"id": BOT, "is_bot": True},
            "chat": {"id": 111, "type": "private"}}}}
        self.assertEqual(self.adapter.process(value), "sent")
        self.assertEqual(self.rows()[0]["input_text"], "p:confirm")
        self.assertNotIn(token, json.dumps(self.rows()))
        value = incoming(2, "private secret")
        value["message"]["chat"]["type"] = "group"
        self.assertEqual(self.adapter.process(value), "ignored")
        self.assertEqual(len(self.rows()), 1)

    def test_secret_redaction_limits_and_chat_scoping(self):
        token = "123456:" + "x" * 32
        key = "sk-or-" + "y" * 28
        with patch.dict(os.environ, {"KOFE_TELEGRAM_TOKEN": token, "KOFE_LLM_API_KEY": key}):
            text = f"token={token} Authorization: Bearer abcsecret {key} карта 4111 1111 1111 1111 cvv:123"
            self.adapter.journal.audit.begin(1, 111, text)
            self.adapter.journal.audit.begin(2, 222, "другой диалог")
            result = json.dumps(self.rows(), ensure_ascii=False)
            for secret in (token, key, "abcsecret", "4111 1111", "cvv:123", "другой диалог"):
                self.assertNotIn(secret, result)
            self.assertIn("[REDACTED]", result)
        self.assertLess(len(scrub("я" * 30000)), 20100)

    def test_retention_prunes_age_per_chat_and_global_but_not_dedup(self):
        audit = self.adapter.journal.audit
        audit.per_chat = 2
        audit.total = 3
        for number, chat in ((1, 111), (2, 111), (3, 111), (4, 222)):
            self.adapter.journal.claim(number, chat)
            audit.begin(number, chat, "латте")
        self.assertEqual([r["update_id"] for r in self.rows()], [2, 3])
        audit.begin(5, 333, "меню")
        self.assertEqual(len(audit.db.execute("SELECT update_id FROM dialogue_audit").fetchall()), 3)
        self.assertEqual(len(audit.db.execute("SELECT update_id FROM updates").fetchall()), 4)
        with audit.db:
            audit.db.execute("UPDATE dialogue_audit SET created_at='2000-01-01 00:00:00'")
        audit.prune()
        self.assertEqual(self.rows(), [])

    def test_additive_schema_migration_keeps_existing_update_journal(self):
        path = self.path / "legacy.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL); CREATE TABLE updates(update_id INTEGER PRIMARY KEY,chat_id INTEGER,state TEXT NOT NULL,outcome TEXT NOT NULL DEFAULT '{}',updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP); INSERT INTO updates(update_id,chat_id,state) VALUES(7,111,'sent'); INSERT INTO metadata VALUES('offset','8');")
        j = Journal(path)
        try:
            self.assertEqual(j.offset, 8)
            self.assertFalse(j.claim(7, 111))
            self.assertEqual(j.db.execute("SELECT state FROM updates WHERE update_id=7").fetchone()[0], "sent")
            self.assertEqual(j.audit.read(111), [])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600 if os.name != "nt" else path.stat().st_mode & 0o777)
        finally:
            j.close()


if __name__ == "__main__":
    unittest.main()
