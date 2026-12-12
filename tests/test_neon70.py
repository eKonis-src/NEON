"""NEON-70: shipping a cancelled release is refused (409) unless explicitly confirmed with reopen."""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon import cli  # noqa: E402
from neon.store import Conflict, Invalid  # noqa: E402


class TestStore(StoreCase):
    def setUp(self):
        super().setUp()
        self.store.create_release("app", {"version": "1.5.0", "status": "cancelled"})

    def test_refused_without_flag_and_nothing_changes(self):
        events = len(self.store.events("app"))
        with self.assertRaises(Conflict) as cm:
            self.store.ship_release("app", "1.5.0", {})
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("cancelled", str(cm.exception))
        self.assertIn("--reopen", str(cm.exception))
        rel = self.store.list_releases("app")[0]
        self.assertEqual((rel["status"], rel["released_at"]), ("cancelled", None))
        self.assertEqual(self.store.get_project("app")["version"], "1.2.3")
        self.assertEqual(len(self.store.events("app")), events)

    def test_force_and_carry_do_not_bypass(self):
        t = self.ticket(target_release="1.5.0")
        for payload in ({"force": True}, {"carry_over_to": "1.6.0"}, {"create": True}):
            with self.subTest(payload=payload), self.assertRaises(Conflict):
                self.store.ship_release("app", "1.5.0", payload)
        self.assertEqual(self.store.get_ticket(t["key"])["target_release"], "1.5.0")

    def test_reopen_ships_and_is_audited(self):
        out = self.store.ship_release("app", "1.5.0", {"reopen": True}, actor="rel")
        self.assertEqual(out["release"]["status"], "released")
        self.assertIsNotNone(out["release"]["released_at"])
        self.assertEqual(out["project_version"], "1.5.0")
        shipped = [e for e in self.store.events("app") if e["kind"] == "release_shipped"]
        self.assertEqual(shipped[-1]["body"], "was cancelled; shipped with reopen")

    def test_moving_back_to_planned_then_ship_works(self):
        self.store.update_release("app", "1.5.0", {"status": "planned"})
        self.assertEqual(self.store.ship_release("app", "1.5.0", {})["release"]["status"], "released")

    def test_reopen_flag_harmless_on_planned_release(self):
        self.store.create_release("app", {"version": "1.6.0"})
        out = self.store.ship_release("app", "1.6.0", {"reopen": True})
        self.assertEqual(out["release"]["status"], "released")
        ev = [e for e in self.store.events("app") if e["kind"] == "release_shipped"][-1]
        self.assertIsNone(ev["body"])

    def test_reopen_must_be_boolean(self):
        with self.assertRaises(Invalid):
            self.store.ship_release("app", "1.5.0", {"reopen": "yes"})


class TestHTTPAndCLI(HTTPCase):
    def setUp(self):
        super().setUp()
        self.call("POST", "/api/v1/projects/app/releases", {"version": "1.5.0", "status": "cancelled"})

    def test_http_409_then_reopen(self):
        status, body, _ = self.call("POST", "/api/v1/projects/app/releases/1.5.0/ship", {})
        self.assertEqual(status, 409, body)
        self.assertIn("reopen", body["error"])
        status, body, _ = self.call("POST", "/api/v1/projects/app/releases/1.5.0/ship", {"reopen": True})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["release"]["status"], "released")

    def test_cli_reopen_flag(self):
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]):
            with self.assertRaises(SystemExit) as cm:
                cli.main(["release", "ship", "1.5.0"])
            self.assertIn("409", str(cm.exception.code))
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli.main(["release", "ship", "1.5.0", "--reopen"])
        self.assertEqual(json.loads(buf.getvalue())["release"]["status"], "released")


if __name__ == "__main__":
    unittest.main()
