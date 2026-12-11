"""NEON-12: typed ticket links (relates, blocks, regression_of, duplicate_of)."""
from __future__ import annotations

import os
import unittest

from test_neon import StoreCase
from test_neon5 import HTTPCase

from neon import db
from neon.store import Conflict, Invalid, NotFound, Store


def links(store, key):
    return [(link["kind"], link["key"], link["direction"]) for link in store.get_ticket(key)["links"]]


class TestLinks(StoreCase):
    def setUp(self):
        super().setUp()
        self.store.create_project({"slug": "other", "key_prefix": "OTH"})
        self.a = self.ticket(title="A")["key"]  # APP-1
        self.b = self.ticket(title="B")["key"]  # APP-2
        self.o = self.store.create_ticket("other", {"title": "O", "type": "bug", "urgency": "P2"})["key"]

    def test_blocks_link_both_directions_and_events(self):
        t = self.store.add_link(self.a, {"to": "app-2", "kind": "blocks"}, actor="me")
        self.assertEqual(t["links"], [{"kind": "blocks", "key": self.b, "title": "B", "status": "open",
                                       "direction": "outgoing"}])
        self.assertEqual(links(self.store, self.b), [("blocked_by", self.a, "incoming")])
        ev_a = [e for e in self.store.events(key=self.a) if e["kind"] == "link_added"]
        ev_b = [e for e in self.store.events(key=self.b) if e["kind"] == "link_added"]
        self.assertEqual((ev_a[0]["body"], ev_a[0]["actor"]), (f"added link: blocks {self.b}", "me"))
        self.assertEqual(ev_b[0]["body"], f"added link: blocked_by {self.a}")
        with self.assertRaises(Conflict):
            self.store.add_link(self.a, {"to": self.b, "kind": "blocks"})

    def test_inverse_labels(self):
        c = self.ticket(title="C")["key"]
        self.store.add_link(self.a, {"to": self.b, "kind": "regression_of"})
        self.store.add_link(c, {"to": self.b, "kind": "relates"})
        self.store.add_link(self.a, {"to": c, "kind": "duplicate_of"})
        self.assertEqual(links(self.store, self.b), [("has_regression", self.a, "incoming"),
                                                     ("relates", c, "incoming")])
        self.assertEqual(links(self.store, c), [("relates", self.b, "outgoing"),
                                                ("duplicated_by", self.a, "incoming")])

    def test_validation(self):
        for payload, exc in (({"to": self.a, "kind": "blocks"}, Invalid),        # self
                             ({"to": "APP-99", "kind": "blocks"}, Invalid),      # missing target
                             ({"to": self.b, "kind": "causes"}, Invalid),        # bad kind
                             ({"kind": "blocks"}, Invalid),                      # no target
                             ({"to": self.b}, Invalid)):                         # no kind
            with self.assertRaises(exc, msg=payload):
                self.store.add_link(self.a, payload)
        with self.assertRaises(NotFound):
            self.store.add_link("APP-77", {"to": self.a, "kind": "blocks"})
        self.assertEqual(self.store.get_ticket(self.a)["links"], [])

    def test_cross_project_allowed_except_duplicate_of(self):
        self.store.add_link(self.a, {"to": self.o, "kind": "blocks"})
        self.assertEqual(links(self.store, self.o), [("blocked_by", self.a, "incoming")])
        self.assertTrue(any(e["kind"] == "link_added" for e in self.store.events("other")))
        with self.assertRaises(Invalid):
            self.store.add_link(self.a, {"to": self.o, "kind": "duplicate_of"})

    def test_relates_is_symmetric(self):
        self.store.add_link(self.a, {"to": self.b, "kind": "relates"})
        with self.assertRaises(Conflict):
            self.store.add_link(self.b, {"to": self.a, "kind": "relates"})
        n = self.store.read().execute("SELECT COUNT(*) FROM ticket_links").fetchone()[0]
        self.assertEqual(n, 1)
        self.assertEqual(links(self.store, self.b), [("relates", self.a, "incoming")])
        # either side can unlink it
        self.store.remove_link(self.b, {"to": self.a, "kind": "relates"})
        self.assertEqual(links(self.store, self.a), [])

    def test_unlink_keeps_audit_log(self):
        self.store.add_link(self.a, {"to": self.b, "kind": "blocks"})
        self.store.remove_link(self.a, {"to": self.b, "kind": "blocks"}, actor="me")
        self.assertEqual(links(self.store, self.a), [])
        for key, label in ((self.a, "blocks"), (self.b, "blocked_by")):
            kinds = [(e["kind"], e["field"]) for e in self.store.events(key=key) if e["kind"].startswith("link_")]
            self.assertEqual(kinds, [("link_added", label), ("link_removed", label)])
        with self.assertRaises(NotFound):
            self.store.remove_link(self.a, {"to": self.b, "kind": "blocks"})
        self.store.add_link(self.a, {"to": self.b, "kind": "blocks"})  # re-linking after unlink works
        with self.assertRaises(NotFound):  # blocks is directional
            self.store.remove_link(self.b, {"to": self.a, "kind": "blocks"})

    def test_duplicate_of_link_syncs_ticket_field(self):
        t = self.store.add_link(self.b, {"to": self.a, "kind": "duplicate_of"})
        self.assertEqual(t["duplicate_of"], self.a)
        self.assertTrue(any(e["kind"] == "duplicate_linked" for e in self.store.events(key=self.a)))
        with self.assertRaises(Invalid):  # cycle, NEON-5 rules
            self.store.add_link(self.a, {"to": self.b, "kind": "duplicate_of"})
        c = self.ticket(title="C")["key"]
        with self.assertRaises(Conflict):  # only one duplicate_of target
            self.store.add_link(self.b, {"to": c, "kind": "duplicate_of"})
        self.store.update_ticket(self.b, {"status": "duplicate"})
        with self.assertRaises(Invalid):  # still closed as duplicate
            self.store.remove_link(self.b, {"to": self.a, "kind": "duplicate_of"})
        self.store.update_ticket(self.b, {"status": "open"})
        t = self.store.remove_link(self.b, {"to": self.a, "kind": "duplicate_of"})
        self.assertIsNone(t["duplicate_of"])
        self.assertEqual(t["links"], [])

    def test_update_duplicate_of_maintains_link(self):
        c = self.ticket(title="C")["key"]
        self.store.update_ticket(self.b, {"status": "duplicate", "duplicate_of": self.a})
        self.assertEqual(links(self.store, self.b), [("duplicate_of", self.a, "outgoing")])
        self.store.update_ticket(self.b, {"duplicate_of": c})
        self.assertEqual(links(self.store, self.b), [("duplicate_of", c, "outgoing")])
        self.assertEqual(links(self.store, self.a), [])
        self.assertTrue(any(e["kind"] == "link_removed" for e in self.store.events(key=self.a)))
        self.store.update_ticket(self.b, {"status": "open", "duplicate_of": None})
        self.assertEqual(links(self.store, self.b), [])
        d = self.ticket(title="D", status="duplicate", duplicate_of=c)["key"]
        self.assertEqual(links(self.store, c), [("duplicated_by", d, "incoming")])


class TestMigration(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "old.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_migrate_v1_db_backfills_duplicate_links(self):
        conn = db.connect(self.path)
        for stmt in db._split(db.MIGRATIONS[1]):
            conn.execute(stmt)
        conn.execute("PRAGMA user_version=1")
        ts = db.now()
        conn.execute("INSERT INTO projects(id,slug,name,key_prefix,ticket_seq,created_at,updated_at)"
                     " VALUES (1,'app','app','APP',5,?,?), (2,'oth','oth','OTH',1,?,?)", (ts, ts, ts, ts))
        rows = [(1, 1, "APP-1", None), (2, 1, "APP-2", "APP-1"), (3, 1, "APP-3", " app-1 "),
                (4, 1, "APP-4", "APP-99"), (5, 1, "APP-5", "APP-5"), (6, 2, "OTH-1", "APP-1")]
        for tid, pid, key, dup in rows:
            conn.execute("INSERT INTO tickets(id,project_id,key,title,type,urgency,duplicate_of,created_at,updated_at)"
                         " VALUES (?,?,?,?,'bug','P2',?,?,?)", (tid, pid, key, key, dup, ts, ts))
        conn.close()

        store = Store(self.path)
        try:
            self.assertEqual(db.schema_version(store.read()), db.SCHEMA_VERSION)
            got = store.read().execute(
                "SELECT s.key, d.key, l.kind, l.actor FROM ticket_links l JOIN tickets s ON s.id=l.src_ticket_id"
                " JOIN tickets d ON d.id=l.dst_ticket_id ORDER BY l.id").fetchall()
            self.assertEqual([tuple(r) for r in got], [("APP-2", "APP-1", "duplicate_of", "migration"),
                                                        ("APP-3", "APP-1", "duplicate_of", "migration")])
            self.assertEqual(links(store, "APP-1"), [("duplicated_by", "APP-2", "incoming"),
                                                     ("duplicated_by", "APP-3", "incoming")])
            # the new table works after migrating
            store.add_link("APP-4", {"to": "OTH-1", "kind": "blocks"})
            self.assertEqual(links(store, "OTH-1"), [("blocked_by", "APP-4", "incoming")])
        finally:
            store.close()


class TestLinksHTTP(HTTPCase):
    def test_link_endpoints(self):
        self.call("POST", "/api/v1/projects", {"slug": "lnk", "key_prefix": "LNK"})
        for title in ("one", "two"):
            self.call("POST", "/api/v1/projects/lnk/tickets", {"title": title, "type": "bug", "urgency": "P2"})
        status, body = self.call("POST", "/api/v1/tickets/LNK-1/links", {"to": "lnk-2", "kind": "blocks"})
        self.assertEqual(status, 201)
        self.assertEqual(body["links"][0]["kind"], "blocks")
        self.assertEqual(self.call("POST", "/api/v1/tickets/LNK-1/links", {"to": "LNK-2", "kind": "blocks"})[0], 409)
        self.assertEqual(self.call("POST", "/api/v1/tickets/LNK-1/links", {"to": "LNK-9", "kind": "blocks"})[0], 400)
        status, body = self.call("GET", "/api/v1/tickets/LNK-2")
        self.assertEqual(body["links"], [{"kind": "blocked_by", "key": "LNK-1", "title": "one", "status": "open",
                                          "direction": "incoming"}])
        status, body = self.call("POST", "/api/v1/tickets/LNK-1/links/remove", {"to": "LNK-2", "kind": "blocks"})
        self.assertEqual((status, body["links"]), (200, []))
        self.assertEqual(self.call("POST", "/api/v1/tickets/LNK-1/links/remove",
                                   {"to": "LNK-2", "kind": "blocks"})[0], 404)


if __name__ == "__main__":
    unittest.main()
