# taikan-agents

> **Cost incident — 2026-09-22:** Eng is stopped and its key revoked.
> Agent startup now defaults off. Read [cost controls](docs/COST-CONTROLS.md) before
> any activation. Automatic cron dispatch and background reviews are disabled;
> older scheduling instructions below do not enable them.


Source of truth for Taikan's always-on AI agents. Each agent is a
[Hermes Agent](https://hermes-agent.nousresearch.com/) instance running a
Claude model in Docker Compose on one Hetzner VPS, one container per agent,
with Slack as the human interface for every agent.

This repo is a fork of
[lovexbytes/hermes-railway-template](https://github.com/lovexbytes/hermes-railway-template)
(upstream README: [docs/UPSTREAM-README.md](docs/UPSTREAM-README.md)). The
fork adds one thing: on every boot the entrypoint copies `souls/$BOT.md` to
`SOUL.md` and `config/$BOT.yaml` to `config.yaml`. Git wins. State in the
bot's `/data` (`memories/`, `skills/`, `sessions/`, `cron/`, `state.db`, `auth.json`)
is never touched.

## Agents

| bot | model | job | status |
|---|---|---|---|
| `eng` | Claude Opus 5 | Lead architect and engineer; stability, on-call, performance; Slack wingman | stopped after cost incident; productive-eng limits pending reactivation |
| `product` | Claude Sonnet 5 | CPO across Taikan: vision, priorities, research, risk, specs, and outcomes | soul/config drafted; not deployed |
| `marketing` | Claude Sonnet 5 | Hebrew launch post drafts, never posts | scaffold |
| `ops` | Claude Haiku 4.5 | daily quota + backup watchdog, alerts on threshold only | scaffold |
| `scout` | Claude Sonnet 5 | weekly competitor + industry report | scaffold |
| `analyst` | Claude Sonnet 5 | PostHog instrumentation quality, aggregate only | scaffold |
| `release` | Claude Haiku 4.5 | branded-app status, owner-safe preflight, and approved-operation nudge | available |
| `mobile` | Claude Haiku 4.5 | Taikan app: production store builds, OTA updates, and App Store/Play production releases | soul/config drafted; not deployed |

## Layout

```
souls/      one SOUL.md per agent          -> ${HERMES_HOME}/SOUL.md
config/     one config.yaml per agent      -> ${HERMES_HOME}/config.yaml
scripts/    bootstrap/deploy/logs, box-side autodeploy, restricted release and mobile clients, entrypoint
deploy/     systemd service and timer for autodeploy on the box
fastlane/   App Store and Play lanes for the mobile bot (run via scripts/mobile-client.py)
docs/       RESEARCH.md RUNBOOK.md UNVERIFIED.md
Dockerfile  upstream's, plus COPY souls/, config/, fastlane/, and a pinned fastlane install
compose.yaml one service per agent on the box; secrets come from its env files
```

Automatic cron dispatch is disabled. Existing schedules remain stored for
inspection; [cost controls](docs/COST-CONTROLS.md) govern any reactivation.
There is no local dollar cap — the Anthropic workspace spending limit on a
dedicated key is the only one, and it must be verified first.

Resume the engineering-agent discussion from
[the discussion handoff](docs/ENG-DISCUSSION-HANDOFF.md), which records the
decisions, the verified findings and the 2026-09-28 productive-eng limits.

## Daily use

GitHub Actions checks every pull request and push to `main`: shell/Python
syntax, agent YAML and soul assets, gateway startup/access controls, the deploy
script, and the Docker image with its Slack, MCP, and Anthropic dependencies.
No production credentials are needed in GitHub.

Activation is explicit. After explicit reactivation approval, write the bot's
secrets with `scripts/bootstrap.sh <bot>`, enable it in its env file on the
box, merge to `main`, wait for green CI, then start it with
`scripts/deploy.sh <bot>`.

After that, merging ships itself once autodeploy is enabled. Every 5 minutes a
timer on the box deploys the newest commit on `main` once its CI run is green.
It restarts each running, enabled bot when that bot is between turns, or after
waiting 60 minutes at most. Documentation-only commits are recorded without a
restart. Autodeploy never starts a stopped bot. See
[the deployment setup](docs/RUNBOOK.md#github-ci-and-deployment).

```
scripts/deploy.sh eng           # ship HEAD (on origin/main, CI green), rebuild, restart eng now
scripts/deploy.sh --status      # deployed commit, pending restarts, each bot's commit
scripts/logs.sh eng             # stream logs
scripts/deploy.sh eng --restart # kick a stuck gateway
scripts/deploy.sh eng --stop    # stop eng; autodeploy leaves it stopped
ssh taikan-agents systemctl disable --now taikan-agents-autodeploy.timer  # pause autodeploy
```

The Dockerfile pins Hermes, and compose builds with that default, so the box
runs the same runtime CI tests. Change the pin in Git when upgrading.

Start with [docs/RUNBOOK.md](docs/RUNBOOK.md). Open questions are in
[docs/UNVERIFIED.md](docs/UNVERIFIED.md).

For `eng`'s authority, integrations, and Slack activation, read
[souls/eng.md](souls/eng.md) and [docs/ENG.md](docs/ENG.md). Configuration in
this repo does not establish live tool access or install monitoring jobs.

For `product`'s decision process, document knowledge, and first assignment, read
[souls/product.md](souls/product.md) and [docs/PRODUCT.md](docs/PRODUCT.md).
[Acceptance scenarios](docs/PRODUCT-EVALS.md) check its judgment after activation.
