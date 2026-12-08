#!/usr/bin/env bash
# Box-side deployment for taikan-agents. Runs as root on the box; the only
# place that swaps the deployed tree, builds the image, and starts, restarts or
# stops bots. scripts/deploy.sh ships a commit here; the systemd timer runs
# `run` to follow green main.
#
# Usage: autodeploy.sh run
#          Deploy the newest commit on main once its CI run succeeded, then
#          restart each running, enabled bot when it is between turns.
#        autodeploy.sh deploy --sha <sha> --bot <bot> --tar <file>
#          Deploy an archive shipped by scripts/deploy.sh and restart <bot> now.
#        autodeploy.sh status
#        autodeploy.sh install [--enable]
#          Install the runner and systemd units from this script's tree; reads
#          the GitHub token (empty keeps the stored one) from stdin.
#
# Layout under AGENTS_ROOT (default /srv/taikan-agents):
#   repo/                 deployed tree; compose project directory
#   env/<bot>.env         bot secrets; TAIKAN_AGENT_ENABLED=true enables the bot
#   data/<bot>/           bot /data; Hermes writes .hermes/gateway_state.json
#   autodeploy.env        AUTODEPLOY_GITHUB_TOKEN (0600; never mounted into a container)
#   autodeploy/           runner copy, lock and state (0700):
#     staged-sha          commit in repo/ whose image built successfully
#     deployed-sha        staged commit once no restart is pending
#     pending             bots still to restart onto staged-sha
#     pending-since       epoch seconds when the oldest pending restart was queued
set -euo pipefail
shopt -s inherit_errexit
umask 077

ROOT="${AGENTS_ROOT:-/srv/taikan-agents}"
REPO_DIR="$ROOT/repo"
NEW_DIR="$ROOT/repo.new"
OLD_DIR="$ROOT/repo.old"
STATE="$ROOT/autodeploy"
CONFIG="$ROOT/autodeploy.env"
SYSTEMD_DIR="${AUTODEPLOY_SYSTEMD_DIR:-/etc/systemd/system}"
UNIT=taikan-agents-autodeploy
GITHUB_REPO=desmotech/taikan-agents
GITHUB_API=https://api.github.com
WORKFLOW=ci.yml
DOCS_RE='^(docs/.*|[^/]*\.md)$'

STEP=starting
STAGED=""
TOKEN=""
MAX_DEFER_MINUTES=60
IN_SERVICE=""
IN_SERVICE_LOADED=false

log() { printf 'autodeploy: %s\n' "$*"; }
die() { printf 'autodeploy: error: %s\n' "$*" >&2; exit 1; }

state() { cat "$STATE/$1" 2>/dev/null || true; }
put_state() { printf '%s\n' "$2" > "$STATE/$1.tmp"; mv -f "$STATE/$1.tmp" "$STATE/$1"; }

config_value() {
  [[ -r "$CONFIG" ]] || return 0
  sed -n "s/^$1=//p" "$CONFIG" | tail -n 1
}

load_config() {
  TOKEN="$(config_value AUTODEPLOY_GITHUB_TOKEN)"
  MAX_DEFER_MINUTES="$(config_value AUTODEPLOY_MAX_DEFER_MINUTES)"
  MAX_DEFER_MINUTES="${MAX_DEFER_MINUTES:-60}"
  [[ "$MAX_DEFER_MINUTES" =~ ^[0-9]+$ ]] || die "AUTODEPLOY_MAX_DEFER_MINUTES must be a whole number of minutes"
}

# Overlapping runs would race on repo.new and the state files. The timer skips
# a held lock; a manual deploy waits for the running build to finish.
take_lock() {
  mkdir -p "$STATE"
  chmod 700 "$STATE"
  exec 9>"$STATE/lock"
  if [[ "$1" == wait ]]; then
    log "waiting for any running deploy to finish"
    flock -w 3600 9 || die "timed out waiting for $STATE/lock"
  elif ! flock -n 9; then
    log "another deploy holds $STATE/lock; skipping this run"
    exit 0
  fi
}

# A crash between the two renames in swap_in leaves only repo.old.
recover_tree() {
  if [[ ! -d "$REPO_DIR" && -d "$OLD_DIR" ]]; then
    log "restoring $REPO_DIR from an interrupted swap"
    mv "$OLD_DIR" "$REPO_DIR"
  fi
  rm -rf "$NEW_DIR" "$OLD_DIR" "$STATE/download.tar.gz"
}

notify() {
  local bot="${AUTODEPLOY_NOTIFY_BOT:-eng}" token channel
  token="$(sed -n 's/^SLACK_BOT_TOKEN=//p' "$ROOT/env/$bot.env" 2>/dev/null | tail -n 1)" || true
  channel="$(sed -n 's/^SLACK_HOME_CHANNEL=//p' "$ROOT/env/$bot.env" 2>/dev/null | tail -n 1)" || true
  [[ -n "$token" && -n "$channel" ]] || return 0
  python3 -c 'import json, sys; print(json.dumps({"channel": sys.argv[1], "text": sys.argv[2]}))' \
      "$channel" "taikan-agents: $*" \
    | curl -fsS --proto '=https' --max-time 15 -o /dev/null \
        -H @<(printf 'Authorization: Bearer %s\n' "$token") \
        -H 'Content-Type: application/json; charset=utf-8' \
        --data-binary @- https://slack.com/api/chat.postMessage \
    || log "Slack notice failed"
}

on_exit() {
  local status=$?
  rm -rf "$NEW_DIR" "$STATE/download.tar.gz" 2>/dev/null || true
  (( status != 0 )) || return 0
  local message="deploy failed while $STEP (exit $status); see journalctl -u $UNIT"
  log "$message" >&2
  if [[ "$(state last-failure)" != "$message" ]]; then
    put_state last-failure "$message" 2>/dev/null || true
    notify "$message"
  fi
}

github() {
  local accept="$1" path="$2"; shift 2
  [[ -n "$TOKEN" ]] || die "no AUTODEPLOY_GITHUB_TOKEN in $CONFIG; run scripts/deploy.sh --install-autodeploy"
  curl -fsS --proto '=https' --max-time 300 --retry 2 \
    -H @<(printf 'Authorization: Bearer %s\n' "$TOKEN") \
    -H "Accept: $accept" -H 'X-GitHub-Api-Version: 2022-11-28' \
    "$@" "$GITHUB_API/repos/$GITHUB_REPO/$path"
}

# Prints status/conclusion of the newest CI run for the commit on main.
ci_result() {
  github application/vnd.github+json "actions/workflows/$WORKFLOW/runs?head_sha=$1&branch=main&per_page=1" \
    | python3 -c 'import json, sys
runs = json.load(sys.stdin).get("workflow_runs") or []
print("%s/%s" % (runs[0].get("status"), runs[0].get("conclusion")) if runs else "missing")'
}

bots() {
  local soul
  for soul in "$REPO_DIR"/souls/*.md; do
    soul="${soul##*/}"
    printf '%s\n' "${soul%.md}"
  done
}

enabled() { grep -qx 'TAIKAN_AGENT_ENABLED=true' "$ROOT/env/$1.env" 2>/dev/null; }

compose() {
  (cd "$REPO_DIR" && AGENTS_ROOT="$ROOT" GIT_COMMIT_SHA="${STAGED:-unknown}" docker compose "$@") </dev/null
}

# Running or crash-looping containers. Created or stopped ones stay stopped.
in_service() {
  if [[ "$IN_SERVICE_LOADED" != true ]]; then
    IN_SERVICE="$(compose ps --services --status running --status restarting)"
    IN_SERVICE_LOADED=true
  fi
  grep -qx -- "$1" <<<"$IN_SERVICE"
}

# Hermes persists gateway_state.json in HERMES_HOME at every turn boundary
# (a session slot claimed or released). Busy means the gateway is running and
# at least one turn, cron job or API run is in flight. A missing or unreadable
# file reads as idle, matching Hermes' own derive_gateway_busy.
busy() {
  python3 - "$ROOT/data/$1/.hermes/gateway_state.json" <<'PY'
import json, sys
try:
    with open(sys.argv[1]) as handle:
        status = json.load(handle)
    busy = status.get("gateway_state") == "running" and int(status.get("active_agents") or 0) > 0
except (OSError, ValueError, TypeError, AttributeError):
    busy = False
sys.exit(0 if busy else 1)
PY
}

extract_tree() {
  local archive="$1" strip="$2"
  rm -rf "$NEW_DIR"
  mkdir -m 0755 "$NEW_DIR"
  tar -xf "$archive" -C "$NEW_DIR" --strip-components="$strip" --no-same-owner --same-permissions
  [[ -f "$NEW_DIR/compose.yaml" && -f "$NEW_DIR/scripts/autodeploy.sh" && -d "$NEW_DIR/souls" ]] \
    || die "archive is missing compose.yaml, scripts/autodeploy.sh or souls/"
}

# Paths whose content, symlink target or executable bit differ between repo/
# and repo.new/, one per line. Other mode bits vary with the archiver's umask
# (git archive on a laptop, GitHub's tarball) and are ignored. Manifests go
# through files so a failed listing aborts the run instead of reading as
# "nothing changed".
changed_paths() {
  manifest "$REPO_DIR" > "$STATE/manifest.old"
  manifest "$NEW_DIR" > "$STATE/manifest.new"
  { diff "$STATE/manifest.old" "$STATE/manifest.new" || true; } \
    | sed -n -E 's/^[<>] ([0-9a-f]{64}  |exec )\.\///p' | sort -u
  rm -f "$STATE/manifest.old" "$STATE/manifest.new"
}
manifest() {
  (cd "$1" && find . -type f -print0 | sort -z | xargs -0 -r sha256sum \
    && find . -type l -print0 | sort -z | xargs -0 -r -n 1 sh -c \
      'printf "%s  %s\n" "$(readlink "$1" | sha256sum | cut -c1-64)" "$1"' link \
    && find . -type f -perm -u+x -printf 'exec %p\n' | sort)
}

# True when every changed path is documentation. souls/*.md are not
# documentation: they change bot behaviour.
docs_paths_only() {
  [[ -z "$1" ]] || ! grep -qvE "$DOCS_RE" <<<"$1"
}

# Replace repo/ with repo.new/. staged-sha is cleared first, so a failure
# after this point makes the next run fetch and build again.
swap_in() {
  rm -f "$STATE/staged-sha"
  rm -rf "$OLD_DIR"
  if [[ -d "$REPO_DIR" ]]; then mv "$REPO_DIR" "$OLD_DIR"; fi
  mv "$NEW_DIR" "$REPO_DIR"
  rm -rf "$OLD_DIR"
  install -m 0700 "$REPO_DIR/scripts/autodeploy.sh" "$STATE/autodeploy.sh.new"
  mv -f "$STATE/autodeploy.sh.new" "$STATE/autodeploy.sh"
}

build() {
  local all
  mapfile -t all < <(bots)
  STEP="building ${STAGED:0:12}"
  log "building taikan-agents:latest from ${STAGED:0:12}"
  mkdir -p "$ROOT/env"
  chmod 700 "$ROOT/env"
  # Every service shares the image taikan-agents:latest; one build covers all.
  compose build "${all[0]}"
  put_state staged-sha "$STAGED"
}

# After a build: running, enabled bots (except $1) wait for an idle restart;
# running, disabled bots stop. A disabled bot exits 0 at boot and
# unless-stopped would restart it forever.
queue_restarts() {
  local except="${1:-}" bot queued=()
  while read -r bot; do
    [[ "$bot" != "$except" ]] || continue
    if ! in_service "$bot"; then
      enabled "$bot" && log "$bot is enabled but not running; autodeploy never starts a bot (scripts/deploy.sh $bot)"
      continue
    fi
    if enabled "$bot"; then
      queued+=("$bot")
    else
      STEP="stopping $bot"
      log "$bot is not enabled in $ROOT/env/$bot.env: stopping it"
      compose stop "$bot"
    fi
  done < <(bots)
  if (( ${#queued[@]} )); then
    [[ -s "$STATE/pending" ]] || put_state pending-since "$(date +%s)"
    { state pending; printf '%s\n' "${queued[@]}"; } | sed '/^$/d' | sort -u > "$STATE/pending.tmp"
    mv -f "$STATE/pending.tmp" "$STATE/pending"
  fi
}

restart() {
  STEP="restarting $1"
  log "restarting $1 on ${STAGED:0:12}"
  mkdir -p "$ROOT/data/$1"
  compose up -d --no-build --force-recreate "$1"
}

process_pending() {
  local bot since now waited keep=() restarted=() forced=()
  if [[ -s "$STATE/pending" ]]; then
    now="$(date +%s)"
    since="$(state pending-since)"
    [[ "$since" =~ ^[0-9]+$ ]] || since="$now"
    waited=$(( (now - since) / 60 ))
    while read -r bot; do
      [[ -n "$bot" ]] || continue
      if ! enabled "$bot" || ! in_service "$bot"; then
        log "$bot is no longer enabled and running; dropping its pending restart"
        continue
      fi
      if busy "$bot"; then
        if (( waited < MAX_DEFER_MINUTES )); then
          log "$bot has a turn in progress; restart deferred (${waited} of ${MAX_DEFER_MINUTES} minutes)"
          keep+=("$bot")
          continue
        fi
        log "$bot is still busy after ${waited} minutes; restarting anyway (Hermes resumes the interrupted turn)"
        forced+=("$bot")
      fi
      restart "$bot"
      restarted+=("$bot")
    done < <(state pending)
    if (( ${#keep[@]} )); then
      printf '%s\n' "${keep[@]}" > "$STATE/pending.tmp"
      mv -f "$STATE/pending.tmp" "$STATE/pending"
    else
      rm -f "$STATE/pending" "$STATE/pending-since"
    fi
  else
    rm -f "$STATE/pending" "$STATE/pending-since"
  fi
  if [[ ! -s "$STATE/pending" && "$(state deployed-sha)" != "$STAGED" ]]; then
    put_state deployed-sha "$STAGED"
    log "deployed ${STAGED:0:12}"
  fi
  if (( ${#restarted[@]} )); then
    local message="restarted ${restarted[*]} on $GITHUB_REPO@${STAGED:0:12} (https://github.com/$GITHUB_REPO/commit/$STAGED)"
    (( ${#forced[@]} == 0 )) || message+="; ${forced[*]} interrupted after the ${MAX_DEFER_MINUTES}-minute deferral limit"
    (( ${#keep[@]} == 0 )) || message+="; ${keep[*]} deferred until idle"
    notify "$message"
  fi
}

stage_from_github() {
  local sha="$1" previous paths docs_only=false
  STEP="downloading ${sha:0:12}"
  log "fetching $GITHUB_REPO@${sha:0:12}"
  github application/vnd.github+json "tarball/$sha" -L -o "$STATE/download.tar.gz"
  extract_tree "$STATE/download.tar.gz" 1
  rm -f "$STATE/download.tar.gz"
  previous="$(state staged-sha)"
  # Only a fully deployed tree is a valid base: after a failed build or with
  # restarts pending, repo/ differs from what the bots run.
  if [[ -n "$previous" && "$previous" == "$(state deployed-sha)" && ! -s "$STATE/pending" && -d "$REPO_DIR" ]]; then
    paths="$(changed_paths)"
    if docs_paths_only "$paths"; then docs_only=true; fi
  fi
  STEP="swapping in ${sha:0:12}"
  swap_in
  STAGED="$sha"
  if [[ "$docs_only" == true ]]; then
    put_state staged-sha "$sha"
    put_state deployed-sha "$sha"
    log "deployed ${sha:0:12}: documentation only, no rebuild or restart"
    return
  fi
  build
  queue_restarts
}

cmd_run() {
  take_lock nowait
  trap on_exit EXIT
  recover_tree
  load_config
  STEP="checking $GITHUB_REPO main"
  local target ci
  target="$(github application/vnd.github.sha commits/main)"
  [[ "$target" =~ ^[0-9a-f]{40}$ ]] || die "GitHub returned no commit SHA for main"
  if [[ "$target" != "$(state staged-sha)" ]]; then
    ci="$(ci_result "$target")"
    if [[ "$ci" == completed/success ]]; then
      stage_from_github "$target"
    else
      log "main is ${target:0:12} with CI $ci; nothing to deploy"
    fi
  fi
  STAGED="$(state staged-sha)"
  if [[ -n "$STAGED" ]]; then
    process_pending
  fi
  rm -f "$STATE/last-failure"
}

cmd_deploy() {
  local sha="" bot="" archive=""
  while (( $# )); do
    case "$1" in
      --sha) sha="$2"; shift 2 ;;
      --bot) bot="$2"; shift 2 ;;
      --tar) archive="$2"; shift 2 ;;
      *) die "unknown deploy option $1" ;;
    esac
  done
  [[ "$sha" =~ ^[0-9a-f]{40}$ && -n "$bot" && -f "$archive" ]] || die "deploy needs --sha <40-hex> --bot <bot> --tar <file>"
  take_lock wait
  trap on_exit EXIT
  recover_tree
  load_config
  STEP="unpacking ${sha:0:12}"
  extract_tree "$archive" 0
  [[ -f "$NEW_DIR/souls/$bot.md" ]] || die "unknown bot '$bot'"
  STEP="swapping in ${sha:0:12}"
  swap_in
  STAGED="$sha"
  build
  if enabled "$bot"; then
    restart "$bot"
  else
    log "$bot is not enabled in $ROOT/env/$bot.env: built only, keeping it stopped"
    STEP="stopping $bot"
    compose stop "$bot"
  fi
  # The bot just restarted (or stopped) on this commit; an older queued restart is moot.
  if [[ -s "$STATE/pending" ]]; then
    { grep -vx -- "$bot" "$STATE/pending" || true; } > "$STATE/pending.tmp"
    mv -f "$STATE/pending.tmp" "$STATE/pending"
  fi
  queue_restarts "$bot"
  if [[ -s "$STATE/pending" ]]; then
    log "pending idle restarts: $(state pending | tr '\n' ' ')(the timer restarts them between turns)"
  fi
  process_pending
  rm -f "$STATE/last-failure"
}

cmd_status() {
  local since bot id commit
  printf 'deployed  %s\n' "$(state deployed-sha)"
  printf 'staged    %s\n' "$(state staged-sha)"
  if [[ -s "$STATE/pending" ]]; then
    since="$(state pending-since)"
    printf 'pending   %s(queued %s minutes ago)\n' "$(state pending | tr '\n' ' ')" "$(( ($(date +%s) - ${since:-0}) / 60 ))"
  else
    printf 'pending   none\n'
  fi
  [[ ! -s "$STATE/last-failure" ]] || printf 'failure   %s\n' "$(state last-failure)"
  printf 'timer     %s, %s\n' "$(systemctl is-enabled "$UNIT.timer" 2>/dev/null || true)" \
    "$(systemctl is-active "$UNIT.timer" 2>/dev/null || true)"
  [[ -d "$REPO_DIR" ]] || return 0
  STAGED="$(state staged-sha)"
  while read -r bot; do
    id="$(compose ps -q "$bot" 2>/dev/null || true)"
    [[ -n "$id" ]] || continue
    commit="$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$id" | sed -n 's/^GIT_COMMIT_SHA=//p')"
    printf 'bot       %-10s %-10s %s\n' "$bot" "$(docker inspect -f '{{.State.Status}}' "$id")" "$commit"
  done < <(bots)
}

cmd_install() {
  local enable=false source token unit
  [[ "${1:-}" != --enable ]] || enable=true
  source="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  mkdir -p "$STATE"
  chmod 700 "$STATE"
  install -m 0700 "$source/scripts/autodeploy.sh" "$STATE/autodeploy.sh"
  for unit in "$UNIT.service" "$UNIT.timer"; do
    sed "s|/srv/taikan-agents|$ROOT|g" "$source/deploy/$unit" > "$SYSTEMD_DIR/$unit.tmp"
    chmod 644 "$SYSTEMD_DIR/$unit.tmp"
    mv -f "$SYSTEMD_DIR/$unit.tmp" "$SYSTEMD_DIR/$unit"
  done
  log "installed $STATE/autodeploy.sh and $SYSTEMD_DIR/$UNIT.{service,timer}"

  IFS= read -r token || true
  touch "$CONFIG"
  chmod 600 "$CONFIG"
  if [[ -n "$token" ]]; then
    { grep -v '^AUTODEPLOY_GITHUB_TOKEN=' "$CONFIG" || true; printf 'AUTODEPLOY_GITHUB_TOKEN=%s\n' "$token"; } > "$CONFIG.new"
    mv -f "$CONFIG.new" "$CONFIG"
    log "stored the GitHub token in $CONFIG"
  fi
  load_config
  [[ -n "$TOKEN" ]] || log "no GitHub token in $CONFIG yet; runs fail until one is stored"

  systemctl daemon-reload
  if [[ "$enable" == true ]]; then
    [[ -n "$TOKEN" ]] || die "refusing to enable the timer without a GitHub token"
    systemctl enable --now "$UNIT.timer"
    log "timer enabled: main deploys automatically once its CI run is green"
  else
    log "timer installed but not enabled; enable with: systemctl enable --now $UNIT.timer"
  fi
}

case "${1:-}" in
  run) shift; cmd_run "$@" ;;
  deploy) shift; cmd_deploy "$@" ;;
  status) shift; cmd_status "$@" ;;
  install) shift; cmd_install "$@" ;;
  *) echo "usage: $0 run | deploy --sha <sha> --bot <bot> --tar <file> | status | install [--enable]" >&2; exit 2 ;;
esac
