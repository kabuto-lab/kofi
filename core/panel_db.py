"""Private database of the operator panel (operator-panel.sqlite3).

Orders, sessions and the Telegram journal stay in their own files: the panel
never changes their schema, so removing the panel needs no data migration.
Each panel module creates its own tables with CREATE TABLE IF NOT EXISTS.
"""
import contextlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

FILENAME = "operator-panel.sqlite3"


def connect(path):
    """One connection per thread; sqlite3 refuses use from another thread."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
    except BaseException:  # a damaged file, for example
        db.close()
        raise
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    return db


@contextlib.contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except BaseException:
        db.execute("ROLLBACK")
        raise
    else:
        db.execute("COMMIT")


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")
