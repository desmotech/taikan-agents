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
  supervisor. The large servers advertise only an allowlisted subset of their
  tools ([tool allowlists](#tool-allowlists)).
- A one-hour prompt cache and only the built-in toolsets eng's work uses
  ([prompt cache](#prompt-cache), [built-in tools](#built-in-tools)).
- Sentry Agent Monitoring of eng itself: every turn, model call and tool call
  is traced to Sentry when `SENTRY_DSN` is set
  ([Sentry agent monitoring](#sentry-agent-monitoring)).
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
and the affected repository's rules. Eng's GitHub token may open and merge pull
requests on `desmotech/taikan`; the GitHub tool allowlist exposes branch, file,
PR, review and merge tools for that (see [tool allowlists](#tool-allowlists)).
A merge to `desmotech/taikan-agents` main autodeploys eng itself, so the token
must be read-only on that repository, or its `main` must require an approving
review that eng cannot give. A repo checkout and its build/test dependencies
must be available before the agent can claim it can implement or test a fix.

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
| GitHub | `GITHUB_TOKEN`: a fine-grained token that can read code and Actions and open and merge pull requests on `desmotech/taikan` (contents, pull requests and issues read/write, Actions read). On `desmotech/taikan-agents` give it read-only access, or protect `main` with a required review: a merge there autodeploys eng. The MCP sends it as a header. Hermes strips it from terminal commands, so on boot the entrypoint stores it in `~/.config/gh/hosts.yml` (0600) and points git's `https://github.com` credential helper at `gh`; `gh` and `git` then work from the terminal (CI runs and logs: `gh run`, since the GitHub MCP's default toolsets carry no Actions tools). Removing the variable deletes the stored copy on the next boot. Verify the target repo and one CI run. |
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

## Sentry agent monitoring

Eng traces its own work to the Sentry project `taikan/taikan-agents` through a
plugin shipped in this repository (`plugins/observability/sentry`, installed
into the image as a bundled Hermes plugin and enabled by `plugins.enabled` in
[the config](../config/eng.yaml)). It is inert unless `SENTRY_DSN` is set in
`/srv/taikan-agents/env/eng.env` (write it with `scripts/bootstrap.sh eng`).
The DSN is not a secret in the usual sense, but keep it out of Git. Only eng
may carry it: the release and mobile bots refuse every `SENTRY_*` variable.

Where to look: Sentry → Explore → Agents (the agent is named `eng`), and its
Conversations tab. Each Slack conversation is one Hermes session and so one
Conversation; each message Saar sends is one trace:

- `invoke_agent eng`: the turn. Saar's message, the final reply, the Slack
  member ID as the user, and an error status when the turn failed.
- `chat <model>`: one per model request. Requested and responding model,
  token usage including cache reads and writes (Sentry derives cost from it),
  finish reason, the assistant's text, reasoning and tool calls, and the newest
  input messages up to about 60,000 characters. The system prompt is recorded
  on the first request of each turn only. Provider errors (overload, refusals
  by the cost guard) end the span with an error status and type.
- `execute_tool <tool>`: one per tool call, with its arguments and result
  (each clipped to 16,000 characters) and an error status when the tool failed.

This is full content capture: prompts, replies, code, query results and
anything a tool returned reach Sentry unmasked, at a 100% sample rate.
Release is the deployed commit, environment `production`, server name `eng`.
Sentry's automatic integrations are off in eng: its Anthropic integration
would report every model call a second time, and the HTTP ones would add trace
headers to every request to Slack and the MCP servers. Stack-frame variables
are never sent.

The production database gateway (`prod`) reports to the same project from the
supervisor: one `tools/call db_query` (and so on) span per call with its
arguments and result, marked failed with the Postgres error class or the
gateway's refusal, plus any unexpected exception. Everything it sends is
scrubbed of the database URL, its password and the gateway token. These spans
are separate traces: Hermes's MCP client sends no trace headers, so a gateway
call is found by time and tool name next to the turn's `execute_tool
mcp__prod__…` span, not nested under it.

Without `SENTRY_DSN`, or if the SDK fails to start, eng and the gateway run
unchanged. The plugin's hooks never raise and never block a turn.

## Prompt cache

Eng caches its prompt prefix for an hour instead of Hermes's default five
minutes (`prompt_caching.cache_ttl: "1h"` in [the config](../config/eng.yaml)).
Hermes then marks every cache breakpoint of an Opus request (the static system
prefix, the whole system prompt and the latest message; the tools array is
part of the cached prefix) `{"type": "ephemeral", "ttl": "1h"}`. The 1-hour
lifetime needs no beta header
([Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#1-hour-cache-duration)),
and the cost guard forwards the markers unchanged.

On Opus 5 a 1-hour cache write costs $10 per million tokens instead of $6.25,
and a read $0.50. The fixed prefix (system prompt plus tool definitions) is
about 18,600 tokens, so the first message of an hour pays about $0.19 to write
it and each further message within the hour about $0.01 to read it, instead of
writing it again. Every call's new tokens are also written at the 1-hour
rate. For a typical four-call message, one alone in its hour costs about
$0.30 instead of $0.21 on the 5-minute cache, a second within the hour about
breaks even, and each later one saves about $0.08. Follow-ups in the same
thread also keep their history cached. Auxiliary Haiku calls are not cached.

Sentry's cost figures cannot tell the lifetimes apart: the `chat` spans carry
one cache-write count, which Sentry prices as 5-minute writes. Compare 1-hour
writes against the cost guard's ledger, which prices each lifetime from the
provider's usage split.

To go back, set `cache_ttl: "5m"` (or remove the key) and deploy; `off`
disables caching entirely.

## Built-in tools

Every built-in tool schema, and the Hermes prompt guidance that comes with
some toolsets, is sent with every model call. Eng keeps only what its work
uses; `agent.disabled_toolsets` in [the config](../config/eng.yaml) removes
the rest.

| Toolset | Tools | Eng | Why |
| --- | --- | --- | --- |
| `terminal`, `file` | `terminal`, `process`, `read_file`, `write_file`, `patch`, `search_files` | Kept | Code, checkouts, tests, `gh`, `git`. |
| `memory`, `todo`, `session_search` | `memory`, `todo`, `session_search` | Kept | Task continuity, planning within a task, recalling earlier conversations. |
| `web` | `web_search`, `web_extract` | Kept | Vendor status pages, changelogs and library documentation during an incident. |
| `vision` | `vision_analyze` | Kept | Hermes hands Slack images to Opus 5 as text descriptions; this is how eng looks closer at a screenshot. |
| `browser` | `browser_*` | Not disabled | Disabling it also removes `web_search`. Its own tools stay hidden while the `agent-browser` CLI is not installed. |
| `skills` | `skills_list`, `skill_view`, `skill_manage` | Disabled | Eng must not create or maintain skills. Removing the toolset also removes the 7,700-character skills index and Hermes's instructions to create and patch skills from every call. |
| `code_execution` | `execute_code` | Disabled | Duplicates the terminal; programmatic tool fan-out works against eng's bounded-evidence rules. |
| `clarify` | `clarify` | Disabled | Eng asks in its reply and ends the turn, which is how it waits for Saar. |
| `delegation`, `cronjob` | `delegate_task`, `cronjob` | Disabled | Required off for every agent ([cost controls](COST-CONTROLS.md)). |
| `computer_use`, `image_gen`, `tts`, `kanban` | | Disabled | No engineering use; hidden today only because their requirements are missing. |

Measured offline from the request Hermes sends for eng's first Slack message
(eng's skills, memory and MCP schema cache, fake provider): the system prompt
went from 31,737 to 17,137 characters (soul 15,549 to 11,201; Hermes's own
sections 16,188 to 5,936), the built-in tool definitions from 29,287 to 21,723,
and the MCP bridge (below) from 11,461 to 11,164.

To re-enable a toolset, remove it from `agent.disabled_toolsets` and deploy;
the runtime check in `scripts/verify_runtime.py` (`--prompt-cache`) lists the
tools that must stay absent and needs the same change.

## Tool allowlists

Hermes's `tool_search` defers every MCP tool: the model sees three bridge
tools (`tool_search`, `tool_describe`, `tool_call`) whose description lists
each allowlisted tool by name with a short description, and a full schema
enters the context only when eng asks for it. Unfiltered, eng registered 268
MCP tools (112,621 bytes of schemas); with the allowlists in
[the config](../config/eng.yaml) it registers 104, and the bridge with its
listing is about 11,200 characters per call. The allowlists keep that listing
short and the write surface reviewed.

| Server | Advertised | Kept |
| --- | --- | --- |
| Sentry | 81 → 28 | Issues, events, traces, spans, logs, metrics, profiles, releases, search, `get_sentry_resource`, and `update_issue` (status, assignment). No monitors, alerts, dashboards, project or DSN management, Seer, docs. |
| Linear | 66 → 18 | Issue search, read, create and update (`save_issue`), comments, projects, milestones, cycles, labels and statuses, users and teams, `extract_images`. No documents, releases, labels or project writes, sharing. |
| GitHub | 50 → 31 | Repository, file, commit, branch, tag, release, issue and PR reads and search; `create_branch`, `create_or_update_file`, `push_files`, `create_pull_request`, `update_pull_request`, `update_pull_request_branch`, `merge_pull_request`, PR reviews and comments. No repository creation, forks, file deletion, issue writes. |
| Render | 56 → 16 | Workspaces, services, deploys, events, logs, metrics, Postgres and Key Value details. Nothing that creates, changes, suspends, deploys or runs; no `list_environment_variables` (it returns secret values) or `query_render_postgres`. |
| prod | 8 → 4 | The four `db_*` tools; the gateway's empty resource and prompt catalogs are dropped. |
| PostHog, Taikan | unchanged | 5 and 2 tools. |

To change a list, edit `mcp_servers.<server>.tools.include` in
[config/eng.yaml](../config/eng.yaml) with the server's exact tool names
(without the `mcp__<server>__` prefix) and deploy. After the deploy, eng's log
line `MCP server '<name>' (HTTP): registered N tool(s): …` lists what is
advertised; a misspelt name is silently absent from it, so compare the count
with the list. To see everything a server offers, read its documentation or
drop its `include` for one deploy. A tool a server adds later stays hidden
until listed. `resources: false` and `prompts: false` drop the generated
`list_resources`, `read_resource`, `list_prompts` and `get_prompt` tools for
that server.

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
