"""NEON-85: client-only setup (`install.sh --client`) on a machine that is not the server, and the
admin's one-line setup command from `neon token create`. Runs the real installer in a temp HOME
against a throwaway server."""
from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon import cli, client_setup  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import Store  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
ADMIN = "admin-secret"


class ClientSetupCase(unittest.TestCase):
    public_url = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"), token=ADMIN,
                     backup_dir=os.path.join(cls.tmp.name, "bk"), backup_max_age_hours=13, min_free_mb=1,
                     max_body_bytes=4096, public_url=cls.public_url)
        store = Store(cfg.db_path)
        store.create_project({"slug": "demo", "key_prefix": "DEM", "version": "1.0.0"})
        store.create_ticket("demo", {"title": "Crash on save", "type": "bug", "urgency": "P2"})
        cls.alice = store.create_token({"name": "alice"}, "admin")["token"]
        cls.httpd = make_server(cfg, store)
        cls.port = cls.httpd.server_address[1]
        cls.url = f"http://127.0.0.1:{cls.port}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = d.name

    def env(self, **extra):
        # A clean environment, like a fresh login on another machine: no NEON_* settings, no sudo.
        return {"HOME": self.home, "PATH": os.path.join(self.home, ".local/bin") + ":/usr/bin:/bin", **extra}

    def install(self, *args, stdin=None, url=None):
        return subprocess.run(["bash", os.path.join(ROOT, "scripts", "install.sh"), "--client",
                               "--url", url or self.url, *args], input=stdin, capture_output=True, text=True,
                              env=self.env(), cwd=self.home)

    def neon(self, *args):
        return subprocess.run([os.path.join(self.home, ".local/bin/neon"), *args], capture_output=True, text=True,
                              env=self.env(), cwd=self.home)

    @property
    def config_path(self):
        return os.path.join(self.home, ".config/neon/config.json")


class TestClientInstall(ClientSetupCase):
    def test_end_to_end_with_token_on_stdin(self):
        r = self.install("--token-file", "-", stdin=self.alice + "\n")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("you are 'alice'", r.stdout)
        self.assertIn("neon summary: ok", r.stdout)
        self.assertNotIn(self.alice, r.stdout + r.stderr)

        # config: 0600 in a 0700 dir, per-actor token, actor = token name, the only project as default
        self.assertEqual(stat.S_IMODE(os.stat(self.config_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.config_path)).st_mode), 0o700)
        with open(self.config_path) as f:
            cfg = json.load(f)
        self.assertEqual(cfg, {"url": self.url, "token": self.alice, "actor": "alice", "default_project": "demo",
                               "context": "extended"})  # NEON-102: default workflow size, no terminal to ask on

        # skills for Claude Code
        skills = os.path.join(self.home, ".claude/skills")
        self.assertEqual(sorted(os.listdir(skills)), sorted(os.listdir(os.path.join(ROOT, "skills"))))
        self.assertTrue(os.path.isfile(os.path.join(skills, "neon-status", "SKILL.md")))

        # CLI only: no server, store, database, backup code; no systemd units, no /etc
        pkg = os.path.join(self.home, ".local/share/neon/neon")
        self.assertEqual(sorted(f for f in os.listdir(pkg) if f != "__pycache__"), sorted(client_setup.CLIENT_MODULES))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local/share/neon/deploy")))

        # working CLI with nothing but the written config; changes are attributed to alice
        s = self.neon("summary")
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertEqual(json.loads(s.stdout)["project"]["slug"], "demo")
        self.assertEqual(self.neon("ticket", "comment", "DEM-1", "from the laptop").returncode, 0)
        events = json.loads(self.neon("ticket", "history", "DEM-1", "--format", "json").stdout)
        self.assertEqual(events[-1]["actor"], "alice")

    def test_token_file_and_rerun_keeps_other_settings(self):
        tok = os.path.join(self.home, "alice.token")
        with open(tok, "w") as f:
            f.write(self.alice)
        self.assertEqual(self.install("--token-file", tok).returncode, 0)
        with open(self.config_path) as f:
            cfg = json.load(f)
        cfg["extra"] = "kept"
        with open(self.config_path, "w") as f:
            json.dump(cfg, f)
        r = self.install("--token-file", tok, "--project", "demo")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.config_path) as f:
            self.assertEqual(json.load(f)["extra"], "kept")
        self.assertEqual(stat.S_IMODE(os.stat(self.config_path).st_mode), 0o600)

    def assert_nothing_written(self, r, message):
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(message, r.stderr)
        if "HTTP" in message:
            self.assertIn("nothing was changed", r.stderr)
        self.assertFalse(os.path.exists(self.config_path))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude")))

    def test_bad_token_changes_nothing(self):
        self.assert_nothing_written(self.install("--token-file", "-", stdin="neon_wrong\n"), "HTTP 401")

    def test_admin_token_refused(self):
        self.assert_nothing_written(self.install("--token-file", "-", stdin=ADMIN), "admin token")

    def test_plain_http_to_remote_host_refused(self):
        self.assert_nothing_written(self.install("--token-file", "-", stdin=self.alice,
                                                 url="http://neon.example.com"), "must use https://")

    def test_empty_or_multiple_tokens_refused(self):
        self.assert_nothing_written(self.install("--token-file", "-", stdin="\n"), "exactly one token")
        self.assert_nothing_written(self.install("--token-file", "-", stdin="a b"), "exactly one token")

    def test_unreachable_server(self):
        self.assert_nothing_written(self.install("--token-file", "-", stdin=self.alice, url="http://127.0.0.1:1"),
                                    "cannot reach")


class TestClientModulesComplete(unittest.TestCase):
    def test_client_modules_import_only_client_modules(self):
        """Every neon module a client module imports (incl. lazy imports like `neon mcp`) is installed."""
        import re
        pkg = os.path.join(ROOT, "neon")
        for name in client_setup.CLIENT_MODULES:
            with open(os.path.join(pkg, name)) as f:
                src = f.read()
            deps = re.findall(r"^\s*from \.(\w*) import (\w+)", src, re.M)
            for mod, first in deps:
                dep = f"{mod or first}.py"
                if dep == "__version__.py":
                    continue
                self.assertIn(dep, client_setup.CLIENT_MODULES, f"{name} imports {dep}")


class TestEmptyConfigEnv(unittest.TestCase):
    def test_empty_neon_config_means_default_path(self):
        """NEON_CONFIG="" (e.g. `NEON_CONFIG= neon ...`) must not make the config path the current directory."""
        import importlib
        with mock.patch.dict(os.environ, {"NEON_CONFIG": ""}):
            try:
                path = importlib.reload(cli).CONFIG_PATH
            finally:
                importlib.reload(cli)
        self.assertTrue(path.endswith(os.path.join(".config", "neon", "config.json")), path)


class TestSetupCommand(ClientSetupCase):
    public_url = "https://neon.example.com"

    def run_cli(self, *argv):
        with mock.patch.object(cli, "load_config", return_value={}), redirect_stderr(io.StringIO()), \
                mock.patch.dict(os.environ, {"NEON_REPO_URL": ""}):
            return cli.run(["--url", self.url, "--token", ADMIN, *argv])

    def test_token_create_prints_setup_command_without_the_token(self):
        out = self.run_cli("token", "create", "bob")
        self.assertTrue(out["token"].startswith("neon_"))
        cmd = out["setup_command"]
        self.assertEqual(cmd, f"git clone --depth 1 {cli.DEFAULT_REPO_URL} neon-client && neon-client/scripts/"
                              "install.sh --client --url https://neon.example.com --token-file -")
        self.assertNotIn(out["token"], cmd)
        self.assertIn("separately", out["setup_note"])
        self.assertNotIn("loopback", out["setup_note"])

    def test_rotate_too(self):
        self.run_cli("token", "create", "carol")
        out = self.run_cli("token", "rotate", "carol")
        self.assertIn("--token-file -", out["setup_command"])
        self.assertNotIn(out["token"], out["setup_command"])

    def test_revoke_has_no_setup_command(self):
        self.run_cli("token", "create", "dave")
        self.assertNotIn("setup_command", self.run_cli("token", "revoke", "dave"))


class TestSetupCommandLoopback(ClientSetupCase):
    def test_hint_when_no_public_url(self):
        with mock.patch.object(cli, "load_config", return_value={}), redirect_stderr(io.StringIO()):
            out = cli.run(["--url", self.url, "--token", ADMIN, "token", "create", "erin"])
        self.assertIn(f"--url {self.url} ", out["setup_command"])
        self.assertIn("NEON_PUBLIC_URL", out["setup_note"])


if __name__ == "__main__":
    unittest.main()
