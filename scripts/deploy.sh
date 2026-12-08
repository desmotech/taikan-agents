#!/usr/bin/env bash
# Deploy to the taikan-agents box by hand. Ships `git archive` of a commit that
# is on origin/main and passed CI, then hands it to that commit's
# scripts/autodeploy.sh on the box, which builds and restarts. Uncommitted files
# never deploy.
#
# Usage: scripts/deploy.sh <bot> [--restart|--stop]
#        scripts/deploy.sh --status
#        scripts/deploy.sh --install-autodeploy [--enable]
#   <bot>         ship HEAD, rebuild, and restart <bot> now if its env file enables
#                 it; other running bots restart onto it once idle
#   --restart     restart the running container without shipping or rebuilding
#   --stop        stop the bot; it stays stopped across reboots and autodeploys
#                 until the next `scripts/deploy.sh <bot>`
#   --status      deployed commit, pending restarts, timer state, each bot's commit
#   --install-autodeploy  install or refresh the autodeploy runner and systemd
#                 units from HEAD and prompt for the GitHub token; the timer
#                 stays off unless --enable is given
# Env:   AGENTS_HOST  ssh alias of the box   (default: taikan-agents)
#        AGENTS_ROOT  layout root on the box (default: /srv/taikan-agents)
set -euo pipefail
usage() {
  echo "usage: $0 <bot> [--restart|--stop] | --status | --install-autodeploy [--enable]" >&2
  exit 1
}
BOT="${1:-}"; MODE="${2:-}"
[[ -n "$BOT" ]] || usage
cd "$(dirname "$0")/.."
HOST="${AGENTS_HOST:-taikan-agents}"
ROOT="${AGENTS_ROOT:-/srv/taikan-agents}"
compose() { ssh "$HOST" "cd '$ROOT/repo' && AGENTS_ROOT='$ROOT' $*"; }

case "$BOT" in
  --status)
    [[ -z "$MODE" ]] || usage
    exec ssh "$HOST" "AGENTS_ROOT='$ROOT' '$ROOT/autodeploy/autodeploy.sh' status" ;;
  --install-autodeploy)
    case "$MODE" in --enable|"") ;; *) usage ;; esac
    [[ -z "$(git status --porcelain -- scripts/autodeploy.sh deploy)" ]] \
      || { echo "error: commit scripts/autodeploy.sh and deploy/ first; the box installs HEAD" >&2; exit 1; }
    echo "==> installing autodeploy from $(git rev-parse --short HEAD) on $HOST"
    read -rs -p "GitHub token (fine-grained, desmotech/taikan-agents only, read-only; empty = keep): " TOKEN; echo
    # The token is the first line on ssh stdin, ahead of the archive; it is
    # never an argument or a file on this machine.
    { printf '%s\n' "$TOKEN"; git archive --format=tar HEAD scripts/autodeploy.sh deploy; } \
      | ssh "$HOST" "set -euo pipefail
        IFS= read -r token
        d=\$(mktemp -d); trap 'rm -rf \"\$d\"' EXIT
        tar -x -C \"\$d\"
        printf '%s\n' \"\$token\" | AGENTS_ROOT='$ROOT' bash \"\$d/scripts/autodeploy.sh\" install $MODE"
    exit ;;
  -*) usage ;;
esac

[[ -f "souls/$BOT.md" ]] || { echo "error: unknown bot '$BOT'" >&2; exit 1; }
case "$MODE" in
  --restart) compose docker compose restart "$BOT"; exit ;;
  --stop)    compose docker compose stop "$BOT"; exit ;;
  "") ;;
  *) usage ;;
esac

[[ -z "$(git status --porcelain)" ]] || { echo "error: commit or stash local changes first" >&2; exit 1; }
git fetch -q origin main
SHA="$(git rev-parse HEAD)"
git merge-base --is-ancestor "$SHA" origin/main \
  || { echo "error: $SHA is not on origin/main; merge it first" >&2; exit 1; }
CI="$(gh run list --repo desmotech/taikan-agents --commit "$SHA" --workflow CI \
  --json conclusion --jq '.[0].conclusion // "missing"')"
[[ "$CI" == success ]] || { echo "error: CI for $SHA is '$CI', not success" >&2; exit 1; }

echo "==> shipping $SHA to $HOST:$ROOT"
git archive --format=tar "$SHA" | ssh "$HOST" "set -euo pipefail
  mkdir -p '$ROOT/autodeploy'; chmod 700 '$ROOT/autodeploy'
  t=\$(mktemp '$ROOT/autodeploy/ship.XXXXXX'); trap 'rm -f \"\$t\" \"\$t.sh\"' EXIT
  cat > \"\$t\"
  tar -xOf \"\$t\" scripts/autodeploy.sh > \"\$t.sh\"
  AGENTS_ROOT='$ROOT' bash \"\$t.sh\" deploy --sha '$SHA' --bot '$BOT' --tar \"\$t\""
