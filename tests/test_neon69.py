"""NEON-69: history keeps the old and new text of long fields; rationale updates can append."""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon import cli, table  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


class TestLongFieldHistory(StoreCase):
    def changes(self, key, field):
        return [(e["old_value"], e["new_value"]) for e in self.store.events(key=key)
                if e["kind"] == "ticket_updated" and e["field"] == field]

    def test_every_version_of_long_ticket_fields_is_recoverable(self):
        long = "x" * 9000
        t = self.ticket(description="v1", ai_rationale="bug: P2 because workaround; 1.3.0 per suggest-release",
                        resolution_note="r1")
        self.store.update_ticket(t["key"], {"ai_rationale": "report_count 2", "urgency": "P1"})
        self.store.update_ticket(t["key"], {"ai_rationale": long})
        self.store.update_ticket(t["key"], {"ai_rationale": None})
        self.store.update_ticket(t["key"], {"description": "v2", "resolution_note": "r2"})
        self.store.update_ticket(t["key"], {"description": None})
        self.assertEqual(self.changes(t["key"], "ai_rationale"), [
            ("bug: P2 because workaround; 1.3.0 per suggest-release", "report_count 2"),
            ("report_count 2", long), (long, None)])
        self.assertEqual(self.changes(t["key"], "description"), [("v1", "v2"), ("v2", "")])
        self.assertEqual(self.changes(t["key"], "resolution_note"), [("r1", "r2")])

    def test_project_brief_and_state(self):
        self.store.update_project("app", {"brief": "new brief", "state": "freeze", "name": "App"})
        ev = {e["field"]: e for e in self.store.events("app") if e["kind"] == "project_updated"}
        self.assertEqual((ev["brief"]["old_value"], ev["brief"]["new_value"], ev["brief"]["body"]),
                         ("b", "new brief", "new brief"))
        self.assertEqual((ev["state"]["old_value"], ev["state"]["new_value"]), ("", "freeze"))
        self.assertEqual((ev["name"]["old_value"], ev["name"]["new_value"], ev["name"]["body"]), ("app", "App", None))

    def test_release_notes(self):
        self.store.create_release("app", {"version": "1.3.0", "notes": "first"})
        self.store.update_release("app", "1.3.0", {"notes": "second"})
        ev = [e for e in self.store.events("app") if e["field"] == "1.3.0.notes"]
        self.assertEqual([(e["old_value"], e["new_value"]) for e in ev], [("first", "second")])

    def test_table_line_shows_new_text_for_long_fields(self):
        line = table.event_line({"kind": "ticket_updated", "ticket": "APP-1", "field": "ai_rationale", "ts": None,
                                 "actor": "a", "old_value": "old reasoning", "new_value": "new\nreasoning"},
                                width=200)
        self.assertIn("ai_rationale: new reasoning", line)
        self.assertNotIn("old reasoning", line)
        line = table.event_line({"kind": "ticket_updated", "ticket": "APP-1", "field": "urgency", "ts": None,
                                 "actor": "a", "old_value": "P2", "new_value": "P1"}, width=200)
        self.assertIn("urgency: P2 -> P1", line)


class TestCLIAppendRationale(HTTPCase):
    def neon(self, *argv):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app", "NEON_ACTOR": "cli-agent",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                redirect_stdout(out):
            cli.main(list(argv))
        return json.loads(out.getvalue())

    def test_append_keeps_original_and_history(self):
        self.call("PATCH", f"/api/v1/tickets/{self.key}", {"ai_rationale": "bug: P2, has a workaround"})
        t = self.neon("ticket", "update", self.key, "--urgency", "P1", "--append-rationale", "Raised to P1: 4 reports")
        self.assertEqual(t["urgency"], "P1")
        first, second = t["ai_rationale"].split("\n\n")
        self.assertEqual(first, "bug: P2, has a workaround")
        self.assertRegex(second, r"^\[\d{4}-\d{2}-\d{2}\] Raised to P1: 4 reports$")
        events = self.neon("ticket", "history", self.key, "--format", "json")
        last = [e for e in events if e["field"] == "ai_rationale"][-1]
        self.assertEqual((last["old_value"], last["new_value"]), ("bug: P2, has a workaround", t["ai_rationale"]))

    def test_append_to_empty_rationale(self):
        t = self.neon("ticket", "update", self.key, "--append-rationale", "first words")
        self.assertRegex(t["ai_rationale"], r"^\[[\d-]+\] first words$")

    def test_append_retries_when_ticket_changes_meanwhile(self):
        real = cli.Client.request
        state = {"raced": False}

        def racing(client, method, path, body=None, query=None):
            out = real(client, method, path, body, query)
            if method == "GET" and not state["raced"]:  # another agent writes between our GET and PATCH
                state["raced"] = True
                self.call("PATCH", f"/api/v1/tickets/{self.key}", {"ai_rationale": "concurrent reasoning"})
            return out

        with mock.patch.object(cli.Client, "request", racing):
            t = self.neon("ticket", "update", self.key, "--append-rationale", "mine")
        self.assertTrue(t["ai_rationale"].startswith("concurrent reasoning\n\n["))
        self.assertTrue(t["ai_rationale"].endswith("] mine"))

    def test_pinned_version_and_conflicting_flags(self):
        with self.assertRaises(SystemExit) as cm:
            self.neon("ticket", "update", self.key, "--rationale", "a", "--append-rationale", "b")
        self.assertIn("not both", str(cm.exception.code))
        self.call("PATCH", f"/api/v1/tickets/{self.key}", {"title": "bump"})
        with self.assertRaises(SystemExit) as cm:
            self.neon("ticket", "update", self.key, "--append-rationale", "b", "--expect-version", "1")
        self.assertIn("409", str(cm.exception.code))
        self.assertIsNone(self.call("GET", f"/api/v1/tickets/{self.key}")[1]["ai_rationale"])


class TestSkillGuidance(unittest.TestCase):
    def test_raising_urgency_keeps_the_original_rationale(self):
        for name in ("neon-feedback", "neon-project"):
            with open(os.path.join(ROOT, "skills", name, "SKILL.md"), encoding="utf-8") as f:
                text = f.read()
            with self.subTest(skill=name):
                self.assertIn("--append-rationale", text)
                for line in text.splitlines():
                    if "--urgency" in line and "ticket update" in line:
                        self.assertNotIn("--rationale", line, line)


if __name__ == "__main__":
    unittest.main()
