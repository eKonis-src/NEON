"""NEON-3: releasing only happens through the ship flow (no status=released via create/update)."""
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
from neon.store import Invalid


class TestNoReleaseBypass(StoreCase):
    def test_update_to_released_is_refused(self):
        self.store.create_release("app", {"version": "1.2.4"})
        self.ticket(target_release="1.2.4")
        with self.assertRaisesRegex(Invalid, r"neon release ship 1\.2\.4.*/ship"):
            self.store.update_release("app", "1.2.4", {"status": "released"}, actor="rm")
        # nothing changed: still planned, no release date, project version untouched, no event
        rel = self.store.list_releases("app")[0]
        self.assertEqual((rel["status"], rel["released_at"]), ("planned", None))
        self.assertEqual(self.store.get_project("app")["version"], "1.2.3")
        kinds = [e["kind"] for e in self.store.events("app")]
        self.assertNotIn("release_shipped", kinds)
        self.assertNotIn("release_updated", kinds)

    def test_update_to_released_refused_even_with_other_fields(self):
        self.store.create_release("app", {"version": "1.2.4", "title": "old"})
        with self.assertRaises(Invalid):
            self.store.update_release("app", "1.2.4", {"status": "released", "title": "new"})
        self.assertEqual(self.store.list_releases("app")[0]["title"], "old")

    def test_other_status_updates_still_work(self):
        self.store.create_release("app", {"version": "1.2.4"})
        rel = self.store.update_release("app", "1.2.4", {"status": "in_progress"})
        self.assertEqual((rel["status"], rel["released_at"]), ("in_progress", None))
        rel = self.store.update_release("app", "1.2.4", {"status": "cancelled"})
        self.assertEqual(rel["status"], "cancelled")

    def test_create_as_released_is_refused(self):
        with self.assertRaisesRegex(Invalid, r"neon release ship 1\.3\.0.*--create"):
            self.store.create_release("app", {"version": "1.3.0", "status": "released"})
        self.assertEqual(self.store.list_releases("app"), [])
        for version, status in (("1.4.0", "planned"), ("1.5.0", "in_progress"), ("1.6.0", "cancelled")):
            rel = self.store.create_release("app", {"version": version, "status": status})
            self.assertEqual((rel["status"], rel["released_at"]), (status, None))

    def test_ship_is_the_single_path(self):
        self.store.create_release("app", {"version": "1.3.0"})
        out = self.store.ship_release("app", "1.3.0", {}, actor="rm")
        self.assertEqual((out["release"]["status"], out["project_version"]), ("released", "1.3.0"))
        self.assertIn("release_shipped", [e["kind"] for e in self.store.events("app")])


class TestNoReleaseBypassCLI(unittest.TestCase):
    def test_cli_passes_status_released_through_to_server(self):
        # The CLI does not hide 'released'; the server answers 400 pointing to `release ship`.
        calls = []
        with mock.patch.object(cli.Client, "request", lambda _c, *a: calls.append(a)):
            cli.run(["--url", "http://127.0.0.1:1", "-p", "app", "release", "update", "1.0.0", "--status", "released"])
        self.assertEqual(calls, [("PATCH", "/api/v1/projects/app/releases/1.0.0", {"status": "released"})])


class TestNoReleaseBypassHTTP(unittest.TestCase):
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

    def test_patch_and_create_released_are_400(self):
        self.assertEqual(self.call("POST", "/api/v1/projects", {"slug": "n3", "key_prefix": "NTH"})[0], 201)
        self.assertEqual(self.call("POST", "/api/v1/projects/n3/releases", {"version": "1.0.0"})[0], 201)
        status, err = self.call("PATCH", "/api/v1/projects/n3/releases/1.0.0", {"status": "released"})
        self.assertEqual(status, 400)
        self.assertIn("/ship", err["error"])
        status, err = self.call("POST", "/api/v1/projects/n3/releases", {"version": "1.1.0", "status": "released"})
        self.assertEqual(status, 400)
        self.assertIn("--create", err["error"])
        self.assertEqual(self.call("GET", "/api/v1/projects/n3")[1]["version"], "0.0.0")
        status, out = self.call("POST", "/api/v1/projects/n3/releases/1.0.0/ship", {})
        self.assertEqual((status, out["project_version"]), (200, "1.0.0"))


if __name__ == "__main__":
    unittest.main()
