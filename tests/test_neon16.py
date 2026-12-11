"""NEON-16: outbound webhooks for P0/P1 tickets and shipped releases."""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402

from neon.config import Config, parse_webhook_urls  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import Conflict, Store  # noqa: E402
from neon.webhooks import WebhookDispatcher, redact  # noqa: E402

NO_BACKOFF = (0, 0, 0)


class Receiver:
    """Local webhook receiver. `statuses` is consumed one per request (then 200)."""

    def __init__(self, statuses=()):
        self.bodies: list[dict] = []
        self.statuses = list(statuses)
        self.hits = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.hits += 1
                status = outer.statuses.pop(0) if outer.statuses else 200
                if status == 200:
                    outer.bodies.append(json.loads(body))
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/hook/SECRET"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class WebhookStoreCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.rx = Receiver()
        self.hooks = WebhookDispatcher([self.rx.url], "P1", timeout=2, backoff=NO_BACKOFF).start()
        self.store.add_listener(self.hooks)

    def tearDown(self):
        self.hooks.stop()
        self.rx.close()
        super().tearDown()

    def flushed(self):
        self.assertTrue(self.hooks.flush(5))
        return self.rx.bodies


class TestTriggers(WebhookStoreCase):
    def test_p0_create_triggers(self):
        self.ticket(urgency="P0", title="DB on fire", target_release="1.2.4")
        (body,) = self.flushed()
        self.assertEqual(body["text"], ":rotating_light: P0 bug APP-1: DB on fire (project app) — target 1.2.4")
        n = body["neon"]
        self.assertEqual((n["event"], n["project"], n["actor"]), ("ticket_created", "app", "test"))
        self.assertEqual(n["ticket"], {"key": "APP-1", "title": "DB on fire", "type": "bug", "urgency": "P0",
                                       "status": "open", "target_release": "1.2.4"})
        self.assertTrue(n["ts"])
        self.assertEqual(self.hooks.stats()["delivered"], 1)

    def test_below_threshold_does_not_trigger(self):
        self.ticket(urgency="P3")
        self.ticket(urgency="P2")
        self.assertEqual(self.flushed(), [])

    def test_urgency_raise_into_threshold_triggers(self):
        self.ticket(urgency="P2", title="Slow login")
        self.store.update_ticket("APP-1", {"urgency": "P1"}, actor="lead")
        (body,) = self.flushed()
        self.assertEqual(body["neon"]["event"], "ticket_urgency_changed")
        self.assertEqual(body["neon"]["previous_urgency"], "P2")
        self.assertEqual(body["neon"]["ticket"]["urgency"], "P1")
        self.assertEqual(body["neon"]["actor"], "lead")
        self.assertIn("APP-1 raised P2 → P1", body["text"])

    def test_change_within_or_out_of_threshold_does_not_trigger(self):
        self.ticket(urgency="P1")
        self.flushed()
        self.store.update_ticket("APP-1", {"urgency": "P0"}, actor="x")  # already notified as P1
        self.store.update_ticket("APP-1", {"urgency": "P3"}, actor="x")
        self.store.update_ticket("APP-1", {"title": "renamed"}, actor="x")
        self.assertEqual(len(self.flushed()), 1)

    def test_release_ship_triggers(self):
        self.store.create_release("app", {"version": "1.3.0", "title": "Spring"}, actor="rm")
        self.store.ship_release("app", "1.3.0", {}, actor="rm")
        (body,) = self.flushed()
        self.assertEqual(body["text"], ":rocket: app 1.3.0 shipped — Spring")
        self.assertEqual(body["neon"]["event"], "release_shipped")
        self.assertEqual(body["neon"]["release"], {"version": "1.3.0", "title": "Spring"})

    def test_rollback_delivers_nothing(self):
        with self.assertRaises(RuntimeError):
            with self.store.tx() as conn:
                self.store._notify({"kind": "ticket_created", "project": "app",
                                    "ticket": {"key": "APP-9", "urgency": "P0"}})
                conn.execute("UPDATE projects SET brief='x'")
                raise RuntimeError("boom")
        # a failed write path (conflict raised inside the tx) notifies nothing either
        self.ticket(urgency="P3", target_release="1.2.4")
        with self.assertRaises(Conflict):
            self.store.ship_release("app", "1.2.4", {"create": True}, actor="rm")  # unfinished ticket -> 409
        self.assertEqual(self.flushed(), [])
        self.assertEqual(self.store.get_project("app")["brief"], "b")

    def test_failing_listener_never_affects_write(self):
        def broken(event):
            raise ValueError("listener bug")
        self.store.add_listener(broken)
        with self.assertLogs("neon.store", "ERROR"):
            t = self.ticket(urgency="P0")
        self.assertEqual(self.store.get_ticket(t["key"])["urgency"], "P0")
        self.assertEqual(len(self.flushed()), 1)  # later listeners still run


class TestDelivery(unittest.TestCase):
    def test_receiver_500_retries_then_logs_failure(self):
        rx = Receiver(statuses=[500, 500, 500, 500])
        delays = []
        hooks = WebhookDispatcher([rx.url], timeout=2, sleep=delays.append).start()
        tmp = tempfile.TemporaryDirectory()
        try:
            store =Store(os.path.join(tmp.name, "neon.db"))
            store.add_listener(hooks)
            store.create_project({"slug": "app", "key_prefix": "APP"})
            with self.assertLogs("neon.webhooks", "WARNING") as logs:
                t = store.create_ticket("app", {"title": "x", "type": "bug", "urgency": "P0"}, actor="a")
                self.assertTrue(hooks.flush(5))
            self.assertEqual(store.get_ticket(t["key"])["urgency"], "P0")  # the write succeeded
            self.assertEqual(rx.hits, 4)  # first attempt + 3 retries
            self.assertEqual(delays, [0.5, 2.0, 5.0])
            self.assertEqual(hooks.stats()["failed"], 1)
            self.assertIn("failed after 4 attempt(s): HTTP 500", logs.output[0])
            self.assertNotIn("SECRET", logs.output[0])
            store.close()
        finally:
            hooks.stop()
            rx.close()
            tmp.cleanup()

    def test_recovers_after_transient_error(self):
        rx = Receiver(statuses=[503])
        hooks = WebhookDispatcher([rx.url], timeout=2, backoff=NO_BACKOFF).start()
        try:
            hooks({"kind": "release_shipped", "project": "p", "release": {"version": "1.0.0"}})
            self.assertTrue(hooks.flush(5))
            self.assertEqual((rx.hits, len(rx.bodies), hooks.stats()["delivered"]), (2, 1, 1))
        finally:
            hooks.stop()
            rx.close()

    def test_4xx_is_not_retried(self):
        rx = Receiver(statuses=[404])
        hooks = WebhookDispatcher([rx.url], timeout=2, backoff=NO_BACKOFF).start()
        try:
            with self.assertLogs("neon.webhooks", "WARNING"):
                hooks({"kind": "release_shipped", "project": "p", "release": {"version": "1.0.0"}})
                self.assertTrue(hooks.flush(5))
            self.assertEqual((rx.hits, hooks.stats()["failed"]), (1, 1))
        finally:
            hooks.stop()
            rx.close()

    def test_full_queue_drops_and_never_blocks(self):
        hooks = WebhookDispatcher(["http://127.0.0.1:9/x"], queue_size=2)  # worker not started
        event = {"kind": "release_shipped", "project": "p", "release": {"version": "1.0.0"}}
        start = time.monotonic()
        with self.assertLogs("neon.webhooks", "WARNING"):
            for _ in range(5):
                hooks(event)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(hooks.stats(), {"delivered": 0, "failed": 0, "dropped": 3, "queued": 2})

    def test_redact_hides_path(self):
        self.assertEqual(redact("https://hooks.slack.com/services/T0/B0/xyz"), "https://hooks.slack.com/…")


class TestConfig(unittest.TestCase):
    def test_parses_urls(self):
        self.assertEqual(parse_webhook_urls(""), ())
        self.assertEqual(parse_webhook_urls(" http://a/x , https://b/y ,"), ("http://a/x", "https://b/y"))

    def test_rejects_non_http_urls(self):
        for bad in ("ftp://a/x", "file:///etc/passwd", "hooks.slack.com/x", "http://a/x,javascript:alert(1)"):
            with self.assertRaises(ValueError, msg=bad):
                parse_webhook_urls(bad)

    def test_from_env(self):
        cfg = Config.from_env({"NEON_WEBHOOK_URLS": "https://x/y", "NEON_WEBHOOK_MIN_URGENCY": "p0",
                               "NEON_WEBHOOK_TIMEOUT": "1.5"})
        self.assertEqual((cfg.webhook_urls, cfg.webhook_min_urgency, cfg.webhook_timeout),
                         (("https://x/y",), "P0", 1.5))
        default = Config.from_env({})
        self.assertEqual((default.webhook_urls, default.webhook_min_urgency, default.webhook_timeout),
                         ((), "P1", 5.0))
        for env in ({"NEON_WEBHOOK_MIN_URGENCY": "P5"}, {"NEON_WEBHOOK_TIMEOUT": "soon"},
                    {"NEON_WEBHOOK_TIMEOUT": "0"}, {"NEON_WEBHOOK_URLS": "gopher://x"}):
            with self.assertRaises(ValueError, msg=env):
                Config.from_env(env)


class TestHTTPWebhooks(unittest.TestCase):
    """The API with a black-hole webhook URL: connections are accepted by the kernel but never answered."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.blackhole = socket.socket()
        cls.blackhole.bind(("127.0.0.1", 0))
        cls.blackhole.listen(16)
        hole = f"http://127.0.0.1:{cls.blackhole.getsockname()[1]}/hook"
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"),
                         token="t0ken", backup_dir=os.path.join(cls.tmp.name, "bk"),
                         backup_max_age_hours=13, min_free_mb=1, max_body_bytes=4096,
                         webhook_urls=(hole,), webhook_min_urgency="P1", webhook_timeout=3)
        cls.httpd = make_server(cls.cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.blackhole.close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer t0ken")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read().decode()
                return r.status, json.loads(raw) if "json" in r.headers["Content-Type"] else raw
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_unreachable_url_does_not_slow_the_api(self):
        self.assertIsNotNone(self.httpd.webhooks)
        self.call("POST", "/api/v1/projects", {"slug": "web", "key_prefix": "WEB"})
        start = time.monotonic()
        for i in range(3):
            status, _ = self.call("POST", "/api/v1/projects/web/tickets",
                                  {"title": f"outage {i}", "type": "bug", "urgency": "P0"})
            self.assertEqual(status, 201)
        self.assertLess(time.monotonic() - start, 1.0)  # one delivery alone would take >= 3s (timeout)
        status, metrics = self.call("GET", "/metrics")
        self.assertIn('neon_webhooks_total{result="delivered"} 0', metrics)
        self.assertIn('neon_webhooks_total{result="dropped"} 0', metrics)
        self.assertIn("neon_webhooks_queued", metrics)


if __name__ == "__main__":
    unittest.main()


class TestBackupIgnoresWebhookConfig(unittest.TestCase):
    def test_bad_webhook_config_does_not_break_backup_config(self):
        from neon.config import Config
        env = {"NEON_WEBHOOK_URLS": "ftp://nope", "NEON_WEBHOOK_TIMEOUT": "x", "NEON_DB": "/tmp/x.db"}
        with self.assertRaises(ValueError):
            Config.from_env(env)
        cfg = Config.from_env(env, webhooks=False)
        self.assertEqual((cfg.db_path, cfg.webhook_urls), ("/tmp/x.db", ()))
