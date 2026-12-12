"""NEON-72: reopening a done ticket of a shipped release warns, keeps the shipped patch notes stable
and clears the stale resolution (fixed_in / resolution_note)."""
from __future__ import annotations

import io
import os
import sqlite3
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon import cli, db  # noqa: E402
from neon.store import Store  # noqa: E402


class ShippedCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.store.create_release("app", {"version": "1.1.0"})
        self.a = self.ticket(title="Crash on save", target_release="1.1.0")["key"]
        self.b = self.ticket(title="Slow export", target_release="1.1.0")["key"]
        for key, sha in ((self.a, "abc1234"), (self.b, "def5678")):
            self.store.update_ticket(key, {"status": "done", "fixed_in": sha, "resolution_note": f"fixed {key}"})
        self.store.ship_release("app", "1.1.0", {})
        self.before_md = self.store.patchnotes("app", version="1.1.0", with_resolution=True)


class TestReopenWarning(ShippedCase):
    def test_warning_names_version(self):
        t = self.store.update_ticket(self.a, {"status": "open", "comment": "regressed"})
        shipped = [w for w in t["warnings"] if "shipped in 1.1.0" in w]
        self.assertEqual(len(shipped), 1, t["warnings"])
        self.assertIn("regression_of", shipped[0])

    def test_warning_after_retarget_uses_snapshot(self):
        # moved to another release while done, then reopened: it still shipped in 1.1.0
        self.store.update_ticket(self.a, {"target_release": "1.2.0"})
        t = self.store.update_ticket(self.a, {"status": "in_progress"})
        self.assertTrue(any("shipped in 1.1.0" in w for w in t["warnings"]), t["warnings"])

    def test_no_shipped_warning_for_unreleased_target(self):
        self.store.create_release("app", {"version": "1.2.0"})
        k = self.ticket(target_release="1.2.0", status="done", fixed_in="aaa1111")["key"]
        t = self.store.update_ticket(k, {"status": "open"})
        self.assertFalse(any("shipped in" in w for w in t["warnings"]), t["warnings"])

    def test_no_warning_without_reopen(self):
        t = self.store.update_ticket(self.a, {"comment": "still fine"})
        self.assertEqual(t["warnings"], [])


class TestResolutionOnReopen(ShippedCase):
    def test_cleared_and_kept_in_history(self):
        t = self.store.update_ticket(self.a, {"status": "open"})
        self.assertIsNone(t["fixed_in"])
        self.assertIsNone(t["resolution_note"])
        self.assertTrue(any("cleared fixed_in and resolution_note" in w for w in t["warnings"]))
        hist = self.store.events(key=self.a)
        fx = [e for e in hist if e["field"] == "fixed_in"][-1]
        self.assertEqual((fx["old_value"], fx["new_value"]), ("abc1234", None))
        rn = [e for e in hist if e["field"] == "resolution_note"][-1]
        self.assertEqual(rn["body"], f"cleared on reopen; was: fixed {self.a}")
        # re-closing without a new fix now warns instead of carrying the stale SHA
        t = self.store.update_ticket(self.a, {"status": "done"})
        self.assertTrue(any("without fixed_in" in w for w in t["warnings"]))

    def test_values_in_same_request_win(self):
        t = self.store.update_ticket(self.a, {"status": "open", "resolution_note": "partly fixed"})
        self.assertEqual((t["fixed_in"], t["resolution_note"]), (None, "partly fixed"))

    def test_wontfix_reopen_also_clears(self):
        k = self.ticket(status="wontfix", resolution_note="by design")["key"]
        t = self.store.update_ticket(k, {"status": "open"})
        self.assertIsNone(t["resolution_note"])

    def test_closed_to_closed_keeps_resolution(self):
        t = self.store.update_ticket(self.a, {"status": "wontfix"})
        self.assertEqual(t["fixed_in"], "abc1234")


class TestStablePatchNotes(ShippedCase):
    def test_reopen_does_not_change_shipped_notes(self):
        self.store.update_ticket(self.a, {"status": "open", "comment": "regressed"})
        self.assertEqual(self.store.patchnotes("app", version="1.1.0", with_resolution=True), self.before_md)
        self.assertIn(f"Crash on save ({self.a}) — fixed {self.a}", self.before_md)
        data = self.store.patchnotes("app", version="1.1.0", fmt="json")
        item = next(i for s in data["sections"] for i in s["items"] if i["key"] == self.a)
        self.assertEqual((item["status"], item["current_status"], item["reopened"]), ("done", "open", True))
        self.assertEqual(item["fixed_in"], "abc1234")  # what it shipped with
        other = next(i for s in data["sections"] for i in s["items"] if i["key"] == self.b)
        self.assertFalse(other["reopened"])
        self.assertEqual(data["done_count"], 2)

    def test_retarget_does_not_change_shipped_notes(self):
        self.store.update_ticket(self.b, {"target_release": "1.2.0"})
        self.assertEqual(self.store.patchnotes("app", version="1.1.0", with_resolution=True), self.before_md)

    def test_late_done_ticket_still_added(self):
        k = self.ticket(title="Late fix", target_release="1.1.0", status="done", fixed_in="fff0000")["key"]
        self.assertIn(f"Late fix ({k})", self.store.patchnotes("app", version="1.1.0"))

    def test_regressed_then_fixed_again_in_next_release(self):
        self.store.create_release("app", {"version": "1.2.0"})
        self.store.update_ticket(self.a, {"status": "open", "target_release": "1.2.0"})
        self.store.update_ticket(self.a, {"status": "done", "fixed_in": "9999999", "resolution_note": "really"})
        self.assertIn(f"({self.a}) — fixed {self.a}",
                      self.store.patchnotes("app", version="1.1.0", with_resolution=True))
        self.assertIn(f"({self.a}) — really", self.store.patchnotes("app", version="1.2.0", with_resolution=True))

    def test_release_reopen_makes_notes_live_again(self):
        self.store.update_ticket(self.a, {"status": "open"})
        self.store.update_release("app", "1.1.0", {"status": "planned", "reopen": True})
        self.assertNotIn(self.a, self.store.patchnotes("app", version="1.1.0"))
        self.store.update_ticket(self.a, {"target_release": "1.2.0"})
        self.store.ship_release("app", "1.1.0", {})
        md = self.store.patchnotes("app", version="1.1.0")
        self.assertNotIn(self.a, md)
        self.assertIn(self.b, md)

    def test_since_notes_include_snapshot_only_by_version(self):
        self.store.update_ticket(self.a, {"status": "open"})
        md = self.store.patchnotes("app", since="2000-01-01")
        self.assertNotIn(self.a, md)  # 'since' lists what is done now
        self.assertIn(self.b, md)

    def test_draft_shows_live_state(self):
        self.store.update_ticket(self.a, {"status": "open"})
        self.assertIn(f"({self.a}) [open]", self.store.patchnotes("app", version="1.1.0", draft=True))


class TestMigrationBackfill(unittest.TestCase):
    def test_backfills_shipped_releases(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            conn = db.connect(path)
            for v in sorted(db.MIGRATIONS):
                if v >= 13:
                    break
                m = db.MIGRATIONS[v]
                for stmt in (m if isinstance(m, list) else db._split(m)):
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version={v}")
            conn.execute("INSERT INTO projects(slug, name, key_prefix, created_at, updated_at)"
                         " VALUES ('old','Old','OLD','x','x')")
            conn.execute("INSERT INTO releases(project_id, version, status, released_at, created_at, updated_at)"
                         " VALUES (1,'1.0.0','released','2026-01-01T00:00:00.000Z','x','x')")
            conn.execute("INSERT INTO releases(project_id, version, status, created_at, updated_at)"
                         " VALUES (1,'1.1.0','planned','x','x')")
            for key, status, rel in (("OLD-1", "done", "1.0.0"), ("OLD-2", "open", "1.0.0"),
                                     ("OLD-3", "done", "1.1.0")):
                conn.execute("INSERT INTO tickets(project_id, key, title, type, urgency, status, target_release,"
                             " fixed_in, created_at, updated_at) VALUES (1,?,?,'bug','P2',?,?,'abc1234','x','x')",
                             (key, key, status, rel))
            conn.close()
            store = Store(path)
            try:
                rows = store.read().execute("SELECT r.version, t.key, rt.fixed_in FROM release_tickets rt"
                                            " JOIN releases r ON r.id=rt.release_id"
                                            " JOIN tickets t ON t.id=rt.ticket_id").fetchall()
                self.assertEqual([tuple(r) for r in rows], [("1.0.0", "OLD-1", "abc1234")])
                self.assertEqual(db.schema_version(store.read()), db.SCHEMA_VERSION)
            finally:
                store.close()


class TestHTTPAndCLI(HTTPCase):
    def test_http_warning_and_cli_stderr(self):
        self.call("POST", "/api/v1/projects/app/releases", {"version": "0.1.0"})
        self.call("PATCH", f"/api/v1/tickets/{self.key}",
                  {"status": "done", "target_release": "0.1.0", "fixed_in": "abc1234"})
        self.call("POST", "/api/v1/projects/app/releases/0.1.0/ship", {})
        status, body, _ = self.call("PATCH", f"/api/v1/tickets/{self.key}", {"status": "open"})
        self.assertEqual(status, 200, body)
        self.assertTrue(any("shipped in 0.1.0" in w for w in body["warnings"]), body)
        self.assertIsNone(body["fixed_in"])
        self.call("PATCH", f"/api/v1/tickets/{self.key}", {"status": "done", "fixed_in": "abc1234"})
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        err = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            cli.main(["ticket", "update", self.key, "--status", "open"])
        self.assertIn(f"warning: {self.key} shipped in 0.1.0", err.getvalue())
        conn = sqlite3.connect(self.cfg.db_path)
        try:
            n = conn.execute("SELECT COUNT(*) FROM release_tickets").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main()
