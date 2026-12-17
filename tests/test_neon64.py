"""NEON-64: NUL bytes, lone surrogates and control characters → 400 (or stripped), never 500."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon.config import Config  # noqa: E402
from neon.server import ROUTES, clean_json, make_server  # noqa: E402
from neon.store import NeonError, Store  # noqa: E402

NASTY = ["\x00", "a\x00b", "\ud800", "x \udfff y", "􏰀"[::-1], "\x01\x1b[31m\x7f", "￾￿",
         "‮", "\U0001F600", "\\", '"', "%00", "\r\n", "", " ", "x" * 300]
# valid bodies per write route; the fuzzer replaces each field (and list items) with NASTY strings
BODIES = {
    "projects_create": {"slug": "fz", "key_prefix": "FZ", "name": "n", "brief": "b"},
    "project_update": {"name": "n", "brief": "b", "state": "s", "version": "1.0.0", "repo_url": "https://x"},
    "releases_create": {"version": "2.0.0", "title": "t", "notes": "n", "target_date": "2027-01-01"},
    "release_update": {"title": "t", "notes": "n", "status": "planned", "target_date": "2027-01-01"},
    "release_ship": {"carry_over_to": "1.0.1", "create": True},
    "tickets_create": {"title": "t", "type": "bug", "urgency": "P3", "description": "d", "raw_feedback": "r",
                       "component": "c", "tags": ["a", "b"], "reporter": "r", "source": "s",
                       "ai_rationale": "x", "target_release": "1.0.1", "assignee": "a", "fixed_in": "f",
                       "resolution_note": "n", "status": "open"},
    "ticket_update": {"title": "t", "description": "d", "comment": "c", "add_tags": ["x"], "assignee": "a",
                      "component": "c", "resolution_note": "n", "fixed_in": "f"},
    "ticket_claim": {"assignee": "a", "comment": "c"},
    "ticket_unclaim": {"comment": "c", "force": True},
    "ticket_comment": {"body": "hello"},
    "ticket_watch": {"watcher": "w"},
    "ticket_unwatch": {"watcher": "w", "force": True},
    "ticket_link": {"to": "APP-2", "kind": "relates"},
    "ticket_unlink": {"to": "APP-2", "kind": "relates"},
    "ticket_report": {"feedback": "f", "source": "s", "reporter": "r"},
    "inbox_add": {"text": "t", "source": "s", "reporter": "r", "url": "https://x", "external_id": "e"},
    "inbox_resolve": {"status": "ignored", "reason": "r"},
    "tokens_create": {"name": "bot"},
    "token_revoke": {},
    "token_rotate": {},
}
SEGS = {"slug": "app", "version": "1.0.0", "key": "APP-1", "name": "bot"}


class TestCleanJson(unittest.TestCase):
    def test_rules(self):
        self.assertEqual(clean_json({"a": ["x\x01y\x7f", {"b": "t\tn\nr\r"}], "n": 1}),
                         {"a": ["xy", {"b": "t\tn\nr\r"}], "n": 1})
        for bad in ({"t": "\ud800"}, {"t": ["ok", "a\x00"]}, {"\udc00": 1}, {"x": {"y": "\x00"}}):
            with self.assertRaises(NeonError, msg=repr(bad)):
                clean_json(bad)

    def test_store_fts_nul(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(os.path.join(tmp, "n.db"))
            store.create_project({"slug": "app", "key_prefix": "APP"})
            store.create_ticket("app", {"title": "a b", "type": "bug", "urgency": "P3"})
            # was sqlite "unterminated string"; NUL now reads as a word break
            self.assertEqual([t["key"] for t in store.list_tickets("app", {"q": "a\x00b"})], ["APP-1"])
            self.assertIsInstance(store.ticket_stats("app", {"q": "\x00"})["total"], int)


class HTTPCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"), token="t0ken",
                         backup_dir=os.path.join(cls.tmp.name, "bk"), backup_max_age_hours=13, min_free_mb=1,
                         max_body_bytes=65536)
        cls.httpd = make_server(cls.cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        cls.call("POST", "/api/v1/projects", {"slug": "app", "key_prefix": "APP", "version": "1.0.0"})
        cls.call("POST", "/api/v1/projects/app/releases", {"version": "1.0.1"})
        for title in ("first ticket", "second ticket"):
            cls.call("POST", "/api/v1/projects/app/tickets", {"title": title, "type": "bug", "urgency": "P2"})

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    @classmethod
    def call(cls, method, path, body=None, raw: bytes | None = None):
        if body is not None:
            raw = json.dumps(body).encode()  # ensure_ascii: lone surrogates travel as \\udXXX escapes
        req = urllib.request.Request(cls.url + path, data=raw, method=method,
                                     headers={"Authorization": "Bearer t0ken", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read()
                return r.status, (json.loads(data) if "json" in r.headers.get("Content-Type", "") else data)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")


class TestReported(HTTPCase):
    def test_nul_in_search_400(self):
        for path in ("/api/v1/projects/app/tickets?q=a%00b", "/api/v1/projects/app/stats?q=%00",
                     "/api/v1/projects/app/tickets/similar?text=%00", "/api/v1/projects/app/tickets?status=%00"):
            status, body = self.call("GET", path)
            self.assertEqual(status, 400, path)
            self.assertIn("NUL", body["error"])

    def test_lone_surrogates_400(self):
        cases = [("POST", "/api/v1/projects/app/tickets", {"title": "x \ud800", "type": "bug", "urgency": "P3"}),
                 ("POST", "/api/v1/tickets/APP-1/comments", {"body": "\udc00"}),
                 ("PATCH", "/api/v1/projects/app", {"brief": "brief \ud83d"}),
                 ("PATCH", "/api/v1/tickets/APP-1", {"add_tags": ["\ud800"]})]
        for method, path, body in cases:
            status, out = self.call(method, path, body)
            self.assertEqual(status, 400, (path, out))
            self.assertIn("invalid unicode", out["error"])

    def test_valid_surrogate_pair_ok(self):
        status, t = self.call("POST", "/api/v1/projects/app/tickets",
                              {"title": "emoji \U0001F600", "type": "bug", "urgency": "P3"})
        self.assertEqual((status, t["title"]), (201, "emoji \U0001F600"))

    def test_nul_in_title_rejected(self):
        status, out = self.call("POST", "/api/v1/projects/app/tickets", {"title": "a\x00b", "type": "bug",
                                                                          "urgency": "P3"})
        self.assertEqual(status, 400)
        self.assertIn("NUL", out["error"])

    def test_control_chars_stripped(self):
        status, t = self.call("POST", "/api/v1/projects/app/tickets",
                              {"title": "bell\x07 esc\x1b[0m", "type": "bug", "urgency": "P3",
                               "description": "keep\ttabs\nand lines\r\n"})
        self.assertEqual(status, 201, t)
        self.assertEqual(t["title"], "bell esc[0m")
        self.assertEqual(t["description"], "keep\ttabs\nand lines")  # (strip() trims the trailing \r\n)
        status, found = self.call("GET", "/api/v1/projects/app/tickets?q=bell")
        self.assertIn(t["key"], [x["key"] for x in found])

    def test_invalid_utf8_body_400(self):
        status, out = self.call("POST", "/api/v1/projects/app/tickets", raw=b'{"title": "\xff\xfe"}')
        self.assertEqual(status, 400)


class TestFuzz(HTTPCase):
    def write_routes(self):
        out = []
        for method, pattern, name in ROUTES:
            if method == "GET" or not pattern.pattern.startswith("^/api/"):  # /hooks/github: tests/test_neon37.py
                continue
            segs = iter(["app", "1.0.0"] if "releases" in pattern.pattern else
                        ["app", "1"] if "/inbox/" in pattern.pattern else
                        ["APP-1"] if "/tickets/" in pattern.pattern and "projects" not in pattern.pattern else
                        ["bot"] if "tokens/" in pattern.pattern else ["app"])
            path = re.sub(r"\(\[\^/\]\+\)", lambda _m, it=segs: next(it), pattern.pattern.strip("^$"))
            out.append((method, path, name))
        return out

    def test_all_write_routes_covered(self):
        self.assertEqual({n for _, _, n in self.write_routes()}, set(BODIES))

    def test_fuzz_write_routes_no_5xx(self):
        self.call("POST", "/api/v1/tokens", {"name": "bot"})
        failures = []
        for method, path, name in self.write_routes():
            base = BODIES[name]
            bodies = [{**base, field: s} for field in base for s in NASTY]
            bodies += [{**base, field: [s, "ok"]} for field in base for s in NASTY[:6]]
            bodies += [{s: "x"} for s in NASTY[:6]] + [{**base, "extra": {"n": s}} for s in NASTY[:6]]
            for body in bodies:
                status, out = self.call(method, path, body)
                if status >= 500:
                    failures.append((method, path, body, status, out))
            for bad_path in (path.replace("app", "a%00p"), path.replace("APP-1", "APP-1%00"),
                             path.replace("app", "%ED%A0%80"), path.replace("bot", "b%01t")):
                status, out = self.call(method, bad_path, base)
                if status >= 500:
                    failures.append((method, bad_path, base, status, out))
        self.assertEqual(failures, [])

    def test_fuzz_read_query_params_no_5xx(self):
        failures = []
        params = ("q", "text", "status", "urgency", "type", "release", "component", "assignee", "tag",
                  "updated_since", "sort", "limit", "since", "after_id", "version", "format", "stale_days")
        for method, pattern, _ in ROUTES:
            if method != "GET" or "(.+)" in pattern.pattern:
                continue
            path = pattern.pattern.strip("^$").replace("([^/]+)", "app")
            if path.startswith("/api/v1/tickets/"):
                path = path.replace("app", "APP-1")
            for p in params:
                for s in ("\x00", "a\x01b", "%ED%A0%80", "\ud800", "\x7f"):
                    qs = urllib.parse.quote(s.encode("utf-8", "surrogatepass"), safe="%")
                    status, out = self.call("GET", f"{path}?{p}={qs}")
                    if status >= 500:
                        failures.append((path, p, s, status, out))
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
