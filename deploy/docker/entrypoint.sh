#!/usr/bin/env bash
# NEON container entrypoint (NEON-108).
#   server (default)  run the NEON server, plus a backup every NEON_BACKUP_INTERVAL_HOURS (0 = off)
#   backup ARGS       neon-backup (run | list | verify FILE | restore FILE)
#   health            the health probe
#   anything else     run as a command (e.g. `neon whoami`, `bash`)
# Without NEON_TOKEN, an admin token is generated on first start and kept in /data/.neon-token.
set -euo pipefail

TOKEN_FILE="${NEON_TOKEN_FILE:-/data/.neon-token}"

load_token() {
  if [[ -n "${NEON_TOKEN:-}" ]]; then
    return
  fi
  if [[ ! -s "$TOKEN_FILE" ]]; then
    umask 077
    python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$TOKEN_FILE"
    echo "neon: generated an admin token in $TOKEN_FILE; print it with: docker exec <container> neon-token" >&2
  fi
  NEON_TOKEN="$(cat "$TOKEN_FILE")"
  export NEON_TOKEN
}

backup_loop() {
  local hours="${NEON_BACKUP_INTERVAL_HOURS:-6}"
  [[ "$hours" == "0" ]] && return 0
  local seconds
  seconds="$(python3 -c "import sys; print(max(60, int(float(sys.argv[1]) * 3600)))" "$hours")"
  sleep 30  # let the server create/migrate the database first
  while true; do
    python3 -m neon.backup run >/dev/null || echo "neon: backup failed" >&2
    sleep "$seconds"
  done
}

cmd="${1:-server}"
case "$cmd" in
  server)
    load_token
    mkdir -p "$(dirname "$NEON_DB")" "$NEON_BACKUP_DIR"
    backup_loop &
    backup_pid=$!
    python3 -m neon.server &
    server_pid=$!
    trap 'kill -TERM "$server_pid" 2>/dev/null' TERM INT
    status=0
    wait "$server_pid" || status=$?
    # wait returns early when a trapped signal arrives: wait again for the server to finish.
    if kill -0 "$server_pid" 2>/dev/null; then wait "$server_pid" || status=$?; fi
    kill "$backup_pid" 2>/dev/null || true
    exit "$status"
    ;;
  backup)
    shift
    load_token
    exec python3 -m neon.backup "${@:-run}"
    ;;
  health)
    load_token
    exec python3 -m neon.health
    ;;
  *)
    exec "$@"
    ;;
esac
