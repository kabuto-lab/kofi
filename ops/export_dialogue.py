"""Read one explicitly selected KOFE chat without modifying production SQLite.

Example (server): python3 ops/export_dialogue.py --db /var/lib/kofe/telegram.sqlite3
  --chat-id 123 --since '2026-12-02T18:00:00+03:00' --out /private/dialogue.json
Never instantiate Journal here: its constructor performs recovery and retention.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3


def export(db_path, chat_id, out, *, since=None, until=None, limit=2000):
    db_path, out = Path(db_path).resolve(strict=True), Path(out).absolute()
    if not 1 <= limit <= 2000 or chat_id <= 0:
        raise ValueError('Specify one positive chat ID and limit 1..2000')
    if out.resolve() == db_path:
        raise ValueError('Output cannot replace the database')
    clauses, values = ['chat_id=?'], [chat_id]
    for column, value, operator in [('created_at', since, '>='), ('created_at', until, '<=')]:
        if value:
            stamp = datetime.fromisoformat(value)
            if stamp.utcoffset() is None:
                raise ValueError('Include time zone, for example +03:00')
            clauses.append(column+operator+'?')
            values.append(stamp.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'))
    fields = ('update_id', 'input_kind', 'input_text', 'input_message_id', 'state_before',
              'state_after', 'intended', 'delivered', 'attempted', 'status', 'reason', 'created_at', 'updated_at')
    with closing(sqlite3.connect(db_path.as_uri()+'?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT '+','.join(fields)+' FROM dialogue_audit WHERE '+
                          ' AND '.join(clauses)+' ORDER BY update_id DESC LIMIT ?', (*values, limit+1)).fetchall()
    truncated = len(rows) > limit
    entries = []
    for row in reversed(rows[:limit]):
        value = dict(zip(fields, row))
        for field in ('state_before', 'state_after', 'intended', 'delivered', 'attempted'):
            value[field] = json.loads(value[field])
        entries.append(value)
    result = {'schema': 'kofe-dialogue-export/v1', 'timestamps': 'UTC', 'chat_id': chat_id,
              'since': since, 'until': until, 'limit': limit, 'truncated': truncated, 'entries': entries}
    # Private by default, do not overwrite an existing export or state file.
    fd = os.open(out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    return {'entries': len(entries), 'truncated': truncated, 'output': str(out)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    parser.add_argument('--chat-id', type=int, required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--since')
    parser.add_argument('--until')
    parser.add_argument('--limit', type=int, default=2000)
    args = parser.parse_args()
    print(json.dumps(export(args.db, args.chat_id, args.out, since=args.since, until=args.until, limit=args.limit)))


if __name__ == '__main__':
    main()
