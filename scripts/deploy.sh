#!/usr/bin/env bash
# Deploy one bot to the taikan-agents box from a commit that is on origin/main and
# passed CI. Ships `git archive` of that commit, so uncommitted files never deploy
# and the box needs no GitHub credential.
#
# Usage: scripts/deploy.sh <bot> [--restart|--stop]
#   (none)      ship HEAD, rebuild, and start the bot if its env file enables it
#   --restart   restart the running container without shipping or rebuilding
#   --stop      stop the bot; it stays stopped across reboots until the next deploy
# Env:   AGENTS_HOST  ssh alias of the box   (default: taikan-agents)
#        AGENTS_ROOT  layout root on the box (default: /srv/taikan-agents)
set -euo pipefail
BOT="${1:-}"; MODE="${2:-}"
[[ -n "$BOT" ]] || { echo "usage: $0 <bot> [--restart|--stop]" >&2; exit 1; }
cd "$(dirname "$0")/.."
[[ -f "souls/$BOT.md" ]] || { echo "error: unknown bot '$BOT'" >&2; exit 1; }
HOST="${AGENTS_HOST:-taikan-agents}"
ROOT="${AGENTS_ROOT:-/srv/taikan-agents}"
compose() { ssh "$HOST" "cd '$ROOT/repo' && AGENTS_ROOT='$ROOT' $*"; }

case "$MODE" in
  --restart) compose docker compose restart "$BOT"; exit ;;
  --stop)    compose docker compose stop "$BOT"; exit ;;
  "") ;;
  *) echo "usage: $0 <bot> [--restart|--stop]" >&2; exit 1 ;;
esac

[[ -z "$(git status --porcelain)" ]] || { echo "error: commit or stash local changes first" >&2; exit 1; }
git fetch -q origin main
SHA="$(git rev-parse HEAD)"
git merge-base --is-ancestor "$SHA" origin/main \
  || { echo "error: $SHA is not on origin/main; merge it first" >&2; exit 1; }
CI="$(gh run list --repo desmotech/taikan-agents --commit "$SHA" --workflow CI \
  --json conclusion --jq '.[0].conclusion // "missing"')"
[[ "$CI" == success ]] || { echo "error: CI for $SHA is '$CI', not success" >&2; exit 1; }

echo "==> shipping $SHA to $HOST:$ROOT/repo"
git archive --format=tar "$SHA" | ssh "$HOST" "set -e
  mkdir -p '$ROOT/env' '$ROOT/data/$BOT'
  chmod 700 '$ROOT/env'
  rm -rf '$ROOT/repo.new' && mkdir '$ROOT/repo.new'
  tar -x -C '$ROOT/repo.new'
  rm -rf '$ROOT/repo' && mv '$ROOT/repo.new' '$ROOT/repo'"

if ssh "$HOST" "grep -qx 'TAIKAN_AGENT_ENABLED=true' '$ROOT/env/$BOT.env' 2>/dev/null"; then
  echo "==> building and starting $BOT"
  compose GIT_COMMIT_SHA="$SHA" docker compose up -d --build "$BOT"
else
  # unless-stopped would restart a disabled bot's clean exit forever; build only.
  echo "==> $BOT is not enabled in $ROOT/env/$BOT.env: building only"
  compose GIT_COMMIT_SHA="$SHA" docker compose build "$BOT"
  compose docker compose stop "$BOT" >/dev/null 2>&1 || true
fi
