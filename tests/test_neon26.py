"""NEON-26: per-project settings and the triage autonomy policy (needs_review queue)."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402

from neon import cli, db  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import DEFAULT_MIN_CONFIDENCE, Invalid, Store  # noqa: E402

DEFAULT_RULE = {"auto_apply_min_confidence": DEFAULT_MIN_CONFIDENCE}


class TestSettings(StoreCase):
    def test_defaults_are_effective(self):
        p = self.store.get_project("app")
        self.assertEqual(p["settings"]["triage_policy"],
                         {"type": DEFAULT_RULE, "urgency": DEFAULT_RULE, "target_release": DEFAULT_RULE})
        self.assertEqual(self.store.list_projects()[0]["settings"], p["settings"])
        self.assertEqual(self.store.summary("app")["project"]["settings"], p["settings"])

    def test_update_normalises_and_merges(self):
        p = self.store.update_project("app", {"settings": {"triage_policy": {
            "urgency": {"auto_apply_min_confidence": 0.8}, "type": "auto", "target_release": "suggest"}}})
        self.assertEqual(p["settings"]["triage_policy"], {
            "urgency": {"auto_apply_min_confidence": 0.8}, "type": "auto", "target_release": "suggest"})
        # dotted path changes one field; a bare number is shorthand for the threshold
        p = self.store.update_project("app", {"settings": {"triage_policy.type": 0.9}})
        self.assertEqual(p["settings"]["triage_policy"]["type"], {"auto_apply_min_confidence": 0.9})
        self.assertEqual(p["settings"]["triage_policy"]["target_release"], "suggest")
        # null resets a field, then the whole key, to the default
        p = self.store.update_project("app", {"settings": {"triage_policy.target_release": None}})
        self.assertEqual(p["settings"]["triage_policy"]["target_release"], DEFAULT_RULE)
        p = self.store.update_project("app", {"settings": {"triage_policy": None}})
        self.assertEqual(p["settings"]["triage_policy"]["urgency"], DEFAULT_RULE)

    def test_partial_policy_keeps_defaults_for_other_fields(self):
        p = self.store.update_project("app", {"settings": {"triage_policy": {"type": "auto"}}})
        self.assertEqual(p["settings"]["triage_policy"]["urgency"], DEFAULT_RULE)

    def test_validation(self):
        bad = [
            {"nope": 1},
            {"triage_policy": "auto"},
            {"triage_policy": {"severity": "auto"}},
            {"triage_policy": {"urgency": "hidden"}},
            {"triage_policy": {"urgency": {"auto_apply_min_confidence": 1.5}}},
            {"triage_policy": {"urgency": {"min": 0.5}}},
            {"triage_policy": {"urgency": True}},
            {"triage_policy.urgency.x": 1},
            {"nope.x": 1},
        ]
        before = self.store.get_project("app")
        for settings in bad:
            with self.subTest(settings=settings), self.assertRaises(Invalid):
                self.store.update_project("app", {"settings": settings})
        with self.assertRaises(Invalid):
            self.store.update_project("app", {"settings": "x"})
        self.assertEqual(self.store.get_project("app"), before)

    def test_create_with_settings_and_event(self):
        p = self.store.create_project({"slug": "other", "settings": {"triage_policy": {"urgency": "suggest"}}})
        self.assertEqual(p["settings"]["triage_policy"]["urgency"], "suggest")
        self.store.update_project("app", {"settings": {"triage_policy.type": "auto"}}, actor="alice")
        ev = [e for e in self.store.events("app") if e["field"] == "settings"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["actor"], "alice")
        self.assertEqual(json.loads(ev[0]["new_value"])["triage_policy"]["type"], "auto")

    def test_migration_adds_columns_to_existing_rows(self):
        path = os.path.join(self.tmp.name, "old.db")
        conn = db.connect(path)
        for v in sorted(db.MIGRATIONS):
            if v >= 10:
                break
            m = db.MIGRATIONS[v]
            for stmt in (m if isinstance(m, list) else db._split(m)):
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version={v}")
        conn.execute("INSERT INTO projects(slug, name, key_prefix, created_at, updated_at)"
                     " VALUES ('old','Old','OLD','x','x')")
        conn.execute("INSERT INTO tickets(project_id, key, title, type, urgency, created_at, updated_at)"
                     " VALUES (1,'OLD-1','t','bug','P2','x','x')")
        conn.close()
        store = Store(path)
        try:
            self.assertEqual(store.get_project("old")["settings"]["triage_policy"]["type"], DEFAULT_RULE)
            self.assertIs(store.get_ticket("OLD-1")["needs_review"], False)
        finally:
            store.close()


class TestTriagePolicy(StoreCase):
    def policy(self, **rules):
        self.store.update_project("app", {"settings": {"triage_policy": rules}})

    def test_default_threshold_matches_old_skill_rule(self):
        low = self.ticket(confidence=0.5, ai_rationale="r")
        self.assertTrue(low["needs_review"])
        self.assertTrue(any("confidence 0.5 < 0.6" in r for r in low["review_reasons"]))
        ok = self.ticket(confidence=0.6, ai_rationale="r")
        self.assertFalse(ok["needs_review"])
        self.assertEqual(ok["review_reasons"], [])

    def test_ticket_example_policy(self):
        self.policy(urgency={"auto_apply_min_confidence": 0.8}, type="auto", target_release="suggest")
        t = self.ticket(confidence=0.9)  # no target release decided -> nothing to suggest
        self.assertFalse(t["needs_review"])
        t = self.ticket(confidence=0.9, target_release="1.3.0")
        self.assertTrue(t["needs_review"])
        self.assertEqual(t["review_reasons"], ["target_release: policy is 'suggest'"])
        t = self.ticket(confidence=0.7)
        self.assertEqual(t["review_reasons"], ["urgency: confidence 0.7 < 0.8"])

    def test_all_auto_never_queues(self):
        self.policy(type="auto", urgency="auto", target_release="auto")
        self.assertFalse(self.ticket(confidence=0.1, target_release="1.3.0")["needs_review"])

    def test_human_filed_tickets_are_not_queued(self):
        self.policy(type="suggest", urgency="suggest")
        self.assertFalse(self.ticket()["needs_review"])  # no confidence, no ai_rationale
        t = self.ticket(ai_rationale="r")  # AI triage that forgot its confidence counts as below threshold
        self.assertTrue(t["needs_review"])

    def test_explicit_flag_overrides_policy(self):
        self.assertTrue(self.ticket(needs_review=True)["needs_review"])
        self.assertFalse(self.ticket(confidence=0.1, needs_review=False)["needs_review"])
        with self.assertRaises(Invalid):
            self.ticket(needs_review="yes")

    def test_review_event_and_clearing(self):
        t = self.ticket(confidence=0.4, ai_rationale="r")
        ev = [e for e in self.store.events(key=t["key"]) if e["kind"] == "review_requested"]
        self.assertEqual(len(ev), 1)
        self.assertIn("confidence 0.4", ev[0]["body"])
        t = self.store.update_ticket(t["key"], {"needs_review": False, "urgency": "P1"}, actor="bob")
        self.assertFalse(t["needs_review"])
        ev = [e for e in self.store.events(key=t["key"]) if e["field"] == "needs_review"]
        self.assertEqual((ev[0]["old_value"], ev[0]["new_value"], ev[0]["actor"]), ("true", "false", "bob"))
        self.assertTrue(self.store.update_ticket(t["key"], {"needs_review": True})["needs_review"])
        with self.assertRaises(Invalid):
            self.store.update_ticket(t["key"], {"needs_review": 0})

    def test_review_queue_filter_and_attention(self):
        q = self.ticket(title="queued", confidence=0.3, ai_rationale="r", target_release="1.3.0")
        self.ticket(title="fine", confidence=0.9, ai_rationale="r", target_release="1.3.0")
        done = self.ticket(title="closed", confidence=0.3, ai_rationale="r", target_release="1.3.0")
        self.store.update_ticket(done["key"], {"status": "wontfix"})
        keys = [t["key"] for t in self.store.list_tickets("app", {"needs_review": "true"})]
        self.assertEqual(sorted(keys), sorted([q["key"], done["key"]]))
        self.assertNotIn(q["key"], [t["key"] for t in self.store.list_tickets("app", {"needs_review": "0"})])
        with self.assertRaises(Invalid):
            self.store.list_tickets("app", {"needs_review": "maybe"})
        s = self.store.summary("app")
        self.assertEqual(s["attention_counts"]["needs_review"], 1)
        item = [a for a in s["attention"] if a["kind"] == "needs_review"]
        self.assertEqual(item[0]["key"], q["key"])
        self.assertIn("confidence 0.3", item[0]["detail"])
        self.store.update_ticket(q["key"], {"needs_review": False})
        self.assertEqual(self.store.summary("app")["attention_counts"]["needs_review"], 0)


class TestHTTPAndCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(self.tmp.name, "neon.db"),
                          token="t0ken", backup_dir=os.path.join(self.tmp.name, "bk"),
                          backup_max_age_hours=13, min_free_mb=1, max_body_bytes=65536)
        self.httpd = make_server(self.cfg)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.call("POST", "/api/v1/projects", {"slug": "app", "key_prefix": "APP"})

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer t0ken")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def neon(self, *argv, stdin=None):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app", "NEON_ACTOR": "cli",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin or "")), redirect_stdout(out):
            cli.main(list(argv))
        return json.loads(out.getvalue())

    def test_patch_project_settings_over_http(self):
        status, p = self.call("PATCH", "/api/v1/projects/app",
                              {"settings": {"triage_policy": {"urgency": {"auto_apply_min_confidence": 0.8}}}})
        self.assertEqual(status, 200)
        self.assertEqual(p["settings"]["triage_policy"]["urgency"], {"auto_apply_min_confidence": 0.8})
        status, err = self.call("PATCH", "/api/v1/projects/app", {"settings": {"bogus": 1}})
        self.assertEqual(status, 400)
        self.assertIn("unknown setting", err["error"])
        status, meta = self.call("GET", "/api/v1/meta")
        self.assertIn("triage_policy", meta["project_settings"])
        self.assertIn("needs_review", meta["attention_kinds"])

    def test_http_review_flow(self):
        status, t = self.call("POST", "/api/v1/projects/app/tickets",
                              {"title": "x", "type": "bug", "urgency": "P2", "confidence": 0.2})
        self.assertEqual(status, 201)
        self.assertTrue(t["needs_review"])
        self.assertTrue(t["review_reasons"])
        _, queue = self.call("GET", "/api/v1/projects/app/tickets?needs_review=true")
        self.assertEqual([x["key"] for x in queue], [t["key"]])
        _, s = self.call("GET", "/api/v1/projects/app/summary")
        self.assertEqual(s["attention_counts"]["needs_review"], 1)
        status, t = self.call("PATCH", f"/api/v1/tickets/{t['key']}", {"needs_review": False})
        self.assertEqual((status, t["needs_review"]), (200, False))

    def test_cli_settings_and_review(self):
        p = self.neon("project", "update", "--setting", "triage_policy.urgency=0.8",
                      "--setting", "triage_policy.type=auto")
        self.assertEqual(p["settings"]["triage_policy"]["urgency"], {"auto_apply_min_confidence": 0.8})
        self.assertEqual(p["settings"]["triage_policy"]["type"], "auto")
        p = self.neon("project", "update", "--settings-json", '{"triage_policy": {"target_release": "suggest"}}')
        self.assertEqual(p["settings"]["triage_policy"]["target_release"], "suggest")
        p = self.neon("project", "update", "--settings-json", "-", stdin='{"triage_policy": null}')
        self.assertEqual(p["settings"]["triage_policy"]["type"], DEFAULT_RULE)
        with self.assertRaises(SystemExit) as cm:
            self.neon("project", "update", "--setting", "nope")
        self.assertIn("KEY=VALUE", str(cm.exception.code))
        with self.assertRaises(SystemExit) as cm:
            self.neon("project", "update", "--setting", "bogus=1")
        self.assertIn("400", str(cm.exception.code))

        t = self.neon("ticket", "create", "--title", "t", "--type", "bug", "--urgency", "P2", "--confidence", "0.3")
        self.assertTrue(t["needs_review"])
        self.assertEqual([x["key"] for x in self.neon("ticket", "list", "--needs-review", "--format", "json")],
                         [t["key"]])
        t = self.neon("ticket", "update", t["key"], "--reviewed", "--comment", "checked")
        self.assertFalse(t["needs_review"])
        self.assertEqual(self.neon("ticket", "list", "--needs-review", "--format", "json"), [])
        t = self.neon("ticket", "update", t["key"], "--needs-review")
        self.assertTrue(t["needs_review"])
        h = self.neon("ticket", "create", "--title", "h", "--type", "bug", "--urgency", "P2", "--needs-review")
        self.assertTrue(h["needs_review"])


if __name__ == "__main__":
    unittest.main()
