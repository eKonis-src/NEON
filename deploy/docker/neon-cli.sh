#!/usr/bin/env bash
# `neon` inside the container (NEON-108): the CLI, using the admin token of this container unless
# NEON_TOKEN is set. `neon-token` (a link to this script) prints that token.
set -euo pipefail
TOKEN_FILE="${NEON_TOKEN_FILE:-/data/.neon-token}"
if [[ -z "${NEON_TOKEN:-}" && -s "$TOKEN_FILE" ]]; then
  NEON_TOKEN="$(cat "$TOKEN_FILE")"
  export NEON_TOKEN
fi
if [[ "$(basename "$0")" == "neon-token" ]]; then
  [[ -n "${NEON_TOKEN:-}" ]] || { echo "no token: set NEON_TOKEN or start the server once" >&2; exit 1; }
  printf '%s\n' "$NEON_TOKEN"
  exit 0
fi
export NEON_URL="${NEON_URL:-http://127.0.0.1:${NEON_PORT:-6366}}"
exec python3 -m neon.cli "$@"
