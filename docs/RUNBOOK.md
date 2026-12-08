# Runbook

> **Cost incident — 2026-09-22:** Eng is stopped and its key revoked.
> Agent startup now defaults off. Read [cost controls](COST-CONTROLS.md) before
> any activation. Automatic cron dispatch and background reviews are disabled;
> older scheduling instructions below do not enable them.


For the founder. Hermes commands were checked against the Hermes docs; see
`RESEARCH.md` for sources. Hosting commands match `scripts/bootstrap.sh`,
`scripts/deploy.sh`, `scripts/autodeploy.sh`, and `scripts/logs.sh`.

## The box

One Hetzner CX23 in Helsinki, IPv4 `5.222.82.76`, ssh alias `taikan-agents`
(root, key-only SSH, password login off). Ubuntu 26.04, IPv6 disabled, ufw
allows inbound SSH only, Docker and Compose from Ubuntu packages (patched by
unattended-upgrades), 4 GB swap, Hetzner Backups on. Rebuilding or deleting
the server wipes its local disk.

```
/srv/taikan-agents/repo           deployed tree, replaced on each deploy
/srv/taikan-agents/env/<bot>.env  secrets, 0600, written by scripts/bootstrap.sh
/srv/taikan-agents/data/<bot>     the bot's /data: memories, sessions, OAuth tokens, usage ledger
/srv/taikan-agents/autodeploy.env autodeploy's GitHub token, 0600; never mounted into a container
/srv/taikan-agents/autodeploy/    autodeploy runner, lock and deployed-commit records, 0700
```

`compose.yaml` (project `taikan-agents`) has one service per bot, image
`taikan-agents:latest`, `restart: unless-stopped`, rotated json-file logs, and
`mem_limit` 3g for eng, 1g for the others. It sets `BOT`, `HOME=/data`,
`HERMES_HOME=/data/.hermes`, `TZ`, both allow-all flags `false`, and
`GIT_COMMIT_SHA`. No ports are published and the Docker socket is not mounted.

## Slack: every agent

Every agent uses its own Slack bot connection. Set `SLACK_BOT_TOKEN`,
`SLACK_APP_TOKEN`, `SLACK_ALLOWED_USERS` (the owner's member ID), and
`SLACK_HOME_CHANNEL` (the DM conversation or private channel ID). Both
`GATEWAY_ALLOW_ALL_USERS` and `SLACK_ALLOW_ALL_USERS` must be `false`.
The entrypoint requires both tokens and a nonempty owner allowlist.

See [ENG.md](ENG.md#slack-activation) for app setup. The same Slack steps apply
to all agents; use separate app/bot tokens per agent. `eng` additionally uses
Sentry, PostHog, Render, Linear, and GitHub. `product` uses GitHub docs/code,
Linear, PostHog aggregates, and public web research; its first-run knowledge
workflow is in [PRODUCT.md](PRODUCT.md). Live activation is separate from
editing souls or config.

## Add a new agent in four steps

1. `souls/<bot>.md`: define identity, ownership, communication, workflow, and
   authority. Keep it below Hermes's default 20,000-character context limit.
2. `config/<bot>.yaml`: copy the closest existing one, set `model.default`,
   add `mcp_servers` if it needs tools. Secrets go in as `${ENV_VAR}`.
3. `scripts/bootstrap.sh`: if the bot needs extra secrets, add a `case` line,
   and add a service to `compose.yaml`. Validate locally, then merge when
   authorized. Merging does not deploy.
4. When deployment is authorized, follow the deployment steps below with the
   bot's own Slack credentials. Confirm actual Slack delivery and integration
   reads. If it needs cron, see below.

## GitHub CI and deployment

The `CI` workflow runs on pull requests and every push to `main`. It validates
the fleet assets, tests the entrypoint and the deploy script with fake
credentials and isolated state, builds the actual Dockerfile, and checks that
Slack, MCP, and Anthropic dependencies import. It does not connect to Slack,
call a model, or deploy. No deploy credential belongs in GitHub Actions.

One script on the box, `scripts/autodeploy.sh`, swaps the deployed tree,
builds the image, and starts, restarts or stops bots. Two things drive it:

- **Autodeploy**, a systemd timer on the box, follows green `main` once it is
  enabled. Merging updates the bots that are already running.
- **`scripts/deploy.sh <bot>`**, run from a laptop, ships a commit and
  restarts one bot right away. Use it to start a bot for the first time, to
  start one again after `--stop`, or to deploy while autodeploy is off.

Neither one enables a bot. Only `TAIKAN_AGENT_ENABLED=true` in its env file
does, and only a manual deploy starts a stopped bot.

### What autodeploy does

Every 5 minutes the timer asks GitHub for the newest commit on `main` and that
commit's `CI` run. It acts only when the run is completed with `success` and
the commit is not the one already deployed. It does not look at older commits.
When it acts:

1. It downloads the commit's tarball and swaps it into
   `/srv/taikan-agents/repo`. A failed or incomplete download leaves the
   deployed tree untouched.
2. A change that touches only documentation (`docs/**`, `README.md` and other
   top-level `*.md` files) is recorded as deployed, with no rebuild and no
   restart. `souls/*.md` is not documentation, because it changes how a bot
   behaves.
3. Otherwise it builds `taikan-agents:latest` once and queues a restart for
   every running bot whose env file has `TAIKAN_AGENT_ENABLED=true`. A running
   bot that is no longer enabled is stopped. A disabled bot exits at boot and
   `unless-stopped` would restart it forever. A stopped bot stays stopped.
4. A queued bot restarts only when it is between turns. Hermes rewrites
   `/data/.hermes/gateway_state.json` whenever a turn starts or ends. When it
   reads `"gateway_state": "running"` with `active_agents` above 0, a Slack
   turn, cron job or API run is in flight. A missing or unreadable file counts
   as idle. A busy bot is checked again on every run. If it is still busy 60
   minutes after its restart was queued, the next run restarts it anyway.
   Hermes tells the user the turn was interrupted and resumes it on their next
   message. Change the limit with `AUTODEPLOY_MAX_DEFER_MINUTES=<minutes>` in
   `/srv/taikan-agents/autodeploy.env`. The idle check and the restart are a
   few seconds apart, so a message that arrives in that gap is interrupted the
   same way.
5. Once nothing is left to restart, the commit is recorded as deployed.

Only one deploy runs at a time. A timer run skips while another deploy holds
the lock, and a manual deploy waits for it. A failed run exits non-zero and
logs to journald, and the next run retries it. A failed build is rebuilt
rather than recorded. If `/srv/taikan-agents/env/eng.env` has
`SLACK_BOT_TOKEN` and `SLACK_HOME_CHANNEL`, every restart and the first
occurrence of each failure are posted to eng's home channel. Without them,
nothing is posted.

The timer runs `/srv/taikan-agents/autodeploy/autodeploy.sh`, which every
deploy replaces with that commit's `scripts/autodeploy.sh`. Changes to
`deploy/*.service` or `deploy/*.timer` take effect only after running
`scripts/deploy.sh --install-autodeploy` again.

### Set up autodeploy

1. Saar creates the token. Go to GitHub → Settings → Developer settings →
   Personal access tokens → Fine-grained tokens → Generate new token.
   - Resource owner: `desmotech`
   - Repository access: Only select repositories → `desmotech/taikan-agents`
   - Repository permissions: **Contents: Read-only**, **Actions: Read-only**.
     **Metadata: Read-only** is added automatically.
   - Expiration: the longest that `desmotech` allows. Put the renewal date in
     your calendar, because an expired token fails every run and posts one
     failure notice.

   If `desmotech` requires approval for fine-grained tokens, approve it under
   the organization's Settings → Personal access tokens → Pending requests.
2. From a checkout whose HEAD contains `scripts/autodeploy.sh` and `deploy/`,
   run `scripts/deploy.sh --install-autodeploy` and paste the token at the
   hidden prompt. The token travels only over ssh stdin, and an empty answer
   keeps the stored one. This installs the runner and both units and leaves
   the timer **off**. Run it again to rotate the token or refresh the units.
3. Enable the timer only after `main` contains the Hetzner deployment (this
   script, `compose.yaml` and `deploy/`). Until then `main` still holds the
   Railway setup, and enabling the timer would deploy it:

   ```sh
   ssh taikan-agents systemctl enable --now taikan-agents-autodeploy.timer
   ```

   `scripts/deploy.sh --install-autodeploy --enable` does the same and also
   refuses when no token is stored.

### Pause autodeploy

```sh
ssh taikan-agents systemctl disable --now taikan-agents-autodeploy.timer   # pause
ssh taikan-agents systemctl enable --now taikan-agents-autodeploy.timer    # resume
```

A run that has already started finishes. While autodeploy is paused, deploy
by hand. Restarts that were queued before the pause stay queued until the
timer runs again.

### See what is deployed

`scripts/deploy.sh --status` prints:

- the deployed commit
- the staged commit, which is in `repo/` and has a built image
- bots waiting for an idle restart, and how long they have waited
- the last failure
- the timer state
- each container's state and its `GIT_COMMIT_SHA`

To see the run history and the next run:

```sh
ssh taikan-agents journalctl -u taikan-agents-autodeploy -n 50 --no-pager
ssh taikan-agents systemctl list-timers taikan-agents-autodeploy.timer
```

### Deploy a bot by hand

1. `scripts/bootstrap.sh <bot>` prompts for its secrets (hidden; empty keeps
   the current value) and merges them into `/srv/taikan-agents/env/<bot>.env`
   over ssh stdin. A new file starts with `TAIKAN_AGENT_ENABLED=false`.
   Non-secret settings live in `compose.yaml`.
2. After the [cost-control prerequisites](COST-CONTROLS.md), enable it:
   `ssh taikan-agents`, edit that file to `TAIKAN_AGENT_ENABLED=true`.
3. Merge the change to `main` and wait for a green `CI` run on that commit.
4. From a clean checkout at that commit, run `scripts/deploy.sh <bot>`. It
   refuses a dirty tree, a HEAD not on `origin/main`, or a SHA whose `CI` run
   is not `success` (checked with `gh`). It ships `git archive` of HEAD over
   ssh and runs that commit's `scripts/autodeploy.sh deploy` on the box. That
   swaps in the tree, builds, and restarts `<bot>` immediately, even
   mid-turn, if its env file enables it. Otherwise it builds only and keeps
   the bot stopped. Other running, enabled bots restart once idle under the
   rules above.
5. Inspect the boot with `scripts/logs.sh <bot> -n 100` and, for eng, perform
   [the activation checks](ENG.md#activation-checks).

`scripts/deploy.sh <bot> --restart` restarts the container without shipping or
rebuilding. `--stop` stops it. A stopped bot stays stopped across reboots and
autodeploys until the next `scripts/deploy.sh <bot>`.

Run the fast checks locally with Python 3.11 or newer. The deploy-script tests
run on Linux only and are skipped elsewhere:

```sh
python -m pip install -r requirements-ci.txt
python scripts/validate.py
python -m unittest discover -s tests -v
```

## Change a soul and ship it

Edit `souls/<bot>.md`, merge, and wait for green CI. With autodeploy on, the
bot restarts on the new soul at its next idle moment, within about 5 minutes
of green CI. Otherwise run `scripts/deploy.sh <bot>`.
The entrypoint copies the new file over `SOUL.md` on boot. Confirm with
`scripts/logs.sh <bot> -n 50` and look for `Installed SOUL.md and config.yaml`.
Same for `config/<bot>.yaml`. No `hermes` command is needed.

## Shell into a bot

```sh
ssh taikan-agents
cd /srv/taikan-agents/repo && docker compose exec <bot> bash
```

The shell is root with the real Anthropic key in its environment, while the
gateway runs as the unprivileged `hermes` user. Run Hermes commands as that
user and without the key, so files they write stay readable to the gateway:

```sh
runuser -u hermes -- env -u ANTHROPIC_API_KEY hermes <cmd>
```

The short `hermes <cmd>` form in this runbook also works; anything it writes as
root is handed back to `hermes` on the next boot, so restart the bot if the
gateway must see it immediately. One-off commands from the box:
`docker compose exec <bot> hermes <cmd>` in `/srv/taikan-agents/repo`.

## Cron jobs (registered once per bot, stored in its /data)

Hermes has no declarative cron files. Register from the bot's shell, once. They
persist in `/data/.hermes/cron/jobs.json` across deploys. `--deliver slack`
sends to `SLACK_HOME_CHANNEL`. Times are in the bot's `timezone`
(`Asia/Jerusalem`).

Inspect `hermes cron list` first. If eng's morning digest already exists,
update its prompt and delivery using the installed `hermes cron edit --help`;
do not create a second job. The command below is for a missing job only.

```
# eng: morning digest 07:30 (in eng's shell)
hermes cron create "30 7 * * *" \
  "Morning digest per SOUL.md: unresolved incidents, new regressions, failed deploys or CI, performance changes, and decisions waiting on Saar. Read connected sources for the last 24h, link FIT issues, and report coverage gaps. Say Quiet night only after successful checks with no actionable findings." \
  --name "morning-digest" --deliver slack

# ops: daily watchdog 08:00, silence is a pass (in ops' shell)
hermes cron create "0 8 * * *" \
  "Run the daily checks from your soul: GitHub Actions minutes, Sentry quota, Railway usage, last night's Postgres backup in R2 (exists, under 26h old, non-zero, size vs previous). If every check passes reply exactly: [SILENT]. Otherwise report only the crossed thresholds." \
  --name "daily-watchdog" --deliver slack

# scout: weekly report, Sunday 09:00 (in scout's shell)
hermes cron create "0 9 * * 0" \
  "Weekly market report: pricing and feature changes at Arbox, Boostaff, TrueCoach since last week, and up to five Israeli fitness industry news items. Diff against your memory. If nothing changed say so in one line." \
  --name "weekly-report" --deliver slack
```

### Release status monitor

Deploy with `scripts/bootstrap.sh release`. The only non-common variables are
`TAIKAN_RELEASE_API_URL` and an opaque `TAIKAN_RELEASE_ASSISTANT_TOKEN` minted
by the backend with read/preflight/nudge scope and an organization allowlist.
Do not copy credentials from any other bot into this service; the entrypoint
refuses Expo, store, signing, GitHub, database, and infrastructure credentials.

Register a read-only monitor if desired:

```
hermes cron create "*/15 * * * *" \
  "Monitor branded-app releases using release-client.py list. Report only status changes and actionable owner-safe blockers. Never execute an operation. If nothing changed reply exactly: [SILENT]." \
  --name "release-status-monitor" --deliver slack
```

Slack can never grant store-review or public-release approval. The bot may
only nudge an already-approved internal-upload operation after an explicit
human request; the backend rechecks the stored approval and dispatches the
protected workflow. Store review and public release remain manual console
actions recorded by an administrator.

### Mobile release operator

Deploy with `scripts/bootstrap.sh mobile`. It requires exactly these
variables beyond the common ones; the entrypoint refuses to start without them
and refuses Expo, signing, general GitHub, and infrastructure credentials:

| Variable | Source and scope |
|---|---|
| `TAIKAN_MOBILE_GITHUB_TOKEN` | Fine-grained PAT, `desmotech/taikan-mobile` only, **Actions: read and write** |
| `TAIKAN_MOBILE_ASC_KEY_ID`, `TAIKAN_MOBILE_ASC_ISSUER_ID` | App Store Connect → Users and Access → Integrations → Team Keys; role **App Manager** (needed to submit for review) |
| `TAIKAN_MOBILE_ASC_KEY_P8_BASE64` | That key's `.p8`, one line: `base64 -i AuthKey_XXXX.p8 \| tr -d '\n'` |
| `TAIKAN_MOBILE_PLAY_SERVICE_ACCOUNT_JSON_BASE64` | Dedicated GCP service account JSON, one line base64. Invite it in Play Console → Users and permissions with access to `fit.taikan.app` only: **Release to production** and **Release apps to testing tracks** |

Use dedicated keys, not the ones EAS Submit holds, so they can be revoked
independently. The agent has a terminal, so it can read these values; the
client allowlist and soul limit what it does with them, not what it could do.
An App Manager team key can act on every app in the team.

`scripts/mobile-client.py` is the bot's only release path:

- `build` and `ota` dispatch taikan-mobile's `eas-build.yml` (production
  profile, auto-submit) and `eas-update.yml` (production or preview branch with
  the matching environment), always from `main`, and refuse while a dispatched
  run of the same workflow is queued or running. A green build run means the
  build is queued on EAS; completion and store upload are visible only in the
  Expo dashboard and then in `store-status`.
- `store-status`, `ios-release`, and `android-release` run the lanes in
  `fastlane/Fastfile` (fastlane pinned in the Dockerfile). `ios-release`
  creates or reuses the App Store version, attaches a `VALID` build, sets
  What's New for every existing localization, and submits for review with
  automatic release to all users on approval; it refuses when another version
  is editable, attached to an unsent submission, in review, or pending release,
  and deliver removes any App Review attachments on the version.
  `android-release` promotes an internal-track release to production at 100%
  and refuses codes already in production. When Play requires a production
  change to be sent for review manually, the lane fails without committing;
  finish that promotion in Play Console.

The bot confirms every action in Slack before running it. Cancelling a review
submission, halting a rollout, and editing listings stay manual console
actions. Play release notes are not set; EAS uploads none. EAS submits Android
builds to the internal track as drafts, so they reach production without
internal-tester exposure.

Manage, in the bot's shell: `hermes cron list|pause <id>|resume <id>|run <id>|remove <id>`.

## Logs and a stuck gateway

- Stream: `scripts/logs.sh eng`. Last 200 lines: `scripts/logs.sh eng -n 200`.
  Build output prints during `scripts/deploy.sh`; autodeploy's goes to
  `journalctl -u taikan-agents-autodeploy`.
- Hermes' own logs are in its `/data`:
  `ssh taikan-agents tail -n 100 /srv/taikan-agents/data/eng/.hermes/logs/gateway.log`
  (secrets are redacted there by Hermes).
- What eng did in a turn — each model call with tokens and cost, each tool
  call with arguments and result, and failures — is in Sentry → Explore →
  Agents (project `taikan-agents`, agent `eng`), grouped by Slack conversation.
  It needs `SENTRY_DSN` in `env/eng.env`; see
  [ENG.md](ENG.md#sentry-agent-monitoring). With the database gateway on, the
  supervisor logs `[db-gateway] Sentry monitoring on` (or `off: <reason>`) at
  boot; Hermes logs `Sentry agent monitoring disabled: <error>` if the SDK
  cannot start.
- Stuck (no replies, no errors): `scripts/deploy.sh eng --restart`. Restarts
  the container without rebuilding. `/data` is untouched.
- Still stuck: `hermes doctor` in eng's shell, then
  `scripts/deploy.sh eng` for a full rebuild from the latest commit.
- Bot ignores you: check `SLACK_ALLOWED_USERS` against your Slack member ID
  and follow [ENG.md](ENG.md). Read only the needed line of the env file;
  `cat` of the whole file exposes every secret. Inspect pending pairing
  requests with `hermes pairing list`; approve only the verified owner.
- Eng stopped mid-task with a summary instead of a result: it reached the
  40-call checkpoint for that Slack message. Nothing failed and nothing was
  disabled — read the summary and reply `continue` in the same thread. Other
  agents reach their own checkpoint at 12 calls.

### Startup warnings and deployment notifications

- `Early reject of unauthorized user U...`: incoming Slack events work, but
  that member ID is not allowed. Set `SLACK_ALLOWED_USERS` to the owner's raw
  member ID (comma-separated IDs for multiple authorized owners), with no
  quotes, mentions, display names, or channel IDs. Keep allow-all disabled.
- `Gateway shutting down` is the old container's notification during a
  deploy or restart. Check the newest container's logs before concluding the
  replacement failed.
- Sentry MCP parks until its first OAuth login. Follow
  [ENG.md](ENG.md#integrations); a REST API token is not a substitute for
  Sentry MCP OAuth.
- SQLite's WAL-reset warning means Hermes selected `journal_mode=DELETE` to
  avoid the affected WAL path. It is not a startup failure. Fix the linked
  SQLite runtime in a tested image rebuild (3.51.3+ or a documented fixed
  backport); do not force WAL or run `hermes update` inside this pinned image.
  See [SQLite's advisory](https://sqlite.org/wal.html#walresetbug).
- Slack's missing `mpim:history` / `message.mpim` warning affects group DMs.
  One-to-one DMs and channels do not require group-DM access. If group DMs are
  needed, add `mpim:history` and `mpim:read`, subscribe to `message.mpim`, and
  reinstall the app. The `client` / `token` Bolt warning is nonfatal.

## Inspect a bot's /data

In eng's shell:

```
ls -la /data/.hermes
cat /data/.hermes/SOUL.md        # should match souls/eng.md
cat /data/.hermes/memories/MEMORY.md
hermes cron list
hermes status
```
On the box the same files are under `/srv/taikan-agents/data/eng`.
`hermes backup --quick` snapshots config, state.db, `.env`, auth and cron jobs
into `/data/.hermes/backups/`.

## Production database audit log

Every call to eng's read-only database tools (`prod`: `db_query`,
`db_explain`, `db_schema`, `db_activity`), including refused and failed ones,
appends one JSON line before its result reaches the agent: `ts` (UTC), `tool`,
`sql` (the table name for `db_schema`), `limit`, `rows`, `bytes`, `truncated`,
`duration_ms`, `error`. If the line cannot be written, the result is withheld.

Files are per UTC month, `queries-YYYY-MM.jsonl`; the newest 12 are kept. The
directory is root-only (0700, files 0600) and is never handed to the `hermes`
user, so eng can neither read nor edit it. On the box, as root (the box has
`python3`, not `jq`):

```sh
cd /srv/taikan-agents/data/eng/db-audit
tail -n 20 "queries-$(date -u +%Y-%m).jsonl"
# Failures only:
python3 -c 'import json,sys; [print(r["ts"], r["tool"], r["error"]) for l in sys.stdin for r in [json.loads(l)] if r["error"]]' < "queries-$(date -u +%Y-%m).jsonl"
```

To revoke the tool, remove `TAIKAN_DB_READONLY_URL` from `env/eng.env` and
redeploy eng, or disable the role as in the Taikan repository's
`docs/runbooks/agent-db-access.md`.

## Upgrading Hermes

Never run `hermes update` in a bot. It git-pulls `main` into the image, which
is thrown away on the next deploy and is not what Git says you run. Instead:

1. Pick a tag from https://github.com/NousResearch/hermes-agent/releases.
2. Update the Dockerfile's `HERMES_GIT_REF` default, `scripts/bootstrap.sh`, and
   `.env.example` together. Update the verified commit assertion in Dockerfile
   and scripts/validate.py, then pass scripts/verify_runtime.py in the image.
   Merge after approval and wait for CI to build the new runtime. Autodeploy
   then ships it, or run `scripts/deploy.sh <bot>`.
3. After it boots, in the bot's shell: `hermes config check`, and if it
   reports new options, `hermes config migrate`.
   Note: `config.yaml` is overwritten from Git on the next boot, so copy any
   change migrate makes into `config/eng.yaml` and push it.

## Cost per service, and stopping one

There is no local dollar limit. The Anthropic workspace spending limit on the
fleet's dedicated key is the only cap; verify it before reactivation. The
local guard records what each completed call cost, for visibility only — see
[COST-CONTROLS.md](COST-CONTROLS.md#reading-recorded-spend) for the sqlite
record and the per-day query. Each call also logs one line:

```
[cost-guard] usd=<this call> today_usd=<UTC day total> model=<model id>
```

Reconcile those totals against the Console's own usage rather than trusting
either alone. The Hetzner server and other paid services are separate.

To stop a bot: `scripts/deploy.sh <bot> --stop`. It stays stopped across
reboots and autodeploys until the next `scripts/deploy.sh <bot>`. Also set
`TAIKAN_AGENT_ENABLED=false` in its env file so a later deploy builds without
starting it. Revoke the agent's dedicated provider key if spend is still at
risk.

Keep `/srv/taikan-agents/data/<bot>`: it holds evidence, memory, OAuth state
and the recorded usage history. Deleting the usage record loses history and
nothing else; it never blocked a call.
