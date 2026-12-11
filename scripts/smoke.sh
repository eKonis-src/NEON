#!/usr/bin/env bash
# End-to-end smoke test against a throwaway server. Used by CI and `make smoke`.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"; trap 'kill $PID $HOOK_PID 2>/dev/null || true; rm -rf "$WORK"' EXIT
export PYTHONPATH="$ROOT" NEON_DB="$WORK/neon.db" NEON_BACKUP_DIR="$WORK/backups" NEON_PORT="${NEON_PORT:-16399}"
export NEON_TOKEN=smoke-token NEON_URL="http://127.0.0.1:$NEON_PORT" NEON_CONFIG="$WORK/none.json" NEON_ACTOR=smoke
neon() { "$ROOT/bin/neon" "$@"; }

# Webhook receiver on a free port: appends each POSTed body to hooks.jsonl.
python3 - "$WORK" <<'PY' & HOOK_PID=$!
import http.server, os, sys
work = sys.argv[1]
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        with open(os.path.join(work, "hooks.jsonl"), "ab") as f:
            f.write(body + b"\n")
        self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()
srv = http.server.HTTPServer(("127.0.0.1", 0), H)
with open(os.path.join(work, "hook.port.tmp"), "w") as f:
    f.write(str(srv.server_address[1]))
os.rename(os.path.join(work, "hook.port.tmp"), os.path.join(work, "hook.port"))
srv.serve_forever()
PY
for _ in $(seq 1 50); do [[ -s "$WORK/hook.port" ]] && break; sleep 0.1; done
HOOK_PORT="$(cat "$WORK/hook.port")"; export NEON_WEBHOOK_URLS="http://127.0.0.1:$HOOK_PORT/hook"
hooked() { for _ in $(seq 1 50); do grep -q "$1" "$WORK/hooks.jsonl" 2>/dev/null && return 0; sleep 0.1; done; return 1; }

python3 -m neon.server >"$WORK/server.log" 2>&1 & PID=$!
for _ in $(seq 1 50); do curl -fsS "$NEON_URL/healthz" >/dev/null 2>&1 && break; sleep 0.1; done

step() { echo "--> $*"; }
step liveness;      curl -fsS "$NEON_URL/healthz" | grep -q '"ok"'
step auth;          [[ $(curl -s -o /dev/null -w '%{http_code}' "$NEON_URL/api/v1/projects") == 401 ]]
step project;       neon project create smoke --prefix SMK --version 1.0.0 --brief "smoke test" >/dev/null
export NEON_PROJECT=smoke
step ticket;        neon ticket create --title "Crash on save" --type bug --urgency P1 --release 1.0.1 | grep -q SMK-1
step webhook;       hooked 'P1 bug SMK-1: Crash on save'
step suggest;       neon suggest-release --urgency P2 --type feature | grep -q '"1.1.0"'
step close;         neon ticket update SMK-1 --status "done" --comment fixed | grep -q '"done"'
step release;       neon release create 1.0.1 --title "Smoke fixes" | grep -q '"planned"'
step ship-unknown;  { neon release ship 9.9.9 2>&1 || true; } | grep -q 'HTTP 404: release 9.9.9 not found'
step ship;          neon release ship 1.0.1 | grep -q '"project_version": "1.0.1"'
step webhook-ship;  hooked 'smoke 1.0.1 shipped'
step patchnotes;    neon patchnotes --version 1.0.1 | grep -q 'Crash on save (SMK-1)'
step updates;       neon updates --since 1h | grep -q release_shipped
step backup;        python3 -m neon.backup run | grep -q sha256
step readiness;     neon health | grep -q '"status": "ok"'
step verify-backup; BK=("$NEON_BACKUP_DIR"/neon-*.db.gz); python3 -m neon.backup verify "${BK[0]}" | grep -q '"ok": true'
step probe;         python3 -m neon.health --url "$NEON_URL" >/dev/null
step metrics;       curl -fsS "$NEON_URL/metrics" | grep -q 'neon_tickets{project="smoke"'
step webhook-metrics; curl -fsS "$NEON_URL/metrics" | grep -q 'neon_webhooks_total{result="delivered"} 2'
echo "smoke OK"
