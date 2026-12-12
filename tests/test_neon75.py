"""NEON-75: suggest-release skips planned pre-releases by default; reasoning matches urgency and type."""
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
from neon.store import FIX_TYPES, TYPES, URGENCIES  # noqa: E402

PLANNED = ("2.0.1-beta", "2.0.5", "2.0.9", "2.1.0-rc.1", "2.3.0")


class TestPrereleasesSkipped(StoreCase):
    def setUp(self):
        super().setUp()
        self.store.update_project("app", {"version": "2.0.0"})
        for v in PLANNED:
            self.store.create_release("app", {"version": v})

    def s(self, urgency, type_, **kw):
        return self.store.suggest_release("app", urgency, type_, **kw)

    def test_ticket_scenario(self):
        r = self.s("P2", "bug")
        self.assertEqual((r["suggested_release"], r["kind"], r["release_exists"]), ("2.3.0", "minor", True))
        self.assertIn("2.1.0-rc.1 was not considered", r["reasoning"])
        r = self.s("P1", "bug")
        self.assertEqual((r["suggested_release"], r["kind"], r["release_exists"]), ("2.0.5", "patch", True))
        self.assertIn("2.0.1-beta was not considered", r["reasoning"])
        self.assertEqual(r["skipped_prereleases"], ["2.0.1-beta", "2.1.0-rc.1"])
        self.assertEqual(r["planned_releases"], list(PLANNED))

    def test_opt_in_includes_prereleases(self):
        r = self.s("P2", "bug", include_prereleases=True)
        self.assertEqual(r["suggested_release"], "2.1.0-rc.1")
        self.assertEqual(r["skipped_prereleases"], [])
        self.assertNotIn("not considered", r["reasoning"])
        self.assertEqual(self.s("P1", "bug", include_prereleases=True)["suggested_release"], "2.0.1-beta")

    def test_hotfix_and_backlog_unaffected(self):
        self.assertEqual(self.s("P0", "bug")["suggested_release"], "2.0.1")
        self.assertEqual(self.s("P3", "feature")["suggested_release"], "backlog")

    def test_only_prereleases_planned_suggests_final_version(self):
        self.store.update_release("app", "2.0.5", {"status": "cancelled"})
        self.store.update_release("app", "2.0.9", {"status": "cancelled"})
        r = self.s("P1", "bug")
        self.assertEqual((r["suggested_release"], r["release_exists"]), ("2.0.1", False))
        self.assertIn("2.0.1-beta was not considered", r["reasoning"])


class TestReasoning(StoreCase):
    def test_reasoning_names_actual_urgency_and_type(self):
        for urgency in URGENCIES:
            for type_ in TYPES:
                with self.subTest(urgency=urgency, type=type_):
                    r = self.store.suggest_release("app", urgency, type_)
                    self.assertTrue(r["reasoning"].startswith(urgency), r["reasoning"])
                    for other in set(URGENCIES) - {urgency}:
                        self.assertNotIn(other, r["reasoning"])
                    if urgency != "P0":
                        self.assertIn(type_, r["reasoning"])

    def test_p1_non_fix_goes_to_minor_with_matching_reason(self):
        for type_ in set(TYPES) - set(FIX_TYPES):
            with self.subTest(type=type_):
                r = self.store.suggest_release("app", "P1", type_)
                self.assertEqual((r["suggested_release"], r["kind"]), ("1.3.0", "minor"))
                self.assertIn("next minor", r["reasoning"])
                self.assertNotIn("workaround", r["reasoning"])
        r = self.store.suggest_release("app", "P1", "question")
        self.assertIn("not a fix", r["reasoning"])

    def test_p1_fix_goes_to_patch(self):
        for type_ in FIX_TYPES:
            r = self.store.suggest_release("app", "P1", type_)
            self.assertEqual((r["suggested_release"], r["kind"]), ("1.2.4", "patch"))

    def test_planned_release_mentioned(self):
        self.store.create_release("app", {"version": "1.4.0"})
        r = self.store.suggest_release("app", "P2", "bug")
        self.assertEqual(r["suggested_release"], "1.4.0")
        self.assertIn("1.4.0 is already planned", r["reasoning"])


class TestHTTPAndCLI(HTTPCase):
    def setUp(self):
        super().setUp()
        self.call("PATCH", "/api/v1/projects/app", {"version": "2.0.0"})
        for v in PLANNED:
            self.call("POST", "/api/v1/projects/app/releases", {"version": v})

    def test_http_default_and_opt_in(self):
        base = "/api/v1/projects/app/suggest-release?urgency=P2&type=bug"
        status, body, _ = self.call("GET", base)
        self.assertEqual((status, body["suggested_release"]), (200, "2.3.0"))
        status, body, _ = self.call("GET", base + "&include_prereleases=1")
        self.assertEqual((status, body["suggested_release"]), (200, "2.1.0-rc.1"))

    def test_cli_flag(self):
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        for extra, want in (([], "2.0.5"), (["--include-prereleases"], "2.0.1-beta")):
            buf = io.StringIO()
            with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                    redirect_stdout(buf):
                cli.main(["suggest-release", "--urgency", "P1", "--type", "bug", *extra])
            self.assertEqual(json.loads(buf.getvalue())["suggested_release"], want)


if __name__ == "__main__":
    unittest.main()
