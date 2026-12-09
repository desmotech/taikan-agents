#!/usr/bin/env python3
"""Local Anthropic gateway: key isolation, model/feature allowlist, usage ledger.

Only the supervisor receives the real key. Hermes gets a loopback capability
and, when the supervisor runs as root, a separate unprivileged user, so it
cannot read the key from this process's /proc environment or memory.
Spending is capped by the Anthropic workspace limit, not here: the ledger
records what each call cost so spend is visible per UTC day and model.
Amounts are stored as integer microdollars, rounded up.
"""

import collections
import contextlib
import datetime as dt
from decimal import ROUND_CEILING, Decimal
import hmac
import http.client
import json
import os
from pathlib import Path
import pwd
import secrets
import signal
import socketserver
import sqlite3
import subprocess
import sys
import threading
from urllib.parse import urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


Rates = collections.namedtuple("Rates", "input output write_5m write_1h read")


def usd_per_mtok(*prices):
    return Rates(*map(Decimal, prices))


# Standard-tier USD per million tokens from Anthropic's pricing page
# (https://platform.claude.com/docs/en/about-claude/pricing): input, output,
# 5-minute cache write (1.25x input), 1-hour cache write (2x input) and cache
# read (0.1x input). Cache multipliers differ between model families, so an
# admitted model needs its own reviewed row.
RATES = {
    "claude-opus-5": usd_per_mtok("5", "25", "6.25", "10", "0.50"),
    "claude-sonnet-5": usd_per_mtok("2", "10", "2.50", "4", "0.20"),
    "claude-haiku-4-5": usd_per_mtok("1", "5", "1.25", "2", "0.10"),
}
MICRO = Decimal(1_000_000)
MAX_OUTPUT = 16_384
MAX_BODY = 32_000_000
UPSTREAM_TIMEOUT = 600
ALLOWED_FIELDS = {
    "model", "messages", "system", "tools", "tool_choice", "max_tokens",
    "stream", "stop_sequences", "metadata", "thinking", "output_config",
    "temperature", "top_p", "top_k", "cache_control", "service_tier",
}
# Provider headers Hermes/the SDK use for retry decisions and diagnostics.
RELAYED_HEADERS = ("content-type", "retry-after", "x-should-retry", "request-id")


class Denied(Exception):
    pass


def integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def validate_request(body):
    if not isinstance(body, dict) or set(body) - ALLOWED_FIELDS:
        raise Denied("Unsupported request feature; cost review required.")
    if body.get("model") not in RATES:
        raise Denied("Model blocked by cost policy; use a reviewed Opus 5, Sonnet 5 or Haiku 4.5 model.")
    if not isinstance(body.get("messages"), list) or not body["messages"]:
        raise Denied("A Messages request needs at least one message.")
    output = body.get("max_tokens")
    if not integer(output) or output < 1:
        raise Denied("max_tokens must be a positive integer.")
    body["max_tokens"] = min(output, MAX_OUTPUT)
    if body.get("service_tier", "standard_only") not in ("auto", "standard_only"):
        raise Denied("Only standard pricing is allowed.")
    body["service_tier"] = "standard_only"
    tools = body.get("tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(t, dict) or t.get("type", "custom") != "custom"
        for t in tools
    ):
        raise Denied("Provider-hosted paid tools are disabled; use local MCP tools.")
    def visit(item):
        if isinstance(item, dict):
            if item.get("type") in ("server_tool_use", "web_search_tool_result"):
                raise Denied("Provider-hosted paid tools are disabled; use local MCP tools.")
            for v in item.values():
                visit(v)
        elif isinstance(item, list):
            for v in item:
                visit(v)
    visit(body["messages"])
    if "output_config" in body and not valid_output_config(body["output_config"]):
        raise Denied("Unsupported output configuration.")


def valid_output_config(config):
    """Adaptive-thinking effort and a JSON-schema response format only.

    A format constrains what the model writes; it is billed as ordinary tokens,
    still bounded by max_tokens on a reviewed model, so it cannot widen spend.
    """
    if not isinstance(config, dict) or set(config) - {"effort", "format"}:
        return False
    if "format" not in config:
        return True
    fmt = config["format"]
    return (isinstance(fmt, dict) and set(fmt) == {"type", "schema"}
            and fmt["type"] == "json_schema" and isinstance(fmt["schema"], dict))


def usage_cost(model, usage):
    """Exact USD for a usage block, or None if it lacks integer token counts.

    Cache writes are priced by TTL from usage.cache_creation. Writes that split
    does not attribute (a block carrying only cache_creation_input_tokens) are
    priced at the 1-hour rate, the higher one, so the ledger never understates.
    """
    if not isinstance(usage, dict) or not isinstance(usage.get("cache_creation") or {}, dict):
        return None
    split = usage.get("cache_creation") or {}
    counts = (usage.get("input_tokens"), usage.get("output_tokens"),
              usage.get("cache_creation_input_tokens") or 0, usage.get("cache_read_input_tokens") or 0,
              split.get("ephemeral_5m_input_tokens") or 0, split.get("ephemeral_1h_input_tokens") or 0)
    if not all(integer(count) for count in counts):
        return None
    inputs, outputs, writes, reads, writes_5m, writes_1h = counts
    writes_1h += max(writes - writes_5m - writes_1h, 0)
    rate = RATES[model]
    return (inputs * rate.input + outputs * rate.output + writes_5m * rate.write_5m
            + writes_1h * rate.write_1h + reads * rate.read) / MICRO


class Ledger:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS calls (
                    id INTEGER PRIMARY KEY, day TEXT NOT NULL, model TEXT NOT NULL,
                    usd_micro INTEGER NOT NULL, usage TEXT NOT NULL
                )
            """)

    @contextlib.contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, model, usage, day=None):
        """Store one call; returns (call cost, UTC day total) in microdollars, or None if usage is unusable."""
        cost = usage_cost(model, usage)
        if cost is None:
            return None
        micro = int((cost * MICRO).to_integral_value(rounding=ROUND_CEILING))
        day = day or dt.datetime.now(dt.timezone.utc).date().isoformat()
        with self.connect() as db:
            db.execute("INSERT INTO calls(day,model,usd_micro,usage) VALUES(?,?,?,?)",
                       (day, model, micro, json.dumps(usage, sort_keys=True)))
            today = db.execute("SELECT SUM(usd_micro) FROM calls WHERE day=?", (day,)).fetchone()[0]
        return micro, today


class AnthropicUpstream:
    def __init__(self, key):
        self.key = key

    @contextlib.contextmanager
    def request(self, path, body):
        # No inherited proxy, redirects, arbitrary upstream URL, beta features,
        # or user-supplied auth headers. Retries are left to Hermes.
        conn = http.client.HTTPSConnection("api.anthropic.com", timeout=UPSTREAM_TIMEOUT)
        try:
            conn.request("POST", path, json.dumps(body).encode(), {
                "x-api-key": self.key, "anthropic-version": "2023-06-01",
                "Content-Type": "application/json", "Accept-Encoding": "identity",
            })
            yield conn.getresponse()
        finally:
            conn.close()


class Gate:
    def __init__(self, ledger, upstream):
        self.ledger = ledger
        self.upstream = upstream

    def account(self, model, usage):
        try:
            result = self.ledger.record(model, usage)
        except sqlite3.Error as exc:
            print(f"[cost-guard] ledger write failed ({exc}); model={model} usage={json.dumps(usage)}", flush=True)
            return
        if result is None:
            print(f"[cost-guard] unaccounted call: incomplete usage model={model}", flush=True)
        else:
            cost, today = result
            print(f"[cost-guard] usd={cost / 1e6:.4f} today_usd={today / 1e6:.2f} model={model}", flush=True)


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer performs a reverse-DNS lookup even for 127.0.0.1.
        # No hostname is needed for this private listener.
        socketserver.TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.0 closes each response, allowing streaming without buffering the
    # completion or implementing a second chunked transfer encoder.
    def log_message(self, *_):
        pass  # Never log request bodies, keys, completions, or arbitrary URLs.

    def fail(self, status, kind, message):
        data = json.dumps({"type": "error", "error": {
            "type": kind, "message": "Taikan cost guard: " + message,
        }}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not hmac.compare_digest(self.headers.get("x-api-key", ""), self.server.token):
            self.fail(401, "authentication_error", "Invalid local gateway credential.")
            return
        if urlsplit(self.path).path != "/v1/models":
            self.fail(404, "not_found_error", "Only model discovery is supported.")
            return
        # Advertise the gateway's reviewed allowlist, not Hermes's stale bundled
        # catalog. This is local metadata, not a check of upstream account access.
        models = [{"id": model, "type": "model", "display_name": model} for model in RATES]
        data = json.dumps({"data": models, "has_more": False,
                           "first_id": models[0]["id"], "last_id": models[-1]["id"]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        gate = self.server.gate
        started = False
        usage = None
        model = None
        try:
            if not hmac.compare_digest(self.headers.get("x-api-key", ""), self.server.token):
                raise Denied("Invalid local gateway credential.")
            if self.path not in ("/v1/messages", "/v1/messages?beta=true"):
                raise Denied("Only Messages calls are supported.")
            size = int(self.headers.get("Content-Length", "0"))
            if self.headers.get("Transfer-Encoding") or not 0 < size <= MAX_BODY:
                raise Denied("Request body exceeds the gateway limit.")
            self.connection.settimeout(100)
            body = json.loads(self.rfile.read(size))
            validate_request(body)
            model = body["model"]
            with gate.upstream.request("/v1/messages", body) as response:
                self.send_response(response.status)
                for name, value in response.getheaders():
                    if name.lower() in RELAYED_HEADERS or name.lower().startswith("anthropic-ratelimit-"):
                        self.send_header(name, value)
                self.end_headers()
                started = True
                if response.status != 200:
                    # Unbilled provider error: relay as-is so Hermes applies its retry policy.
                    self.wfile.write(response.read())
                    return
                if body.get("stream"):
                    while True:
                        line = response.readline()
                        if not line:
                            break
                        self.wfile.write(line)
                        self.wfile.flush()
                        if line.startswith(b"data: "):
                            event = json.loads(line[6:])
                            kind = event.get("type")
                            if kind == "message_start":
                                usage = dict(event["message"].get("usage") or {})
                            elif kind == "message_delta" and usage is not None:
                                usage.update(event.get("usage") or {})
                else:
                    data = response.read()
                    self.wfile.write(data)
                    usage = json.loads(data).get("usage")
        except Denied as exc:
            print("[cost-guard] refused: " + str(exc), flush=True)
            if not started:
                with contextlib.suppress(OSError):
                    self.fail(400, "invalid_request_error", str(exc))
        except Exception as exc:
            print(f"[cost-guard] request failed: {type(exc).__name__}", flush=True)
            if not started:
                with contextlib.suppress(OSError):
                    # Transport failure before any provider response: retryable for Hermes.
                    self.fail(502, "api_error", "Provider connection failed; retry.")
        finally:
            # Best-known usage is recorded even for interrupted streams.
            if model is not None and usage is not None:
                gate.account(model, usage)


DB_URL = "TAIKAN_DB_READONLY_URL"
DB_TOKEN = "TAIKAN_DB_MCP_TOKEN"


def child_environment(env, token, port, extra=None):
    result = dict(env)
    # Other provider keys would allow alternate model routes around the gate.
    forbidden = ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                 "GOOGLE_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY", "DEEPSEEK_API_KEY",
                 "DASHSCOPE_API_KEY", "KIMI_API_KEY", "GLM_API_KEY", "HF_TOKEN",
                 "AI_GATEWAY_API_KEY", "MINIMAX_API_KEY", "COPILOT_GITHUB_TOKEN", "NOUS_API_KEY")
    if any(result.get(k) for k in forbidden):
        raise Denied("Remove alternate inference credentials before enabling this agent.")
    result["ANTHROPIC_API_KEY"] = token
    result["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{port}"
    result["HERMES_INFERENCE_PROVIDER"] = "anthropic"
    # config.yaml agent.max_turns is authoritative; drop inherited overrides.
    for k in ("LLM_MODEL", "OPENAI_BASE_URL", "HERMES_DUMP_REQUESTS", "HERMES_MAX_ITERATIONS",
              "CONTEXT_COMPRESSION_ENABLED", "CONTEXT_COMPRESSION_THRESHOLD", "CONTEXT_COMPRESSION_MODEL"):
        result.pop(k, None)
    # The database credential stays with the supervisor; Hermes gets only the
    # gateway token this boot issued, never one inherited from the env file.
    result.pop(DB_URL, None)
    result.pop(DB_TOKEN, None)
    result.update(extra or {})
    return result


def start_db_gateway(env, audit_dir):
    """Variables Hermes needs for the read-only database tools; empty when they are off.

    A set but misconfigured credential refuses startup. A gateway that cannot
    load or listen leaves the bot running without the tools.
    """
    if not env.get(DB_URL):
        return {}
    if env.get("BOT") != "eng":
        raise Denied(f"Only the eng bot may carry {DB_URL}.")
    try:
        import db_gateway
    except ImportError as exc:
        print(f"[db-gateway] disabled: {type(exc).__name__}: {exc}", flush=True)
        return {}
    token = secrets.token_hex(32)
    try:
        server, reason = db_gateway.start(env[DB_URL], audit_dir, token, env=env)
    except db_gateway.ConfigError as exc:
        raise Denied(str(exc))
    if server is None:
        print(f"[db-gateway] disabled: {reason}", flush=True)
        return {}
    print(f"[db-gateway] read-only database tools on 127.0.0.1:{db_gateway.PORT}", flush=True)
    return {DB_TOKEN: token}


AGENT_USER = "hermes"


def agent_identity():
    """(uid, gid) for Hermes when the supervisor is root; None when already unprivileged."""
    if os.geteuid() != 0:
        return None
    try:
        entry = pwd.getpwnam(AGENT_USER)
    except KeyError:
        raise Denied(f"Image lacks the unprivileged '{AGENT_USER}' user; refusing to run Hermes as root.")
    return entry.pw_uid, entry.pw_gid


def private_directory(path):
    """Create a supervisor-only directory inside the agent-owned volume."""
    # The agent owns /data; never follow a link it may have put in our place.
    if path.is_symlink():
        path.unlink()
    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)


def hand_over_volume(root, uid, gid, keep):
    """Give the agent its volume, except the supervisor's own directories.

    Runs every boot: older volumes, and files an operator writes as root
    (for example over `docker compose exec`), would otherwise be unreadable to
    Hermes. Only mismatched entries are changed; links are never followed.
    """
    keep = {Path(p) for p in keep}
    def own(path):
        st = os.lstat(path)
        if (st.st_uid, st.st_gid) != (uid, gid):
            os.chown(path, uid, gid, follow_symlinks=False)
    own(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if Path(dirpath, d) not in keep]
        for name in dirnames + filenames:
            if Path(dirpath, name) not in keep:
                own(Path(dirpath, name))


def main():
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        raise Denied("ANTHROPIC_API_KEY is required; alternate providers are disabled.")
    # HOME is the volume root (/data); HERMES_HOME lives inside it.
    data = Path(os.environ.get("HERMES_HOME", "/data/.hermes")).parent
    guard_dir = data / "cost-guard"
    audit_dir = data / "db-audit"
    identity = agent_identity()
    data.mkdir(parents=True, exist_ok=True)
    for path in (guard_dir, audit_dir):
        private_directory(path)
    if identity:
        hand_over_volume(data, *identity, keep=(guard_dir, audit_dir))
        for path in (guard_dir, audit_dir):
            os.chown(path, 0, 0, follow_symlinks=False)
    ledger = Ledger(guard_dir / "usage.sqlite3")
    server = LocalServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.token = "taikan-local-" + secrets.token_hex(32)
    server.gate = Gate(ledger, AnthropicUpstream(key))
    database = start_db_gateway(os.environ, audit_dir)
    env = child_environment(os.environ, server.token, server.server_port, database)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    user = dict(user=identity[0], group=identity[1], extra_groups=[]) if identity else {}
    child = subprocess.Popen(["/bin/bash", sys.argv[1], "--guarded"], env=env, start_new_session=True, **user)
    def stop(signum, _frame):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signum)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        return child.wait()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Denied as exc:
        print("[cost-guard] Startup refused: " + str(exc), file=sys.stderr)
        raise SystemExit(1)
    except sqlite3.Error:
        print("[cost-guard] Startup refused; usage ledger is unavailable.", file=sys.stderr)
        raise SystemExit(1)
