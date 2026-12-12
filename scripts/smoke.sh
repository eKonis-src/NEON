#!/usr/bin/env bash
# End-to-end smoke test against a throwaway server. Used by CI and `make smoke`.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"; trap 'kill $PID $HOOK_PID 2>/dev/null || true; rm -rf "$WORK"' EXIT
export PYTHONPATH="$ROOT" NEON_DB="$WORK/neon.db" NEON_BACKUP_DIR="$WORK/backups" NEON_PORT="${NEON_PORT:-16399}"
export NEON_TOKEN=smoke-token NEON_METRICS_TOKEN=smoke-metrics NEON_URL="http://127.0.0.1:$NEON_PORT" NEON_CONFIG="$WORK/none.json" NEON_ACTOR=smoke
export NEON_ALLOWED_HOSTS=neon.smoke.test
export NEON_PUBLIC_URL="http://localhost:$NEON_PORT"   # loopback http is allowed; https:// in real setups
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
step search;        neon ticket list -q "saving" | grep -q '"score"'
step similar;       echo "the app crashes when saving" | neon ticket similar --text - | grep -q '"matched_terms"'
step suggest;      neon suggest-release --urgency P2 --type feature | grep -q '"1.1.0"'
step suggest-pre;  neon release create 1.2.0-rc.1 >/dev/null
                    neon suggest-release --urgency P2 --type bug | grep -q '"suggested_release": "1.1.0"'
                    neon suggest-release --urgency P2 --type bug --include-prereleases | grep -q '"suggested_release": "1.2.0-rc.1"'
                    neon release update 1.2.0-rc.1 --status cancelled >/dev/null
step dup-missing;   { neon ticket create --title "Dupe" --type bug --urgency P2 --status duplicate --duplicate-of SMK-99 2>&1 || true; } | grep -q 'HTTP 400: .*SMK-99 does not exist'
step dup-backref;   neon ticket create --title "Crash when saving" --type bug --urgency P2 --status duplicate --duplicate-of smk-1 | grep -q '"duplicate_of": "SMK-1"'
neon ticket history SMK-1 | grep -q 'SMK-2 marked as duplicate of this ticket'
step link;          neon ticket link SMK-2 SMK-1 --kind relates | grep -q '"kind": "relates"'
neon ticket show SMK-1 | grep -q '"duplicated_by"'
{ neon ticket link SMK-1 SMK-2 --kind relates 2>&1 || true; } | grep -q 'HTTP 409'
step unlink;        neon ticket unlink SMK-1 SMK-2 --kind relates >/dev/null
neon ticket history SMK-1 | grep -q link_removed
step dup-merge;     neon ticket show SMK-1 | grep -q '"report_count": 2'   # SMK-2 merged in as a duplicate
step report;       neon ticket report SMK-1 --feedback "Crashes for me too on Ubuntu" --source email | grep -q '"report_count": 3'
step report-search; neon ticket list -q ubuntu --brief | grep -q SMK-1
                    neon ticket similar --text "broken on ubuntu" | grep -q '"ubuntu"'
step dup-revert;    neon ticket update SMK-2 --status open --duplicate-of "" >/dev/null
                    neon ticket show SMK-1 | grep -q '"report_count": 2'
                    neon ticket update SMK-2 --status duplicate --duplicate-of SMK-1 >/dev/null
                    neon ticket show SMK-1 | grep -q '"report_count": 3'
step most-reported; neon summary | grep -A3 '"most_reported"' | grep -q SMK-1
step sort-reports;  neon ticket list --sort reports --brief | grep -q '"report_count": 3'
step close-warn;    neon ticket create --title "No release" --type bug --urgency P3 --status "done" 2>&1 >/dev/null \
                      | grep -q 'warning: status is done but target_release is not set'
step close;         neon ticket update SMK-1 --status "done" --fixed-in abc123 --resolution "Saving works again" \
                      --comment fixed | grep -q '"warnings": \[\]'
step release;       neon release create 1.0.1 --title "Smoke fixes" | grep -q '"planned"'
step semver-strict; { neon release create 01.0.2 2>&1 || true; } | grep -q 'HTTP 400: .*leading zeros'
step semver-build;  { neon release create 1.0.1+build.5 2>&1 || true; } | grep -q 'HTTP 409: .*same semver precedence'
step ship-unknown;  { neon release ship 9.9.9 2>&1 || true; } | grep -q 'HTTP 404: release 9.9.9 not found'
step no-bypass;     { neon release update 1.0.1 --status released 2>&1 || true; } | grep -q 'HTTP 400: .*release ship 1.0.1'
step ship;          neon release ship 1.0.1 | grep -q '"project_version": "1.0.1"'
step reopen-guard;  { neon release update 1.0.1 --status planned 2>&1 || true; } | grep -q 'HTTP 409: .*--reopen'
step reopen;        neon release update 1.0.1 --status planned --reopen | grep -q '"released_at": null'
step reship;        neon release ship 1.0.1 | grep -q '"status": "released"'
step ship-cancelled; neon release create 1.0.5 --status cancelled >/dev/null
                    { neon release ship 1.0.5 2>&1 || true; } | grep -q 'HTTP 409: release 1.0.5 is cancelled'
                    neon release ship 1.0.5 --reopen | grep '"project_version": "1.0.5"' >/dev/null
step patchnotes;    neon patchnotes --version 1.0.1 | grep -q 'Crash on save (SMK-1)$'
step resolution;    neon patchnotes --version 1.0.1 --with-resolution | grep -q 'Crash on save (SMK-1) — Saving works again'
step reopen-shipped; neon ticket update SMK-1 --status open 2>&1 >/dev/null | grep -q 'warning: SMK-1 shipped in 1.0.1'
                    neon patchnotes --version 1.0.1 --with-resolution | grep -q 'Crash on save (SMK-1) — Saving works again'
                    neon ticket update SMK-1 --status "done" --fixed-in abc123 --resolution "Saving works again" >/dev/null
step attention;     neon ticket create --title "Unplanned" --type bug --urgency P2 >/dev/null
                    neon summary --stale-days 30 | grep -q '"no_release": 1'
step attention-bad; [[ $(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $NEON_TOKEN" "$NEON_URL/api/v1/projects/smoke/summary?stale_days=0") == 400 ]]
step settings;      neon project update --setting triage_policy.urgency=0.8 --setting triage_policy.type=auto \
                      | grep -q '"auto_apply_min_confidence": 0.8'
                    { neon project update --setting bogus=1 2>&1 || true; } | grep -q 'HTTP 400: unknown setting'
step needs-review;  neon ticket create --title "Low confidence" --type bug --urgency P3 --release 1.1.0 --confidence 0.5 \
                      | grep -q '"needs_review": true'
                    neon summary | grep -q '"needs_review": 1'
                    neon ticket list --needs-review --format json | grep -q '"title": "Low confidence"'
                    neon ticket update SMK-5 --reviewed | grep -q '"needs_review": false'
step brief;         neon ticket brief SMK-4 | grep -q '^# Task brief: SMK-4'
                    neon ticket brief SMK-4 --json --completion "done" | grep -q '"branch": "smk-4-unplanned"'
                    neon project update --setting completion_status=done | grep -q '"completion_status": "done"'
                    neon ticket brief SMK-4 | grep -q 'Completion status: \*\*done\*\* (project setting'
step claim;         neon ticket claim SMK-4 | grep -q '"assignee": "smoke"'
                    { neon ticket claim SMK-4 --assignee other 2>&1 || true; } | grep -q 'HTTP 409: .*claimed by smoke'
step steal-guard;   { NEON_ACTOR=other neon ticket update SMK-4 --assignee other 2>&1 || true; } | grep -q 'HTTP 409: .*claimed by smoke'
step steal;         NEON_ACTOR=other neon ticket update SMK-4 --assignee other --steal | grep -q '"assignee": "other"'
                    neon ticket history SMK-4 | grep -q claim_taken_over
                    NEON_ACTOR=other neon ticket update SMK-4 --assignee smoke | grep -q '"assignee": "smoke"'
step unclaim-guard; { NEON_ACTOR=other neon ticket unclaim SMK-4 2>&1 || true; } | grep -q 'HTTP 409: .*only the holder'
step unclaim;       neon ticket unclaim SMK-4 --comment "back to the pool" | grep -q '"assignee": null'
                    neon ticket history SMK-4 | grep -q claim_released
                    neon ticket claim SMK-4 | grep -q '"assignee": "smoke"'
step tag-edit;      neon ticket update SMK-4 --add-tag a,b --add-tag c | grep -A4 '"tags"' | grep -q '"c"'
                    neon ticket update SMK-4 --remove-tag a | grep -A1 '"tags"' | grep -q '"b"'
step if-unchanged;  { neon ticket update SMK-4 --title nope --if-unchanged 1 2>&1 || true; } | grep -q 'HTTP 409: .*has changed'
step if-match;      [[ $(curl -s -o /dev/null -w '%{http_code}' -X PATCH -H "Authorization: Bearer $NEON_TOKEN" -H 'If-Match: "1"' \
                      -H 'Content-Type: application/json' -d '{"title":"nope"}' "$NEON_URL/api/v1/tickets/SMK-4") == 412 ]]
                    curl -fsS -D - -o /dev/null -H "Authorization: Bearer $NEON_TOKEN" "$NEON_URL/api/v1/tickets/SMK-4" | grep -qi '^etag: "'
step webhook-ship;  hooked 'smoke 1.0.1 shipped'
step updates;       neon updates --since 1h >"$WORK/updates.json"   # file, not a pipe: grep -q would close it early (EPIPE)
                    grep -q release_shipped "$WORK/updates.json"
step mine;          neon mine | grep -q '"key": "SMK-4"'
                    neon ticket list --all-projects --assignee none --brief | grep -q '"project": "smoke"'
                    neon updates --all-projects --since 1h >"$WORK/updates-all.json"
                    grep -q '"project": "smoke"' "$WORK/updates-all.json"
step inbox-add;     neon inbox add --text "Export button does nothing" --source slack --external-id ev-1 | grep -q '"created": true'
                    neon inbox add --text "retry" --external-id ev-1 | grep -q '"created": false'
                    neon summary | grep -q '"inbox_pending": 1'
step inbox-drain;   IID=$(neon inbox drain | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["pending_total"] == 1; print(d["items"][0]["id"])')
step inbox-resolve; neon inbox resolve "$IID" --merged SMK-1 | grep -q '"resolution": "merged → SMK-1"'
                    { neon inbox resolve "$IID" --ignored spam 2>&1 || true; } | grep -q 'HTTP 409'
                    neon inbox list --status all --format table | grep -q 'merged → SMK-1'
step mcp;           printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}' \
                      '{"jsonrpc":"2.0","method":"notifications/initialized"}' '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
                      '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"ticket_show","arguments":{"key":"SMK-1"}}}' \
                      | neon mcp > "$WORK/mcp.out"
                    [[ $(wc -l < "$WORK/mcp.out") == 3 ]] && grep -q '"inbox_drain"' "$WORK/mcp.out" && grep -q 'Crash on save' "$WORK/mcp.out"
step token-create;  BOT=$(neon token create smoke-bot | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
step token-actor;   NEON_TOKEN=$BOT neon ticket comment SMK-1 "via token from Zanzibar" >/dev/null
step comment-search; neon ticket list -q zanzibar --brief | grep -q SMK-1
                    neon ticket history SMK-1 | grep -q '"actor": "smoke-bot (via smoke)"'
step whoami;        neon whoami | grep -q '"actor": "admin (via smoke)"'
                    NEON_TOKEN=$BOT neon whoami | grep -q '"token_name": "smoke-bot"'
step token-403;     { NEON_TOKEN=$BOT neon token list 2>&1 || true; } | grep -q 'HTTP 403'
step setup-cmd;     neon token create smoke-laptop | grep -q '"setup_command": "git clone .*install.sh --client --url http://localhost:'"$NEON_PORT"' --token-file -"'
step client-install; LAPTOP=$(neon token rotate smoke-laptop | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
                    echo "$LAPTOP" | env -i HOME="$WORK/laptop" PATH=/usr/bin:/bin "$ROOT/scripts/install.sh" --client --url "$NEON_URL" --token-file - --project smoke | grep -q 'neon summary: ok'
                    env -i HOME="$WORK/laptop" PATH=/usr/bin:/bin "$WORK/laptop/.local/bin/neon" ticket comment SMK-1 "from the laptop" >/dev/null
                    neon ticket history SMK-1 | grep -q '"actor": "smoke-laptop"'
step token-revoke;  neon token revoke smoke-bot | grep -q '"active": false'
                    { NEON_TOKEN=$BOT neon summary 2>&1 || true; } | grep -q 'HTTP 401'
step backup;        python3 -m neon.backup run | grep -q sha256
step readiness;     neon health | grep -q '"status": "ok"'
step verify-backup; BK=("$NEON_BACKUP_DIR"/neon-*.db.gz); python3 -m neon.backup verify "${BK[0]}" | grep -q '"ok": true'
step http-warning;  NEON_URL=http://neon.invalid:6366 neon ui --no-token 2>&1 >/dev/null | grep -q 'plain http:// to a non-loopback host'
step chunked-411;   [[ $(echo '{"title":"x"}' | curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $NEON_TOKEN" \
                      -H 'Content-Type: application/json' -H 'Transfer-Encoding: chunked' --data-binary @- "$NEON_URL/api/v1/projects/smoke/tickets") == 411 ]]
step host-421;      [[ $(curl -s -o /dev/null -w '%{http_code}' -H 'Host: evil.example' "$NEON_URL/healthz") == 421 ]]
                    [[ $(curl -s -o /dev/null -w '%{http_code}' -H 'Host: neon.smoke.test' "$NEON_URL/healthz") == 200 ]]
step nul-400;       [[ $(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $NEON_TOKEN" "$NEON_URL/api/v1/projects/smoke/tickets?q=a%00b") == 400 ]]
                    [[ $(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $NEON_TOKEN" -H 'Content-Type: application/json' \
                      -d '{"title":"x \ud800","type":"bug","urgency":"P3"}' "$NEON_URL/api/v1/projects/smoke/tickets") == 400 ]]
step public-url;    neon ui --no-token | grep -q "^http://localhost:$NEON_PORT/#/smoke/dashboard$"
                    curl -fsS "$NEON_URL/version" | grep -q "\"public_url\": \"http://localhost:$NEON_PORT\""
step bind-refused;  { NEON_HOST=0.0.0.0 NEON_PORT=0 python3 -m neon.server 2>&1 || true; } | grep -q 'refusing to listen on 0.0.0.0 over plain HTTP'
step http-public;   { NEON_PUBLIC_URL=http://neon.example python3 -m neon.server 2>&1 || true; } | grep -q 'NEON_PUBLIC_URL must use https://'
step probe;         python3 -m neon.health --url "$NEON_URL" | grep -q '"public": {"status": "ok"'
step metrics-auth;  [[ $(curl -s -o /dev/null -w '%{http_code}' "$NEON_URL/metrics") == 401 ]]
step metrics;       curl -fsS -H "Authorization: Bearer $NEON_METRICS_TOKEN" "$NEON_URL/metrics" | grep -q 'neon_tickets{project="smoke"'
step webhook-metrics; curl -fsS -H "Authorization: Bearer $NEON_METRICS_TOKEN" "$NEON_URL/metrics" | grep -q 'neon_webhooks_total{result="delivered"} 4'   # P1 create, ship, reship, ship-cancelled
step triage-snap;   TRI=$(neon ticket create --title "Slow export" --type bug --urgency P3 --confidence 0.7 --rationale r \
                      | python3 -c 'import json,sys; t=json.load(sys.stdin); assert t["ai_triage"]["urgency"] == "P3"; print(t["key"])')
step triage-fix;    neon --actor smoke-human ticket update "$TRI" --urgency P2 >/dev/null
                    neon ticket history "$TRI" | grep -q triage_corrected
step triage-stats;  neon triage stats --since 1h | grep -q '"accuracy": 0.0'
step append-rationale; neon ticket update SMK-4 --rationale "original reasoning" >/dev/null
                    neon ticket update SMK-4 --urgency P3 --append-rationale "lowered" | grep -q 'original reasoning\\n\\n\[.*\] lowered'
step long-history;  neon ticket history SMK-4 | grep -q '"old_value": "original reasoning"'
step idempotency;   K1=$(neon --idempotency-key smoke-idem-1 ticket create --title "Once" --type chore --urgency P3 \
                      | python3 -c 'import json,sys; print(json.load(sys.stdin)["key"])')
                    K2=$(neon --idempotency-key smoke-idem-1 ticket create --title "Once" --type chore --urgency P3 \
                      | python3 -c 'import json,sys; print(json.load(sys.stdin)["key"])')
                    [[ -n "$K1" && "$K1" == "$K2" ]]
                    [[ $(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $NEON_TOKEN" -H 'Idempotency-Key: smoke-idem-1' \
                      -H 'Content-Type: application/json' -d '{"title":"Other","type":"chore","urgency":"P3"}' "$NEON_URL/api/v1/projects/smoke/tickets") == 422 ]]
                    { neon ticket list -q Once --brief | grep -c '"key"'; } | grep -qx 1
step unknown-field; { neon ticket update SMK-1 --json - <<<'{"urgancy":"P0"}' 2>&1 || true; } | grep -q "HTTP 400: unknown field: 'urgancy' (did you mean 'urgency'?)"
step json-aliases;  echo '{"title":"Aliased","type":"performance","urgency":"P3","release":"backlog","rationale":"r"}' \
                      | neon ticket create --json - | grep -q '"ai_rationale": "r"'
echo "smoke OK"
