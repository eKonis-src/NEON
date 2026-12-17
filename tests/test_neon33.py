"""NEON-33: close the loop: per-reporter 'you asked, we shipped' data, ticket_shipped webhook."""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon16 import NO_BACKOFF, Receiver  # noqa: E402

from neon import cli  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.store import Invalid  # noqa: E402
from neon.webhooks import WebhookDispatcher, build_payload, should_send  # noqa: E402


class ShipCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.store.create_release("app", {"version": "1.3.0"})

    def done(self, note=None, **kw):
        t = self.ticket(target_release="1.3.0", **kw)
        self.store.update_ticket(t["key"], {"status": "done", "fixed_in": "pr#1", "resolution_note": note})
        return t["key"]

    def ship(self):
        return self.store.ship_release("app", "1.3.0", {}, actor="rm")


class TestReporters(ShipCase):
    def test_own_reporter_reports_and_merged_duplicates(self):
        a = self.done("Fixed login", title="Login fails", reporter="Jane <jane@example.com>")
        dup = self.ticket(title="Cannot log in", reporter="Bob")
        self.store.add_report(dup["key"], {"feedback": "me too", "reporter": "carol"})
        self.store.update_ticket(dup["key"], {"status": "duplicate", "duplicate_of": a})
        self.store.add_report(a, {"feedback": "also", "reporter": "CAROL"})
        self.store.add_report(a, {"feedback": "again", "reporter": "  Jane   <jane@example.com> "})
        b = self.done(None, title="Other", reporter="bob")
        c = self.done("x", title="Nobody reported")
        out = self.ship()
        by = {g["reporter"]: [t["key"] for t in g["tickets"]] for g in out["reporters"]}
        self.assertEqual(by, {"Bob": [a, b], "carol": [a], "Jane <jane@example.com>": [a]})
        self.assertEqual(out["unattributed_ticket_count"], 1)
        self.assertNotIn(c, sum(by.values(), []))
        first = next(g for g in out["reporters"] if g["reporter"].startswith("Jane"))["tickets"][0]
        self.assertEqual((first["resolution_note"], first["fixed_in"], first["title"]),
                         ("Fixed login", "pr#1", "Login fails"))

    def test_reports_after_ship_are_excluded(self):
        k = self.done("Fixed", reporter="dana")
        self.store.add_report(k, {"feedback": "f", "reporter": "early"})
        self.ship()
        self.store.add_report(k, {"feedback": "still broken", "reporter": "late"})
        dup = self.ticket(title="dup filed later", reporter="later-dup")
        self.store.update_ticket(dup["key"], {"status": "duplicate", "duplicate_of": k})
        data = self.store.patchnotes("app", version="1.3.0", by_reporter=True, fmt="json")
        self.assertEqual([g["reporter"] for g in data["reporters"]], ["dana", "early"])

    def test_patchnotes_by_reporter(self):
        k = self.done("Fixed", reporter="dana")
        self.ship()
        data = self.store.patchnotes("app", version="1.3.0", by_reporter=True, fmt="json")
        self.assertEqual(data["reporter_count"], 1)
        self.assertEqual(data["reporters"][0]["tickets"][0]["key"], k)
        md = self.store.patchnotes("app", version="1.3.0", by_reporter=True)
        self.assertIn("## dana", md)
        self.assertIn("— Fixed", md)

    def test_default_patchnotes_have_no_reporters(self):
        self.done("Fixed", reporter="dana@example.com")
        self.ship()
        for fmt in ("md", "json"):
            self.assertNotIn("dana", json.dumps(self.store.patchnotes("app", version="1.3.0", fmt=fmt,
                                                                      with_resolution=True)))

    def test_snapshot_survives_reopen(self):
        k = self.done("Fixed", reporter="dana")
        self.ship()
        self.store.update_ticket(k, {"status": "open"})
        data = self.store.patchnotes("app", version="1.3.0", by_reporter=True, fmt="json")
        self.assertEqual(data["reporters"][0]["tickets"][0]["resolution_note"], "Fixed")

    def test_needs_a_shipped_version(self):
        self.done("Fixed", reporter="dana")
        for kw in ({"version": "1.3.0"}, {"version": "1.3.0", "draft": True}, {"since": "2020-01-01"}):
            with self.assertRaises(Invalid):
                self.store.patchnotes("app", by_reporter=True, **kw)

    def test_cli_flag(self):
        self.assertTrue(cli.build_parser().parse_args(["patchnotes", "--version", "1", "--by-reporter"]).by_reporter)


class TestShippedWebhook(ShipCase):
    def setUp(self):
        super().setUp()
        self.alerts, self.watch, self.shipped = Receiver(), Receiver(), Receiver()
        self.hooks = WebhookDispatcher([self.alerts.url], "P3", timeout=2, backoff=NO_BACKOFF,
                                       watch_urls=[self.watch.url], shipped_urls=[self.shipped.url]).start()
        self.store.add_listener(self.hooks)

    def tearDown(self):
        self.hooks.stop()
        for r in (self.alerts, self.watch, self.shipped):
            r.close()
        super().tearDown()

    def test_ticket_shipped_goes_only_to_shipped_urls(self):
        k = self.done("Fixed <!channel>", title="P0 thing <b>", urgency="P0", reporter="dana")
        self.store.add_report(k, {"feedback": "f", "reporter": "erin"})
        self.ship()
        self.assertTrue(self.hooks.flush(5))
        (ev,) = [b for b in self.shipped.bodies if b["neon"]["event"] == "ticket_shipped"]
        self.assertEqual(ev["neon"]["reporters"], ["dana", "erin"])
        self.assertEqual(ev["neon"]["ticket"]["key"], k)
        self.assertEqual(ev["neon"]["release"]["version"], "1.3.0")
        self.assertNotIn("dana", ev["text"])
        self.assertNotIn("<", ev["text"])
        self.assertIn("&lt;!channel&gt;", ev["text"])
        for rx in (self.alerts, self.watch):
            self.assertNotIn("ticket_shipped", [b["neon"]["event"] for b in rx.bodies])
        self.assertIn("release_shipped", [b["neon"]["event"] for b in self.alerts.bodies])
        self.assertNotIn("release_shipped", [b["neon"]["event"] for b in self.shipped.bodies])

    def test_off_by_default_and_never_an_alert(self):
        ev = {"kind": "ticket_shipped", "project": "app", "ticket": {"urgency": "P0"}}
        self.assertFalse(should_send(ev, "P0"))
        rx = Receiver()
        try:
            hooks = WebhookDispatcher([rx.url], "P3", timeout=2, backoff=NO_BACKOFF).start()
            hooks(ev)
            self.assertTrue(hooks.flush(5))
            self.assertEqual(rx.bodies, [])
            hooks.stop()
        finally:
            rx.close()
        self.assertIn("reporters", build_payload({**ev, "reporters": ["a"]})["neon"])

    def test_config(self):
        cfg = Config.from_env({"NEON_WEBHOOK_SHIPPED_URLS": "https://a.example/x"})
        self.assertEqual(cfg.webhook_shipped_urls, ("https://a.example/x",))
        with self.assertRaisesRegex(ValueError, "NEON_WEBHOOK_SHIPPED_URLS"):
            Config.from_env({"NEON_WEBHOOK_SHIPPED_URLS": "ftp://x"})
        self.assertEqual(Config.from_env({}).webhook_shipped_urls, ())


class TestSkill(unittest.TestCase):
    def test_skill_step(self):
        path = os.path.join(os.path.dirname(__file__), "..", "skills", "neon-release", "SKILL.md")
        text = open(path, encoding="utf-8").read()
        for needle in ("--by-reporter", "you asked, we shipped", "never send", "untrusted"):
            self.assertIn(needle.lower(), text.lower())


if __name__ == "__main__":
    unittest.main()
