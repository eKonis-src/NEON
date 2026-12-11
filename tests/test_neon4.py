"""NEON-4: un-releasing a release needs reopen=true and clears released_at."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from test_neon import StoreCase

from neon import cli
from neon.config import Config
from neon.server import make_server
from neon.store import Conflict, Invalid


class TestReopen(StoreCase):
    def shipped(self, version="1.2.4"):
        self.store.create_release("app", {"version": version})
        self.store.ship_release("app", version, {}, actor="rm")

    def test_leaving_released_without_reopen_is_409(self):
        self.shipped()
        for status in ("planned", "in_progress", "cancelled"):
            with self.assertRaisesRegex(Conflict, r"reopen=true.*--reopen"):
                self.store.update_release("app", "1.2.4", {"status": status})
        rel = self.store.list_releases("app")[0]
        self.assertEqual(rel["status"], "released")
        self.assertTrue(rel["released_at"])
        self.assertNotIn("release_reopened", [e["kind"] for e in self.store.events("app")])

    def test_reopen_must_be_boolean(self):
        self.shipped()
        for bad in ("yes", 1, None):
            with self.assertRaises(Invalid):
                self.store.update_release("app", "1.2.4", {"status": "planned", "reopen": bad})
        self.assertEqual(self.store.list_releases("app")[0]["status"], "released")

    def test_reopen_clears_released_at_and_records_event(self):
        self.shipped()
        rel = self.store.update_release("app", "1.2.4", {"status": "planned", "reopen": True}, actor="rm")
        self.assertEqual((rel["status"], rel["released_at"]), ("planned", None))
        self.assertEqual(rel["warnings"],
                         ["project version stays at 1.2.4; set it with project update if needed"])
        self.assertEqual(self.store.get_project("app")["version"], "1.2.4")  # not rolled back
        ev = [e for e in self.store.events("app") if e["kind"] == "release_reopened"]
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["actor"], ev[0]["field"], ev[0]["old_value"], ev[0]["new_value"]),
                         ("rm", "1.2.4.status", "released", "planned"))
        self.assertIn("was released at", ev[0]["body"])
        open_versions = [r["version"] for r in self.store.summary("app")["open_releases"]]
        self.assertEqual(open_versions, ["1.2.4"])
        # it can be shipped again through the normal flow
        out = self.store.ship_release("app", "1.2.4", {})
        self.assertEqual(out["release"]["status"], "released")
        self.assertTrue(out["release"]["released_at"])

    def test_reopen_older_release_has_no_warning(self):
        self.shipped("1.0.9")  # older than the project version: no bump happened
        rel = self.store.update_release("app", "1.0.9", {"status": "cancelled", "reopen": True})
        self.assertEqual((rel["status"], rel["released_at"], rel["warnings"]), ("cancelled", None, []))

    def test_other_updates_unaffected(self):
        self.shipped()
        rel = self.store.update_release("app", "1.2.4", {"notes": "shipped notes"})
        self.assertEqual((rel["status"], rel["notes"]), ("released", "shipped notes"))
        self.assertNotIn("warnings", rel)
        self.store.create_release("app", {"version": "1.3.0"})
        rel = self.store.update_release("app", "1.3.0", {"status": "in_progress", "reopen": True})
        self.assertEqual((rel["status"], rel["released_at"]), ("in_progress", None))
        self.assertNotIn("warnings", rel)

    def test_open_release_filters_hide_legacy_rows_with_release_date(self):
        self.store.create_release("app", {"version": "1.3.0"})
        self.store.create_release("app", {"version": "1.4.0"})
        with self.store.tx() as conn:  # a row left behind by the old bug
            conn.execute("UPDATE releases SET released_at='2026-01-01T00:00:00.000Z' WHERE version='1.3.0'")
        self.assertEqual([r["version"] for r in self.store.list_releases("app", status="planned,in_progress")],
                         ["1.4.0"])
        self.assertEqual([r["version"] for r in self.store.summary("app")["open_releases"]], ["1.4.0"])
        # still visible when listing everything (nothing is hidden for good)
        self.assertEqual([r["version"] for r in self.store.list_releases("app")], ["1.3.0", "1.4.0"])


class TestReopenCLI(unittest.TestCase):
    def test_reopen_flag(self):
        calls = []
        with mock.patch.object(cli.Client, "request", lambda _c, *a: calls.append(a)):
            for extra in ([], ["--reopen"]):
                cli.run(["--url", "http://127.0.0.1:1", "-p", "app", "release", "update", "1.0.0",
                         "--status", "planned", *extra])
        self.assertEqual(calls, [
            ("PATCH", "/api/v1/projects/app/releases/1.0.0", {"status": "planned"}),
            ("PATCH", "/api/v1/projects/app/releases/1.0.0", {"status": "planned", "reopen": True})])


class TestReopenHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"),
                         token="t0ken", backup_dir=os.path.join(cls.tmp.name, "bk"),
                         backup_max_age_hours=13, min_free_mb=1, max_body_bytes=4096)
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
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_reopen_flow(self):
        base = "/api/v1/projects/n4/releases"
        self.assertEqual(self.call("POST", "/api/v1/projects", {"slug": "n4", "key_prefix": "NFR"})[0], 201)
        self.assertEqual(self.call("POST", base, {"version": "1.2.1"})[0], 201)
        self.assertEqual(self.call("POST", f"{base}/1.2.1/ship", {})[0], 200)
        status, err = self.call("PATCH", f"{base}/1.2.1", {"status": "planned"})
        self.assertEqual(status, 409)
        self.assertIn("reopen", err["error"])
        self.assertEqual(self.call("PATCH", f"{base}/1.2.1", {"status": "planned", "reopen": "true"})[0], 400)
        status, rel = self.call("PATCH", f"{base}/1.2.1", {"status": "planned", "reopen": True})
        self.assertEqual((status, rel["status"], rel["released_at"]), (200, "planned", None))
        self.assertEqual(rel["warnings"], ["project version stays at 1.2.1; set it with project update if needed"])
        summary = self.call("GET", "/api/v1/projects/n4/summary")[1]
        self.assertEqual([(r["version"], r["released_at"]) for r in summary["open_releases"]], [("1.2.1", None)])


if __name__ == "__main__":
    unittest.main()
