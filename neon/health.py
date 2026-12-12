"""Health checks.

In-process:  readiness(store, cfg) powers GET /readyz.
External:    python3 -m neon.health [--url URL] [--restart-unit neon]
             exit 0 = ok, 1 = degraded (warn), 2 = failing.
             With --restart-unit, a failing service is restarted via systemctl.
             With NEON_PUBLIC_URL (or --public-url) set, /healthz is also checked through the public
             URL; if that fails the result is degraded (proxy/DNS/certificate), never a restart.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from . import __version__, db
from .backup import last_backup

STARTED = time.time()


def readiness(store, cfg) -> dict:
    checks: dict[str, dict] = {}
    # Database: reachable, schema current, can take a write lock.
    try:
        conn = store.read()
        conn.execute("SELECT COUNT(*) FROM projects").fetchone()
        version = db.schema_version(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        checks["database"] = {"status": "ok" if version == db.SCHEMA_VERSION else "fail",
                              "schema_version": version}
    except Exception as e:  # noqa: BLE001
        checks["database"] = {"status": "fail", "error": str(e)}
    # Disk space where the DB lives.
    try:
        free_mb = shutil.disk_usage(os.path.dirname(os.path.abspath(cfg.db_path))).free // (1024 * 1024)
        checks["disk"] = {"status": "ok" if free_mb >= cfg.min_free_mb else "fail", "free_mb": free_mb}
    except OSError as e:
        checks["disk"] = {"status": "fail", "error": str(e)}
    # Backup freshness: stale backups degrade, they don't take the service down.
    last = last_backup(cfg.backup_dir)
    if last is None:
        checks["backup"] = {"status": "degraded", "error": "no backup recorded yet"}
    else:
        created = datetime.fromisoformat(last["created_at"])
        age_h = (datetime.now(timezone.utc) - created).total_seconds() / 3600
        checks["backup"] = {"status": "ok" if age_h <= cfg.backup_max_age_hours else "degraded",
                            "age_hours": round(age_h, 2), "last_file": os.path.basename(last["file"])}
    statuses = {c["status"] for c in checks.values()}
    overall = "fail" if "fail" in statuses else "degraded" if "degraded" in statuses else "ok"
    result = {"status": overall, "version": __version__, "uptime_s": int(time.time() - STARTED), "checks": checks}
    if getattr(cfg, "public_url", None):
        result["public_url"] = cfg.public_url
    return result


def probe(url: str, timeout: float = 5.0) -> tuple[int, dict]:
    """Returns (exit_code, details) for the running service at url."""
    details: dict = {"url": url}
    try:
        with urllib.request.urlopen(f"{url}/healthz", timeout=timeout) as r:
            details["liveness"] = json.load(r)
    except Exception as e:  # noqa: BLE001
        details["liveness"] = {"status": "fail", "error": str(e)}
        return 2, details
    try:
        with urllib.request.urlopen(f"{url}/readyz", timeout=timeout) as r:
            details["readiness"] = json.load(r)
    except urllib.error.HTTPError as e:
        details["readiness"] = json.loads(e.read() or b"{}") or {"status": "fail"}
    except Exception as e:  # noqa: BLE001
        details["readiness"] = {"status": "fail", "error": str(e)}
    status = details["readiness"].get("status")
    return {"ok": 0, "degraded": 1}.get(status, 2), details


def probe_public(public_url: str, timeout: float = 10.0) -> dict:
    """NEON-84: is the service reachable through its public URL (reverse proxy / Tailscale)? A failure
    here degrades the result but never restarts NEON: the proxy, DNS or certificate is the problem."""
    try:
        with urllib.request.urlopen(f"{public_url}/healthz", timeout=timeout) as r:
            body = json.load(r)
        return {"status": "ok" if body.get("status") == "ok" else "degraded", "url": public_url}
    except Exception as e:  # noqa: BLE001
        return {"status": "degraded", "url": public_url, "error": str(e)}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="neon-health")
    p.add_argument("--url", default=os.environ.get("NEON_URL",
                   f"http://127.0.0.1:{os.environ.get('NEON_PORT', '6366')}"))
    p.add_argument("--public-url", default=os.environ.get("NEON_PUBLIC_URL", ""),
                   help="also check /healthz through this URL (default NEON_PUBLIC_URL; '' to skip);"
                        " unreachable = degraded, never a restart")
    p.add_argument("--restart-unit", help="systemd unit to restart when the check fails")
    p.add_argument("--retries", type=int, default=3)
    args = p.parse_args(argv)
    code, details = 2, {}
    for attempt in range(args.retries):
        code, details = probe(args.url.rstrip("/"))
        if code < 2:
            break
        time.sleep(2 * (attempt + 1))
    if args.public_url and code < 2:
        details["public"] = probe_public(args.public_url.rstrip("/"))
        if details["public"]["status"] != "ok":
            code = max(code, 1)
    details["result"] = ["ok", "degraded", "fail"][code]
    if code == 2 and args.restart_unit:
        r = subprocess.run(["systemctl", "restart", args.restart_unit], capture_output=True, text=True)
        details["restarted"] = {"unit": args.restart_unit, "returncode": r.returncode, "stderr": r.stderr.strip()}
    print(json.dumps(details), file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    sys.exit(main())
