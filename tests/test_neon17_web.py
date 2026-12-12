"""NEON-17: web UI — static serving, /meta, /stats, /changes, multi-key sort, multi-value release filter —
and human-readable CLI output (--format table|json, one line per event)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402

from neon import cli, table  # noqa: E402
from neon.config import DEFAULT_WEB_DIR, Config, parse_web_dir  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import Invalid, parse_fixed_in  # noqa: E402


class TestMultiSort(StoreCase):
    def setUp(self):
        super().setUp()
        self.ticket(title="a", urgency="P3", target_release="1.3.0")
        self.ticket(title="b", urgency="P0", target_release="1.10.0")
        self.ticket(title="c", urgency="P1", target_release="1.3.0")
        self.ticket(title="d", urgency="P0", target_release="backlog")
        self.ticket(title="e", urgency="P2")
        self.ticket(title="f", urgency="P2", target_release="1.3.0", status="blocked")

    def titles(self, **f):
        return [t["title"] for t in self.store.list_tickets("app", f)]

    def test_release_then_urgency_semver_order(self):
        self.assertEqual(self.titles(sort="release,urgency"), ["c", "f", "a", "b", "d", "e"])

    def test_reversed_second_key(self):
        self.assertEqual(self.titles(sort="release,-urgency"), ["a", "f", "c", "b", "d", "e"])

    def test_status_workflow_order(self):
        self.assertEqual(self.titles(sort="status,urgency")[-1], "f")

    def test_limit_applies_after_sort(self):
        self.assertEqual(self.titles(sort="release,urgency", limit=2), ["c", "f"])

    def test_legacy_sorts_unchanged(self):
        self.assertEqual(sorted(self.titles(sort="urgency")[:2]), ["b", "d"])  # both P0

    def test_unknown_key_rejected(self):
        with self.assertRaises(Invalid):
            self.store.list_tickets("app", {"sort": "release,colour"})

    def test_release_filter_multi(self):
        self.assertEqual(sorted(self.titles(release="1.3.0,backlog")), ["a", "c", "d", "f"])
        self.assertEqual(self.titles(release="unset"), ["e"])
        self.assertEqual(sorted(self.titles(release="none")), ["d", "e"])  # legacy meaning kept


class TestStatsAndChanges(StoreCase):
    def test_stats_follow_filters(self):
        self.ticket(type="bug", urgency="P1", target_release="1.3.0")
        self.ticket(type="feature", urgency="P2", target_release="1.3.0")
        self.ticket(type="bug", urgency="P2", status="done", target_release="1.2.3")
        s = self.store.ticket_stats("app", {"status": "active"})
        self.assertEqual(s["total"], 2)
        self.assertEqual(s["by_type"]["bug"], 1)
        self.assertEqual(s["by_type"]["question"], 0)
        self.assertEqual(s["by_release"], {"1.3.0": 2})
        self.assertEqual(s["versions"], ["1.2.3", "1.3.0"])
        self.assertEqual(self.store.ticket_stats("app", {"urgency": "P2"})["by_status"]["done"], 1)

    def test_stats_facets_ignore_their_own_filter(self):
        self.ticket(type="bug", urgency="P1", target_release="1.3.0")
        self.ticket(type="feature", urgency="P2", target_release="1.3.0")
        self.ticket(type="bug", urgency="P2", target_release="1.4.0")
        s = self.store.ticket_stats("app", {"urgency": "P1", "release": "1.3.0"})
        self.assertEqual(s["total"], 1)
        self.assertEqual(s["by_urgency"]["P2"], 0)
        self.assertEqual(s["facets"]["urgency"]["P2"], 1)   # other priorities, still within 1.3.0
        self.assertEqual(s["facets"]["release"], {"1.3.0": 1})  # P1 only, every version
        self.assertEqual(s["facets"]["type"]["bug"], 1)     # unfiltered dim: same as by_type

    def test_changes_group_by_pull_request(self):
        pr = "https://github.com/o/r/pull/7"
        self.ticket(status="done", target_release="1.3.0", fixed_in=f"{pr} (abc1234)")
        self.ticket(status="done", target_release="1.3.0", fixed_in=pr)
        self.ticket(status="done", fixed_in="deadbeef1")
        self.ticket(status="done")
        out = self.store.changes("app")
        self.assertEqual(len(out), 2)
        g = next(c for c in out if c["kind"] == "pull_request")
        self.assertEqual((g["number"], len(g["tickets"]), g["commits"], g["releases"]), (7, 2, ["abc1234"], ["1.3.0"]))
        self.assertEqual(len(self.store.changes("app", release="9.9.9")), 0)

    def test_parse_fixed_in(self):
        self.assertEqual(parse_fixed_in("a1b2c3d")["kind"], "commit")
        self.assertEqual(parse_fixed_in("https://gitlab.com/x/-/merge_requests/12")["number"], 12)
        self.assertEqual(parse_fixed_in("see release notes")["kind"], "note")
        self.assertEqual(parse_fixed_in("https://example.com/x")["kind"], "link")


class TestWebHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        web = os.path.join(cls.tmp.name, "web")
        os.makedirs(os.path.join(web, "js"))
        with open(os.path.join(web, "index.html"), "w") as f:
            f.write("<!DOCTYPE html><title>t</title>")
        with open(os.path.join(web, "js", "app.js"), "w") as f:
            f.write("export {}")
        with open(os.path.join(web, ".secret.js"), "w") as f:
            f.write("x")
        with open(os.path.join(cls.tmp.name, "outside.js"), "w") as f:
            f.write("x")
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"), token="t0ken",
                         backup_dir=os.path.join(cls.tmp.name, "bk"), backup_max_age_hours=13, min_free_mb=1,
                         max_body_bytes=4096, web_dir=web)
        cls.httpd = make_server(cls.cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.httpd.RequestHandlerClass.store.create_project({"slug": "app", "key_prefix": "APP", "version": "1.0.0"})

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def get(self, path, token="t0ken"):
        req = urllib.request.Request(self.url + path)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_index_served_without_token_with_csp(self):
        status, headers, body = self.get("/", token=None)
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.get("/ui/js/app.js", token=None)[1]["Content-Type"], "text/javascript; charset=utf-8")

    def test_no_traversal_or_dotfiles(self):
        for path in ("/ui/../outside.js", "/ui/%2e%2e/outside.js", "/ui/.secret.js", "/ui/js/missing.js",
                     "/ui/../neon.db"):
            self.assertEqual(self.get(path, token=None)[0], 404, path)

    def test_api_still_needs_token(self):
        self.assertEqual(self.get("/api/v1/meta", token=None)[0], 401)

    def test_meta_and_stats(self):
        status, _, body = self.get("/api/v1/meta")
        meta = json.loads(body)
        self.assertEqual(status, 200)
        self.assertIn("release", meta["sort_keys"])
        self.assertEqual(meta["identity"], "admin")
        status, _, body = self.get("/api/v1/projects/app/stats?status=active")
        self.assertEqual((status, json.loads(body)["total"]), (200, 0))
        self.assertEqual(self.get("/api/v1/projects/app/changes")[0], 200)


class TestWebConfig(unittest.TestCase):
    def test_parse_web_dir(self):
        self.assertEqual(parse_web_dir(None), DEFAULT_WEB_DIR)
        self.assertIsNone(parse_web_dir("off"))
        self.assertEqual(parse_web_dir("/srv/my-ui"), "/srv/my-ui")
        self.assertTrue(os.path.isfile(os.path.join(DEFAULT_WEB_DIR, "index.html")))

    def test_disabled_ui_is_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(tmp, "n.db"), token=None, backup_dir=tmp,
                         backup_max_age_hours=13, min_free_mb=1, max_body_bytes=4096, web_dir=None)
            httpd = make_server(cfg)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/")
                self.assertEqual(cm.exception.code, 404)
            finally:
                httpd.shutdown()
                httpd.server_close()


TICKET = {"key": "APP-1", "urgency": "P1", "type": "bug", "status": "open", "target_release": "1.3.0",
          "title": "Login\nfails  on Safari", "report_count": 1, "updated_at": "2026-12-10T10:00:00Z"}


class TestCliTable(unittest.TestCase):
    def test_ticket_table_aligns_and_drops_empty_columns(self):
        out = table.tickets([TICKET, {**TICKET, "key": "APP-12", "report_count": 3, "target_release": None}])
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("KEY     PRI"))
        self.assertIn("Login fails on Safari", lines[2])          # one line, spaces collapsed
        self.assertIn("-", lines[3].split()[4])                   # no version shows as "-"
        self.assertTrue(lines[-1].endswith("2 tickets"))
        self.assertNotIn("SCORE", lines[0])
        self.assertNotIn("REP", table.tickets([TICKET]).splitlines()[0])  # nobody reported twice: no column

    def test_event_lines(self):
        ev = [{"ts": "2026-12-10T10:00:00Z", "actor": "alice", "kind": "ticket_updated", "ticket": "APP-1",
               "field": "status", "old_value": "open", "new_value": "done"},
              {"ts": "2026-12-10T10:01:00Z", "actor": None, "kind": "comment", "ticket": "APP-1",
               "body": "line one\nline two"},
              {"ts": "2026-12-10T10:02:00Z", "actor": "bob", "kind": "ticket_created", "ticket": "APP-2",
               "ticket_title": "New"}]
        lines = table.events(ev).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("APP-1 status: open -> done"))
        self.assertTrue(lines[1].endswith("APP-1 comment: line one line two"))
        self.assertIn(" -  ", lines[1])
        self.assertTrue(lines[2].endswith("APP-2 created: New"))
        self.assertEqual(table.events([]), "(no activity)")

    def test_format_choice(self):
        p = cli.build_parser()
        args = p.parse_args(["ticket", "list"])
        with mock.patch.dict(os.environ, {"NEON_FORMAT": ""}):
            with mock.patch.object(sys.stdout, "isatty", return_value=False):
                self.assertEqual(cli.output_format(args), "json")          # pipes and agents get JSON
            with mock.patch.object(sys.stdout, "isatty", return_value=True):
                self.assertEqual(cli.output_format(args), "table")         # a person gets a table
                self.assertEqual(cli.output_format(p.parse_args(["ticket", "list", "--format", "json"])), "json")
                self.assertEqual(cli.output_format(p.parse_args(["ticket", "show", "APP-1"])), "json")
        with mock.patch.dict(os.environ, {"NEON_FORMAT": "table"}):
            self.assertEqual(cli.output_format(args), "table")
        # patchnotes keeps its own --format (markdown|json)
        self.assertEqual(p.parse_args(["patchnotes", "--format", "json", "--since", "7d"]).format, "json")

    def test_main_prints_table(self):
        with mock.patch.object(cli, "run", return_value=[TICKET]), \
                mock.patch.object(sys, "stdout", new_callable=lambda: __import__("io").StringIO()) as buf:
            self.assertEqual(cli.main(["ticket", "list", "--format", "table"]), 0)
        self.assertIn("APP-1", buf.getvalue())
        self.assertNotIn("{", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
