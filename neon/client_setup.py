"""Client-only setup (NEON-85): the `neon` CLI, ~/.config/neon/config.json and the Claude skills on a
machine that is not the server. No sudo, no systemd, no database. Run through the installer:

    ./scripts/install.sh --client --url https://neon.example.com --token-file -    # paste the token

or directly: python3 -m neon.client_setup --url URL --token-file FILE|- [--project SLUG] [--context small|extended]

--context picks the size of the workflows given to AI clients (Claude skills and `neon mcp`): extended (full)
or small (condensed, for local or small-context models). Asked on a terminal when not given (NEON-102).

The token is read from a file or stdin (hidden prompt on a terminal), never from the command line, so
it does not end up in shell history or `ps`. Nothing is written until the server has accepted it.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile

from . import workflows
from .cli import Client
from .config import parse_flag, parse_public_url

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Only the client side of the package is installed: no server, store, database or backup code.
CLIENT_MODULES = ("__init__.py", "cli.py", "config.py", "table.py", "client_setup.py", "mcp.py", "workflows.py")


def fail(msg: str) -> SystemExit:
    return SystemExit(f"neon client setup: {msg}")


def read_token(path: str) -> str:
    if path == "-":
        if sys.stdin.isatty():
            token = getpass.getpass("NEON token (input hidden): ")
        else:
            token = sys.stdin.readline()
    else:
        try:
            with open(os.path.expanduser(path)) as f:
                token = f.read()
        except OSError as e:
            raise fail(f"cannot read token file: {e}") from None
    token = token.strip()
    if not token or any(c.isspace() for c in token):
        raise fail("the token file must contain exactly one token")
    return token


def check_server(url: str, token: str) -> dict:
    """Ask the server who this token is. Raises on a bad URL/token, refuses the admin token."""
    c = Client(url, token, actor="")
    try:
        meta = c.request("GET", "/api/v1/meta")
        projects = c.request("GET", "/api/v1/projects")
    except SystemExit as e:
        raise fail(f"{e} (nothing was changed)") from None
    identity = meta.get("identity") if isinstance(meta, dict) else None
    if not identity or identity == "anonymous":
        raise fail(f"{url} did not identify the token (is it a NEON server with tokens enabled?)")
    if identity == "admin":
        raise fail("that is the admin token: give each person a per-actor token (`neon token create NAME`"
                   " on the server) and use that instead")
    return {"identity": identity, "projects": [p["slug"] for p in projects if isinstance(p, dict)]}


def write_config(path: str, url: str, token: str, actor: str, project: str | None, projects: list,
                 context: str | None = None) -> dict:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    try:
        with open(path) as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            cfg = {}
    except (OSError, ValueError):
        cfg = {}
    cfg.update({"url": url, "token": token, "actor": actor})
    if context:
        cfg["context"] = context
    if project:
        cfg["default_project"] = project
    elif cfg.get("default_project") not in projects and len(projects) == 1:
        cfg["default_project"] = projects[0]
    fd, tmp = tempfile.mkstemp(prefix=".config.", dir=os.path.dirname(path))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    os.chmod(path, 0o600)
    return cfg


def install_files(prefix: str, bin_dir: str, skills_dir: str, context: str = workflows.DEFAULT_CONTEXT) -> list[str]:
    """CLI code -> prefix (atomically replaced), prefix/bin/neon -> bin_dir/neon, skills -> skills_dir."""
    os.makedirs(os.path.dirname(prefix) or ".", exist_ok=True)
    stage = tempfile.mkdtemp(prefix=".neon-stage.", dir=os.path.dirname(prefix) or ".")
    os.makedirs(os.path.join(stage, "neon"))
    for name in CLIENT_MODULES:
        shutil.copy2(os.path.join(ROOT, "neon", name), os.path.join(stage, "neon", name))
    shutil.copytree(os.path.join(ROOT, "bin"), os.path.join(stage, "bin"))
    shutil.copytree(os.path.join(ROOT, "skills"), os.path.join(stage, "skills"))
    exe = os.path.join(stage, "bin", "neon")
    os.chmod(exe, os.stat(exe).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if os.path.isdir(prefix):
        shutil.rmtree(prefix)
    os.replace(stage, prefix)
    os.makedirs(bin_dir, exist_ok=True)
    link = os.path.join(bin_dir, "neon")
    if os.path.islink(link) or os.path.exists(link):
        os.unlink(link)
    os.symlink(os.path.join(prefix, "bin", "neon"), link)
    return workflows.install_skills(os.path.join(prefix, "skills"), skills_dir, context)


def main(argv=None) -> int:
    home = os.path.expanduser("~")
    p = argparse.ArgumentParser(prog="install.sh --client", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", required=True, help="the server's address, e.g. https://neon.example.com")
    p.add_argument("--token-file", required=True, help="file holding your per-actor token, or '-' for stdin")
    p.add_argument("-p", "--project", help="default project (default: the only project, if there is one)")
    p.add_argument("--prefix", default=os.environ.get("NEON_CLIENT_PREFIX", os.path.join(home, ".local/share/neon")))
    p.add_argument("--bin-dir", default=os.environ.get("NEON_BIN_DIR", os.path.join(home, ".local/bin")))
    p.add_argument("--skills-dir", default=os.path.join(home, ".claude", "skills"))
    p.add_argument("--config", default=os.environ.get("NEON_CONFIG") or os.path.join(home, ".config/neon/config.json"))
    p.add_argument("--context", choices=workflows.CONTEXTS,
                   help="workflow size for AI clients: extended (full) or small (condensed); asked on a terminal")
    args = p.parse_args(argv)
    try:
        url = parse_public_url(args.url, parse_flag(os.environ.get("NEON_ALLOW_INSECURE_HTTP")), name="--url")
    except ValueError as e:
        raise fail(str(e)) from None
    token = read_token(args.token_file)
    print(f"==> checking {url}")
    who = check_server(url, token)
    print(f"    token accepted: you are '{who['identity']}' (projects: {', '.join(who['projects']) or 'none'})")
    context = args.context or (workflows.ask_context() if sys.stdin.isatty() else workflows.DEFAULT_CONTEXT)
    print(f"==> CLI -> {args.prefix}, {args.bin_dir}/neon")
    skills = install_files(os.path.abspath(args.prefix), os.path.abspath(args.bin_dir),
                           os.path.abspath(args.skills_dir), context)
    print(f"==> Claude skills -> {args.skills_dir}: {', '.join(skills)} ({context} context)")
    cfg = write_config(os.path.abspath(args.config), url, token, who["identity"], args.project, who["projects"],
                       context)
    print(f"==> config -> {args.config} (mode 0600)")
    on_path = [os.path.abspath(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    if os.path.abspath(args.bin_dir) not in on_path:
        print(f"    note: {args.bin_dir} is not on your PATH; add it, e.g. export PATH=\"{args.bin_dir}:$PATH\"")
    # End-to-end check with the installed CLI and the written config only (NEON-92 will add `neon whoami`).
    check = ["summary"] if cfg.get("default_project") else ["project", "list", "--format", "json"]
    env = {k: v for k, v in os.environ.items() if k not in ("NEON_URL", "NEON_TOKEN", "NEON_PROJECT", "NEON_ACTOR")}
    env["NEON_CONFIG"] = os.path.abspath(args.config)
    r = subprocess.run([os.path.join(os.path.abspath(args.bin_dir), "neon"), *check], env=env,
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise fail(f"`neon {' '.join(check)}` failed after setup: {r.stderr.strip()}")
    print(f"==> neon {' '.join(check)}: ok")
    print(f"==> done. Try: neon {' '.join(check[:2])}   or ask Claude \"what's going on with "
          f"{cfg.get('default_project') or '<project>'}?\"")
    return 0


if __name__ == "__main__":
    sys.exit(main())
