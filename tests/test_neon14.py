"""NEON-14: resolution capture (fixed_in, resolution_note), write warnings, patch notes with resolution."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402

from neon import cli, db  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import Invalid, Store  # noqa: E402

NO_RELEASE = ("status is done but target_release is not set: "
              "this ticket won't appear in any versioned patch notes")


class TestMigration(unittest.TestCase):
    def test_migrates_v1_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "neon.db")
            conn = db.connect(path)
            for stmt in db._split(db.MIGRATIONS[1]):
                conn.execute(stmt)
            conn.execute("PRAGMA user_version=1")
            conn.execute("INSERT INTO projects(slug,name,key_prefix,created_at,updated_at)"
                         " VALUES ('old','old','OLD','t','t')")
            conn.execute("INSERT INTO tickets(project_id,key,title,type,urgency,created_at,updated_at)"
                         " VALUES (1,'OLD-1','legacy','bug','P2','t','t')")
            conn.close()
            store = Store(path)
            try:
                self.assertEqual(db.schema_version(store.read()), db.SCHEMA_VERSION)
                self.assertGreaterEqual(db.SCHEMA_VERSION, 6)
                t = store.get_ticket("OLD-1")
                self.assertIsNone(t["fixed_in"])
                self.assertIsNone(t["resolution_note"])
                t = store.update_ticket("OLD-1", {"fixed_in": "abc123"})
                self.assertEqual(t["fixed_in"], "abc123")
            finally:
                store.close()


class TestResolutionFields(StoreCase):
    def test_create_and_update_store_and_audit(self):
        t = self.ticket(fixed_in="https://example.test/pr/1", resolution_note="Saving no longer crashes.")
        self.assertEqual(t["fixed_in"], "https://example.test/pr/1")
        self.assertEqual(t["resolution_note"], "Saving no longer crashes.")
        self.store.update_ticket(t["key"], {"fixed_in": "deadbeef", "resolution_note": "Fixed for real."})
        events = {e["field"]: e for e in self.store.events(key=t["key"]) if e["kind"] == "ticket_updated"}
        self.assertEqual((events["fixed_in"]["old_value"], events["fixed_in"]["new_value"]),
                         ("https://example.test/pr/1", "deadbeef"))
        # long field: old and new text kept (NEON-69)
        self.assertEqual((events["resolution_note"]["old_value"], events["resolution_note"]["new_value"]),
                         ("Saving no longer crashes.", "Fixed for real."))
        self.assertEqual(self.store.get_ticket(t["key"])["resolution_note"], "Fixed for real.")

    def test_length_limits(self):
        with self.assertRaises(Invalid):
            self.ticket(fixed_in="x" * 501)
        with self.assertRaises(Invalid):
            self.ticket(resolution_note="x" * 5001)
        t = self.ticket(fixed_in="x" * 500, resolution_note="y" * 5000)
        with self.assertRaises(Invalid):
            self.store.update_ticket(t["key"], {"fixed_in": "x" * 501})


class TestWarnings(StoreCase):
    def test_always_present(self):
        t = self.ticket()
        self.assertEqual(t["warnings"], [])
        self.assertEqual(self.store.update_ticket(t["key"], {"status": "in_progress"})["warnings"], [])
        self.assertEqual(self.store.update_ticket(t["key"], {"status": "wontfix"})["warnings"], [])
        self.assertNotIn("warnings", self.store.get_ticket(t["key"]))

    def test_done_without_release_and_fixed_in(self):
        t = self.ticket()
        w = self.store.update_ticket(t["key"], {"status": "done"})["warnings"]
        self.assertEqual(len(w), 2)
        self.assertEqual(w[0], NO_RELEASE)
        self.assertIn("fixed_in", w[1])
        # never blocks the write
        self.assertEqual(self.store.get_ticket(t["key"])["status"], "done")

    def test_done_with_backlog_release(self):
        t = self.ticket(target_release="backlog", fixed_in="abc")
        w = self.store.update_ticket(t["key"], {"status": "done"})["warnings"]
        self.assertEqual(len(w), 1)
        self.assertIn("'backlog'", w[0])

    def test_done_with_release_without_fixed_in(self):
        t = self.ticket(target_release="1.3.0", status="done")
        self.assertEqual(len(t["warnings"]), 1)
        self.assertIn("fixed_in", t["warnings"][0])

    def test_done_complete_has_no_warnings(self):
        t = self.ticket(target_release="1.3.0")
        t = self.store.update_ticket(t["key"], {"status": "done", "fixed_in": "abc123",
                                                "resolution_note": "Fixed."})
        self.assertEqual(t["warnings"], [])

    def test_create_done_without_release(self):
        t = self.ticket(status="done", fixed_in="abc")
        self.assertEqual(t["warnings"], [NO_RELEASE])


class TestPatchnotesResolution(StoreCase):
    def setUp(self):
        super().setUp()
        a = self.ticket(title="Fix crash", component="store", target_release="1.3.0")
        self.store.update_ticket(a["key"], {"status": "done", "fixed_in": "abc123",
                                            "resolution_note": "Saving large files works again."})
        b = self.ticket(title="Fix typo", target_release="1.3.0")
        self.store.update_ticket(b["key"], {"status": "done"})
        self.ticket(title="Still open", target_release="1.3.0",
                    resolution_note="Planned workaround.")

    def test_default_markdown_unchanged(self):
        self.assertEqual(self.store.patchnotes("app", version="1.3.0"),
                         "# app 1.3.0\n\n## Bug fixes\n- **store:** Fix crash (APP-1)\n- Fix typo (APP-2)\n")

    def test_with_resolution(self):
        self.assertEqual(
            self.store.patchnotes("app", version="1.3.0", with_resolution=True),
            "# app 1.3.0\n\n## Bug fixes\n"
            "- **store:** Fix crash (APP-1) — Saving large files works again.\n- Fix typo (APP-2)\n")

    def test_with_resolution_and_draft(self):
        md = self.store.patchnotes("app", version="1.3.0", draft=True, with_resolution=True)
        self.assertIn("- **store:** Fix crash (APP-1) [done] — Saving large files works again.\n", md)
        self.assertIn("- Fix typo (APP-2) [done]\n", md)
        self.assertIn("- Still open (APP-3) [open] — Planned workaround.", md)
        plain = self.store.patchnotes("app", version="1.3.0", draft=True)
        self.assertNotIn(" — ", plain.split("\n", 1)[1])

    def test_json_items_include_resolution(self):
        data = self.store.patchnotes("app", version="1.3.0", fmt="json")
        items = {t["key"]: t for s in data["sections"] for t in s["items"]}
        self.assertEqual(items["APP-1"]["fixed_in"], "abc123")
        self.assertEqual(items["APP-1"]["resolution_note"], "Saving large files works again.")
        self.assertIsNone(items["APP-2"]["fixed_in"])
        self.assertIsNone(items["APP-2"]["resolution_note"])


class TestHTTP14(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"),
                         token="t0ken", backup_dir=os.path.join(cls.tmp.name, "bk"),
                         backup_max_age_hours=13, min_free_mb=1, max_body_bytes=8192)
        cls.httpd = make_server(cls.cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer t0ken")
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read().decode()
                return r.status, json.loads(raw) if "json" in r.headers["Content-Type"] else raw
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_flow(self):
        self.call("POST", "/api/v1/projects", {"slug": "web", "key_prefix": "WEB", "version": "1.0.0"})
        s, t = self.call("POST", "/api/v1/projects/web/tickets",
                         {"title": "Crash", "type": "bug", "urgency": "P1", "target_release": "1.0.1"})
        self.assertEqual((s, t["warnings"]), (201, []))
        s, t = self.call("PATCH", "/api/v1/tickets/WEB-1", {"status": "done"})
        self.assertEqual(s, 200)
        self.assertEqual(len(t["warnings"]), 1)
        s, t = self.call("PATCH", "/api/v1/tickets/WEB-1",
                         {"fixed_in": "abc123", "resolution_note": "No more crash."})
        self.assertEqual((s, t["warnings"]), (200, []))
        s, md = self.call("GET", "/api/v1/projects/web/patchnotes?version=1.0.1")
        self.assertNotIn("No more crash", md)
        s, md = self.call("GET", "/api/v1/projects/web/patchnotes?version=1.0.1&with_resolution=1")
        self.assertIn("- Crash (WEB-1) — No more crash.", md)
        s, md = self.call("GET", "/api/v1/projects/web/patchnotes?version=1.0.1&with_resolution=1&draft=1")
        self.assertIn("- Crash (WEB-1) [done] — No more crash.", md)


class TestCLI14(unittest.TestCase):
    def test_flags_map_to_payload(self):
        with mock.patch.object(cli.Client, "request", return_value={"key": "X-1", "warnings": []}) as req:
            cli.run(["-p", "app", "ticket", "update", "X-1", "--status", "done",
                     "--fixed-in", "abc123", "--resolution", "Fixed."])
        body = req.call_args[0][2]
        self.assertEqual((body["fixed_in"], body["resolution_note"]), ("abc123", "Fixed."))

    def test_patchnotes_with_resolution_flag(self):
        with mock.patch.object(cli.Client, "request", return_value="# notes\n") as req:
            cli.run(["-p", "app", "patchnotes", "--version", "1.0.0", "--draft", "--with-resolution"])
        q = req.call_args[1]["query"]
        self.assertEqual((q["with_resolution"], q["draft"]), ("1", "1"))
        with mock.patch.object(cli.Client, "request", return_value="# notes\n") as req:
            cli.run(["-p", "app", "patchnotes", "--version", "1.0.0"])
        self.assertIsNone(req.call_args[1]["query"]["with_resolution"])

    def test_warnings_go_to_stderr(self):
        out = {"key": "X-1", "warnings": [NO_RELEASE]}
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "run", return_value=out), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(cli.main([]), 0)
        self.assertIn(f"neon: warning: {NO_RELEASE}", stderr.getvalue())
        self.assertEqual(json.loads(stdout.getvalue())["warnings"], [NO_RELEASE])


if __name__ == "__main__":
    unittest.main()
