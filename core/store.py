"""Separate SQLite session store. Never reads the legacy CRM."""
import json
import sqlite3
from pathlib import Path


class Store:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, state TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS drafts (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
        self.db.commit()

    def get(self, session_id):
        row = self.db.execute("SELECT state FROM sessions WHERE id=?", (str(session_id),)).fetchone()
        return json.loads(row[0]) if row else {"branch_id": None, "history": [], "offtopic_turns": 0}

    def save(self, session_id, state, draft=None):
        with self.db:
            self.db.execute("INSERT INTO sessions(id,state) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state",
                            (str(session_id), json.dumps(state, ensure_ascii=False)))
            if draft:
                self.db.execute("INSERT INTO drafts(id,session_id,content) VALUES(?,?,?)",
                                (draft["id"], str(session_id), json.dumps(draft, ensure_ascii=False)))

    def close(self):
        self.db.close()
