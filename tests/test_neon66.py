"""NEON-66: unknown or misspelled fields are rejected (400, naming them) on every write route;
missing required fields are reported together; the CLI's --json accepts flag-name aliases."""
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

from neon import cli  # noqa: E402
from neon.store import Invalid  # noqa: E402


class TestStoreValidation(StoreCase):
    def test_typo_on_update_names_field_and_changes_nothing(self):
        t = self.ticket()
        with self.assertRaises(Invalid) as cm:
            self.store.update_ticket(t["key"], {"urgancy": "P0", "title": "t1b"})
        msg = str(cm.exception)
        self.assertIn("'urgancy' (did you mean 'urgency'?)", msg)
        self.assertEqual(cm.exception.details["unknown_fields"], ["urgancy"])
        after = self.store.get_ticket(t["key"])
        self.assertEqual((after["title"], after["urgency"], after["version"]), (t["title"], "P2", 1))

    def test_typo_only_update_names_field(self):
        t = self.ticket()
        with self.assertRaises(Invalid) as cm:
            self.store.update_ticket(t["key"], {"urgancy": "P0"})
        self.assertIn("urgancy", str(cm.exception))
        self.assertNotIn("nothing to update", str(cm.exception))

    def test_flag_names_get_a_hint(self):
        with self.assertRaises(Invalid) as cm:
            self.ticket(release="1.3.0", rationale="r", feedback="f")
        msg = str(cm.exception)
        for alias, field in (("release", "target_release"), ("rationale", "ai_rationale"),
                             ("feedback", "raw_feedback")):
            self.assertIn(f"'{alias}' (use '{field}')", msg)
        self.assertEqual(self.store.list_tickets("app", {}), [])

    def test_missing_required_fields_reported_together(self):
        with self.assertRaises(Invalid) as cm:
            self.store.create_ticket("app", {"description": "d", "urgancy": "P1"})
        msg = str(cm.exception)
        self.assertIn("missing required fields: 'title', 'type', 'urgency'", msg)
        self.assertIn("unknown field: 'urgancy'", msg)
        self.assertEqual(cm.exception.details["missing_fields"], ["title", "type", "urgency"])
        with self.assertRaises(Invalid) as cm:
            self.store.create_ticket("app", {"title": "  ", "type": "bug"})
        self.assertIn("missing required fields: 'title', 'urgency'", str(cm.exception))

    def test_read_only_fields(self):
        t = self.ticket()
        full = {k: v for k, v in t.items() if k != "warnings"}
        with self.assertRaises(Invalid) as cm:
            self.store.update_ticket(t["key"], {**full, "title": "new"})
        msg = str(cm.exception)
        self.assertIn("'key' (read-only)", msg)
        self.assertIn("'version' (read-only; use 'expected_version')", msg)
        self.assertEqual(self.store.get_ticket(t["key"])["title"], t["title"])

    def test_release_and_project_routes(self):
        with self.assertRaises(Invalid) as cm:
            self.store.create_release("app", {"version": "1.3.0", "nme": "x", "date": "2027-01-01"})
        self.assertIn("'nme'", str(cm.exception))
        self.assertIn("'date' (use 'target_date')", str(cm.exception))
        self.assertEqual(self.store.list_releases("app"), [])
        self.store.create_release("app", {"version": "1.3.0"})
        for call in (lambda: self.store.update_release("app", "1.3.0", {"titel": "x"}),
                     lambda: self.store.ship_release("app", "1.3.0", {"carry_over": "1.4.0"}),
                     lambda: self.store.create_project({"slug": "p2", "prefix": "PP"}),
                     lambda: self.store.update_project("app", {"breif": "x"}),
                     lambda: self.store.create_token({"name": "bob", "scope": "all"})):
            with self.assertRaises(Invalid):
                call()
        self.assertEqual(self.store.get_project("app")["brief"], "b")
        self.assertEqual(self.store.list_releases("app")[0]["status"], "planned")

    def test_ticket_subroutes(self):
        t, o = self.ticket(), self.ticket(title="other")
        for call in (lambda: self.store.claim_ticket(t["key"], {"asignee": "me"}),
                     lambda: self.store.add_link(t["key"], {"to": o["key"], "kind": "blocks", "note": "x"}),
                     lambda: self.store.remove_link(t["key"], {"target": o["key"], "kind": "blocks"}),
                     lambda: self.store.add_report(t["key"], {"feedback": "x", "sorce": "email"})):
            with self.assertRaises(Invalid):
                call()
        self.assertEqual(self.store.get_ticket(t["key"])["version"], 1)
        with self.assertRaises(Invalid) as cm:
            self.store.add_link(t["key"], {})
        self.assertIn("missing required fields: 'to', 'kind'", str(cm.exception))

    def test_valid_payloads_still_work(self):
        t = self.ticket(target_release="1.3.0", ai_rationale="r", raw_feedback="f", tags=["a"])
        self.assertEqual((t["target_release"], t["ai_rationale"], t["raw_feedback"]), ("1.3.0", "r", "f"))
        t = self.store.update_ticket(t["key"], {"add_tags": ["b"], "comment": "c", "expected_version": 1})
        self.assertEqual(t["tags"], ["a", "b"])


class TestHTTPAllWriteRoutes(HTTPCase):
    def test_every_write_route_rejects_unknown_fields(self):
        other = self.call("POST", "/api/v1/projects/app/tickets", {"title": "o", "type": "bug", "urgency": "P3"})[1]
        self.call("POST", "/api/v1/projects/app/releases", {"version": "1.0.0"})
        tok = "/api/v1/tokens"
        self.call("POST", tok, {"name": "bob"})
        k = self.key
        routes = [
            ("POST", "/api/v1/projects", {"slug": "p2", "bogus": 1}),
            ("PATCH", "/api/v1/projects/app", {"bogus": 1}),
            ("POST", "/api/v1/projects/app/releases", {"version": "2.0.0", "bogus": 1}),
            ("PATCH", "/api/v1/projects/app/releases/1.0.0", {"bogus": 1}),
            ("POST", "/api/v1/projects/app/releases/1.0.0/ship", {"bogus": 1}),
            ("POST", "/api/v1/projects/app/tickets", {"title": "t", "type": "bug", "urgency": "P1", "bogus": 1}),
            ("PATCH", f"/api/v1/tickets/{k}", {"title": "t", "bogus": 1}),
            ("POST", f"/api/v1/tickets/{k}/claim", {"bogus": 1}),
            ("POST", f"/api/v1/tickets/{k}/unclaim", {"bogus": 1}),
            ("POST", f"/api/v1/tickets/{k}/comments", {"body": "hi", "bogus": 1}),
            ("POST", f"/api/v1/tickets/{k}/links", {"to": other["key"], "kind": "relates", "bogus": 1}),
            ("POST", f"/api/v1/tickets/{k}/links/remove", {"to": other["key"], "kind": "relates", "bogus": 1}),
            ("POST", f"/api/v1/tickets/{k}/reports", {"feedback": "f", "bogus": 1}),
            ("POST", f"/api/v1/tickets/{k}/watch", {"bogus": 1}),
            ("POST", f"/api/v1/tickets/{k}/unwatch", {"bogus": 1}),
            ("POST", tok, {"name": "carol", "bogus": 1}),
            ("POST", f"{tok}/bob/revoke", {"bogus": 1}),
            ("POST", f"{tok}/bob/rotate", {"bogus": 1}),
            ("POST", "/api/v1/projects/app/inbox", {"text": "t", "bogus": 1}),
            ("POST", "/api/v1/projects/app/inbox/1/resolve", {"status": "ignored", "reason": "r", "bogus": 1}),
        ]
        from neon.server import ROUTES
        api_writes = sum(1 for m, p, _ in ROUTES if m != "GET" and p.pattern.startswith("^/api/"))
        self.assertEqual(len(routes), api_writes, "a write route is not covered")  # /hooks/github: test_neon37
        for method, path, body in routes:
            status, err, _ = self.call(method, path, body)
            self.assertEqual(status, 400, (method, path, err))
            self.assertIn("unknown field: 'bogus'", err["error"], path)
            self.assertEqual(err["unknown_fields"], ["bogus"], path)
            self.assertIn("allowed_fields", err)
        status, t, _ = self.call("GET", f"/api/v1/tickets/{k}")
        self.assertEqual((t["version"], t["title"], t["comments"], t["links"]), (1, "x", [], []))
        self.assertEqual(len(self.call("GET", "/api/v1/projects")[1]), 1)
        self.assertTrue(self.call("GET", tok)[1][0]["active"])

    def test_typo_patch_from_ticket(self):
        status, err, _ = self.call("PATCH", f"/api/v1/tickets/{self.key}", {"urgancy": "P0", "title": "t1b"})
        self.assertEqual(status, 400)
        self.assertEqual(err["field_hints"], {"urgancy": "did you mean 'urgency'?"})
        self.assertEqual(self.call("GET", f"/api/v1/tickets/{self.key}")[1]["title"], "x")

    def test_missing_fields_together(self):
        status, err, _ = self.call("POST", "/api/v1/projects/app/tickets", {"title": "t"})
        self.assertEqual(status, 400)
        self.assertEqual(err["missing_fields"], ["type", "urgency"])
        status, err, _ = self.call("POST", f"/api/v1/tickets/{self.key}/comments", {})
        self.assertEqual((status, err["missing_fields"]), (400, ["body"]))

    def test_empty_bodies_where_nothing_is_required(self):
        self.call("POST", "/api/v1/tokens", {"name": "bob"})
        self.assertEqual(self.call("POST", "/api/v1/tokens/bob/rotate", None)[0], 200)
        self.assertEqual(self.call("POST", "/api/v1/tokens/bob/revoke", {})[0], 200)
        self.assertEqual(self.call("POST", f"/api/v1/tickets/{self.key}/claim", None)[0], 200)


class TestCLI(HTTPCase):
    def neon(self, *argv, stdin=None):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app", "NEON_ACTOR": "cli-agent",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin or "")), redirect_stdout(out):
            cli.main(list(argv))
        return json.loads(out.getvalue())

    def test_json_accepts_flag_name_aliases(self):
        payload = {"title": "t", "type": "performance", "urgency": "P2", "release": "1.3.0", "rationale": "r",
                   "feedback": "verbatim", "resolution": "note", "fixed-in": "abc1234", "duplicate-of": None}
        t = self.neon("ticket", "create", "--json", "-", stdin=json.dumps(payload))
        self.assertEqual((t["target_release"], t["ai_rationale"], t["raw_feedback"], t["resolution_note"],
                          t["fixed_in"]), ("1.3.0", "r", "verbatim", "note", "abc1234"))
        t = self.neon("ticket", "update", t["key"], "--json", "-",
                      stdin=json.dumps({"release": "backlog", "expect_version": 1}))
        self.assertEqual(t["target_release"], "backlog")
        t = self.neon("ticket", "update", t["key"], "--rationale", "flag wins", "--json", "-",
                      stdin=json.dumps({"ai_rationale": "json"}))
        self.assertEqual(t["ai_rationale"], "flag wins")

    def test_json_conflicting_alias_and_field(self):
        with self.assertRaises(SystemExit) as cm:
            self.neon("ticket", "create", "--json", "-", stdin=json.dumps(
                {"title": "t", "type": "bug", "urgency": "P2", "release": "1.0.0", "target_release": "2.0.0"}))
        self.assertIn("target_release", str(cm.exception.code))

    def test_json_typo_is_an_error(self):
        with self.assertRaises(SystemExit) as cm:
            self.neon("ticket", "create", "--json", "-",
                      stdin=json.dumps({"title": "t", "type": "bug", "urgancy": "P2"}))
        msg = str(cm.exception.code)
        self.assertIn("HTTP 400", msg)
        self.assertIn("'urgancy' (did you mean 'urgency'?)", msg)
        self.assertIn("missing required field: 'urgency'", msg)
        with self.assertRaises(SystemExit) as cm:
            self.neon("ticket", "create", "--json", "-", stdin="[1]")
        self.assertIn("JSON object", str(cm.exception.code))

    def test_cli_write_commands_send_only_known_fields(self):
        """Every CLI write, with every option, is accepted by the strict server."""
        self.neon("project", "create", "p2", "--name", "P2", "--prefix", "PTWO", "--version", "1.0.0",
                  "--brief", "b", "--state", "s", "--repo-url", "https://x")
        self.neon("project", "update", "p2", "--name", "n", "--version", "1.0.1", "--brief", "b2", "--state", "s2",
                  "--repo-url", "https://y")
        t = self.neon("ticket", "create", "--title", "a", "--description", "d", "--feedback", "f", "--type", "bug",
                      "--urgency", "P1", "--status", "open", "--release", "1.1.0", "--component", "c", "--tags",
                      "x,y", "--reporter", "r", "--assignee", "a", "--source", "s", "--rationale", "why",
                      "--confidence", "0.5", "--fixed-in", "abc1234", "--resolution", "n")
        o = self.neon("ticket", "create", "--title", "b", "--type", "bug", "--urgency", "P3")
        self.neon("ticket", "update", t["key"], "--title", "a2", "--comment", "c", "--expect-version", "1",
                  "--add-tag", "z", "--remove-tag", "x", "--status", "blocked", "--duplicate-of", o["key"])
        self.neon("ticket", "claim", o["key"], "--assignee", "me", "--comment", "mine")
        self.neon("ticket", "update", o["key"], "--assignee", "someone", "--steal", "--correction",
                  "--needs-review")
        self.neon("ticket", "update", o["key"], "--reviewed", "--no-correction", "--append-rationale", "more")
        self.neon("ticket", "unclaim", o["key"], "--comment", "free", "--force")
        self.neon("ticket", "create", "--title", "c", "--type", "bug", "--urgency", "P3", "--needs-review")
        self.neon("project", "update", "p2", "--setting", "completion_status=done",
                  "--setting", "triage_policy.urgency=0.8")
        item = self.neon("inbox", "add", "--text", "raw", "--source", "slack", "--reporter", "r",
                         "--link", "https://x/1", "--external-id", "e1")
        self.neon("inbox", "resolve", str(item["id"]), "--merged", t["key"], "--note", "dup")
        self.neon("inbox", "resolve", str(item["id"]), "--reopen")
        self.neon("inbox", "resolve", str(item["id"]), "--ignored", "spam")
        self.neon("ticket", "comment", t["key"], "hello")
        self.neon("ticket", "link", t["key"], o["key"], "--kind", "blocks")
        self.neon("ticket", "unlink", t["key"], o["key"], "--kind", "blocks")
        self.neon("ticket", "report", t["key"], "--feedback", "again", "--source", "email", "--reporter", "r")
        self.neon("release", "create", "1.1.0", "--title", "t", "--notes", "n", "--target-date", "2027-01-01",
                  "--status", "planned")
        self.neon("release", "update", "1.1.0", "--title", "t2", "--notes", "n2", "--target-date", "2027-02-01",
                  "--status", "in_progress")
        self.neon("release", "ship", "1.1.0", "--carry-over-to", "1.2.0", "--title", "t", "--notes", "n")
        self.neon("release", "update", "1.1.0", "--status", "planned", "--reopen")
        self.neon("release", "ship", "1.1.0", "--force")
        self.neon("release", "ship", "1.3.0", "--create")
        self.neon("release", "create", "1.4.0", "--status", "cancelled")
        self.neon("release", "ship", "1.4.0", "--reopen")
        self.neon("token", "create", "bob")
        self.neon("token", "rotate", "bob")
        self.neon("token", "revoke", "bob")


if __name__ == "__main__":
    unittest.main()
