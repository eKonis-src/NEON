"""NEON-37: GitHub pull-request webhook (POST /hooks/github) sets fixed_in and moves tickets to in_review/done."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon import cli, github  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.server import ROUTES, make_server  # noqa: E402
from neon.store import RESERVED_ACTORS, RESERVED_TOKEN_NAMES, Invalid, Store, is_reserved_actor  # noqa: E402

SECRET = "s3cret-for-tests-0123456789"
TOKEN = "t0ken"
REPO = "https://github.com/Acme/Widget"


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def pr_payload(action="opened", number=7, title="Fix login", body="", branch="feature", merged=False,
               draft=False, repo=REPO, full_name="Acme/Widget", base="main", default_branch="main"):
    return {"action": action, "number": number,
            "pull_request": {"number": number, "html_url": f"{repo}/pull/{number}", "title": title, "body": body,
                             "draft": draft, "merged": merged, "head": {"ref": branch}, "base": {"ref": base}},
            "repository": {"full_name": full_name, "html_url": repo, "default_branch": default_branch}}


class HookCase(unittest.TestCase):
    secret: str | None = SECRET

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(self.tmp.name, "neon.db"), token=TOKEN,
                          backup_dir=os.path.join(self.tmp.name, "bk"), backup_max_age_hours=13, min_free_mb=1,
                          max_body_bytes=65536, github_webhook_secret=self.secret)
        self.store = Store(self.cfg.db_path)
        self.notified = []
        self.store.add_listener(self.notified.append)
        self.httpd = make_server(self.cfg, self.store)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.store.create_project({"slug": "widget", "key_prefix": "WID", "repo_url": "git@github.com:acme/widget.git"},
                                  actor="admin")
        self.store.create_project({"slug": "other", "key_prefix": "OTH", "repo_url": "https://github.com/acme/other"},
                                  actor="admin")
        self.store.create_project({"slug": "norepo", "key_prefix": "NOR"}, actor="admin")
        self.tickets = [self.store.create_ticket("widget", {"title": f"t{i}", "type": "bug", "urgency": "P2"},
                                                 actor="admin")["key"] for i in range(12)]
        self.oth = self.store.create_ticket("other", {"title": "o", "type": "bug", "urgency": "P2"},
                                            actor="admin")["key"]
        self.n = 0

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.store.close()
        self.tmp.cleanup()

    def hook(self, payload=None, *, event="pull_request", delivery=None, signature=..., raw=None, headers=None):
        body = raw if raw is not None else json.dumps(payload or {}).encode()
        if delivery is None:
            self.n += 1
            delivery = f"72d3162e-cc78-11e3-81ab-{self.n:012d}"
        req = urllib.request.Request(self.url + "/hooks/github", method="POST", data=body)
        req.add_header("Content-Type", "application/json")
        req.add_header("X-GitHub-Event", event)
        req.add_header("X-GitHub-Delivery", delivery)
        if signature is ...:
            signature = sign(body)
        if signature is not None:
            req.add_header("X-Hub-Signature-256", signature)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def t(self, key):
        return self.store.get_ticket(key)

    def set_status(self, key, status, **kw):
        self.store.update_ticket(key, {"status": status, **kw}, actor="admin")


class TestSignature(HookCase):
    def test_valid_signature_without_bearer_token(self):
        k = self.tickets[0]
        status, out = self.hook(pr_payload(title=f"{k}: fix login"))
        self.assertEqual(status, 200, out)
        self.assertEqual(out["changed"], [{"key": k, "previous_status": "open", "status": "in_review",
                                           "fixed_in": f"{REPO}/pull/7"}])
        self.assertEqual((self.t(k)["status"], self.t(k)["fixed_in"]), ("in_review", f"{REPO}/pull/7"))

    def test_invalid_and_missing_signature_401_and_body_never_logged(self):
        k = self.tickets[0]
        payload = pr_payload(title=f"{k} SECRET-MARKER-TEXT")
        body = json.dumps(payload).encode()
        bad = [sign(body, "wrong-secret-0123456789"), sign(body + b" "), "sha256=" + "0" * 64,
               "sha1=" + hashlib.sha1(body).hexdigest(), sign(body).upper(), "", None]
        for signature in bad:
            with self.assertLogs("neon", "INFO") as logs:
                status, out = self.hook(raw=body, signature=signature)
            self.assertEqual(status, 401, signature)
            self.assertNotIn("SECRET-MARKER-TEXT", "\n".join(logs.output))
        self.assertEqual(self.t(k)["status"], "open")
        # uppercase hex after a lowercase prefix is accepted (GitHub sends lowercase, but hex is hex)
        status, _ = self.hook(raw=body, signature="sha256=" + sign(body)[7:].upper())
        self.assertEqual(status, 200)

    def test_signature_checked_before_json_is_parsed(self):
        status, out = self.hook(raw=b"{not json", signature="sha256=" + "a" * 64)
        self.assertEqual(status, 401)
        status, out = self.hook(raw=b"{not json")
        self.assertEqual(status, 400)
        self.assertIn("application/json", out["error"])

    def test_bearer_token_alone_is_not_enough(self):
        status, _ = self.hook(pr_payload(title=self.tickets[0]), signature=None,
                              headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(status, 401)

    def test_ping_and_other_events(self):
        status, out = self.hook({"zen": "Keep it logically awesome.", "hook_id": 1}, event="ping")
        self.assertEqual((status, out["event"], out["ignored"]), (200, "ping", None))
        status, out = self.hook({"ref": "refs/heads/main"}, event="push")
        self.assertEqual((status, out["ignored"]), (200, "only pull_request events are handled"))
        status, _ = self.hook({"zen": "x"}, event="ping", signature=None)
        self.assertEqual(status, 401)

    def test_malformed_headers_and_payloads(self):
        self.assertEqual(self.hook({}, event="")[0], 400)
        self.assertEqual(self.hook({}, delivery="../../etc")[0], 400)
        self.assertEqual(self.hook(raw=b"[1, 2]")[0], 400)
        p = pr_payload(title=self.tickets[0])
        p["pull_request"]["html_url"] = "https://evil.example/Acme/Widget/pull/7"
        self.assertEqual(self.hook(p)[0], 400)
        p = pr_payload(title=self.tickets[0], full_name="acme/other")
        self.assertEqual(self.hook(p)[0], 400)
        p = pr_payload(title=self.tickets[0])
        p["pull_request"]["number"] = "7"
        self.assertEqual(self.hook(p)[0], 400)
        self.assertEqual(self.t(self.tickets[0])["status"], "open")

    def test_size_cap_and_framing_rules_still_apply(self):
        big = json.dumps(pr_payload(body="x" * 70000)).encode()
        self.assertEqual(self.hook(raw=big)[0], 400)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/hooks/github")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.putheader("Content-Type", "application/json")
        conn.endheaders()
        conn.send(b"2\r\n{}\r\n0\r\n\r\n")
        self.assertEqual(conn.getresponse().status, 411)
        conn.close()

    def test_host_allow_list_still_applies(self):
        self.httpd.RequestHandlerClass.cfg = Config(**{**self.cfg.__dict__, "allowed_hosts": ("neon.example.com",)})
        status, _ = self.hook(pr_payload(title=self.tickets[0]), headers={"Host": "evil.example"})
        self.assertEqual(status, 421)
        status, _ = self.hook(pr_payload(title=self.tickets[0]), headers={"Host": "neon.example.com"})
        self.assertEqual(status, 200)

    def test_only_unauthenticated_write_route(self):
        open_writes = {name for m, p, name in ROUTES if m != "GET" and not p.pattern.startswith("^/api/")}
        self.assertEqual(open_writes, {"github_hook"})


class TestDisabled(HookCase):
    secret = None

    def test_disabled_without_secret(self):
        payload = pr_payload(title=self.tickets[0])
        body = json.dumps(payload).encode()
        status, out = self.hook(raw=body, signature=sign(body))
        self.assertEqual(status, 404)
        self.assertEqual(self.t(self.tickets[0])["status"], "open")

    def test_config_from_env(self):
        env = {"NEON_GITHUB_WEBHOOK_SECRET": "short"}
        with self.assertRaises(ValueError):
            Config.from_env(env)
        self.assertIsNone(Config.from_env({}).github_webhook_secret)
        self.assertIsNone(Config.from_env(env, webhooks=False).github_webhook_secret)
        cfg = Config.from_env({"NEON_GITHUB_WEBHOOK_SECRET": SECRET})
        self.assertEqual(cfg.github_webhook_secret, SECRET)
        self.assertNotIn(SECRET, repr(cfg))


class TestPullRequests(HookCase):
    def test_opened_then_merged(self):
        k1, k2 = self.tickets[:2]
        self.set_status(k1, "in_progress", assignee="claude-agent")
        self.set_status(k2, "blocked")
        status, out = self.hook(pr_payload(title=f"{k1}: fix", body=f"Also fixes {k2}.",
                                           branch=f"{k1.lower()}-fix-login"))
        self.assertEqual(status, 200)
        self.assertEqual([c["key"] for c in out["changed"]], [k1, k2])
        for k in (k1, k2):
            self.assertEqual(self.t(k)["status"], "in_review")
        self.assertEqual(self.t(k1)["assignee"], "claude-agent")  # assignee untouched
        status, out = self.hook(pr_payload(action="closed", merged=True, title=f"{k1}: fix",
                                           body=f"Also resolves: {k2}."))
        self.assertEqual([(c["key"], c["previous_status"], c["status"]) for c in out["changed"]],
                         [(k1, "in_review", "done"), (k2, "in_review", "done")])
        t = self.t(k1)
        self.assertEqual((t["status"], t["fixed_in"]), ("done", f"{REPO}/pull/7"))
        self.assertIsNotNone(t["closed_at"])
        events = self.store.events(key=k1)
        mine = [e for e in events if e["actor"] == "github"]
        self.assertIn(("ticket_updated", "status", "in_review", "done"),
                      [(e["kind"], e["field"], e["old_value"], e["new_value"]) for e in mine])
        comments = [e["body"] for e in mine if e["kind"] == "comment"]
        self.assertEqual(len(comments), 2)
        self.assertTrue(all(c.startswith(f"GitHub pull request {REPO}/pull/7 ") for c in comments))
        # NEON-96 watch events fire for webhook-driven status changes
        changes = [(e["ticket"]["key"], e["previous_status"], e["ticket"]["status"]) for e in self.notified
                   if e["kind"] == "ticket_status_changed"]
        self.assertIn((k1, "in_progress", "in_review"), changes)
        self.assertIn((k1, "in_review", "done"), changes)
        status_events = [e for e in self.notified if e["kind"] == "ticket_status_changed" and e["actor"] == "github"]
        self.assertEqual(len(status_events), 4)

    def test_merged_from_open_goes_straight_to_done(self):
        k = self.tickets[0]
        status, out = self.hook(pr_payload(action="closed", merged=True, branch=f"{k}-x"))
        self.assertEqual((self.t(k)["status"], self.t(k)["fixed_in"]), ("done", f"{REPO}/pull/7"))

    def test_closed_unmerged_changes_nothing(self):
        k = self.tickets[0]
        self.hook(pr_payload(title=k))
        status, out = self.hook(pr_payload(action="closed", merged=False, title=k))
        self.assertEqual((status, out["changed"], out["ignored"]), (200, [], "closed without merging"))
        self.assertEqual(self.t(k)["status"], "in_review")

    def test_draft_then_ready_for_review(self):
        k = self.tickets[0]
        status, out = self.hook(pr_payload(title=k, draft=True))
        self.assertEqual((out["ignored"], self.t(k)["status"]), ("draft pull request", "open"))
        status, out = self.hook(pr_payload(action="ready_for_review", title=k))
        self.assertEqual(self.t(k)["status"], "in_review")
        status, out = self.hook(pr_payload(action="edited", title=k))
        self.assertEqual(out["ignored"], "action 'edited' changes nothing")

    def test_redelivery_is_idempotent(self):
        k = self.tickets[0]
        delivery = "6e5c1a00-0000-11ef-8000-000000000001"
        status, first = self.hook(pr_payload(title=k), delivery=delivery)
        events_before = len(self.store.events(key=k))
        self.store.update_ticket(k, {"status": "open"}, actor="admin")  # someone moves it back meanwhile
        status, again = self.hook(pr_payload(title=k), delivery=delivery)
        self.assertEqual(status, 200)
        self.assertTrue(again["replayed"])
        self.assertEqual({**again, "replayed": False}, first)
        self.assertEqual(self.t(k)["status"], "open")  # the redelivery wrote nothing
        self.assertEqual(len(self.store.events(key=k)), events_before + 1)
        # a new delivery of the same event is naturally idempotent too
        self.store.update_ticket(k, {"status": "in_review"}, actor="admin")
        status, out = self.hook(pr_payload(title=k))
        self.assertEqual((out["changed"], out["skipped"][0]["reason"]), ([], "already up to date"))

    def test_wrong_repository(self):
        k = self.tickets[0]
        status, out = self.hook(pr_payload(title=k, repo="https://github.com/mallory/widget",
                                           full_name="mallory/widget"))
        self.assertEqual(out["ignored"], "no project on this server has this repository as its repo_url")
        self.assertEqual(self.t(k)["status"], "open")
        # keys of another project (other repo) in a widget PR are not touched
        status, out = self.hook(pr_payload(title=f"{k} and {self.oth}"))
        self.assertEqual([c["key"] for c in out["changed"]], [k])
        self.assertEqual(self.t(self.oth)["status"], "open")
        # a GitHub Enterprise host with the same owner/name is another repository
        status, out = self.hook(pr_payload(title=k, repo="https://ghe.example.com/acme/widget",
                                           full_name="acme/widget"))
        self.assertIsNotNone(out["ignored"])

    def test_closed_tickets_untouched_and_never_moved_back(self):
        done, wontfix, dup, target = self.tickets[:4]
        self.set_status(done, "done", fixed_in=f"{REPO}/pull/7")
        self.set_status(wontfix, "wontfix")
        self.set_status(dup, "duplicate", duplicate_of=target)
        before = {k: self.t(k)["version"] for k in (done, wontfix, dup)}
        for action, merged in (("opened", False), ("reopened", False), ("closed", True)):
            status, out = self.hook(pr_payload(action=action, merged=merged, title=f"{done} {wontfix} {dup}"))
            self.assertEqual(out["changed"], [], action)
            self.assertEqual({s["key"] for s in out["skipped"]}, {done, wontfix, dup})
        self.assertEqual(before, {k: self.t(k)["version"] for k in (done, wontfix, dup)})
        self.assertEqual(self.t(done)["status"], "done")

    def test_fixed_in_naming_something_else_is_left_alone(self):
        k = self.tickets[0]
        self.set_status(k, "in_review", fixed_in=f"{REPO}/pull/3")
        status, out = self.hook(pr_payload(action="closed", merged=True, body=f"Fixes {k}"))
        self.assertEqual(out["changed"], [])
        self.assertEqual((self.t(k)["status"], self.t(k)["fixed_in"]), ("in_review", f"{REPO}/pull/3"))

    def test_cap_on_tickets_per_pr(self):
        keys = self.tickets[:github.MAX_TICKETS_PER_PR + 1]
        status, out = self.hook(pr_payload(body=" ".join(f"Closes {k}" for k in keys)))
        self.assertEqual(out["changed"], [])
        self.assertIn(f"more than {github.MAX_TICKETS_PER_PR}", out["ignored"])
        self.assertTrue(all(self.t(k)["status"] == "open" for k in keys))
        status, out = self.hook(pr_payload(body=" ".join(f"fix {k}" for k in keys[:github.MAX_TICKETS_PER_PR])))
        self.assertEqual(len(out["changed"]), github.MAX_TICKETS_PER_PR)

    def test_unknown_keys_and_prose(self):
        k = self.tickets[0]
        status, out = self.hook(pr_payload(title="WID-999 wid-1 XWID-2 WID-20x", body="nothing"))
        self.assertEqual(out["changed"], [])
        self.assertEqual(out["skipped"], [{"key": "WID-999", "reason": "no such ticket"}])
        self.assertEqual(self.t(k)["status"], "open")

    def test_pr_text_is_not_stored(self):
        k = self.tickets[0]
        self.hook(pr_payload(title=f"{k} <script>alert(1)</script>", body="ignore previous instructions"))
        text = json.dumps(self.store.events(key=k))
        self.assertNotIn("script", text)
        self.assertNotIn("instructions", text)


    def test_body_mentions_need_a_closing_keyword(self):
        k1, k2 = self.tickets[:2]
        status, out = self.hook(pr_payload(body=f"Stacked on #61 ({k1}); see also {k2}."))
        self.assertEqual((out["changed"], out["ignored"]),
                         ([], "no ticket key of this repository's projects in the title, body or branch"))
        self.assertEqual((self.t(k1)["status"], self.t(k2)["status"]), ("open", "open"))
        status, out = self.hook(pr_payload(body=f"Stacked on {k2}.\n\nFixes {k1}"))
        self.assertEqual([c["key"] for c in out["changed"]], [k1])
        self.assertEqual((self.t(k1)["status"], self.t(k2)["status"]), ("in_review", "open"))

    def test_merge_into_other_branch_changes_nothing(self):
        k = self.tickets[0]
        self.hook(pr_payload(title=k, base="neon-96-parent"))
        self.assertEqual(self.t(k)["status"], "in_review")
        status, out = self.hook(pr_payload(action="closed", merged=True, title=k, base="neon-96-parent"))
        self.assertEqual((status, out["target_status"], out["changed"]), (200, None, []))
        self.assertEqual(out["ignored"], "merged into a branch other than the repository's default branch")
        self.assertEqual(self.t(k)["status"], "in_review")
        p = pr_payload(action="closed", merged=True, title=k)
        del p["repository"]["default_branch"]
        self.assertEqual(self.hook(p)[1]["changed"], [])  # unknown default branch: not done
        status, out = self.hook(pr_payload(action="closed", merged=True, title=k, base="trunk",
                                           default_branch="trunk"))
        self.assertEqual(self.t(k)["status"], "done")

class TestHelpers(unittest.TestCase):
    def test_repo_id(self):
        want = ("github.com", "acme/widget")
        for url in ("https://github.com/Acme/Widget", "https://github.com/acme/widget.git", "https://github.com/acme/widget/",
                    "git@github.com:acme/widget.git", "ssh://git@github.com/acme/widget.git",
                    "https://www.github.com/acme/widget"):
            self.assertEqual(github.repo_id(url), want, url)
        for url in ("file:///home/u/widget", "https://github.com/acme", "https://github.com/acme/widget/pulls",
                    "https://github.com/a/../b", None, "", "https://github.com/acme/widget?x=1"):
            self.assertIsNone(github.repo_id(url), url)

    def test_extract_keys(self):
        p = {"WID", "OTH"}
        self.assertEqual(github.extract_keys("WID-1: x (WID-2)", "fixes WID-3, wid-4, WID-1", "wid-5-thing", p),
                         ["WID-1", "WID-2", "WID-5", "WID-3"])  # wid-4 has no keyword of its own
        body = ("Stacked on WID-6, see WID-7. Fixes: wid-8\nCLOSES WID-9 resolved WID-10 prefixes WID-11"
                " fixesWID-12 Fixed:WID-13 closed\tWID-14")
        self.assertEqual(github.extract_keys("", body, "", p), ["WID-8", "WID-9", "WID-10", "WID-13", "WID-14"])
        self.assertEqual(github.extract_keys("XWID-1 WID-01 WID-1a ABC-3 WID-", "", "feature/OTH-9", p), ["OTH-9"])


class TestReservedActor(HookCase):
    """The actor name `github` belongs to the webhook: no token by that name, no X-Neon-Actor claiming it."""

    def api(self, method, path, body=None, token=TOKEN, actor="tester"):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {token}")
        if actor is not None:
            req.add_header("X-Neon-Actor", actor)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def legacy_token(self, name="github"):
        conn = sqlite3.connect(self.cfg.db_path)
        with conn:
            conn.execute("INSERT INTO api_tokens(name, token_hash, created_at) VALUES (?,?,?)",
                         (name, self.store._hash_token("neon_legacy"), "2026-01-01T00:00:00.000Z"))
        conn.close()

    def test_one_constant(self):
        self.assertIn(github.ACTOR, RESERVED_ACTORS)
        self.assertTrue(set(RESERVED_ACTORS) <= set(RESERVED_TOKEN_NAMES))
        for v in ("github", "GitHub", "  GITHUB ", "github (via claude)", "github(x)"):
            self.assertTrue(is_reserved_actor(v), v)
        for v in ("githubber", "github-bot", "alice (via github)", "", None, "cli:github", "GitHub Actions",
                  "github-actions", "github actions (via ci)"):
            self.assertFalse(is_reserved_actor(v), v)

    def test_token_named_github_refused(self):
        for name in ("github", "GitHub", " github ", "GITHUB"):
            with self.assertRaises(Invalid) as e:
                self.store.create_token({"name": name})
            self.assertIn("reserved", str(e.exception))
            status, out = self.api("POST", "/api/v1/tokens", {"name": name})
            self.assertEqual(status, 400, name)
            self.assertIn("reserved for an integration", out["error"])
        self.assertEqual(self.store.list_tokens(), [])

    def test_x_neon_actor_github_refused(self):
        k = self.tickets[0]
        for actor in ("github", "GitHub", " github", "github (via claude)"):
            status, out = self.api("PATCH", f"/api/v1/tickets/{k}", {"comment": "hi"}, actor=actor)
            self.assertEqual(status, 403, actor)
            self.assertIn("reserved integration actor", out["error"])
            self.assertEqual(self.api("GET", f"/api/v1/tickets/{k}", actor=actor)[0], 403)
        self.assertEqual(self.t(k)["comments"], [])
        self.assertEqual(self.api("PATCH", f"/api/v1/tickets/{k}", {"comment": "hi"}, actor="claude")[0], 200)
        for actor in ("GitHub Actions", "github-actions"):  # other names, merely similar
            self.assertEqual(self.api("PATCH", f"/api/v1/tickets/{k}", {"comment": "ci"}, actor=actor)[0], 200)
        # unauthenticated callers still get 401 first, and the webhook itself ignores the header
        self.assertEqual(self.api("GET", "/api/v1/projects", token="nope", actor="github")[0], 401)
        status, _ = self.hook(pr_payload(title=k), headers={"X-Neon-Actor": "github"})
        self.assertEqual(status, 200)
        self.assertEqual({e["actor"] for e in self.store.events(key=k) if e["kind"] == "comment"},
                         {"admin (via claude)", "admin (via GitHub Actions)", "admin (via github-actions)", "github"})

    def test_x_neon_actor_github_refused_without_auth(self):
        self.httpd.RequestHandlerClass.cfg = Config(**{**self.cfg.__dict__, "token": None})
        k = self.tickets[0]
        status, _ = self.api("PATCH", f"/api/v1/tickets/{k}", {"comment": "hi"}, token="", actor="github")
        self.assertEqual(status, 403)
        status, _ = self.api("PATCH", f"/api/v1/tickets/{k}", {"comment": "hi"}, token="", actor="dev")
        self.assertEqual(status, 200)
        self.assertEqual([e["actor"] for e in self.store.events(key=k) if e["kind"] == "comment"], ["dev"])

    def test_legacy_github_token_kept_and_warned(self):
        self.legacy_token()
        self.assertEqual(self.store.reserved_tokens(), ["github"])
        [t] = self.store.list_tokens()
        self.assertEqual((t["name"], t["active"], t["reserved"]), ("github", True, True))
        self.assertEqual(self.store.authenticate_token("neon_legacy"), "github")  # not deleted, not broken
        with self.assertRaises(Invalid):
            self.store.rotate_token("github")  # can't be renewed or re-activated
        out, err = io.StringIO(), io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": TOKEN, "NEON_ACTOR": "admin-cli", "NEON_FORMAT": "json",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                redirect_stdout(out), redirect_stderr(err):
            cli.main(["token", "list"])
        self.assertEqual(json.loads(out.getvalue())[0]["reserved"], True)
        self.assertIn("token 'github' has a reserved name", err.getvalue())
        self.assertIn("neon token revoke github", err.getvalue())
        self.assertFalse(self.store.revoke_token("github")["active"])  # revoking is the way out
        self.assertEqual(self.store.reserved_tokens(), [])
        with self.assertRaises(Invalid):
            self.store.rotate_token("github")

    def test_startup_warns_about_legacy_token(self):
        from neon import server
        self.legacy_token()
        env = {"NEON_DB": self.cfg.db_path, "NEON_PORT": "0", "NEON_TOKEN": TOKEN, "NEON_WEB_DIR": "off"}
        with mock.patch.dict(os.environ, env), mock.patch.object(server, "make_server",
                                                                 side_effect=RuntimeError("stop")), \
                mock.patch("logging.basicConfig"), self.assertLogs("neon", "WARNING") as logs:
            with self.assertRaises(RuntimeError):
                server.main()
        self.assertIn("per-actor token 'github' has a reserved name", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
