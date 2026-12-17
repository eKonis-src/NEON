"""NEON-101: the web UI edits tickets. The browser code can't run here, so this covers (1) the exact HTTP
requests the UI sends (same headers, same body shape) against a real server, (2) the pure helpers of
neon/web/js/components/ticket-edit.js under node, (3) that the ticket page is wired to them and the docs
no longer call the UI read-only."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon.config import DEFAULT_WEB_DIR, Config  # noqa: E402
from neon.server import make_server  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
EDIT_JS = os.path.join(ROOT, "neon", "web", "js", "components", "ticket-edit.js")


class TestWebEditRequests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "n.db"), token="t0ken",
                     backup_dir=os.path.join(cls.tmp.name, "bk"), backup_max_age_hours=13, min_free_mb=1,
                     max_body_bytes=65536, web_dir=DEFAULT_WEB_DIR)
        cls.httpd = make_server(cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.store = cls.httpd.RequestHandlerClass.store
        cls.store.create_project({"slug": "app", "key_prefix": "APP", "version": "1.0.0"})
        cls.token = cls.store.create_token({"name": "alice"})["token"]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        """What js/api.js sends: the user's bearer token, X-Neon-Actor: web, JSON."""
        req = urllib.request.Request(self.url + "/api/v1" + path, method=method,
                                     data=None if body is None else json.dumps(body).encode())
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("X-Neon-Actor", "web")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def me_as(self, token):
        req = urllib.request.Request(self.url + "/api/v1/me")
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("X-Neon-Actor", "web")
        with urllib.request.urlopen(req) as r:
            return json.load(r)

    def test_assign_to_me_uses_token_name(self):
        """'Assign to me' must name the token's person, never the client label `web` (admin token)."""
        self.assertEqual(self.me_as(self.token)["token_name"], "alice")
        self.assertIsNone(self.me_as("t0ken")["token_name"])
        with open(os.path.join(ROOT, "neon", "web", "js", "pages", "ticket.js"), encoding="utf-8") as f:
            page = f.read()
        self.assertIn("who?.token_name", page)
        self.assertNotIn("who?.name", page)

    def triaged(self, **kw):
        t = self.store.create_ticket("app", {"title": "Login fails", "type": "bug", "urgency": "P2",
                                             "component": "auth", "target_release": "backlog",
                                             "confidence": 0.4, "needs_review": True, **kw},
                                     actor="triager (via claude)")
        return t

    def test_edit_fields_and_audit_actor(self):
        t = self.store.create_ticket("app", {"title": "x", "type": "bug", "urgency": "P2"}, actor="t")
        code, out = self.call("PATCH", f"/tickets/{t['key']}", {
            "status": "in_progress", "urgency": "P1", "type": "improvement", "component": "ui",
            "target_release": "1.1.0", "assignee": "alice", "expected_version": t["version"]})
        self.assertEqual(code, 200, out)
        self.assertEqual((out["status"], out["urgency"], out["type"], out["component"], out["assignee"],
                          out["target_release"]), ("in_progress", "P1", "improvement", "ui", "alice", "1.1.0"))
        actors = {e["actor"] for e in self.store.events(key=t["key"]) if e["kind"] != "ticket_created"}
        self.assertEqual(actors, {"alice (via web)"})

    def test_comment(self):
        t = self.store.create_ticket("app", {"title": "x", "type": "bug", "urgency": "P2"}, actor="t")
        code, out = self.call("POST", f"/tickets/{t['key']}/comments", {"body": "Seen it twice today."})
        self.assertEqual(code, 200 if code == 200 else 201, out)
        self.assertEqual(out["comments"][-1]["actor"], "alice (via web)")

    def test_stale_edit_is_409_with_clear_message(self):
        t = self.store.create_ticket("app", {"title": "x", "type": "bug", "urgency": "P2"}, actor="t")
        self.call("PATCH", f"/tickets/{t['key']}", {"urgency": "P0", "expected_version": t["version"]})
        code, out = self.call("PATCH", f"/tickets/{t['key']}", {"status": "blocked", "expected_version": t["version"]})
        self.assertEqual(code, 409)
        self.assertIn("has changed", out["error"])  # errorText() in ticket-edit.js keys on this
        self.assertEqual(self.store.get_ticket(t["key"])["status"], "open")

    def test_confirm_triage_clears_review_without_correction(self):
        t = self.triaged()
        body = self.node("patchBody", t, {}, {"confirm": True})
        self.assertEqual(body, {"expected_version": t["version"], "needs_review": False})
        code, out = self.call("PATCH", f"/tickets/{t['key']}", body)
        self.assertEqual(code, 200, out)
        self.assertFalse(out["needs_review"])
        self.assertFalse([e for e in self.store.events(key=t["key"]) if e["kind"] == "triage_corrected"])

    def test_correct_triage_counts_in_stats(self):
        t = self.triaged()
        diff = self.node("changes", t, {"urgency": "P0", "type": "bug", "component": "auth ", "status": "open",
                                         "target_release": "backlog", "assignee": ""})
        self.assertEqual(diff, {"urgency": "P0"})
        body = self.node("patchBody", t, diff)
        self.assertTrue(body["triage_correction"] and body["needs_review"] is False)
        code, out = self.call("PATCH", f"/tickets/{t['key']}", body)
        self.assertEqual(code, 200, out)
        self.assertFalse(out["needs_review"])
        ev = [e for e in self.store.events(key=t["key"]) if e["kind"] == "triage_corrected"]
        self.assertEqual([(e["field"], e["new_value"]) for e in ev], [("urgency", "P0")])
        self.assertEqual(ev[0]["actor"], "alice (via web)")
        stats = self.store.triage_stats("app")
        self.assertEqual(json.dumps(stats).count('"corrected": 1') >= 1, True)

    def node(self, fn, *args):
        script = (f"import('{EDIT_JS}').then(m => console.log(JSON.stringify(m.{fn}(...{json.dumps(list(args))}))))")
        if not shutil.which("node"):
            self.skipTest("node not installed")
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        return json.loads(out)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestHelpers(unittest.TestCase):
    def run_js(self, expr):
        script = f"import('{EDIT_JS}').then(m => console.log(JSON.stringify({expr})))"
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    def test_no_change_no_diff(self):
        t = {"status": "open", "urgency": "P2", "type": "bug"}
        form = "{status:'open',urgency:'P2',type:'bug',target_release:'',component:'',assignee:' '}"
        self.assertEqual(self.run_js(f"m.changes({json.dumps(t)}, {form})"), {})

    def test_clearing_assignee_sends_null(self):
        t = {"status": "open", "urgency": "P2", "type": "bug", "assignee": "bob"}
        self.assertEqual(self.run_js(f"m.changes({json.dumps(t)}, {{assignee:''}})"), {"assignee": None})

    def test_error_text(self):
        stale = "m.errorText({status:409,message:'APP-1 has changed: it is at version 3'})"
        self.assertIn("Nothing was saved", self.run_js(stale))
        self.assertIn("not allowed", self.run_js("m.errorText({status:403,message:'read-only token'})"))


class TestWiring(unittest.TestCase):
    def read(self, *p):
        with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
            return f.read()

    def test_ticket_page_uses_edit_components(self):
        page = self.read("neon", "web", "js", "pages", "ticket.js")
        for name in ("bindEdit", "editForm", "commentForm", "reviewBox"):
            self.assertIn(name, page)
        self.assertIn("updateTicket", self.read("neon", "web", "js", "components", "ticket-edit.js"))

    def test_edit_js_never_fetches_directly(self):
        self.assertNotIn("fetch(", self.read("neon", "web", "js", "components", "ticket-edit.js"))

    def test_docs_no_longer_read_only(self):
        docs = self.read("docs", "DOCUMENTATION.md")
        self.assertNotIn("read-only web UI", docs)
        self.assertIn("edit tickets", docs.split("## Web UI")[1].split("\n## ")[0])


if __name__ == "__main__":
    unittest.main()
