"""NEON-60: timestamps are assigned inside the write transaction (after BEGIN IMMEDIATE holds the
lock), strictly increase across transactions, and `updated_since` never misses a later commit."""
from __future__ import annotations

import json
import os
import random
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from unittest import mock

from test_neon import StoreCase

from neon import cli, db
from neon.config import Config
from neon.server import make_server
from neon.store import Invalid, NotFound, Store


def plus_ms(ts: str, ms: int) -> str:
    return db.iso(datetime.fromisoformat(ts.replace("Z", "+00:00")) + timedelta(milliseconds=ms))


def ticket_events(store, key):
    row = store.read().execute("SELECT id FROM tickets WHERE key=?", (key,)).fetchone()
    return store.read().execute("SELECT id, ts, kind FROM events WHERE ticket_id=? ORDER BY id",
                                (row["id"],)).fetchall()


class TestTransactionTimestamp(StoreCase):
    def test_timestamp_taken_after_the_lock_is_acquired(self):
        """The NEON-60 race made deterministic: a writer waits for the lock while a poller checkpoints."""
        blocker = db.connect(self.db_path)
        blocker.execute("BEGIN IMMEDIATE")  # another writer (or process) holds the write lock
        out = {}
        writer = threading.Thread(target=lambda: out.setdefault("t", self.ticket(title="waited for the lock")))
        writer.start()
        time.sleep(0.3)  # the create is now blocked in BEGIN IMMEDIATE
        self.assertTrue(writer.is_alive())
        checkpoint = db.now()
        time.sleep(0.01)
        blocker.execute("COMMIT")
        blocker.close()
        writer.join(10)
        t = out["t"]
        self.assertGreater(t["created_at"], checkpoint)  # was ~300 ms before the checkpoint
        self.assertEqual(t["updated_at"], t["created_at"])
        listed = self.store.list_tickets("app", {"updated_since": checkpoint})
        self.assertEqual([x["key"] for x in listed], [t["key"]])

    def test_one_timestamp_per_transaction(self):
        target = self.ticket(title="original")
        dup = self.ticket(title="copy", status="duplicate", duplicate_of=target["key"])
        ts = dup["created_at"]
        self.assertEqual((dup["updated_at"], dup["closed_at"]), (ts, ts))
        link_ts = self.store.read().execute("SELECT created_at FROM ticket_links").fetchone()[0]
        self.assertEqual(link_ts, ts)
        # ticket_created, link_added on dup; duplicate_linked and link_added on target: all one ts
        first_id = ticket_events(self.store, dup["key"])[0]["id"]
        evs = self.store.read().execute("SELECT DISTINCT ts FROM events WHERE id>=?", (first_id,)).fetchall()
        self.assertEqual([r[0] for r in evs], [ts])
        # update with status change + comment: updated_at, closed_at and every event share one ts
        last_id = ticket_events(self.store, target["key"])[-1]["id"]  # incl. NEON-34 report_count merge
        u = self.store.update_ticket(target["key"], {"status": "done", "comment": "fixed"}, actor="t")
        self.assertEqual(u["closed_at"], u["updated_at"])
        self.assertEqual({e["ts"] for e in ticket_events(self.store, target["key"])
                          if e["kind"] in ("ticket_updated", "comment") and e["id"] > last_id}, {u["updated_at"]})
        self.assertGreater(u["updated_at"], ts)

    def test_every_write_path_uses_the_transaction_timestamp(self):
        a, b = self.ticket(), self.ticket()
        writes = [
            lambda: self.store.update_project("app", {"state": "s"}),
            lambda: self.store.create_release("app", {"version": "1.3.0"}),
            lambda: self.store.update_release("app", "1.3.0", {"title": "t"}),
            lambda: self.store.add_link(a["key"], {"to": b["key"], "kind": "blocks"}),
            lambda: self.store.remove_link(a["key"], {"to": b["key"], "kind": "blocks"}),
            lambda: self.store.add_comment(a["key"], "hi"),
            lambda: self.store.add_report(a["key"], {"feedback": "me too"}),
            lambda: self.store.update_ticket(b["key"], {"target_release": "1.3.0"}),
            lambda: self.store.ship_release("app", "1.3.0", {"carry_over_to": "1.3.1"}),
        ]
        last = self.store.read().execute("SELECT MAX(id) FROM events").fetchone()[0]
        for write in writes:
            write()
            new = self.store.read().execute("SELECT DISTINCT ts FROM events WHERE id>?", (last,)).fetchall()
            self.assertEqual(len(new), 1, write)  # one timestamp per transaction
            last = self.store.read().execute("SELECT MAX(id) FROM events").fetchone()[0]
        conn = self.store.read()
        ship_ts = conn.execute("SELECT ts FROM events WHERE kind='release_shipped'").fetchone()[0]
        rel = conn.execute("SELECT released_at, updated_at FROM releases WHERE version='1.3.0'").fetchone()
        self.assertEqual(tuple(rel), (ship_ts, ship_ts))
        self.assertEqual(conn.execute("SELECT created_at FROM releases WHERE version='1.3.1'").fetchone()[0], ship_ts)
        self.assertEqual(self.store.get_ticket(b["key"])["updated_at"], ship_ts)  # carried over
        self.assertEqual(self.store.get_project("app")["updated_at"], ship_ts)  # version bump
        # every event ts strictly increases with the event id across transactions
        tss = [r[0] for r in conn.execute("SELECT ts FROM events GROUP BY ts ORDER BY MIN(id)")]
        self.assertEqual(tss, sorted(tss))

    def test_tokens_use_the_transaction_timestamp(self):
        created = self.store.create_token({"name": "alice"})
        rotated = self.store.rotate_token("alice")
        revoked = self.store.revoke_token("alice")
        self.assertLessEqual(created["created_at"], rotated["rotated_at"])
        self.assertLessEqual(rotated["rotated_at"], revoked["revoked_at"])

    def test_monotonic_when_the_clock_goes_back(self):
        first = self.ticket()
        with mock.patch("neon.db.now", return_value="2001-01-01T00:00:00.000Z"):
            second = self.ticket()
            third = self.ticket()
        self.assertLess(first["created_at"], second["created_at"])
        self.assertLess(second["created_at"], third["created_at"])
        self.assertEqual(second["created_at"], plus_ms(first["created_at"], 1))  # newest event + 1 ms
        self.assertEqual(third["created_at"], plus_ms(first["created_at"], 2))

    def test_one_millisecond_steps_under_a_frozen_clock(self):
        with mock.patch("neon.db.now", return_value="2999-01-01T00:00:00.000Z"):
            ts = [self.ticket()["created_at"] for _ in range(3)]
        self.assertEqual(ts, ["2999-01-01T00:00:00.000Z", "2999-01-01T00:00:00.001Z", "2999-01-01T00:00:00.002Z"])

    def test_now_outside_a_transaction_is_an_error(self):
        with self.assertRaises(RuntimeError):
            self.store._now()
        with self.store.tx():
            self.assertTrue(self.store._now())
        with self.assertRaises(RuntimeError):
            self.store._now()

    def test_failed_transaction_clears_the_timestamp(self):
        with self.assertRaises(NotFound):  # raised inside the transaction
            self.store.update_ticket("APP-99", {"title": "x"})
        with self.assertRaises(RuntimeError):
            self.store._now()


class TestConcurrentWrites(unittest.TestCase):
    """Many writers (two Store instances, like two processes) and a poller that checkpoints mid-run."""

    WRITERS, PER_WRITER = 10, 6

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "neon.db")
        self.stores = [Store(self.db_path), Store(self.db_path)]
        self.stores[0].create_project({"slug": "app", "key_prefix": "APP"})

    def tearDown(self):
        for s in self.stores:
            s.close()
        self.tmp.cleanup()

    def test_updated_since_never_misses_a_later_commit(self):
        done = threading.Event()
        errors: list[BaseException] = []
        checkpoints: list[tuple[int, str]] = []  # (last event id, its ts) read in one snapshot
        polled: list[tuple[str, set[str]]] = []  # poller following max(updated_at) it received

        def writer(n):
            store = self.stores[n % 2]
            try:
                for i in range(self.PER_WRITER):
                    t = store.create_ticket("app", {"title": f"w{n} #{i}", "type": "bug", "urgency": "P2"},
                                            actor=f"w{n}")
                    if random.random() < 0.5:
                        store.update_ticket(t["key"], {"status": "in_progress"}, actor=f"w{n}")
            except BaseException as e:  # noqa: BLE001
                errors.append(e)
            finally:
                store.close()

        def poller():
            conn = db.connect(self.db_path)
            store = Store(self.db_path)
            since = "0"
            try:
                while not done.is_set():
                    conn.execute("BEGIN")
                    row = conn.execute("SELECT id, ts FROM events ORDER BY id DESC LIMIT 1").fetchone()
                    conn.execute("COMMIT")
                    checkpoints.append((row[0], row[1]))
                    got = store.list_tickets("app", {"updated_since": since, "limit": 1000})
                    polled.append((since, {t["key"] for t in got}))
                    if got:
                        since = max(t["updated_at"] for t in got)
                    time.sleep(0.002)
            finally:
                conn.close()
                store.close()

        p = threading.Thread(target=poller)
        p.start()
        ws = [threading.Thread(target=writer, args=(n,)) for n in range(self.WRITERS)]
        for w in ws:
            w.start()
        for w in ws:
            w.join(60)
        done.set()
        p.join(60)
        self.assertEqual(errors, [])
        self.assertGreater(len(checkpoints), 3)

        conn = db.connect(self.db_path)
        tickets = conn.execute("SELECT id, key, created_at, updated_at FROM tickets").fetchall()
        self.assertEqual(len(tickets), self.WRITERS * self.PER_WRITER)
        last_event = {r[0]: r[1] for r in conn.execute("SELECT ticket_id, MAX(id) FROM events GROUP BY ticket_id")}
        reader = Store(self.db_path)
        try:
            for event_id, ts in checkpoints:
                committed_after = {t["key"] for t in tickets if last_event[t["id"]] > event_id}
                listed = {t["key"] for t in reader.list_tickets("app", {"updated_since": ts, "limit": 1000})}
                self.assertEqual(committed_after - listed, set(), f"missed after checkpoint {ts}")
        finally:
            reader.close()

        # the incremental poller saw every ticket (each poll used the max updated_at it had received)
        seen = set().union(*(keys for _, keys in polled)) if polled else set()
        final = {t["key"] for t in Store(self.db_path).list_tickets("app", {"updated_since": polled[-1][0],
                                                                            "limit": 1000})}
        self.assertEqual(seen | final, {t["key"] for t in tickets})

        # created_at order == key order == ticket_created event order; event ts strictly increase per tx
        by_key = sorted(tickets, key=lambda t: int(t["key"].split("-")[1]))
        created = [t["created_at"] for t in by_key]
        self.assertEqual(created, sorted(created))
        self.assertEqual(len(set(created)), len(created))
        created_events = conn.execute("SELECT ticket_id, ts FROM events WHERE kind='ticket_created'"
                                      " ORDER BY id").fetchall()
        self.assertEqual([r[1] for r in created_events], created)
        ts_by_id = [r[0] for r in conn.execute("SELECT ts FROM events ORDER BY id")]
        self.assertEqual(ts_by_id, sorted(ts_by_id))
        for t in tickets:  # a ticket's updated_at is the ts of its newest event
            self.assertEqual(t["updated_at"],
                             conn.execute("SELECT ts FROM events WHERE id=?", (last_event[t["id"]],)).fetchone()[0])
        conn.close()


class TestEventCursor(StoreCase):
    def test_after_id_pages_forward_oldest_first(self):
        for i in range(5):
            self.ticket(title=f"t{i}")
        all_events = self.store.events("app", limit=2000)
        ids = [e["id"] for e in all_events]
        self.assertEqual(ids, sorted(ids))
        # without a cursor: the newest `limit`, oldest first
        self.assertEqual([e["id"] for e in self.store.events("app", limit=2)], ids[-2:])
        # with a cursor: the oldest `limit` after it
        page = self.store.events("app", after_id=ids[0], limit=2)
        self.assertEqual([e["id"] for e in page], ids[1:3])
        cursor, collected = 0, []
        while True:
            page = self.store.events("app", after_id=cursor, limit=2)
            if not page:
                break
            collected += [e["id"] for e in page]
            cursor = page[-1]["id"]
        self.assertEqual(collected, ids)
        self.assertEqual(self.store.events("app", after_id=str(ids[-1])), [])
        key_events = self.store.events(key="APP-1", after_id=0)
        self.assertEqual([e["kind"] for e in key_events], ["ticket_created"])

    def test_after_id_validation(self):
        for bad in ("x", "-1", -1, True, "1.5"):
            with self.assertRaises(Invalid):
                self.store.events("app", after_id=bad)
        self.assertEqual(len(self.store.events("app", after_id="")), 1)  # empty = no cursor


class TestEventCursorHTTP(unittest.TestCase):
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

    def test_cursor_and_updated_since(self):
        self.assertEqual(self.call("POST", "/api/v1/projects", {"slug": "cur", "key_prefix": "CUR"})[0], 201)
        status, first = self.call("POST", "/api/v1/projects/cur/tickets",
                                  {"title": "a", "type": "bug", "urgency": "P2"})
        self.assertEqual(status, 201)
        _, evs = self.call("GET", "/api/v1/projects/cur/events")
        cursor = evs[-1]["id"]
        _, second = self.call("POST", "/api/v1/projects/cur/tickets", {"title": "b", "type": "bug", "urgency": "P2"})
        status, new = self.call("GET", f"/api/v1/projects/cur/events?after_id={cursor}")
        self.assertEqual((status, [e["ticket"] for e in new]), (200, ["CUR-2"]))
        status, new = self.call("GET", f"/api/v1/tickets/CUR-1/events?after_id={cursor}")
        self.assertEqual((status, new), (200, []))
        self.assertEqual(self.call("GET", "/api/v1/projects/cur/events?after_id=abc")[0], 400)
        # updated_since is inclusive: the checkpoint ticket comes back, later commits too
        _, listed = self.call("GET", f"/api/v1/projects/cur/tickets?updated_since={first['updated_at']}&sort=created")
        self.assertEqual([t["key"] for t in listed], ["CUR-2", "CUR-1"])
        self.assertGreater(second["created_at"], first["created_at"])


class TestEventCursorCLI(unittest.TestCase):
    def run_cli(self, *argv):
        calls = []
        with mock.patch.object(cli.Client, "request", lambda _c, *a, **kw: calls.append((a, kw)) or []):
            cli.run(["--url", "http://127.0.0.1:1", "-p", "app", *argv])
        return calls

    def test_updates_after_event(self):
        (call,) = self.run_cli("updates", "--after-event", "0")
        self.assertEqual(call[0], ("GET", "/api/v1/projects/app/events"))
        self.assertEqual(call[1]["query"]["after_id"], "0")  # survives the client's falsy-value filter
        self.assertIsNone(call[1]["query"]["since"])  # no implicit 24h window with a cursor
        (call,) = self.run_cli("updates", "--after-event", "42", "--since", "7d")
        self.assertEqual(call[1]["query"]["after_id"], "42")
        self.assertTrue(call[1]["query"]["since"])

    def test_updates_default_window(self):
        (call,) = self.run_cli("updates")
        self.assertIsNone(call[1]["query"]["after_id"])
        self.assertTrue(call[1]["query"]["since"].endswith("Z"))


if __name__ == "__main__":
    unittest.main()
