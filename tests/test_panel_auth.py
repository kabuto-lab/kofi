import contextlib
import io
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from core import panel_auth
from core.panel_auth import Actor, PanelAuth, RateLimiter, client_ip, digest, new_key
from core.panel_contract import PanelError, response_errors
from ops import panel_admin_key


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class AuthCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "operator-panel.sqlite3"
        self.clock = Clock()
        self.root_key = new_key()
        self.auth = self.open(digest(self.root_key))
        self.admin = self.auth.authenticate(self.root_key)

    def open(self, bootstrap=""):
        return PanelAuth(self.path, bootstrap, self.clock)

    def rows(self, sql, *args):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql, args).fetchall()

    def fails(self, code, call, *args, **kwargs):
        with self.assertRaises(PanelError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class KeyTests(AuthCase):
    def test_issue_shows_key_once_and_stores_only_the_hash(self):
        made = self.auth.issue(self.admin, "  Аня   Смирнова ", "operator")
        self.assertEqual(response_errors("issueKey", made), [])
        self.assertEqual(made["name"], "Аня Смирнова")
        self.assertGreaterEqual(len(made["key"]), 48)
        actor = self.auth.authenticate(made["key"])
        self.assertEqual((actor.key_id, actor.role, actor.actor_id), (made["keyId"], "operator", -1000 - made["keyId"]))
        listed = self.auth.list(self.admin)
        self.assertEqual(response_errors("listKeys", listed), [])
        self.assertIsNotNone(listed[0]["lastUsedAt"])
        self.assertNotIn(made["key"], repr(listed) + repr(actor))
        raw = b"".join(p.read_bytes() for p in self.path.parent.iterdir())
        for key in (made["key"], self.root_key):
            self.assertNotIn(key.encode(), raw)
            self.assertNotIn(key[5:].encode(), raw)

    def test_foreign_malformed_and_empty_tokens(self):
        for token in (None, "", " ", b"kofe_", 5, [], self.root_key + "\n", " " + self.root_key, self.root_key[:-1],
                      self.root_key + "A", self.root_key.upper(), self.root_key.replace("kofe", "KOFE"), new_key(),
                      digest(self.root_key), "kofe_" + "й" * 43, "\ud800" * 48, "%" * 48, "' OR 1=1 --"):
            self.assertIsNone(self.auth.authenticate(token), repr(token)[:20])

    def test_revocation_is_immediate_final_and_repeatable(self):
        other = self.open()  # another object over the same file, as after a restart
        made = self.auth.issue(self.admin, "Аня", "operator")
        self.assertIsNotNone(other.authenticate(made["key"]))
        gone = self.auth.revoke(self.admin, made["keyId"])
        self.assertEqual(response_errors("revokeKey", gone), [])
        self.assertIsNone(other.authenticate(made["key"]))
        self.assertEqual(self.auth.revoke(self.admin, made["keyId"]), gone)
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            for change in ("revoked_at=NULL", "role='admin'", "digest='x'"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE panel_keys SET " + change + " WHERE key_id=?", (made["keyId"],))

    def test_last_admin_stays(self):
        self.auth.issue(self.admin, "Аня", "operator")
        self.fails("conflict", self.auth.revoke, self.admin, self.admin.key_id)
        self.assertIsNotNone(self.auth.authenticate(self.root_key))
        second = self.auth.issue(self.admin, "Владелец", "admin")
        self.auth.revoke(self.admin, self.admin.key_id)
        self.fails("conflict", self.auth.revoke, self.auth.authenticate(second["key"]), second["keyId"])

    def test_two_admins_revoking_each_other_leave_one(self):
        second = self.auth.authenticate(self.auth.issue(self.admin, "Владелец", "admin")["key"])
        barrier, codes = threading.Barrier(2), []

        def run(actor, victim):
            barrier.wait()
            try:
                self.auth.revoke(actor, victim.key_id)
                codes.append("ok")
            except PanelError as error:
                codes.append(error.code)

        threads = [threading.Thread(target=run, args=pair) for pair in ((self.admin, second), (second, self.admin))]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(sorted(codes), ["conflict", "ok"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM panel_keys WHERE role='admin' AND revoked_at IS NULL"), [(1,)])

    def test_operator_cannot_manage_keys_even_past_the_role_table(self):
        operator = self.auth.authenticate(self.auth.issue(self.admin, "Аня", "operator")["key"])
        for call in ((self.auth.issue, "Я", "admin"), (self.auth.revoke, self.admin.key_id), (self.auth.list,), (self.auth.list_audit,)):
            for actor in (operator, None, Actor(9, "x", "Admin")):
                self.fails("forbidden", call[0], actor, *call[1:])
        self.assertEqual(len(self.auth.list(self.admin)), 2)

    def test_bad_arguments(self):
        for name in ("", "   ", None, 5, "a" * 61, "a\x00b", "a‮b", new_key()):
            self.fails("validation", self.auth.issue, self.admin, name, "operator")
        for role in ("Admin", "admin ", "", None, ["admin"], "none"):
            self.fails("validation", self.auth.issue, self.admin, "Аня", role)
        for key_id in (True, "1", 0, -1, 1.0, None, 2 ** 70):
            self.fails("validation", self.auth.revoke, self.admin, key_id)
        self.fails("not_found", self.auth.revoke, self.admin, 999)

    def test_number_of_keys_is_bounded(self):
        with mock.patch.object(panel_auth, "MAX_ACTIVE_KEYS", 2):
            self.auth.issue(self.admin, "Аня", "operator")
            self.fails("conflict", self.auth.issue, self.admin, "Боря", "operator")


class BootstrapTests(AuthCase):
    def test_adopted_once_and_never_revived(self):
        self.assertEqual((self.auth.bootstrap_status, self.admin.role), ("adopted", "admin"))
        self.auth.issue(self.admin, "Владелец", "admin")
        self.auth.revoke(self.admin, self.admin.key_id)
        again = self.open(digest(self.root_key).upper() + "\n")
        self.assertEqual(again.bootstrap_status, "already_used")
        self.assertIsNone(again.authenticate(self.root_key))

    def test_absent_and_invalid(self):
        self.assertEqual(self.open("").bootstrap_status, "absent")
        for value in (new_key(), "0" * 63, "g" * 64, "kofe"):
            self.assertEqual(self.open(value).bootstrap_status, "invalid")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM panel_keys"), [(1,)])

    def test_new_hash_recovers_a_lost_admin_key(self):
        fresh = new_key()
        self.assertEqual(self.open(digest(fresh)).bootstrap_status, "adopted")
        self.assertEqual(self.auth.authenticate(fresh).role, "admin")
        self.assertIsNotNone(self.auth.authenticate(self.root_key))

    def test_environment_is_the_default_source(self):
        fresh = new_key()
        with mock.patch.dict(os.environ, {panel_auth.BOOTSTRAP_ENV: digest(fresh)}):
            self.assertEqual(PanelAuth(self.path).bootstrap_status, "adopted")

    def test_tool_prints_only_the_hash(self):
        target, out = self.path.parent / "admin-key.txt", io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(panel_admin_key.main(["new", str(target)]), 0)
        key = target.read_text().strip()
        self.assertEqual(out.getvalue().strip(), f"{panel_auth.BOOTSTRAP_ENV}={digest(key)}")
        with self.assertRaises(FileExistsError):
            panel_admin_key.main(["new", str(target)])
        self.assertEqual(target.read_text().strip(), key)


class AuditTests(AuthCase):
    def test_lines_and_pages(self):
        for number in range(1, 6):
            self.auth.audit(self.admin, "decide", f"order_{number}", "ok")
        page = self.auth.list_audit(self.admin, limit=3)
        self.assertEqual(response_errors("getAudit", page), [])
        self.assertEqual([e["target"] for e in page["entries"]], ["order_5", "order_4", "order_3"])
        self.assertTrue(page["hasMore"])
        rest = self.auth.list_audit(self.admin, before=page["entries"][-1]["id"], limit=100)
        self.assertEqual([e["action"] for e in rest["entries"]], ["decide", "decide", "bootstrapKey"])
        self.assertEqual((rest["hasMore"], rest["entries"][-1]["keyId"]), (False, None))
        for bad in ({"limit": 0}, {"limit": 101}, {"limit": True}, {"before": 0}, {"before": "1"}):
            self.fails("validation", self.auth.list_audit, self.admin, **bad)

    def test_append_only(self):
        self.auth.audit(self.admin, "decide", "order_1")
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            for sql in ("UPDATE panel_audit SET result='x'", "DELETE FROM panel_audit"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)

    def test_only_old_lines_are_purged(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            for days in (364, 366):
                db.execute("INSERT INTO panel_audit(at,key_id,name,role,action,target,result) "
                           "VALUES(strftime('%Y-%m-%dT%H:%M:%f+00:00','now',?),1,'a','admin','decide','','ok')", (f"-{days} days",))
        self.auth.purge()
        self.assertEqual(self.rows("SELECT COUNT(*) FROM panel_audit"), [(2,)])

    def test_guest_data_goes_after_thirty_days(self):
        columns = {"handoff_messages": "created_at", "panel_contacts": "updated_at", "panel_summaries": "created_at",
                   "panel_decisions": "finished_at", "panel_decision_events": "at"}
        self.assertEqual(set(columns), set(panel_auth.GUEST_TABLES))
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            for table, column in columns.items():
                db.execute(f"CREATE TABLE {table}({column} TEXT)")
                for form in ("%Y-%m-%dT%H:%M:%f+00:00", "%Y-%m-%dT%H:%M:%fZ", "%Y-%m-%d %H:%M:%S"):
                    for days in (29, 32):
                        db.execute(f"INSERT INTO {table} VALUES(strftime('{form}','now',?))", (f"-{days} days",))
            db.execute("INSERT INTO panel_decisions VALUES(NULL)")  # still open
        self.auth.authorize("Bearer " + self.root_key, "local")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM panel_contacts"), [(6,)])  # not due yet
        self.clock.now += panel_auth.PURGE_SECONDS
        self.auth.authorize("Bearer " + self.root_key, "local")
        for table in columns:
            self.assertEqual(self.rows(f"SELECT COUNT(*) FROM {table}"), [(4 if table == "panel_decisions" else 3,)], table)

    def test_no_phone_text_or_key_in_the_journal(self):
        phone, key = "79995550142", new_key()
        for target in ("wa_" + phone, "whatsapp:" + phone, key, "Здравствуйте, это Ира", "telegram:1:777", "tg_777", phone):
            self.auth.audit(self.admin, "sendOperatorReply", target, "ok")
        self.auth.audit(self.admin, key, None, "text of a guest")
        stored = self.rows("SELECT action,target,result FROM panel_audit WHERE id>1 ORDER BY id")
        self.assertEqual([r[1] for r in stored], ["wa_…0142", "wa_…0142", "other", "other", "tg_777", "tg_777", "other", ""])
        self.assertEqual(stored[-1], ("other", "", "other"))
        raw = b"".join(p.read_bytes() for p in self.path.parent.iterdir())
        self.assertNotIn(phone.encode(), raw)
        self.assertNotIn(key.encode(), raw)


class LimitTests(AuthCase):
    def test_bucket(self):
        limiter = RateLimiter(1, 3, max_keys=2, clock=self.clock)
        self.assertEqual([limiter.allow("a") for _ in range(4)], [True] * 3 + [False])
        self.clock.now += 1
        self.assertEqual([limiter.allow("a"), limiter.allow("a")], [True, False])
        for name in "bcd":
            limiter.allow(name)
        self.assertEqual(len(limiter.buckets), 2)

    def test_bad_keys_are_limited_by_address_but_a_good_key_still_enters(self):
        bad = "Bearer " + new_key()
        codes = [self.fails_code(bad, "198.51.100.7") for _ in range(12)]
        self.assertEqual(codes, ["unauthorized"] * 10 + ["rate_limited"] * 2)
        self.assertEqual(self.fails_code(bad, "198.51.100.8"), "unauthorized")
        self.assertEqual(self.auth.authorize("Bearer " + self.root_key, "198.51.100.7"), self.admin)
        self.assertEqual(self.rows("SELECT COUNT(*),MAX(target) FROM panel_audit WHERE action='badKey'"), [(1, "")])

    def fails_code(self, header, ip):
        try:
            self.auth.authorize(header, ip)
        except PanelError as error:
            return error.code
        return "ok"

    def test_one_key_is_limited(self):
        good = "Bearer " + self.root_key
        codes = [self.fails_code(good, "local") for _ in range(panel_auth.KEY_BURST + 1)]
        self.assertEqual((codes.count("ok"), codes[-1]), (panel_auth.KEY_BURST, "rate_limited"))
        self.clock.now += 1
        self.assertEqual(self.fails_code(good, "local"), "ok")

    def test_header_forms(self):
        for header in (None, "", "Bearer", "Bearer ", self.root_key, "Basic " + self.root_key, f"Bearer {self.root_key} x",
                       f"Bearer {self.root_key},Bearer x", f"Bearer {self.root_key}\n", b"Bearer"):
            with self.subTest(header=repr(header)[:12]):
                self.assertNotEqual(self.fails_code(header, repr(header)), "ok")
        self.assertEqual(self.fails_code("bearer " + self.root_key, "x"), "ok")

    def test_client_address(self):
        for peer, real, expected in (("127.0.0.1", ["203.0.113.5"], "203.0.113.5"), ("127.0.0.1", None, "local"),
                                     ("127.0.0.1", ["203.0.113.5", "1.1.1.1"], "local"), ("127.0.0.1", ["junk"], "local"),
                                     ("192.0.2.9", ["203.0.113.5"], "192.0.2.9"), ("::1", ["2001:db8:1:2:3::4"], "2001:db8:1:2::/64"),
                                     ("127.0.0.1", ["::ffff:203.0.113.5"], "203.0.113.5"), (None, [], "local")):
            self.assertEqual(client_ip(peer, real), expected)

    def test_shared_by_threads(self):
        made = [self.auth.issue(self.admin, f"Н{n}", "operator")["key"] for n in range(8)]
        errors = []

        def run(key):
            try:
                for _ in range(10):
                    self.auth.audit(self.auth.authorize("Bearer " + key, "local"), "decide", "order_1")
            except Exception as error:  # noqa: BLE001 - reported below
                errors.append(error)

        threads = [threading.Thread(target=run, args=(key,)) for key in made]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM panel_audit WHERE action='decide'"), [(80,)])


if __name__ == "__main__":
    unittest.main()
