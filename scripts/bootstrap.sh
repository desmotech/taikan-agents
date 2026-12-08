#!/usr/bin/env bash
# Create or converge one bot's secrets file on the taikan-agents box:
#   ${AGENTS_ROOT}/env/<bot>.env   (0600, root; compose.yaml reads it)
# Secrets are typed at a hidden prompt and travel only over ssh stdin, never as
# arguments, files on this machine, or shell history. Empty input keeps the
# current value. Non-secret settings live in compose.yaml, not here.
#
# Usage: scripts/bootstrap.sh <bot>
# Env:   AGENTS_HOST  ssh alias of the box   (default: taikan-agents)
#        AGENTS_ROOT  layout root on the box (default: /srv/taikan-agents)
set -euo pipefail

BOT="${1:-}"
cd "$(dirname "$0")/.."
[[ -n "$BOT" ]] || { echo "usage: $0 <bot>   (one of: $(ls souls | sed 's/\.md$//' | tr '\n' ' '))" >&2; exit 1; }
[[ -f "souls/$BOT.md" && -f "config/$BOT.yaml" ]] || { echo "error: souls/$BOT.md or config/$BOT.yaml missing" >&2; exit 1; }
HOST="${AGENTS_HOST:-taikan-agents}"
ROOT="${AGENTS_ROOT:-/srv/taikan-agents}"

UPDATES=""
add() { UPDATES+="$1=$2"$'\n'; }
set_secret() {
  local key="$1" prompt="$2" value
  read -rs -p "$prompt (empty = keep): " value; echo
  if [[ -n "$value" ]]; then add "$key" "$value"; echo "   set $key"; else echo "   kept $key"; fi
}
set_plain() {
  local key="$1" prompt="$2" value
  read -r -p "$prompt (empty = keep): " value
  if [[ -n "$value" ]]; then add "$key" "$value"; echo "   set $key=$value"; else echo "   kept $key"; fi
}
manual() { printf '\n!! Manual step: %s\n' "$*"; }

printf '==> %s:%s/env/%s.env\n' "$HOST" "$ROOT" "$BOT"
set_secret ANTHROPIC_API_KEY "ANTHROPIC_API_KEY (dedicated fleet key with a verified workspace spend limit)"
set_secret SLACK_BOT_TOKEN "SLACK_BOT_TOKEN (this agent's bot OAuth token)"
set_secret SLACK_APP_TOKEN "SLACK_APP_TOKEN (same app, Socket Mode, connections:write)"
set_plain SLACK_ALLOWED_USERS "SLACK_ALLOWED_USERS (your Slack member id)"
set_plain SLACK_HOME_CHANNEL "SLACK_HOME_CHANNEL (your DM or private channel id)"
case "$BOT" in
  eng)     set_secret LINEAR_API_KEY "LINEAR_API_KEY"
           set_secret GITHUB_TOKEN "GITHUB_TOKEN (can open and merge PRs on desmotech/taikan; read-only on desmotech/taikan-agents, whose merges autodeploy eng)"
           set_secret POSTHOG_API_KEY "POSTHOG_API_KEY (personal API key restricted to Taikan, read scopes)"
           set_secret RENDER_API_KEY "RENDER_API_KEY (scoped to the Taikan workspace, 'Read only' permissions)"
           set_secret TAIKAN_DB_READONLY_URL "TAIKAN_DB_READONLY_URL (agent_ro libpq URL, sslmode=verify-full&sslrootcert=system; see docs/ENG.md)"
           set_secret TAIKAN_AGENT_KEY "TAIKAN_AGENT_KEY (tka_..., from admin app > Agent keys; can only propose writes)"
           set_secret SENTRY_DSN "SENTRY_DSN (project taikan/taikan-agents; eng's agent monitoring, see docs/ENG.md)"
           manual "After eng boots, complete Sentry MCP OAuth in its Hermes profile; see docs/ENG.md.";;
  product) set_secret GITHUB_TOKEN "GITHUB_TOKEN (read-only Taikan docs/code access)"
           set_secret LINEAR_API_KEY "LINEAR_API_KEY (product-only key, Read permission)"
           set_secret POSTHOG_API_KEY "POSTHOG_API_KEY (personal key restricted to Taikan, read scopes)"
           manual "Verify public web search/extract before competitor research; optional FIRECRAWL_API_KEY. See docs/PRODUCT.md.";;
  ops)     set_secret GITHUB_TOKEN "GITHUB_TOKEN"; set_secret SENTRY_AUTH_TOKEN "SENTRY_AUTH_TOKEN"; set_secret RAILWAY_API_TOKEN "RAILWAY_API_TOKEN"
           set_secret R2_ACCESS_KEY_ID "R2_ACCESS_KEY_ID"; set_secret R2_SECRET_ACCESS_KEY "R2_SECRET_ACCESS_KEY"
           set_plain R2_ENDPOINT "R2_ENDPOINT"; set_plain R2_BACKUP_BUCKET "R2_BACKUP_BUCKET";;
  analyst) set_secret POSTHOG_API_KEY "POSTHOG_API_KEY (personal API key, read scopes)";;
  release) set_plain TAIKAN_RELEASE_API_URL "TAIKAN_RELEASE_API_URL (https://api.taikan.fit)"
           set_secret TAIKAN_RELEASE_ASSISTANT_TOKEN "TAIKAN_RELEASE_ASSISTANT_TOKEN (backend-scoped, read/preflight/nudge only)";;
  mobile)  set_secret TAIKAN_MOBILE_GITHUB_TOKEN "TAIKAN_MOBILE_GITHUB_TOKEN (fine-grained PAT: desmotech/taikan-mobile only, Actions read/write)"
           set_plain TAIKAN_MOBILE_ASC_KEY_ID "TAIKAN_MOBILE_ASC_KEY_ID (App Store Connect team key, App Manager)"
           set_plain TAIKAN_MOBILE_ASC_ISSUER_ID "TAIKAN_MOBILE_ASC_ISSUER_ID"
           set_secret TAIKAN_MOBILE_ASC_KEY_P8_BASE64 "TAIKAN_MOBILE_ASC_KEY_P8_BASE64 (one-line base64 of the .p8)"
           set_secret TAIKAN_MOBILE_PLAY_SERVICE_ACCOUNT_JSON_BASE64 "TAIKAN_MOBILE_PLAY_SERVICE_ACCOUNT_JSON_BASE64 (one-line base64; fit.taikan.app release permissions only)";;
esac

# Merge on the box: updated keys replace their line, new keys append, and a new
# file starts disabled. The updates arrive on stdin and never touch a disk here.
printf '%s' "$UPDATES" | ssh "$HOST" "set -euo pipefail; umask 077
  f='$ROOT/env/$BOT.env'; mkdir -p '$ROOT/env'; chmod 700 '$ROOT/env'
  [[ -f \"\$f\" ]] || echo 'TAIKAN_AGENT_ENABLED=false' > \"\$f\"
  u=\$(mktemp); trap 'rm -f \"\$u\"' EXIT; cat > \"\$u\"
  awk 'NR==FNR { i=index(\$0,\"=\"); if (i) u[substr(\$0,1,i-1)]=\$0; next }
       { i=index(\$0,\"=\"); k=substr(\$0,1,i-1) }
       i && (k in u) { print u[k]; delete u[k]; next }
       { print }
       END { for (k in u) print u[k] }' \"\$u\" \"\$f\" > \"\$f.new\"
  mv \"\$f.new\" \"\$f\"; chmod 600 \"\$f\""
echo "   written"

printf '\nCost guard: the bot stays disabled until you set TAIKAN_AGENT_ENABLED=true in that file\n'
printf 'after reading docs/COST-CONTROLS.md. Then deploy: scripts/deploy.sh %s\n' "$BOT"
