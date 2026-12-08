#!/usr/bin/env bash
# Tail one bot's container logs on the taikan-agents box. Streams by default;
# -n N prints the last N lines instead. Hermes' own log is on the bot's volume:
#   ssh taikan-agents tail -n 100 /srv/taikan-agents/data/<bot>/.hermes/logs/gateway.log
# Usage: scripts/logs.sh <bot> [-n N]
set -euo pipefail
BOT="${1:-}"; shift || true
[[ -n "$BOT" ]] || { echo "usage: $0 <bot> [-n N]" >&2; exit 1; }
HOST="${AGENTS_HOST:-taikan-agents}"
ROOT="${AGENTS_ROOT:-/srv/taikan-agents}"
if [[ "${1:-}" == -n ]]; then
  ssh "$HOST" "cd '$ROOT/repo' && docker compose logs --no-color --tail '${2:?-n needs a count}' '$BOT'"
else
  ssh -t "$HOST" "cd '$ROOT/repo' && docker compose logs --follow --tail 100 '$BOT'"
fi
