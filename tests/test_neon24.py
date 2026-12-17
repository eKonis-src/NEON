"""NEON-24: AI triage snapshot, triage_corrected events and triage accuracy stats."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402

from neon import cli, db  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import Invalid, Store, actor_agent  # noqa: E402

AI = "ubuntu (via claude)"


class TriageCase(StoreCase):
    def triaged(self, **kw):
        payload = {"title": "Login fails", "type": "bug", "urgency": "P2", "component": "auth",
                   "target_release": "1.3.0", "confidence": 0.8, "ai_rationale": "because", **kw}
        return self.store.create_ticket("app", payload, actor=AI)

    def corrections(self, key):
        return [(e["field"], e["old_value"], e["new_value"], e["actor"])
                for e in self.store.events(key=key) if e["kind"] == "triage_corrected"]


class TestSnapshot(TriageCase):
    def test_snapshot_at_creation(self):
        t = self.triaged()
        want = {"type": "bug", "urgency": "P2", "component": "auth", "target_release": "1.3.0",
                "confidence": 0.8, "actor": AI}
        self.assertEqual(t["ai_triage"], want)
        self.store.update_ticket(t["key"], {"urgency": "P0"}, actor="alice")
        self.assertEqual(self.store.get_ticket(t["key"])["ai_triage"], want)  # never changes
        self.assertEqual(self.store.list_tickets("app", {})[0]["ai_triage"], want)

    def test_rationale_alone_counts_as_triaged(self):
        self.assertEqual(self.triaged(confidence=None)["ai_triage"]["confidence"], None)

    def test_human_filed_ticket_has_no_snapshot(self):
        t = self.ticket()
        self.assertIsNone(t["ai_triage"])
        self.store.update_ticket(t["key"], {"urgency": "P0"}, actor="alice")
        self.assertEqual(self.corrections(t["key"]), [])

    def test_actor_agent(self):
        self.assertEqual(actor_agent("ubuntu (via claude)"), "claude")
        self.assertEqual(actor_agent("claude"), "claude")
        self.assertEqual(actor_agent("ubuntu (via cli:ubuntu)"), "cli:ubuntu")
        self.assertEqual(actor_agent(None), "")


class TestCorrections(TriageCase):
    def test_other_actor_logs_triage_corrected(self):
        t = self.triaged()
        self.store.update_ticket(t["key"], {"urgency": "P1", "component": "login", "title": "x"},
                                 actor="ubuntu (via cli:ubuntu)")
        self.assertEqual(self.corrections(t["key"]),
                         [("urgency", "P2", "P1", "ubuntu (via cli:ubuntu)"),
                          ("component", "auth", "login", "ubuntu (via cli:ubuntu)")])
        # old_value stays the AI's value on a second correction; body says what it was just before
        self.store.update_ticket(t["key"], {"urgency": "P0"}, actor="alice")
        ev = [e for e in self.store.events(key=t["key"]) if e["kind"] == "triage_corrected"][-1]
        self.assertEqual((ev["old_value"], ev["new_value"], ev["body"]), ("P2", "P0", "was P1"))

    def test_same_agent_is_not_a_correction(self):
        t = self.triaged()
        self.store.update_ticket(t["key"], {"urgency": "P1"}, actor="claude")  # same agent, other token
        self.store.update_ticket(t["key"], {"type": "feature"}, actor=AI)
        self.assertEqual(self.corrections(t["key"]), [])

    def test_explicit_flag_overrides(self):
        t = self.triaged()
        self.store.update_ticket(t["key"], {"urgency": "P1", "triage_correction": True}, actor=AI)
        self.store.update_ticket(t["key"], {"target_release": "1.4.0", "triage_correction": False}, actor="bob")
        self.assertEqual(self.corrections(t["key"]), [("urgency", "P2", "P1", AI)])
        with self.assertRaises(Invalid):
            self.store.update_ticket(t["key"], {"urgency": "P3", "triage_correction": "yes"}, actor="bob")

    def test_untracked_fields_and_noops_are_not_corrections(self):
        t = self.triaged()
        self.store.update_ticket(t["key"], {"urgency": "P2", "status": "in_progress", "assignee": "bob",
                                            "confidence": 0.1}, actor="bob")
        self.assertEqual(self.corrections(t["key"]), [])

    def test_release_carry_over_is_not_a_correction(self):
        t = self.triaged(target_release="1.2.4")
        self.store.create_release("app", {"version": "1.2.4"})
        self.store.ship_release("app", "1.2.4", {"carry_over_to": "1.2.5"}, actor="bob")
        self.assertEqual(self.store.get_ticket(t["key"])["target_release"], "1.2.5")
        self.assertEqual(self.corrections(t["key"]), [])


class TestStats(TriageCase):
    def test_stats_per_field_type_and_confidence(self):
        a = self.triaged(confidence=0.95)["key"]                       # stands
        b = self.triaged(confidence=0.6, urgency="P3")["key"]          # urgency corrected
        c = self.triaged(type="feature", confidence=0.55)["key"]       # type + component corrected
        d = self.triaged(confidence=None)["key"]                       # corrected, then back to the AI value
        self.ticket()                                                  # not AI-triaged: ignored
        self.triaged(status="duplicate", duplicate_of=a, urgency="P0")  # closed as duplicate: ignored
        self.store.update_ticket(b, {"urgency": "P1"}, actor="alice")
        self.store.update_ticket(c, {"type": "bug", "component": "ui"}, actor="alice")
        self.store.update_ticket(d, {"urgency": "P0"}, actor="alice")
        self.store.update_ticket(d, {"urgency": "P2"}, actor="bob")
        self.store.update_ticket(a, {"urgency": "P0"}, actor=AI)       # the AI's own change: not counted
        s = self.store.triage_stats("app")
        # a was never reviewed: not counted (NEON-104)
        self.assertEqual((s["tickets"], s["fully_correct"], s["accuracy"]), (4, 1, 0.333))
        self.assertEqual(s["fields"]["urgency"], {"corrected": 1, "accuracy": 0.667})
        self.assertEqual(s["fields"]["type"], {"corrected": 1, "accuracy": 0.667})
        self.assertEqual(s["fields"]["component"], {"corrected": 1, "accuracy": 0.667})
        self.assertEqual(s["fields"]["target_release"], {"corrected": 0, "accuracy": 1.0})
        self.assertEqual(set(s["by_type"]), {"bug", "feature"})
        self.assertEqual((s["by_type"]["bug"]["tickets"], s["by_type"]["bug"]["accuracy"]), (3, 0.5))
        self.assertEqual(s["by_type"]["feature"]["fields"]["type"]["accuracy"], 0.0)
        self.assertEqual({k: v["tickets"] for k, v in s["by_confidence"].items()},
                         {"0.5-0.7": 2, "0.9-1.0": 1, "none": 1})  # empty buckets are left out
        self.assertEqual(s["by_confidence"]["0.5-0.7"]["accuracy"], 0.0)
        self.assertIsNone(s["by_confidence"]["0.9-1.0"]["accuracy"])  # only unreviewed tickets
        self.assertEqual(sorted((x["field"], x["from"], x["to"], x["count"]) for x in s["common_corrections"]),
                         [("component", "auth", "ui", 1), ("type", "feature", "bug", 1), ("urgency", "P3", "P1", 1)])

    def test_since_and_empty(self):
        s = self.store.triage_stats("app")
        self.assertEqual((s["tickets"], s["accuracy"], s["by_type"]), (0, None, {}))
        self.triaged()
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.assertEqual(self.store.triage_stats("app", since=future)["tickets"], 0)
        self.assertEqual(self.store.triage_stats("app", since="2000-01-01")["tickets"], 1)


class TestMigrationBackfill(unittest.TestCase):
    def test_backfill_reconstructs_original_triage_and_corrections(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            conn = db.connect(path)
            for v in sorted(db.MIGRATIONS):
                if v >= 8:
                    break
                m = db.MIGRATIONS[v]
                for stmt in (m if isinstance(m, list) else db._split(m)):
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version={v}")
            conn.execute("INSERT INTO projects(id, slug, name, key_prefix, ticket_seq, created_at, updated_at)"
                         " VALUES (1, 'old', 'Old', 'OLD', 2, 'x', 'x')")
            # OLD-1: triaged (rationale) as bug/P2/auth/1.0.1 @0.7; since then urgency -> P1 by a human,
            # component set by the AI itself, release carried over, confidence edited
            conn.execute("INSERT INTO tickets(id, project_id, key, title, type, urgency, component, target_release,"
                         " ai_rationale, confidence, created_at, updated_at)"
                         " VALUES (1, 1, 'OLD-1', 't', 'bug', 'P1', 'login', '1.0.2', 'r', 0.9, 'x', 'x')")
            conn.execute("INSERT INTO tickets(id, project_id, key, title, type, urgency, created_at, updated_at)"
                         " VALUES (2, 1, 'OLD-2', 'human', 'bug', 'P3', 'x', 'x')")
            ev = [(1, "ticket_created", None, None, None, None, "a (via claude)"),
                  (1, "ticket_updated", "urgency", "P2", "P1", None, "a (via cli:a)"),
                  (1, "ticket_updated", "component", "auth", "login", None, "claude"),
                  (1, "ticket_updated", "target_release", "1.0.1", "1.0.2", "carried over at release", "a (via cli:a)"),
                  (1, "ticket_updated", "confidence", "0.7", "0.9", None, "a (via claude)"),
                  (2, "ticket_created", None, None, None, None, "bob"),
                  (2, "ticket_updated", "urgency", "P2", "P3", None, "carol")]
            for i, (tid, kind, field, old, new, body, actor) in enumerate(ev):
                conn.execute("INSERT INTO events(project_id, ticket_id, ts, actor, kind, field, old_value, new_value,"
                             " body) VALUES (1,?,?,?,?,?,?,?,?)",
                             (tid, f"2026-01-01T00:00:0{i}.000Z", actor, kind, field, old, new, body))
            conn.close()
            store = Store(path)
            try:
                t = store.get_ticket("OLD-1")
                self.assertEqual(t["ai_triage"], {"type": "bug", "urgency": "P2", "component": "auth",
                                                  "target_release": "1.0.1", "confidence": 0.7,
                                                  "actor": "a (via claude)"})
                self.assertEqual(t["version"], 1)  # the backfill does not bump versions
                corr = [e for e in store.events(key="OLD-1") if e["kind"] == "triage_corrected"]
                self.assertEqual([(e["field"], e["old_value"], e["new_value"], e["actor"], e["ts"]) for e in corr],
                                 [("urgency", "P2", "P1", "a (via cli:a)", "2026-01-01T00:00:01.000Z")])
                self.assertIsNone(store.get_ticket("OLD-2")["ai_triage"])
                self.assertEqual([e for e in store.events(key="OLD-2") if e["kind"] == "triage_corrected"], [])
                s = store.triage_stats("old")
                self.assertEqual((s["tickets"], s["fields"]["urgency"]["corrected"]), (1, 1))
                # and the version trigger is back
                self.assertEqual(store.update_ticket("OLD-1", {"title": "u"})["version"], 2)
            finally:
                store.close()


class TestHTTPAndCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"),
                         token="t0ken", backup_dir=os.path.join(cls.tmp.name, "bk"),
                         backup_max_age_hours=13, min_free_mb=1, max_body_bytes=65536)
        cls.httpd = make_server(cls.cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, actor="claude"):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer t0ken")
        req.add_header("X-Neon-Actor", actor)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def neon(self, *argv):
        return cli.run(["--url", self.url, "--token", "t0ken", "--actor", "cli:alice", "-p", "tri", *argv])

    def test_endpoint_and_cli(self):
        self.call("POST", "/api/v1/projects", {"slug": "tri", "key_prefix": "TRI"})
        status, t = self.call("POST", "/api/v1/projects/tri/tickets",
                              {"title": "Crash", "type": "bug", "urgency": "P2", "confidence": 0.75})
        self.assertEqual((status, t["ai_triage"]["actor"]), (201, "admin (via claude)"))
        self.neon("ticket", "update", "TRI-1", "--urgency", "P0")
        hist = self.call("GET", "/api/v1/tickets/TRI-1/events")[1]
        self.assertEqual([(e["field"], e["old_value"], e["new_value"]) for e in hist
                          if e["kind"] == "triage_corrected"], [("urgency", "P2", "P0")])
        self.neon("ticket", "update", "TRI-1", "--type", "security", "--no-correction")
        status, s = self.call("GET", "/api/v1/projects/tri/triage/stats?since=2000-01-01")
        self.assertEqual((status, s["tickets"], s["fields"]["urgency"]["accuracy"], s["fields"]["type"]["accuracy"]),
                         (200, 1, 0.0, 1.0))
        out = self.neon("triage", "stats", "--since", "30d")
        self.assertEqual((out["tickets"], out["by_confidence"]["0.7-0.9"]["tickets"]), (1, 1))
        self.assertTrue(out["since"].endswith("Z"))
        self.assertEqual(self.call("GET", "/api/v1/projects/nope/triage/stats")[0], 404)


if __name__ == "__main__":
    unittest.main()
