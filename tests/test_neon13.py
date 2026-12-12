"""NEON-13: report count / affected users per ticket."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from test_neon import StoreCase

from neon import cli, db
from neon.config import Config
from neon.server import make_server
from neon.store import Invalid, NotFound, Store


class TestReportCount(StoreCase):
    def test_new_ticket_starts_at_one(self):
        t = self.ticket()
        self.assertEqual((t["report_count"], t["reports"]), (1, []))

    def test_report_increments_and_records_event(self):
        t = self.ticket()
        out = self.store.add_report(t["key"], {"feedback": "  same crash here\n", "source": "email",
                                               "reporter": "bob@x.example"}, actor="claude")
        self.assertEqual(out["report_count"], 2)
        self.assertGreaterEqual(out["updated_at"], t["updated_at"])
        self.assertEqual(out["reports"], [{"ts": out["reports"][0]["ts"], "actor": "claude", "source": "email",
                                           "reporter": "bob@x.example", "feedback": "same crash here"}])
        out = self.store.add_report(t["key"].lower(), {"feedback": "and me"})
        self.assertEqual(out["report_count"], 3)
        self.assertEqual((out["reports"][1]["source"], out["reports"][1]["reporter"]), (None, None))
        self.assertEqual(out["comments"], [])
        events = [e for e in self.store.events("app", key=t["key"]) if e["kind"] == "report"]
        self.assertEqual([e["body"] for e in events], ["same crash here", "and me"])

    def test_validation(self):
        t = self.ticket()
        for bad in ({}, {"feedback": None}, {"feedback": "   "}, {"feedback": 5},
                    {"feedback": "x" * 50001}, {"feedback": "ok", "source": "s" * 201},
                    {"feedback": "ok", "reporter": ["a"]}):
            with self.assertRaises(Invalid, msg=bad):
                self.store.add_report(t["key"], bad)
        self.store.add_report(t["key"], {"feedback": "x" * 50000})
        with self.assertRaises(NotFound):
            self.store.add_report("APP-99", {"feedback": "x"})
        self.assertEqual(self.store.get_ticket(t["key"])["report_count"], 2)

    def test_sort_by_reports(self):
        a, b, c = self.ticket(title="a"), self.ticket(title="b"), self.ticket(title="c")
        for _ in range(2):
            self.store.add_report(b["key"], {"feedback": "b again"})
        self.store.add_report(a["key"], {"feedback": "a again"})
        self.store.add_report(c["key"], {"feedback": "c again"})  # c ties with a but is more recent
        conn = self.store.read()
        conn.execute("UPDATE tickets SET updated_at='2026-01-01T00:00:00.000Z' WHERE key=?", (a["key"],))
        conn.execute("UPDATE tickets SET updated_at='2026-01-02T00:00:00.000Z' WHERE key=?", (c["key"],))
        keys = [t["key"] for t in self.store.list_tickets("app", {"sort": "reports"})]
        self.assertEqual(keys, [b["key"], c["key"], a["key"]])
        with self.assertRaises(Invalid) as cm:
            self.store.list_tickets("app", {"sort": "nope"})
        self.assertIn("reports", str(cm.exception))

    def test_summary_most_reported(self):
        keys = [self.ticket(title=f"t{i}")["key"] for i in range(8)]
        for i, key in enumerate(keys[:7]):
            for _ in range(i):  # keys[0] stays at 1, keys[6] gets 7
                self.store.add_report(key, {"feedback": "again"})
        self.store.update_ticket(keys[6], {"status": "done"})  # closed: excluded
        top = self.store.summary("app")["most_reported"]
        self.assertEqual([t["key"] for t in top], [keys[5], keys[4], keys[3], keys[2], keys[1]])
        self.assertEqual([t["report_count"] for t in top], [6, 5, 4, 3, 2])
        self.assertEqual(set(top[0]), {"key", "title", "type", "urgency", "status", "target_release",
                                       "report_count", "updated_at"})

    def test_summary_most_reported_empty(self):
        self.ticket()
        self.assertEqual(self.store.summary("app")["most_reported"], [])


class TestMigration5(unittest.TestCase):
    def test_upgrade_from_v1_keeps_tickets_at_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "neon.db")
            conn = db.connect(path)
            for statement in db._split(db.MIGRATIONS[1]):
                conn.execute(statement)
            conn.execute("PRAGMA user_version=1")
            ts = db.now()
            conn.execute("INSERT INTO projects(slug,name,key_prefix,ticket_seq,created_at,updated_at)"
                         " VALUES ('old','Old','OLD',2,?,?)", (ts, ts))
            for n in (1, 2):
                conn.execute("INSERT INTO tickets(project_id,key,title,type,urgency,created_at,updated_at)"
                             " VALUES (1,?,?,'bug','P2',?,?)", (f"OLD-{n}", f"t{n}", ts, ts))
            conn.close()
            store = Store(path)
            try:
                conn = sqlite3.connect(path)
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
                indexes = [r[1] for r in conn.execute("PRAGMA index_list(tickets)")]
                self.assertIn("ix_tickets_project_reports", indexes)
                conn.close()
                self.assertEqual([t["report_count"] for t in store.list_tickets("old", {})], [1, 1])
                self.assertEqual(store.add_report("OLD-2", {"feedback": "x"})["report_count"], 2)
                self.assertEqual(store.get_ticket("OLD-1")["report_count"], 1)
            finally:
                store.close()


class TestReportHTTP(unittest.TestCase):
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
        req.add_header("X-Neon-Actor", "tester")
        req.add_header("Authorization", "Bearer t0ken")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_report_flow(self):
        self.assertEqual(self.call("POST", "/api/v1/projects", {"slug": "rep", "key_prefix": "REP"})[0], 201)
        self.call("POST", "/api/v1/projects/rep/tickets", {"title": "x", "type": "bug", "urgency": "P2"})
        status, t = self.call("POST", "/api/v1/tickets/rep-1/reports",
                              {"feedback": "me too", "source": "slack", "reporter": "ann"})
        self.assertEqual((status, t["report_count"]), (201, 2))
        self.assertEqual({k: t["reports"][0][k] for k in ("actor", "source", "reporter", "feedback")},
                         {"actor": "admin (via tester)",  # NEON-9: actor derived from the token
                          "source": "slack", "reporter": "ann", "feedback": "me too"})
        self.assertEqual(self.call("POST", "/api/v1/tickets/REP-1/reports", {"source": "slack"})[0], 400)
        self.assertEqual(self.call("POST", "/api/v1/tickets/REP-9/reports", {"feedback": "x"})[0], 404)
        self.assertEqual(self.call("GET", "/api/v1/tickets/REP-1")[1]["report_count"], 2)
        status, lst = self.call("GET", "/api/v1/projects/rep/tickets?sort=reports")
        self.assertEqual((status, lst[0]["key"]), (200, "REP-1"))
        self.assertEqual(self.call("GET", "/api/v1/projects/rep/tickets?sort=bogus")[0], 400)
        self.assertEqual(self.call("GET", "/api/v1/projects/rep/summary")[1]["most_reported"][0]["key"], "REP-1")


class TestReportCLI(unittest.TestCase):
    def run_cli(self, *argv, stdin=None):
        calls = []
        with mock.patch.object(cli.Client, "request", lambda _c, *a, **kw: calls.append((a, kw)) or []), \
                mock.patch("sys.stdin", io.StringIO(stdin or "")):
            cli.run(["--url", "http://127.0.0.1:1", "-p", "app", *argv])
        return calls

    def test_report_command(self):
        calls = self.run_cli("ticket", "report", "APP-3", "--feedback", "it broke", "--source", "email",
                             "--reporter", "bob")
        self.assertEqual(calls, [(("POST", "/api/v1/tickets/APP-3/reports",
                                   {"source": "email", "reporter": "bob", "feedback": "it broke"}),
                                  {"idempotent": True})])

    def test_report_feedback_from_stdin(self):
        calls = self.run_cli("ticket", "report", "APP-3", "--feedback", "-", stdin="line 1\nline 2\n")
        self.assertEqual(calls[0][0][2], {"feedback": "line 1\nline 2\n"})

    def test_report_requires_feedback(self):
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["ticket", "report", "APP-3"])

    def test_list_sort_reports_and_brief(self):
        ticket = {"key": "APP-1", "urgency": "P2", "type": "bug", "status": "open", "target_release": None,
                  "report_count": 4, "title": "x", "updated_at": "t", "description": "long"}
        with mock.patch.object(cli.Client, "request", lambda _c, *a, **kw: [ticket]) as _:
            out = cli.run(["--url", "http://127.0.0.1:1", "-p", "app", "ticket", "list", "--sort", "reports",
                           "--brief"])
        self.assertEqual(out[0]["report_count"], 4)
        self.assertNotIn("description", out[0])
        calls = self.run_cli("ticket", "list", "--sort", "reports")
        self.assertEqual(calls[0][1]["query"]["sort"], "reports")


if __name__ == "__main__":
    unittest.main()
