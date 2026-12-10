"""NEON-5: duplicate_of must reference an existing ticket in the same project, not itself, no cycles."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from test_neon import StoreCase

from neon.config import Config
from neon.server import make_server
from neon.store import Invalid


class TestDuplicateValidation(StoreCase):
    def setUp(self):
        super().setUp()
        self.store.create_project({"slug": "other", "key_prefix": "OTH"})
        self.a = self.ticket(title="Original")["key"]   # APP-1
        self.b = self.ticket(title="Second")["key"]     # APP-2

    def assertInvalid(self, fn, *needles):
        with self.assertRaises(Invalid) as cm:
            fn()
        for n in needles:
            self.assertIn(n, str(cm.exception))

    def test_create_with_valid_duplicate_normalises_case(self):
        t = self.ticket(status="duplicate", duplicate_of="app-1")
        self.assertEqual((t["status"], t["duplicate_of"]), ("duplicate", "APP-1"))

    def test_create_rejects_missing_and_cross_project(self):
        oth = self.store.create_ticket("other", {"title": "x", "type": "bug", "urgency": "P2"})["key"]
        self.assertInvalid(lambda: self.ticket(duplicate_of="APP-99"), "APP-99", "does not exist")
        self.assertInvalid(lambda: self.ticket(duplicate_of=oth), "another project")
        self.assertInvalid(lambda: self.ticket(duplicate_of="APP-3"), "APP-3")  # its own future key
        self.assertEqual(len(self.store.list_tickets("app", {})), 2)  # nothing was created

    def test_create_duplicate_status_requires_duplicate_of(self):
        self.assertInvalid(lambda: self.ticket(status="duplicate"), "requires 'duplicate_of'")

    def test_update_rejects_self_missing_cross_project(self):
        oth = self.store.create_ticket("other", {"title": "x", "type": "bug", "urgency": "P2"})["key"]
        self.assertInvalid(lambda: self.store.update_ticket(self.a, {"duplicate_of": "app-1"}), "itself")
        self.assertInvalid(lambda: self.store.update_ticket(self.a, {"duplicate_of": "APP-42"}), "does not exist")
        self.assertInvalid(lambda: self.store.update_ticket(self.a, {"duplicate_of": oth}), "another project")
        self.assertIsNone(self.store.get_ticket(self.a)["duplicate_of"])

    def test_update_rejects_cycles(self):
        c = self.ticket(title="Third")["key"]  # APP-3
        self.store.update_ticket(self.b, {"duplicate_of": self.a})
        self.assertInvalid(lambda: self.store.update_ticket(self.a, {"duplicate_of": self.b}), "cycle")
        self.store.update_ticket(c, {"duplicate_of": self.b})   # APP-3 -> APP-2 -> APP-1
        self.assertInvalid(lambda: self.store.update_ticket(self.a, {"duplicate_of": c}),
                           "cycle", "APP-1 -> APP-3 -> APP-2 -> APP-1")

    def test_status_duplicate_requires_duplicate_of(self):
        self.assertInvalid(lambda: self.store.update_ticket(self.b, {"status": "duplicate"}), "requires")
        t = self.store.update_ticket(self.b, {"status": "duplicate", "duplicate_of": self.a})
        self.assertEqual((t["status"], t["duplicate_of"]), ("duplicate", self.a))
        # clearing duplicate_of while still a duplicate is rejected too
        self.assertInvalid(lambda: self.store.update_ticket(self.b, {"duplicate_of": None}), "requires")
        # duplicate_of already on the ticket is enough
        c = self.ticket(title="Third")["key"]
        self.store.update_ticket(c, {"duplicate_of": self.a})
        self.assertEqual(self.store.update_ticket(c, {"status": "duplicate"})["status"], "duplicate")
        # reopening and clearing together is fine
        t = self.store.update_ticket(self.b, {"status": "open", "duplicate_of": None})
        self.assertEqual((t["status"], t["duplicate_of"]), ("open", None))

    def test_back_reference_event_on_surviving_ticket(self):
        self.store.update_ticket(self.b, {"status": "duplicate", "duplicate_of": "app-1"}, actor="me")
        c = self.ticket(status="duplicate", duplicate_of=self.a)["key"]
        ev = [e for e in self.store.events(key=self.a) if e["kind"] == "duplicate_linked"]
        self.assertEqual([e["body"] for e in ev], [f"{self.b} marked as duplicate of this ticket",
                                                   f"{c} marked as duplicate of this ticket"])
        self.assertEqual(ev[0]["actor"], "me")
        self.assertFalse([e for e in self.store.events(key=self.b) if e["kind"] == "duplicate_linked"])
        # re-sending the same duplicate_of does not add another back-reference
        self.store.update_ticket(self.b, {"duplicate_of": self.a})
        self.assertEqual(len([e for e in self.store.events(key=self.a) if e["kind"] == "duplicate_linked"]), 2)


class HTTPCase(unittest.TestCase):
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


class TestDuplicateHTTP(HTTPCase):
    def test_duplicate_validation_over_http(self):
        self.call("POST", "/api/v1/projects", {"slug": "dup", "key_prefix": "DUP"})
        base = {"type": "bug", "urgency": "P2"}
        self.call("POST", "/api/v1/projects/dup/tickets", {**base, "title": "one"})
        status, body = self.call("POST", "/api/v1/projects/dup/tickets",
                                 {**base, "title": "two", "duplicate_of": "DUP-404"})
        self.assertEqual(status, 400)
        self.assertIn("does not exist", body["error"])
        self.assertEqual(self.call("PATCH", "/api/v1/tickets/DUP-1", {"duplicate_of": "dup-1"})[0], 400)
        self.assertEqual(self.call("PATCH", "/api/v1/tickets/DUP-1", {"status": "duplicate"})[0], 400)

if __name__ == "__main__":
    unittest.main()
