"""NEON-15: server-side attention items in the project summary."""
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

sys.path.insert(0, os.path.dirname(__file__))

from test_neon import StoreCase  # noqa: E402

from neon import cli, db  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import ATTENTION_KINDS, Invalid  # noqa: E402


def _ago(days: float) -> str:
    ts = datetime.now(timezone.utc) - timedelta(days=days)
    return ts.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class AttentionCase(StoreCase):
    def set_updated(self, key, days_ago):
        conn = db.connect(self.db_path)
        with conn:
            conn.execute("UPDATE tickets SET updated_at=? WHERE key=?", (_ago(days_ago), key))
        conn.close()

    def items(self, **kw):
        return self.store.summary("app", **kw)["attention"]

    def kinds_for(self, key, **kw):
        return {i["kind"] for i in self.items(**kw) if i["key"] == key}


class TestAttentionKinds(AttentionCase):
    def test_shape_and_counts_cover_all_kinds(self):
        s = self.store.summary("app")
        self.assertEqual(s["attention"], [])
        self.assertEqual(s["attention_counts"], {k: 0 for k in ATTENTION_KINDS})
        t = self.ticket(urgency="P0")
        item = self.items()[0]
        self.assertEqual(set(item), {"kind", "key", "title", "urgency", "status", "target_release", "detail"})
        self.assertEqual(item["key"], t["key"])

    def test_urgent_not_started(self):
        p1 = self.ticket(urgency="P1", target_release="1.2.4", assignee="al")
        p2 = self.ticket(urgency="P2", target_release="1.2.4", assignee="al")
        self.assertEqual(self.kinds_for(p1["key"]), {"urgent_not_started"})
        self.assertEqual(self.kinds_for(p2["key"]), set())
        self.store.update_ticket(p1["key"], {"status": "in_progress"}, actor="t")
        self.assertEqual(self.kinds_for(p1["key"]), set())

    def test_urgent_unassigned(self):
        t = self.ticket(urgency="P0", target_release="1.2.4", status="in_progress")
        self.assertEqual(self.kinds_for(t["key"]), {"urgent_unassigned"})
        item = self.items()[0]
        self.assertIn("no assignee", item["detail"])
        self.store.update_ticket(t["key"], {"assignee": "bo"}, actor="t")
        self.assertEqual(self.kinds_for(t["key"]), set())
        self.assertEqual(self.kinds_for(self.ticket(urgency="P3", target_release="backlog")["key"]), set())

    def test_stale_blocked_and_stale_days(self):
        t = self.ticket(target_release="1.2.4", status="blocked")
        self.assertEqual(self.kinds_for(t["key"]), set())
        self.set_updated(t["key"], 12.5)
        items = [i for i in self.items() if i["kind"] == "stale_blocked"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["detail"], "blocked for 12 days")
        self.assertEqual(self.kinds_for(t["key"], stale_days=13), set())
        self.assertEqual(self.kinds_for(t["key"], stale_days="12"), {"stale_blocked"})
        self.assertEqual(self.store.summary("app", stale_days=30)["stale_days"], 30)
        # old but not blocked -> not stale_blocked (in_progress is stale_in_progress since NEON-89)
        o = self.ticket(target_release="1.2.4", status="in_progress")
        self.set_updated(o["key"], 100)
        self.assertEqual(self.kinds_for(o["key"]), {"stale_in_progress"})

    def test_stale_days_validation(self):
        for bad in (0, 366, -1, "x", "1.5", True):
            with self.assertRaises(Invalid, msg=repr(bad)):
                self.store.summary("app", stale_days=bad)
        for ok in (1, 365, "7", None):
            self.store.summary("app", stale_days=ok)

    def test_released_target(self):
        self.store.create_release("app", {"version": "1.2.4"}, actor="t")  # NEON-3: released only via ship
        self.store.ship_release("app", "1.2.4", {}, actor="t")
        t = self.ticket(target_release="1.2.4")
        item = next(i for i in self.items() if i["key"] == t["key"])
        self.assertEqual(item["kind"], "released_target")
        self.assertEqual(item["target_release"], "1.2.4")
        self.assertIn("already released", item["detail"])

    def test_no_release_but_backlog_is_scheduled(self):
        none = self.ticket()
        backlog = self.ticket(target_release="backlog")
        planned = self.ticket(target_release="1.3.0")  # no release row: not flagged
        self.assertEqual(self.kinds_for(none["key"]), {"no_release"})
        self.assertEqual(self.kinds_for(backlog["key"]), set())
        self.assertEqual(self.kinds_for(planned["key"]), set())

    def test_cancelled_target(self):
        self.store.create_release("app", {"version": "1.3.0"}, actor="t")
        self.store.update_release("app", "1.3.0", {"status": "cancelled"}, actor="t")
        t = self.ticket(target_release="1.3.0")
        self.assertEqual(self.kinds_for(t["key"]), {"cancelled_target"})

    def test_closed_tickets_never_appear(self):
        self.store.create_release("app", {"version": "1.2.4"}, actor="t")  # NEON-3: released only via ship
        self.store.ship_release("app", "1.2.4", {}, actor="t")
        self.store.create_release("app", {"version": "1.3.0", "status": "cancelled"}, actor="t")
        keys = []
        for status in ("done", "wontfix", "duplicate"):
            for rel in (None, "1.2.4", "1.3.0"):
                payload = {"urgency": "P0", "status": status, "target_release": rel}
                if status == "duplicate":
                    payload["duplicate_of"] = "APP-1"
                keys.append(self.ticket(**payload)["key"])
        for k in keys:
            self.set_updated(k, 50)
        s = self.store.summary("app", stale_days=1)
        self.assertEqual(s["attention"], [])
        self.assertEqual(sum(s["attention_counts"].values()), 0)

    def test_sorted_by_urgency_then_kind(self):
        self.ticket(urgency="P2")                      # no_release (P2)
        self.ticket(urgency="P1", assignee="a")        # urgent_not_started + no_release (P1)
        self.ticket(urgency="P0", status="in_review")  # urgent_unassigned + no_release (P0)
        got = [(i["urgency"], i["kind"]) for i in self.items()]
        self.assertEqual(got, [("P0", "urgent_unassigned"), ("P0", "no_release"),
                               ("P1", "urgent_not_started"), ("P1", "no_release"),
                               ("P2", "no_release")])

    def test_cap_at_50_counts_uncapped(self):
        for _ in range(30):
            self.ticket(urgency="P1")  # 3 items each: not started, unassigned, no release
        s = self.store.summary("app")
        self.assertEqual(len(s["attention"]), 50)
        self.assertEqual(s["attention_counts"]["urgent_not_started"], 30)
        self.assertEqual(s["attention_counts"]["urgent_unassigned"], 30)
        self.assertEqual(s["attention_counts"]["no_release"], 30)
        self.assertEqual([i["kind"] for i in s["attention"][:30]], ["urgent_not_started"] * 30)


class TestAttentionHTTP(unittest.TestCase):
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
        req.add_header("Authorization", "Bearer t0ken")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_summary_stale_days_query(self):
        self.call("POST", "/api/v1/projects", {"slug": "att", "key_prefix": "ATT"})
        self.call("POST", "/api/v1/projects/att/tickets", {"title": "x", "type": "bug", "urgency": "P0"})
        status, body = self.call("GET", "/api/v1/projects/att/summary?stale_days=30")
        self.assertEqual(status, 200)
        self.assertEqual(body["stale_days"], 30)
        self.assertEqual(body["attention_counts"]["urgent_not_started"], 1)
        for bad in ("0", "366", "abc"):
            status, body = self.call("GET", f"/api/v1/projects/att/summary?stale_days={bad}")
            self.assertEqual(status, 400, bad)

    def test_cli_stale_days_flag(self):
        args = cli.build_parser().parse_args(["-p", "x", "summary", "--stale-days", "3"])
        self.assertEqual(args.stale_days, 3)


if __name__ == "__main__":
    unittest.main()
