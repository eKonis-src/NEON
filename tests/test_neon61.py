"""NEON-61: write responses are read back inside the write transaction (never show a later write)."""
from __future__ import annotations

import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon.store import Store  # noqa: E402


class TestReadBackInTransaction(StoreCase):
    """Every write that returns the object reads it on the transaction's connection, before COMMIT."""

    def assert_read_in_tx(self, method: str, call):
        seen = []
        real = getattr(Store, method)

        def spy(store, *a, **kw):
            seen.append(store.read().in_transaction)
            return real(store, *a, **kw)

        with mock.patch.object(Store, method, spy):
            call()
        self.assertTrue(seen, f"{method} was not called")
        self.assertTrue(all(seen), f"{method} ran outside the write transaction")

    def test_ticket_writes(self):
        t = self.ticket()
        other = self.ticket(title="other")
        key = t["key"]
        self.assert_read_in_tx("get_ticket", lambda: self.ticket(title="new"))
        self.assert_read_in_tx("get_ticket", lambda: self.store.update_ticket(key, {"assignee": "a"}))
        self.assert_read_in_tx("get_ticket", lambda: self.store.add_comment(key, "c"))
        self.assert_read_in_tx("get_ticket", lambda: self.store.claim_ticket(other["key"], {"assignee": "b"}))
        self.assert_read_in_tx("get_ticket", lambda: self.store.add_report(key, {"feedback": "again"}))
        self.assert_read_in_tx("get_ticket", lambda: self.store.add_link(key, {"to": other["key"], "kind": "blocks"}))
        self.assert_read_in_tx("get_ticket",
                               lambda: self.store.remove_link(key, {"to": other["key"], "kind": "blocks"}))

    def test_project_and_release_writes(self):
        self.assert_read_in_tx("get_project", lambda: self.store.create_project({"slug": "p2", "key_prefix": "PTWO"}))
        self.assert_read_in_tx("get_project", lambda: self.store.update_project("app", {"state": "s"}))
        self.assert_read_in_tx("get_project", lambda: self.store.ship_release("app", "1.3.0", {"create": True}))

    def test_returned_object_is_committed(self):
        t = self.store.update_ticket(self.ticket()["key"], {"assignee": "me", "comment": "mine"})
        self.assertFalse(self.store.read().in_transaction)
        self.assertEqual(self.store.get_ticket(t["key"]), {k: v for k, v in t.items() if k != "warnings"})


class TestConcurrentResponses(HTTPCase):
    N = 40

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

    def test_every_patch_response_shows_the_callers_own_value(self):
        for _ in range(3):
            results = self.run_threads(lambda i: self.call(
                "PATCH", f"/api/v1/tickets/{self.key}", {"assignee": f"agent-{i}", "title": f"title {i}"},
                actor=f"agent-{i}")[:2])
            for i, (status, t) in enumerate(results):
                self.assertEqual(status, 200)
                self.assertEqual((t["assignee"], t["title"]), (f"agent-{i}", f"title {i}"))

    def test_every_claim_and_create_response_is_its_own(self):
        keys = [self.call("POST", "/api/v1/projects/app/tickets",
                          {"title": f"c{i}", "type": "bug", "urgency": "P2"})[1]["key"] for i in range(self.N)]

        def work(i):
            status, t, h = self.call("POST", f"/api/v1/tickets/{keys[i]}/claim", {"assignee": f"agent-{i}"})
            # another agent edits the same ticket right away; the claim response must not show it
            self.call("PATCH", f"/api/v1/tickets/{keys[i]}", {"assignee": "someone-else"})
            return status, t, h

        for i, (status, t, h) in enumerate(self.run_threads(work)):
            self.assertEqual((status, t["key"], t["assignee"]), (200, keys[i], f"agent-{i}"))
            self.assertEqual(h["ETag"], f'"{t["version"]}"')

        created = self.run_threads(lambda i: self.call(
            "POST", "/api/v1/projects/app/tickets", {"title": f"new {i}", "type": "bug", "urgency": "P3",
                                                     "assignee": f"agent-{i}"})[1])
        for i, t in enumerate(created):
            self.assertEqual((t["title"], t["assignee"], t["version"]), (f"new {i}", f"agent-{i}", 1))


if __name__ == "__main__":
    unittest.main()
