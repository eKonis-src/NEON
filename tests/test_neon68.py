"""NEON-68: report text (and comments) are searchable by `similar` and `list -q`."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402

from neon import db  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import Store  # noqa: E402


class TestReportTextSearch(StoreCase):
    def keys(self, q):
        return [t["key"] for t in self.store.list_tickets("app", {"q": q})]

    def similar(self, text, status="all"):
        return [t["key"] for t in self.store.similar_tickets("app", text, status=status)]

    def test_ticket_issue_repro(self):
        """The steps from the ticket: a report's wording is found by similar and list -q."""
        key = self.ticket(title="Login is annoying", description="SSO flow")["key"]
        self.assertEqual(self.similar("must type password every time"), [])
        self.store.add_report(key, {"feedback": "... type my password every. single. time ..."})
        self.assertEqual(self.similar("must type password every time"), [key])
        self.assertEqual(self.keys("password"), [key])
        hit = self.store.similar_tickets("app", "must type password every time", status="all")[0]
        self.assertEqual(sorted(hit["matched_terms"]), ["every", "password", "time", "type"])

    def test_comments_are_indexed(self):
        key = self.ticket(title="Export broken")["key"]
        self.store.add_comment(key, "Customer Zanzibar wants xlsx format too")
        self.assertEqual(self.keys("zanzibar"), [key])
        self.assertEqual(self.similar("zanzibar xlsx"), [key])

    def test_report_text_ranks_below_own_text(self):
        own = self.ticket(title="Password reset email never arrives")["key"]
        other = self.ticket(title="Settings page")["key"]
        self.store.add_report(other, {"feedback": "password reset is also slow"})
        self.assertEqual(self.keys("password"), [own, other])
        self.assertEqual(self.similar("password reset"), [own, other])

    def test_index_follows_duplicate_merge_and_revert(self):
        canon = self.ticket(title="Login fails")["key"]
        dup = self.ticket(title="Sign-in broken", description="the keycloak redirect loops")["key"]
        self.store.add_report(dup, {"feedback": "flamingo browser too"})
        self.store.add_comment(dup, "internal note quokka")
        self.assertEqual(self.similar("flamingo", status="active"), [dup])
        self.store.update_ticket(dup, {"status": "duplicate", "duplicate_of": canon})
        # the canonical (active) ticket is now found by the duplicate's reports and original feedback
        self.assertEqual(self.similar("flamingo", status="active"), [canon])
        self.assertEqual(self.similar("keycloak", status="active"), [canon])
        self.assertEqual(sorted(self.keys("flamingo")), [canon, dup])
        self.assertEqual(self.keys("quokka"), [dup])  # comments stay with their own ticket
        # a later report on the closed duplicate, and an edit of its feedback, reach the canonical ticket
        self.store.add_report(dup, {"feedback": "pelican"})
        self.assertEqual(self.similar("pelican", status="active"), [canon])
        self.store.update_ticket(dup, {"description": "the okta redirect loops"})
        self.assertEqual(self.similar("okta", status="active"), [canon])
        self.assertEqual(self.similar("keycloak", status="active"), [])
        # reverting the duplicate takes the text back off the canonical ticket
        self.store.update_ticket(dup, {"status": "open", "duplicate_of": None})
        for word in ("flamingo", "pelican", "okta"):
            self.assertEqual(self.similar(word, status="active"), [dup], word)

    def test_chain_reaches_the_root(self):
        root = self.ticket(title="Root")["key"]
        mid = self.ticket(title="Mid")["key"]
        leaf = self.ticket(title="Leaf")["key"]
        self.store.add_report(leaf, {"feedback": "narwhal"})
        self.store.update_ticket(leaf, {"status": "duplicate", "duplicate_of": mid})
        self.store.update_ticket(mid, {"status": "duplicate", "duplicate_of": root})
        self.assertEqual(self.similar("narwhal", status="active"), [root])
        self.store.add_report(leaf, {"feedback": "axolotl"})
        self.assertEqual(self.similar("axolotl", status="active"), [root])

    def test_title_edits_keep_notes(self):
        key = self.ticket(title="Old title")["key"]
        self.store.add_report(key, {"feedback": "wombat"})
        self.store.update_ticket(key, {"title": "New title"})
        self.assertEqual(self.keys("wombat"), [key])
        self.assertEqual(self.keys("new"), [key])
        self.store.read().execute("INSERT INTO tickets_fts(tickets_fts) VALUES ('integrity-check')")


class TestMigrationBackfill(unittest.TestCase):
    def test_existing_reports_comments_and_duplicates_are_backfilled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            conn = db.connect(path)
            for v in sorted(db.MIGRATIONS):
                if v >= 9:
                    break
                m = db.MIGRATIONS[v]
                for stmt in (m if isinstance(m, list) else db._split(m)):
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version={v}")
            conn.execute("INSERT INTO projects(id, slug, name, key_prefix, ticket_seq, created_at, updated_at)"
                         " VALUES (1, 'old', 'Old', 'OLD', 3, 'x', 'x')")
            for i, (title, status, dup, raw) in enumerate((("Alpha", "open", None, None),
                                                           ("Beta", "duplicate", "OLD-1", "toucan feedback"),
                                                           ("Gamma", "open", None, None)), 1):
                conn.execute("INSERT INTO tickets(id, project_id, key, title, type, urgency, status, duplicate_of,"
                             " raw_feedback, created_at, updated_at) VALUES (?,1,?,?,'bug','P2',?,?,?,'x','x')",
                             (i, f"OLD-{i}", title, status, dup, raw))
            conn.execute("INSERT INTO ticket_links(project_id, src_ticket_id, dst_ticket_id, kind, created_at)"
                         " VALUES (1, 2, 1, 'duplicate_of', 'x')")
            for tid, kind, body in ((3, "report", "the password prompt repeats"), (3, "comment", "Zanzibar"),
                                    (2, "report", "puffin")):
                conn.execute("INSERT INTO events(project_id, ticket_id, ts, kind, body) VALUES (1,?,'x',?,?)",
                             (tid, kind, body))
            conn.close()
            store = Store(path)
            try:
                def similar(text, status="all"):
                    return [t["key"] for t in store.similar_tickets("old", text, status=status)]
                self.assertEqual(similar("password prompt"), ["OLD-3"])
                self.assertEqual([t["key"] for t in store.list_tickets("old", {"q": "zanzibar"})], ["OLD-3"])
                self.assertEqual(similar("puffin", status="active"), ["OLD-1"])
                self.assertEqual(similar("toucan", status="active"), ["OLD-1"])
                self.assertEqual(similar("alpha"), ["OLD-1"])
                c = store.read()
                c.execute("INSERT INTO tickets_fts(tickets_fts) VALUES ('integrity-check')")
                for tid in (1, 2, 3):  # the SQL backfill matches what the store maintains afterwards
                    self.assertEqual(c.execute("SELECT notes FROM tickets_fts WHERE rowid=?", (tid,)).fetchone()[0],
                                     store._notes(c, tid))
            finally:
                store.close()


class TestSearchHTTP(unittest.TestCase):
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

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer t0ken")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_report_and_comment_text_via_api(self):
        self.call("POST", "/api/v1/projects", {"slug": "tq", "key_prefix": "TQ"})
        self.call("POST", "/api/v1/projects/tq/tickets", {"title": "Login annoying", "type": "bug", "urgency": "P2"})
        self.call("POST", "/api/v1/tickets/TQ-1/reports", {"feedback": "type my password every. single. time"})
        self.call("POST", "/api/v1/tickets/TQ-1/comments", {"body": "Customer Zanzibar"})
        text = urllib.parse.quote("must type password every time")
        status, hits = self.call("GET", f"/api/v1/projects/tq/tickets/similar?text={text}&status=all")
        self.assertEqual((status, [h["key"] for h in hits]), (200, ["TQ-1"]))
        for q in ("password", "zanzibar"):
            status, out = self.call("GET", f"/api/v1/projects/tq/tickets?q={q}")
            self.assertEqual((status, [t["key"] for t in out]), (200, ["TQ-1"]), q)


if __name__ == "__main__":
    unittest.main()
