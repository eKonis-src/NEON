"""NEON-47: strict SemVer 2.0 parsing (no leading zeros) and SemVer precedence for releases."""
from __future__ import annotations

import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon.store import Conflict, Invalid, _semver_key, is_semver, parse_semver  # noqa: E402

VALID = ["0.0.0", "1.2.3", "10.20.30", "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-0.3.7", "1.0.0-x.7.z.92",
         "1.0.0-x-y-z.--", "1.0.0-alpha+001", "1.0.0+20130313144700", "1.0.0-beta+exp.sha.5114f85",
         "1.0.0+21AF26D3----117B344092BD", "1.0.0+build-5", "1.0.0-0a.1"]
INVALID = ["01.2.4", "1.02.4", "1.2.04", "00.0.0", "1.0.0-01", "1.0.0-alpha.01", "1.2", "1.2.3.4", "v1.2.3",
           "1.0.0-", "1.0.0+", "1.0.0-a..b", "1.0.0+a..b", "1.0.0-a+b+c", "1.0.0-ä", " 1.0.0", "", None,
           "1.0.0-alpha_beta", "١.2.3"]


class TestStrictParse(unittest.TestCase):
    def test_valid(self):
        for v in VALID:
            with self.subTest(v=v):
                self.assertTrue(is_semver(v))
                parse_semver(v)

    def test_invalid(self):
        for v in INVALID:
            with self.subTest(v=v):
                self.assertFalse(is_semver(v))
                with self.assertRaises(Invalid):
                    parse_semver(v)

    def test_leading_zero_message_explains(self):
        with self.assertRaises(Invalid) as cm:
            parse_semver("01.2.4")
        self.assertIn("leading zeros", str(cm.exception))


class TestPrecedence(unittest.TestCase):
    def test_spec_order(self):
        # the example chain from semver.org section 11, plus the release after it
        chain = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2",
                 "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "1.0.1-0", "1.0.1", "1.1.0", "2.0.0"]
        for a, b in zip(chain, chain[1:], strict=False):
            with self.subTest(a=a, b=b):
                self.assertLess(_semver_key(a), _semver_key(b))
        self.assertEqual(sorted(reversed(chain), key=_semver_key), chain)

    def test_build_metadata_ignored(self):
        self.assertEqual(_semver_key("1.0.0+build-5"), _semver_key("1.0.0"))
        self.assertEqual(_semver_key("1.0.0-rc.1+b.2"), _semver_key("1.0.0-rc.1"))
        self.assertLess(_semver_key("1.0.0-rc.1+zzz"), _semver_key("1.0.0"))

    def test_alpha_before_rc(self):
        self.assertLess(_semver_key("1.0.0-alpha"), _semver_key("1.0.0-rc.1"))

    def test_numeric_identifiers_numerically_and_below_alphanumeric(self):
        self.assertLess(_semver_key("1.0.0-2"), _semver_key("1.0.0-10"))
        self.assertLess(_semver_key("1.0.0-999"), _semver_key("1.0.0-a"))
        self.assertLess(_semver_key("1.0.0-B"), _semver_key("1.0.0-a"))  # ASCII order

    def test_non_versions_last(self):
        self.assertLess(_semver_key("999.0.0"), _semver_key("backlog"))
        self.assertLess(_semver_key("999.0.0"), _semver_key("garbage"))


class TestStoreStrict(StoreCase):
    def test_new_versions_rejected_with_leading_zeros(self):
        with self.assertRaises(Invalid):
            self.store.create_release("app", {"version": "01.2.4"})
        with self.assertRaises(Invalid):
            self.store.create_project({"slug": "p2", "key_prefix": "PTWO", "version": "1.02.0"})
        with self.assertRaises(Invalid):
            self.store.update_project("app", {"version": "01.2.4"})
        with self.assertRaises(Invalid):
            self.ticket(target_release="01.2.4")
        t = self.ticket()
        with self.assertRaises(Invalid):
            self.store.update_ticket(t["key"], {"target_release": "1.2.4-01"})
        with self.assertRaises(Invalid):
            self.store.ship_release("app", "01.2.4", {"create": True})
        self.assertEqual(self.store.list_releases("app"), [])

    def test_carry_over_target_must_be_strict(self):
        self.store.create_release("app", {"version": "1.2.4"})
        self.ticket(target_release="1.2.4")
        with self.assertRaises(Invalid):
            self.store.ship_release("app", "1.2.4", {"carry_over_to": "01.3.0"})
        self.assertEqual(self.store.list_releases("app")[0]["status"], "planned")

    def test_full_semver_accepted(self):
        rel = self.store.create_release("app", {"version": "2.0.0-rc.1+build.7"})
        self.assertEqual(rel["version"], "2.0.0-rc.1+build.7")
        self.assertEqual(self.ticket(target_release="2.0.0-rc.1+build.7")["target_release"], "2.0.0-rc.1+build.7")

    def test_same_precedence_release_conflicts(self):
        self.store.create_release("app", {"version": "1.2.4"})
        with self.assertRaises(Conflict) as cm:
            self.store.create_release("app", {"version": "1.2.4+build.7"})
        self.assertIn("1.2.4", str(cm.exception))
        with self.assertRaises(Conflict):
            self.store.ship_release("app", "1.2.4+b", {"create": True})
        self.store.create_release("app", {"version": "1.2.5-rc.1"})  # a pre-release is a different version

    def test_release_list_in_semver_order(self):
        for v in ("1.3.0", "1.3.0-rc.1", "1.3.0-alpha", "1.3.0-beta.11", "1.3.0-beta.2", "1.2.10", "1.2.9"):
            self.store.create_release("app", {"version": v})
        self.assertEqual([r["version"] for r in self.store.list_releases("app")],
                         ["1.2.9", "1.2.10", "1.3.0-alpha", "1.3.0-beta.2", "1.3.0-beta.11", "1.3.0-rc.1", "1.3.0"])

    def test_shipping_later_prerelease_bumps_version(self):
        self.store.update_project("app", {"version": "2.0.0-beta"})
        out = self.store.ship_release("app", "2.0.0-rc.1", {"create": True})
        self.assertEqual(out["project_version"], "2.0.0-rc.1")
        out = self.store.ship_release("app", "2.0.0-alpha", {"create": True})  # older: no bump
        self.assertEqual(out["project_version"], "2.0.0-rc.1")
        out = self.store.ship_release("app", "2.0.0", {"create": True})
        self.assertEqual(out["project_version"], "2.0.0")

    def test_build_metadata_ship_does_not_bump(self):
        self.store.update_project("app", {"version": "1.3.0"})
        out = self.store.ship_release("app", "1.3.0+build-5", {"create": True})
        self.assertEqual(out["project_version"], "1.3.0")


class TestLegacyRows(StoreCase):
    """Versions accepted before NEON-47 may sit in deployed databases: reading them never fails."""

    def setUp(self):
        super().setUp()
        conn = sqlite3.connect(self.db_path)
        pid = conn.execute("SELECT id FROM projects WHERE slug='app'").fetchone()[0]
        for v, status in (("01.2.4", "planned"), ("1.3.0-01", "planned"), ("1.0.0-", "released")):
            # '1.0.0-' was never valid; seed it anyway to prove odd rows cannot crash a read
            conn.execute("INSERT INTO releases(project_id, version, status, notes, released_at, created_at,"
                         " updated_at) VALUES (?,?,?,'',?,'x','x')",
                         (pid, v, status, "2026-01-01T00:00:00.000Z" if status == "released" else None))
        conn.execute("UPDATE projects SET version='01.2.3' WHERE id=?", (pid,))
        conn.commit()
        conn.close()

    def test_reads_do_not_crash(self):
        versions = [r["version"] for r in self.store.list_releases("app")]
        self.assertEqual(set(versions), {"01.2.4", "1.3.0-01", "1.0.0-"})
        self.assertEqual(versions[:2], ["01.2.4", "1.3.0-01"])
        self.store.summary("app")
        self.store.ticket_stats("app", {})
        self.store.list_tickets("app", {"sort": "release,urgency"})
        out = self.store.suggest_release("app", "P1", "bug")
        self.assertEqual(out["current_version"], "01.2.3")
        self.assertEqual(out["suggested_release"], "01.2.4")  # the planned legacy patch release
        self.store.suggest_release("app", "P2", "feature")

    def test_existing_legacy_release_still_addressable(self):
        t = self.ticket(target_release="01.2.4")  # the release exists: allowed
        self.store.update_ticket(t["key"], {"status": "done", "fixed_in": "abc1234"})
        self.assertIn(t["key"], self.store.patchnotes("app", version="01.2.4"))
        self.store.update_release("app", "01.2.4", {"title": "legacy"})
        out = self.store.ship_release("app", "01.2.4", {})
        self.assertEqual(out["release"]["status"], "released")
        self.assertEqual(out["project_version"], "01.2.4")  # 1.2.4 > 1.2.3
        self.store.update_project("app", {"version": "01.2.4", "name": "App"})  # unchanged legacy value is fine
        with self.assertRaises(Invalid):
            self.ticket(target_release="01.9.9")  # no such release: must be strict

    def test_new_release_equal_to_legacy_conflicts(self):
        with self.assertRaises(Conflict):
            self.store.create_release("app", {"version": "1.2.4"})


class TestHTTP(HTTPCase):
    def test_leading_zero_rejected_400(self):
        status, body, _ = self.call("POST", "/api/v1/projects/app/releases", {"version": "01.2.4"})
        self.assertEqual(status, 400, body)
        self.assertIn("leading zeros", body["error"])
        status, body, _ = self.call("POST", "/api/v1/projects/app/releases", {"version": "1.0.0-alpha"})
        self.assertEqual(status, 201, body)
        status, body, _ = self.call("POST", "/api/v1/projects/app/releases", {"version": "1.0.0-rc.1"})
        self.assertEqual(status, 201, body)
        status, body, _ = self.call("POST", "/api/v1/projects/app/releases", {"version": "1.0.0-rc.1+b.5"})
        self.assertEqual(status, 409, body)
        status, body, _ = self.call("GET", "/api/v1/projects/app/releases")
        self.assertEqual([r["version"] for r in body], ["1.0.0-alpha", "1.0.0-rc.1"])


if __name__ == "__main__":
    unittest.main()
