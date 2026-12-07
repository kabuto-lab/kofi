import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from core.telegram import Journal
from ops.export_dialogue import export


class DialogueExport(unittest.TestCase):
    def test_scoped_read_only_export_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'telegram.sqlite3'
            journal = Journal(path)
            for number, chat in ((1, 111), (2, 222), (3, 111)):
                journal.claim(number, chat)
                journal.audit.begin(number, chat, 'латте' if chat == 111 else 'другой диалог')
                journal.finish(number, 'sent', {'mode': 'paradnaya', 'receipts': []})
            journal.close()
            before = hashlib.sha256(path.read_bytes()).hexdigest()
            out = Path(directory)/'export.json'
            summary = export(path, 111, out, since='2020-01-01T00:00:00+03:00', limit=1)
            self.assertTrue(summary['truncated'])
            data = json.loads(out.read_text(encoding='utf-8'))
            self.assertEqual([r['update_id'] for r in data['entries']], [3])
            self.assertNotIn('другой диалог', out.read_text(encoding='utf-8'))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)
            with self.assertRaises(FileExistsError):
                export(path, 111, out)
            with self.assertRaises(ValueError):
                export(path, 111, Path(directory)/'other.json', since='2026-12-01T21:00:00')
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)


if __name__ == '__main__':
    unittest.main()
