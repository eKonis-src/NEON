"""NEON-11: FTS5 search with stemming/ranking and `ticket similar`."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

from test_neon import StoreCase

from neon import cli, db
from neon.config import Config
from neon.server import make_server
from neon.store import Invalid, Store


class TestFtsSearch(StoreCase):
    def keys(self, **filters):
        return [t["key"] for t in self.store.list_tickets("app", filters)]

    def test_stemming(self):
        a = self.ticket(title="Search is slow", type="performance")["key"]
        self.ticket(title="Dark mode")
        self.assertEqual(self.keys(q="searching"), [a])
        b = self.ticket(title="Crash when searching for users")["key"]
        self.assertEqual(set(self.keys(q="search")), {a, b})

    def test_multiple_words_are_and(self):
        a = self.ticket(title="Safari login crash")["key"]
        self.ticket(title="Chrome login works")
        self.assertEqual(self.keys(q="login safari"), [a])
        self.assertEqual(self.keys(q="login firefox"), [])

    def test_searches_feedback_component_and_tags(self):
        a = self.ticket(title="One", raw_feedback="the exporter explodes")["key"]
        b = self.ticket(title="Two", component="billing")["key"]
        c = self.ticket(title="Three", tags=["onboarding"])["key"]
        self.assertEqual(self.keys(q="exporter"), [a])
        self.assertEqual(self.keys(q="billing"), [b])
        self.assertEqual(self.keys(q="onboarding"), [c])

    def test_ranking_and_score(self):
        for title in ("Dark mode", "Login crash", "Typo on pricing page"):  # realistic idf
            self.ticket(title=title, urgency="P1")
        weak = self.ticket(title="Settings page", description="sometimes the export is slow")["key"]
        strong = self.ticket(title="Export fails", description="export to CSV: export button does nothing",
                             urgency="P3")["key"]
        results = self.store.list_tickets("app", {"q": "export"})
        self.assertEqual([t["key"] for t in results], [strong, weak])  # relevance beats urgency
        self.assertGreater(results[0]["score"], results[1]["score"])
        self.assertGreater(results[1]["score"], 0)
        # explicit sort still works and still carries score
        by_urgency = self.store.list_tickets("app", {"q": "export", "sort": "urgency"})
        self.assertEqual([t["key"] for t in by_urgency], [weak, strong])
        self.assertIn("score", by_urgency[0])
        self.assertNotIn("score", self.store.list_tickets("app", {})[0])
        with self.assertRaises(Invalid):
            self.store.list_tickets("app", {"q": "export", "sort": "bogus"})

    def test_exact_key_match(self):
        self.ticket(title="First")
        b = self.ticket(title="Second")["key"]
        self.ticket(title="Mentions APP-2 in the title")
        res = self.store.list_tickets("app", {"q": "app-2"})
        self.assertEqual(res[0]["key"], b)  # exact key match ranks first
        self.assertEqual(res[0]["score"], 0.0)

    def test_fts_syntax_is_quoted(self):
        a = self.ticket(title='Weird "quoted" AND OR NEAR( title')["key"]
        for q in ['AND OR NEAR(', '"', '""', 'title:foo', 'NOT', '*', '^start', '(', 'a" OR "b',
                  'col:"x" NEAR(a b, 2)', '100%', "it's", "-", "NEAR(quoted"]:
            with self.subTest(q=q):
                self.store.list_tickets("app", {"q": q})
                self.store.similar_tickets("app", q, status="all")
        self.assertEqual(self.keys(q='"quoted"'), [a])
        self.assertEqual(self.keys(q="NEAR("), [a])

    def test_triggers_keep_index_in_sync(self):
        key = self.ticket(title="Upload hangs")["key"]
        self.assertEqual(self.keys(q="upload"), [key])
        self.store.update_ticket(key, {"title": "Download hangs", "tags": ["network"]})
        self.assertEqual(self.keys(q="upload"), [])
        self.assertEqual(self.keys(q="download"), [key])
        self.assertEqual(self.keys(q="network"), [key])
        self.store.update_ticket(key, {"status": "done"})  # non-indexed column change
        self.assertEqual(self.keys(q="download"), [key])
        conn = self.store.read()
        conn.execute("DELETE FROM tickets WHERE key=?", (key,))  # API never deletes; trigger must still work
        self.assertEqual(conn.execute("SELECT count(*) FROM tickets_fts WHERE tickets_fts MATCH 'download'")
                         .fetchone()[0], 0)
        conn.execute("INSERT INTO tickets_fts(tickets_fts) VALUES ('integrity-check')")


class TestMigrationBackfill(unittest.TestCase):
    def test_v1_database_is_backfilled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "neon.db")
            conn = sqlite3.connect(path)
            for stmt in db._split(db.MIGRATIONS[1]):
                conn.execute(stmt)
            conn.execute("PRAGMA user_version=1")
            ts = "2026-01-01T00:00:00.000Z"
            conn.execute("INSERT INTO projects(id, slug, name, key_prefix, ticket_seq, created_at, updated_at)"
                         " VALUES (1, 'old', 'Old', 'OLD', 2, ?, ?)", (ts, ts))
            for i, title in ((1, "Searching is slow"), (2, "Dark mode")):
                conn.execute("INSERT INTO tickets(project_id, key, title, type, urgency, created_at, updated_at)"
                             " VALUES (1, ?, ?, 'bug', 'P2', ?, ?)", (f"OLD-{i}", title, ts, ts))
            conn.commit()
            conn.close()
            store = Store(path)
            try:
                self.assertEqual(db.schema_version(store.read()), db.SCHEMA_VERSION)
                self.assertEqual([t["key"] for t in store.list_tickets("old", {"q": "search"})], ["OLD-1"])
                self.assertEqual([t["key"] for t in store.similar_tickets("old", "search slow")], ["OLD-1"])
            finally:
                store.close()

    def test_list_migrations_run_verbatim(self):
        conn = db.connect(":memory:")
        with mock.patch.dict(db.MIGRATIONS, {1: "CREATE TABLE a (x INTEGER);  CREATE TABLE b (y INTEGER)",
                                             2: ["CREATE TABLE c (z INTEGER)",
                                                 "CREATE TRIGGER t AFTER INSERT ON c BEGIN"
                                                 " INSERT INTO a VALUES (new.z); INSERT INTO b VALUES (new.z); END"]},
                             clear=True), mock.patch.object(db, "SCHEMA_VERSION", 2):
            self.assertEqual(db.migrate(conn), 2)
        conn.execute("INSERT INTO c VALUES (7)")
        self.assertEqual(conn.execute("SELECT (SELECT x FROM a), (SELECT y FROM b)").fetchone()[:], (7, 7))
        conn.close()


class TestSimilarStore(StoreCase):
    def test_similar_or_semantics_ranking_and_terms(self):
        a = self.ticket(title="Search is slow on large projects", type="performance")["key"]
        b = self.ticket(title="Search results miss archived items")["key"]
        self.ticket(title="Dark mode")
        res = self.store.similar_tickets("app", "The searching is really slow when I have a large project")
        self.assertEqual([r["key"] for r in res], [a, b])
        self.assertEqual(res[0]["score"], 1.0)
        self.assertTrue(0 < res[1]["score"] < 1)
        self.assertEqual(res[0]["matched_terms"], ["searching", "slow", "large", "project"])
        self.assertEqual(res[1]["matched_terms"], ["searching"])
        self.assertEqual(set(res[0]), {"key", "title", "status", "urgency", "type", "target_release",
                                       "score", "matched_terms"})

    def test_status_filter_limit_and_validation(self):
        a = self.ticket(title="Export broken")["key"]
        b = self.ticket(title="Export broken again", status="done")["key"]
        self.assertEqual([r["key"] for r in self.store.similar_tickets("app", "export")], [a])
        self.assertEqual([r["key"] for r in self.store.similar_tickets("app", "export", status="closed")], [b])
        self.assertEqual({r["key"] for r in self.store.similar_tickets("app", "export", status="all")}, {a, b})
        self.assertEqual(len(self.store.similar_tickets("app", "export", status="all", limit=1)), 1)
        self.assertEqual(self.store.similar_tickets("app", "the and is a of"), [])  # only stopwords
        for bad in ({"text": ""}, {"text": "   "}, {"text": None}, {"text": "x", "status": "open"},
                    {"text": "x", "limit": "many"}):
            with self.subTest(bad=bad), self.assertRaises(Invalid):
                self.store.similar_tickets("app", bad["text"], status=bad.get("status"), limit=bad.get("limit"))


class TestSimilarHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"),
                         token="t0ken", backup_dir=os.path.join(cls.tmp.name, "bk"),
                         backup_max_age_hours=13, min_free_mb=1, max_body_bytes=4096)
        cls.httpd = make_server(cls.cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.call("POST", "/api/v1/projects", {"slug": "web", "key_prefix": "WEB"})
        cls.call("POST", "/api/v1/projects/web/tickets", {"title": "Search is slow", "type": "bug", "urgency": "P2"})
        cls.call("POST", "/api/v1/projects/web/tickets",
                 {"title": "Old search crash", "type": "bug", "urgency": "P1", "status": "done"})

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    @classmethod
    def call(cls, method, path, body=None):
        req = urllib.request.Request(cls.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer t0ken")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def similar(self, **query):
        return self.call("GET", "/api/v1/projects/web/tickets/similar?" + urllib.parse.urlencode(query))

    def test_similar_endpoint(self):
        status, body = self.similar(text="searching takes forever")
        self.assertEqual(status, 200)
        self.assertEqual([r["key"] for r in body], ["WEB-1"])
        self.assertEqual(body[0]["matched_terms"], ["searching"])
        status, body = self.similar(text="search", status="all", limit=10)
        self.assertEqual((status, {r["key"] for r in body}), (200, {"WEB-1", "WEB-2"}))
        status, body = self.similar(text="search", status="closed")
        self.assertEqual([r["key"] for r in body], ["WEB-2"])

    def test_similar_errors(self):
        self.assertEqual(self.similar(text="")[0], 400)
        self.assertEqual(self.call("GET", "/api/v1/projects/web/tickets/similar")[0], 400)
        self.assertEqual(self.similar(text="x", status="weird")[0], 400)
        self.assertEqual(self.similar(text="search", limit="x")[0], 400)
        self.assertEqual(self.call("GET", "/api/v1/projects/nope/tickets/similar?text=search")[0], 404)

    def test_list_q_over_http(self):
        status, body = self.call("GET", "/api/v1/projects/web/tickets?q=searching")
        self.assertEqual(status, 200)
        self.assertEqual({t["key"] for t in body}, {"WEB-1", "WEB-2"})
        self.assertTrue(all(t["score"] > 0 for t in body))

    def test_cli_similar_reads_stdin(self):
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "web",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdin", io.StringIO("search is slow\n")):
            out = cli.run(["ticket", "similar", "--text", "-", "--status", "all", "--limit", "1"])
        self.assertEqual([r["key"] for r in out], ["WEB-1"])


if __name__ == "__main__":
    unittest.main()
