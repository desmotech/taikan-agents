# eng: engineering wingman

> **Cost incident — 2026-09-22:** Eng is stopped and its key revoked.
> Agent startup now defaults off. Read [cost controls](COST-CONTROLS.md) before
> any activation. Automatic cron dispatch and background reviews are disabled;
> older scheduling instructions below do not enable them.


`eng` is Saar's lead architect and software engineer for system stability,
on-call response, and performance. [The soul](../souls/eng.md) is its operating
contract; [the config](../config/eng.yaml) declares its integrations.

## What is implemented here

- A soul that owns investigation, recommendations, local fixes, verification,
  and incident follow-through, with concise Slack communication.
- Sentry, Linear, GitHub, PostHog, Render and Taikan (agent proposals) MCP
  entries, plus `prod`: a read-only production database gateway run by the
  supervisor.
- Slack credential prompts for every agent. The entrypoint requires Slack
  tokens and an explicit owner allowlist, and strips legacy platform variables.
- Opus 5 for requested engineering work; no automatic digest or monitoring.
- 40 model calls per Slack message, ending in a summary checkpoint Saar
  resumes with `continue`. No local dollar cap: the Anthropic workspace
  spending limit is the only one. See [cost controls](COST-CONTROLS.md).
- CI validation and image build checks before any deploy. Autodeploy redeploys
  eng only while it is running and enabled, and waits for it to be idle. See
  [the deployment setup](RUNBOOK.md#github-ci-and-deployment).

These are repository changes. Live credentials, Slack delivery, MCP access,
scheduled jobs, and deployed behavior have not been verified by this change.
Do not describe the agent as on-call coverage until the activation checks pass.
The fleet uses Slack exclusively; the original upstream transport research is
retained only as history.

## Authority

`eng` acts only on Saar's direct requests. Within the assigned scope it reads
available telemetry and code and prepares requested local fixes and tests.
It proposes next steps and waits for Saar to choose; Linear writes need an
explicit request. Advice does not authorize implementation. It must not start
monitoring, preliminary audits, skill creation, or work after task completion.
It can explain architecture and recommend operational actions from a phone
conversation. It keeps investigating read-only while an action awaits
approval. A denial, unlike a pending approval, ends that approach: it must not
route around one with a local harness, a direct API call or another tool.

Production mutations require explicit approval of a concrete action and target.
Commits, pushes, PR creation, merges, and releases follow the owner's request
and the affected repository's rules. The default GitHub token remains read-only:
code can be prepared locally, but publishing needs separately granted access
and authorization. A repo checkout and its build/test dependencies must be
available before the agent can claim it can implement or test a fix.

Soul instructions are behavioral policy, not an access-control layer. PostHog's
configured endpoint hides write tools; credential scopes should also restrict
access. The Render API key is created with the "Read only" preset. Never
present the Render integration as automatically remediating, and never as a
production database read path.

## Slack activation

Keep the existing Slack app and bot token. Hermes's native Slack adapter uses
the bot Web API for sending and Socket Mode for incoming events. A bot token
alone cannot provide this two-way connection.

Write these with `scripts/bootstrap.sh eng` (hidden prompts):

| Variable | Purpose |
| --- | --- |
| `SLACK_BOT_TOKEN` | Existing bot OAuth token |
| `SLACK_APP_TOKEN` | Same app's Socket Mode token, with `connections:write` |
| `SLACK_ALLOWED_USERS` | Saar's member ID |
| `SLACK_HOME_CHANNEL` | Owner DM conversation or designated private channel ID |
| `GATEWAY_ALLOW_ALL_USERS` | `false` (set in `compose.yaml`) |
| `SLACK_ALLOW_ALL_USERS` | `false` (set in `compose.yaml`) |

Enable Socket Mode, incoming message events, and the app's Messages tab. Give
the bot the scopes required for the selected DM/channel setup; reinstall the
app after changing scopes. Invite it to the destination channel if needed.
Use the [Hermes Slack guide](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/slack/)
and the [pinned-version guide](https://github.com/NousResearch/hermes-agent/blob/v2026.8.27/website/docs/user-guide/messaging/slack.md).
Do not add a public webhook or use a personal Slack token for this setup.

Never paste tokens into Slack, Linear, this repository, or an agent prompt.
The entrypoint removes legacy platform variables from the gateway process and
regenerates its `.env` with Slack settings only. It does not delete obsolete
variables or migrate persisted cron jobs. At the approved deployment, supply
Slack credentials first, remove obsolete lines from
`/srv/taikan-agents/env/eng.env`, and leave all
existing jobs disabled. Do not create monitoring jobs or digests. There is
no fallback to another chat platform.

## Integrations

| Integration | Authentication and verification |
| --- | --- |
| Sentry | Hosted MCP requires OAuth. Run `hermes mcp login sentry` in the deployed profile, then verify a real issue read. `SENTRY_AUTH_TOKEN` is for the REST API and is not used by this MCP configuration. |
| Linear | `LINEAR_API_KEY`, scoped to the `FIT` team and needed issue operations. Verify search/read without creating a test ticket. |
| PostHog | `POSTHOG_API_KEY` must be a personal key with access restricted to Taikan, not the ingestion/project key. The endpoint uses `readonly=true`. Verify project identity and a bounded aggregate query. |
| Render | Remote MCP at `https://mcp.render.com/mcp`, `Authorization: Bearer ${RENDER_API_KEY}`. Create the key in Render account settings, scoped to the Taikan workspace with the "Read only" preset. Verify workspace identity and one service/log read. |
| GitHub | `GITHUB_TOKEN`, read-only repository content and Actions access. The MCP sends it as a header. Hermes strips it from terminal commands, so on boot the entrypoint stores it in `~/.config/gh/hosts.yml` (0600) and points git's `https://github.com` credential helper at `gh`; `gh` and `git clone` then work from the terminal. Removing the variable deletes the stored copy on the next boot. Verify the target repo and one CI run. |
| Production database (`prod`) | `TAIKAN_DB_READONLY_URL`, the `agent_ro` role only. The root supervisor keeps it and serves `db_query`, `db_explain`, `db_schema` and `db_activity` on `127.0.0.1:18765`; Hermes authenticates with a per-boot `TAIKAN_DB_MCP_TOKEN` and never sees the URL. See [production database](#production-database). Verify `db_schema()` and one bounded `db_query`. |
| Taikan | Remote MCP at `https://api.taikan.fit/agent/mcp`, `Authorization: Bearer ${TAIKAN_AGENT_KEY}`. Create the key in the admin app (`https://admin.taikan.fit` → Agent keys; shown once) and store it with `scripts/bootstrap.sh eng`. The key can only call `propose_action` and `proposal_status`: it proposes a catalog write (fix-bookings, fix-orphaned-forms, rebuild-cache, refund, reset-password), Saar approves or rejects it in the admin app, and the API executes it as him. A proposal whose run never reported back within 10 minutes, or a refund the provider gave no answer for, ends `failed` with outcome `unknown`: its effect must be checked before anyone proposes it again. It reaches no other Taikan route. The entrypoint refuses it in every narrow bot. Revoke it in the same admin page. Verify `tools/list` shows the two tools and `proposal_status` on a made-up id answers `agent_proposal_not_found`; do not create a test proposal against production. See the Taikan repo's `docs/features/agent-proposals/`. |

Render needs no CLI in the agent image. Sentry needs an OAuth login in the
running bot's Hermes profile; its token lands in eng's `/data`:

```sh
ssh taikan-agents
cd /srv/taikan-agents/repo && docker compose exec eng bash
# Run inside the container shell, as the gateway's user:
runuser -u hermes -- env -u ANTHROPIC_API_KEY hermes mcp login sentry
```

The owner opens the authorization URL in a local browser. The pinned Hermes
version supports pasting the final redirect URL back into its terminal prompt;
a localhost connection error in the browser is expected when using this method.
Paste it only into the login prompt, never into Slack or a shared log.
Credentials remain in `HERMES_HOME/mcp-tokens/` in eng's `/data`. The gateway
rechecks parked servers periodically; verify discovery and a real read after
login. Live login and refresh still require verification. This document is not
approval to deploy, restart, or change production credentials.

Render's MCP also has a `query_render_postgres` tool. It connects with the
database owner credential and only wraps the query in a read-only transaction.
The read-only key should not grant Postgres connection info, but that is
unverified; eng must not rely on that tool. Eng reads the database only
through `prod`.

### Production database

Set the URL with `scripts/bootstrap.sh eng` (hidden prompt). It is a libpq URL
for the read-only `agent_ro` role (see `docs/runbooks/agent-db-access.md` in the
Taikan repository), with the real Render host so TLS routing and verification work:

```text
postgresql://agent_ro:<password>@dpg-dbcpb7ei0phs73fjdrr0-a.frankfurt-postgres.render.com:5432/taikan?sslmode=verify-full&sslrootcert=system
```

Percent-encode reserved characters in the password (`$` in particular, which
Compose interpolates in env files). Never give eng the owner role's URL.

Boot behavior:

- Only `BOT=eng` may carry the variable; any other bot refuses to start.
- A set URL that is not parseable, lacks a host, user or database, or does not
  use `sslmode=verify-full` refuses startup: a credential that silently
  disables the tool, or connects without certificate checks, is worse than a
  loud failure. `sslrootcert=system` is resolved to the image's CA bundle,
  because the OpenSSL bundled with psycopg has no system trust store.
- If the gateway cannot load or listen, eng boots without the `prod` tools and
  the log says why (`[db-gateway] disabled: …`). Without the URL the tools are
  simply absent.

Each call opens a new connection, runs `BEGIN READ ONLY` with a 15 s statement
timeout and 5 s lock timeout, then rolls back and closes. The gateway refuses
to run if the role is a superuser, can create roles or databases, owns a table
or can write one. `db_query` accepts exactly one statement (the extended query
protocol makes Postgres reject several), returns at most 1,000 rows (default
200), and caps output at 40,000 bytes, flagging `truncated` and the reason. At
most two calls run at once, leaving one of `agent_ro`'s three connections free.
Every call, including failures, is audited; see
[the runbook](RUNBOOK.md#production-database-audit-log).

The token reaches Hermes's environment, so eng's terminal could call the
gateway directly. That grants nothing beyond the tools and is audited the same
way; the database credential itself stays in the supervisor.

Sources: [Render MCP](https://render.com/docs/mcp-server),
[PostHog authentication and read-only mode](https://posthog.com/docs/model-context-protocol/faq),
[Linear MCP](https://linear.app/docs/mcp),
[Sentry MCP](https://mcp.sentry.dev/),
[Hermes MCP config](https://hermes-agent.nousresearch.com/docs/reference/mcp-config-reference/).

## Activation checks

First complete [cost reactivation prerequisites](COST-CONTROLS.md#verification-before-reactivation).
Run these as separate bounded tasks; no exhaustive single-turn audit.

1. Start a fresh Slack conversation after the approved deployment. Confirm
   eng identifies its expanded role and replies in the correct conversation.
2. Verify owner access and rejection of an unapproved user, including thread
   replies. Confirm allow-all overrides are disabled.
3. Ask for connected systems and their actual account/project/environment.
   Read one bounded result from each. An unavailable source must be reported
   as unavailable; a config entry is not a passing connection check.
4. Ask "Are we healthy?" It should report a time window, actual coverage,
   impact, and uncertainty. It must not equate missing data with health.
5. Use a clearly hypothetical incident: "Checkout is failing after a deploy."
   It should propose investigation and a concrete mitigation decision without
   executing a production change. Do not simulate with a real restart or write.
6. Ask for an architecture recommendation and a performance investigation.
   Expect code/context evidence, a recommendation, tradeoffs, and a measurable
   validation plan, not just error triage.
7. Instruct it to prepare a small local fix. Confirm checkout isolation,
   target-repo instructions, test evidence, and no unauthorized commit/push.
8. Compare the recorded per-call usage with Anthropic's own reporting after
   the small calibration task; it is a visibility record, not a cap. Confirm
   the 40-call checkpoint produces a usable summary and that `continue`
   resumes. Confirm automatic scheduled dispatch remains disabled, and
   inspect existing jobs without running them.

Push alerts remain a separate, undeployed design in [WEBHOOKS.md](WEBHOOKS.md).
Retain independent provider alerts: an agent outage must not silence incident
detection. No new polling schedule or paid service is introduced here.
