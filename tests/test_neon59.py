"""NEON-59: optimistic concurrency (version / ETag / If-Match), atomic tag edits, ticket claim."""
from __future__ import annotations

import io
import json
import os
import sqlite3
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
from neon.store import Conflict, Invalid, StaleVersion, Store  # noqa: E402


class TestVersion(StoreCase):
    def test_version_starts_at_one_and_bumps_on_every_write(self):
        t = self.ticket()
        self.assertEqual(t["version"], 1)
        t = self.store.update_ticket(t["key"], {"urgency": "P1"})
        self.assertEqual(t["version"], 2)
        t = self.store.add_comment(t["key"], "hello")
        self.assertGreater(t["version"], 2)
        v = t["version"]
        t = self.store.add_report(t["key"], {"feedback": "me too"})
        self.assertGreater(t["version"], v)
        v = t["version"]
        other = self.ticket(title="other")
        t = self.store.add_link(t["key"], {"to": other["key"], "kind": "relates"})
        self.assertGreater(t["version"], v)
        self.assertGreater(self.store.get_ticket(other["key"])["version"], 1)

    def test_noop_update_does_not_bump(self):
        t = self.ticket(urgency="P2")
        self.assertEqual(self.store.update_ticket(t["key"], {"urgency": "P2"})["version"], 1)

    def test_stale_expected_version_changes_nothing(self):
        t = self.ticket()
        self.store.update_ticket(t["key"], {"title": "changed by someone else"})
        before = self.store.get_ticket(t["key"])
        events = len(self.store.events(key=t["key"]))
        with self.assertRaises(StaleVersion) as cm:
            self.store.update_ticket(t["key"], {"title": "mine", "comment": "x", "expected_version": 1})
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("version 2", str(cm.exception))
        self.assertEqual(self.store.get_ticket(t["key"]), before)
        self.assertEqual(len(self.store.events(key=t["key"])), events)
        ok = self.store.update_ticket(t["key"], {"title": "mine", "expected_version": 2})
        self.assertEqual((ok["title"], ok["version"]), ("mine", 3))

    def test_expected_version_validation(self):
        t = self.ticket()
        for bad in (0, -1, "x", 1.5, True):
            with self.assertRaises(Invalid, msg=bad):
                self.store.update_ticket(t["key"], {"title": "y", "expected_version": bad})
        self.assertEqual(self.store.update_ticket(t["key"], {"title": "y", "expected_version": "1"})["version"], 2)

    def test_migration_backfills_existing_tickets(self):
        path = os.path.join(self.tmp.name, "old.db")
        conn = db.connect(path)
        for v in sorted(db.MIGRATIONS):
            if v >= 7:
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
            self.assertEqual(store.get_ticket("OLD-1")["version"], 1)
            self.assertEqual(store.update_ticket("OLD-1", {"title": "u"})["version"], 2)
        finally:
            store.close()


class TestTagEdits(StoreCase):
    def test_add_and_remove(self):
        t = self.ticket(tags=["a", "b"])
        t = self.store.update_ticket(t["key"], {"add_tags": ["C", "a"], "remove_tags": "b"})
        self.assertEqual(t["tags"], ["a", "c"])
        t = self.store.update_ticket(t["key"], {"remove_tags": ["missing"]})
        self.assertEqual((t["tags"], t["version"]), (["a", "c"], 2))  # nothing changed, no bump
        hist = [e for e in self.store.events(key=t["key"]) if e["field"] == "tags"]
        self.assertEqual(len(hist), 1)

    def test_rejects_mixing_and_overlap_and_overflow(self):
        t = self.ticket()
        with self.assertRaises(Invalid):
            self.store.update_ticket(t["key"], {"tags": ["x"], "add_tags": ["y"]})
        with self.assertRaises(Invalid):
            self.store.update_ticket(t["key"], {"add_tags": ["y"], "remove_tags": ["y"]})
        with self.assertRaises(Invalid):
            self.store.update_ticket(t["key"], {"add_tags": 5})
        self.store.update_ticket(t["key"], {"add_tags": [f"t{i}" for i in range(30)]})
        with self.assertRaises(Invalid):
            self.store.update_ticket(t["key"], {"add_tags": ["one-too-many"]})
        self.assertEqual(len(self.store.get_ticket(t["key"])["tags"]), 30)


class TestClaim(StoreCase):
    def test_claim_open_unassigned(self):
        t = self.ticket()
        out = self.store.claim_ticket(t["key"], {"assignee": "alice", "comment": "on it"}, actor="alice")
        self.assertEqual((out["status"], out["assignee"]), ("in_progress", "alice"))
        self.assertEqual(out["comments"][-1]["body"], "on it")

    def test_claim_defaults_assignee_to_actor(self):
        t = self.ticket()
        self.assertEqual(self.store.claim_ticket(t["key"], {}, actor="bob")["assignee"], "bob")
        with self.assertRaises(Invalid):
            self.store.claim_ticket(self.ticket()["key"], {}, actor=None)

    def test_claim_conflicts(self):
        taken = self.store.claim_ticket(self.ticket()["key"], {"assignee": "alice"})
        with self.assertRaises(Conflict) as cm:
            self.store.claim_ticket(taken["key"], {"assignee": "bob"})
        self.assertIn("alice", str(cm.exception))
        assigned = self.ticket(assignee="carol")
        with self.assertRaises(Conflict):
            self.store.claim_ticket(assigned["key"], {"assignee": "bob"})
        for status in ("blocked", "done"):
            t = self.ticket(status=status)
            with self.assertRaises(Conflict):
                self.store.claim_ticket(t["key"], {"assignee": "bob"})
            self.assertEqual(self.store.get_ticket(t["key"])["version"], 1)

    def test_reclaim_by_holder_is_idempotent(self):
        t = self.store.claim_ticket(self.ticket()["key"], {"assignee": "alice"})
        again = self.store.claim_ticket(t["key"], {"assignee": "alice"})
        self.assertEqual(again["version"], t["version"])
        self.store.update_ticket(t["key"], {"status": "blocked"})
        self.assertEqual(self.store.claim_ticket(t["key"], {"assignee": "alice"})["status"], "blocked")
        # assigned to alice but still open (assigned at creation): alice can claim to start it
        mine = self.ticket(assignee="alice")
        self.assertEqual(self.store.claim_ticket(mine["key"], {"assignee": "alice"})["status"], "in_progress")

    def test_claim_with_stale_version(self):
        t = self.ticket()
        self.store.update_ticket(t["key"], {"urgency": "P1"})
        with self.assertRaises(StaleVersion):
            self.store.claim_ticket(t["key"], {"assignee": "a", "expected_version": 1})
        self.assertIsNone(self.store.get_ticket(t["key"])["assignee"])


class HTTPCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(self.tmp.name, "neon.db"),
                          token="t0ken", backup_dir=os.path.join(self.tmp.name, "bk"),
                          backup_max_age_hours=13, min_free_mb=1, max_body_bytes=65536)
        self.httpd = make_server(self.cfg)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.call("POST", "/api/v1/projects", {"slug": "app", "key_prefix": "APP"})
        self.key = self.call("POST", "/api/v1/projects/app/tickets",
                             {"title": "x", "type": "bug", "urgency": "P1", "tags": ["seed"]})[1]["key"]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token="t0ken", actor="tester", headers=None):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        if actor:
            req.add_header("X-Neon-Actor", actor)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read()), r.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), e.headers

    def db_row(self):
        conn = sqlite3.connect(self.cfg.db_path)
        try:
            return conn.execute("SELECT * FROM tickets WHERE key=?", (self.key,)).fetchone()
        finally:
            conn.close()


class TestHTTPConditional(HTTPCase):
    def test_etag_on_get_and_patch(self):
        status, t, h = self.call("GET", f"/api/v1/tickets/{self.key}")
        self.assertEqual((status, h["ETag"], t["version"]), (200, '"1"', 1))
        status, t, h = self.call("PATCH", f"/api/v1/tickets/{self.key}", {"urgency": "P0"},
                                 headers={"If-Match": '"1"'})
        self.assertEqual((status, h["ETag"], t["version"]), (200, '"2"', 2))

    def test_stale_if_match_is_412_and_changes_nothing(self):
        self.call("PATCH", f"/api/v1/tickets/{self.key}", {"urgency": "P0"})
        before = self.db_row()
        status, err, _ = self.call("PATCH", f"/api/v1/tickets/{self.key}",
                                   {"title": "lost update", "comment": "c"}, headers={"If-Match": '"1"'})
        self.assertEqual(status, 412)
        self.assertIn("version 2", err["error"])
        self.assertEqual(self.db_row(), before)
        status, err, _ = self.call("PATCH", f"/api/v1/tickets/{self.key}", {"title": "z"},
                                   headers={"If-Match": "bogus"})
        self.assertEqual(status, 412)
        self.assertEqual(self.db_row(), before)

    def test_if_match_forms(self):
        for i, value in enumerate(('"1"', 'W/"2"', "3", '"0", "4"', "*")):
            status, t, _ = self.call("PATCH", f"/api/v1/tickets/{self.key}", {"title": f"t{i}"},
                                     headers={"If-Match": value})
            self.assertEqual(status, 200, value)
        self.assertEqual(t["version"], 6)

    def test_stale_expected_version_body_is_409(self):
        self.call("PATCH", f"/api/v1/tickets/{self.key}", {"urgency": "P0"})
        status, _, _ = self.call("PATCH", f"/api/v1/tickets/{self.key}", {"title": "y", "expected_version": 1})
        self.assertEqual(status, 409)
        self.assertEqual(self.call("GET", f"/api/v1/tickets/{self.key}")[1]["title"], "x")

    def test_claim_endpoint(self):
        status, t, h = self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, actor="agent-1")
        self.assertEqual((status, t["status"], t["assignee"]), (200, "in_progress", "agent-1"))
        self.assertEqual(h["ETag"], f'"{t["version"]}"')
        status, err, _ = self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, actor="agent-2")
        self.assertEqual(status, 409)
        self.assertIn("agent-1", err["error"])
        status, _, _ = self.call("POST", f"/api/v1/tickets/{self.key}/claim", {"assignee": "agent-1"},
                                 headers={"If-Match": '"1"'})
        self.assertEqual(status, 412)

    def test_claim_assignee_defaults_to_token_name(self):
        tok = self.call("POST", "/api/v1/tokens", {"name": "alice"})[1]["token"]
        status, t, _ = self.call("POST", f"/api/v1/tickets/{self.key}/claim", None, token=tok, actor="claude")
        self.assertEqual((status, t["assignee"]), (200, "alice"))


class TestHTTPConcurrency(HTTPCase):
    N = 29  # + the "seed" tag = 30, the per-ticket tag cap

    def run_threads(self, fn):
        barrier = threading.Barrier(self.N)
        results = [None] * self.N

        def worker(i):
            barrier.wait()
            results[i] = fn(i)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(self.N)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(60)
        return results

    def test_concurrent_tag_adds_all_survive(self):
        results = self.run_threads(lambda i: self.call(
            "PATCH", f"/api/v1/tickets/{self.key}", {"add_tags": [f"agent-{i}"]})[0])
        self.assertEqual(results, [200] * self.N)
        tags = self.call("GET", f"/api/v1/tickets/{self.key}")[1]["tags"]
        self.assertEqual(set(tags), {"seed"} | {f"agent-{i}" for i in range(self.N)})

    def test_concurrent_claims_exactly_one_wins(self):
        results = self.run_threads(lambda i: self.call(
            "POST", f"/api/v1/tickets/{self.key}/claim", {"assignee": f"agent-{i}"})[:2])
        winners = [i for i, (status, _) in enumerate(results) if status == 200]
        self.assertEqual(len(winners), 1, results)
        self.assertTrue(all(status == 409 for status, _ in results if status != 200))
        t = self.call("GET", f"/api/v1/tickets/{self.key}")[1]
        self.assertEqual((t["status"], t["assignee"]), ("in_progress", f"agent-{winners[0]}"))

    def test_concurrent_read_modify_write_with_if_match(self):
        """Old-style agents (GET, edit the whole list, PATCH with If-Match, retry on 412) lose nothing."""
        def agent(i):
            for _ in range(200):
                _, t, h = self.call("GET", f"/api/v1/tickets/{self.key}")
                status, _, _ = self.call("PATCH", f"/api/v1/tickets/{self.key}",
                                         {"tags": t["tags"] + [f"agent-{i}"]}, headers={"If-Match": h["ETag"]})
                if status != 412:
                    return status
            return "gave up"

        self.assertEqual(self.run_threads(agent), [200] * self.N)
        tags = self.call("GET", f"/api/v1/tickets/{self.key}")[1]["tags"]
        self.assertEqual(len(tags), 1 + self.N)


class TestCLI(HTTPCase):
    def neon(self, *argv):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app", "NEON_ACTOR": "cli-agent",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                redirect_stdout(out):
            cli.main(list(argv))
        return json.loads(out.getvalue())

    def test_tag_flags_and_expect_version(self):
        t = self.neon("ticket", "update", self.key, "--add-tag", "a,b", "--add-tag", "c", "--remove-tag", "seed")
        self.assertEqual(t["tags"], ["a", "b", "c"])
        with self.assertRaises(SystemExit) as cm:
            self.neon("ticket", "update", self.key, "--title", "x2", "--if-unchanged", "1")
        self.assertIn("409", str(cm.exception.code))
        t = self.neon("ticket", "update", self.key, "--title", "x2", "--expect-version", str(t["version"]))
        self.assertEqual(t["title"], "x2")

    def test_claim(self):
        t = self.neon("ticket", "claim", self.key)
        self.assertEqual((t["status"], t["assignee"]), ("in_progress", "cli-agent"))
        with self.assertRaises(SystemExit) as cm:
            self.neon("ticket", "claim", self.key, "--assignee", "someone-else")
        self.assertIn("409", str(cm.exception.code))


if __name__ == "__main__":
    unittest.main()
