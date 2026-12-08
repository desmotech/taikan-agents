#!/usr/bin/env python3
"""Read-only production database tools for eng, served by the root supervisor.

The supervisor holds TAIKAN_DB_READONLY_URL; Hermes reaches these tools over
a loopback MCP endpoint with a per-boot bearer token and never sees the
credential. Every call opens its own connection, runs inside a READ ONLY
transaction with a statement timeout, rolls back, closes, and appends one
line to a root-only audit log before any result is returned.
"""

import contextlib
import datetime as dt
import decimal
import hmac
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import quote

import psycopg
from psycopg import pq
from psycopg.conninfo import conninfo_to_dict


URL_ENV = "TAIKAN_DB_READONLY_URL"
TOKEN_ENV = "TAIKAN_DB_MCP_TOKEN"
# config/eng.yaml names this port: Hermes does not interpolate MCP URLs.
PORT = 18765
DEFAULT_LIMIT = 200
MAX_ROWS = 1000
# Hermes tool_output.max_bytes; a larger result would be cut mid-JSON.
MAX_BYTES = 40_000
MAX_SQL_CHARS = 20_000
# agent_ro's role setting is 15 s; a session can lower it, never raise it here.
STATEMENT_TIMEOUT_MS = 15_000
LOCK_TIMEOUT_MS = 5_000
CONNECT_TIMEOUT_S = 10
# agent_ro has CONNECTION LIMIT 3; one slot stays free for a human.
MAX_CONCURRENT = 2
AUDIT_MONTHS = 12
APPLICATION_NAME = "taikan-eng-db-gateway"
NO_ROWS_STATEMENT = ("db_query runs one statement that returns rows (SELECT, WITH, SHOW, TABLE, VALUES); "
                     "this statement returned none.")
# psycopg's binary wheel bundles an OpenSSL whose default trust store
# (/usr/lib/psycopg-openssl) does not exist, so libpq's sslrootcert=system
# finds no roots. The image's Debian CA bundle is the system store.
CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"

# Refuses a credential that can write or administer: privileges, not the
# READ ONLY transaction, are what protect production data.
WRITE_CAPABLE_SQL = """
SELECT r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
       OR EXISTS (
         SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%'
           AND c.relkind IN ('r', 'p')
           AND (pg_has_role(c.relowner, 'USAGE')
                OR has_table_privilege(c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE')))
FROM pg_roles r WHERE r.rolname = current_user
"""

TABLES_SQL = """
SELECT n.nspname AS schema, c.relname AS name,
       CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'partitioned table'
                      WHEN 'v' THEN 'view' WHEN 'm' THEN 'materialized view' ELSE 'foreign table' END AS kind,
       CASE WHEN c.reltuples >= 0 THEN c.reltuples::bigint END AS estimated_rows,
       has_table_privilege(c.oid, 'SELECT') AS readable
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%'
ORDER BY 1, 2
"""
COLUMNS_SQL = """
SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type, NOT a.attnotnull AS nullable,
       pg_get_expr(d.adbin, d.adrelid) AS "default"
FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""
INDEXES_SQL = """
SELECT i.relname AS name, pg_get_indexdef(x.indexrelid) AS definition,
       x.indisprimary AS primary, x.indisunique AS unique, x.indisvalid AS valid
FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid
WHERE x.indrelid = %s ORDER BY 1
"""
CONSTRAINTS_SQL = """
SELECT conname AS name,
       CASE contype WHEN 'f' THEN 'foreign key' WHEN 'p' THEN 'primary key' WHEN 'u' THEN 'unique'
                    WHEN 'c' THEN 'check' WHEN 'x' THEN 'exclusion' ELSE contype::text END AS type,
       pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE conrelid = %s ORDER BY contype <> 'f', 1
"""
REFERENCED_BY_SQL = """
SELECT conrelid::regclass::text AS "table", conname AS name, pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE confrelid = %s AND contype = 'f' ORDER BY 1, 2
"""
ACTIVITY_SQL = """
SELECT usename AS role, application_name, state, wait_event_type, wait_event, count(*) AS sessions,
       round(extract(epoch FROM max(now() - xact_start))::numeric, 1) AS longest_transaction_s,
       round(extract(epoch FROM max(now() - query_start) FILTER (WHERE state = 'active'))::numeric, 1)
         AS longest_active_query_s
FROM pg_stat_activity WHERE backend_type = 'client backend'
GROUP BY 1, 2, 3, 4, 5 ORDER BY sessions DESC, 1, 2, 3
"""
CAPACITY_SQL = """
SELECT current_setting('max_connections')::int AS max_connections,
       current_setting('superuser_reserved_connections')::int AS superuser_reserved_connections,
       (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend') AS client_sessions,
       pg_has_role('pg_read_all_stats', 'USAGE') AS sees_all_sessions
"""


class ConfigError(Exception):
    """The configured credential is unusable; the supervisor refuses to boot."""


class GatewayError(Exception):
    """A tool call failed; the message is safe to show the agent."""


def connection_settings(url, ca_bundle=CA_BUNDLE):
    """libpq parameters for the read-only URL, or ConfigError. Never echoes the URL."""
    try:
        params = conninfo_to_dict(url)
    except psycopg.Error:
        raise ConfigError(f"{URL_ENV} is not a valid libpq connection string.") from None
    missing = [k for k in ("host", "user", "dbname") if not params.get(k)]
    if missing:
        raise ConfigError(f"{URL_ENV} must name {', '.join(missing)}.")
    if params.get("sslmode") != "verify-full":
        raise ConfigError(f"{URL_ENV} must set sslmode=verify-full.")
    if params.get("sslrootcert", "system") == "system":
        params["sslrootcert"] = ca_bundle
    params["connect_timeout"] = str(CONNECT_TIMEOUT_S)
    return params


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=jsonable)


def jsonable(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    if isinstance(value, (dt.date, dt.time, dt.datetime)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return str(value)
    return str(value)


def size(text):
    return len(text.encode())


def cap_text(text):
    """(text within MAX_BYTES, truncated?) for results without a row structure."""
    if size(text) <= MAX_BYTES:
        return text, False
    marker = f"\n[truncated: output exceeded {MAX_BYTES} bytes; narrow the request]"
    room = MAX_BYTES - size(marker)
    return text.encode()[:room].decode(errors="ignore") + marker, True


class AuditLog:
    """One JSON line per call in a root-only directory, one file per UTC month.

    The directory is held open from boot, so files land in the supervisor's
    directory even if the agent renames it within /data (which it owns).
    """

    NAME = re.compile(r"queries-\d{4}-\d{2}\.jsonl")

    def __init__(self, directory, keep_months=AUDIT_MONTHS):
        self.fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        self.lock = threading.Lock()
        names = sorted(n for n in os.listdir(self.fd) if self.NAME.fullmatch(n))
        for name in names[:-keep_months]:
            os.unlink(name, dir_fd=self.fd)

    def write(self, record):
        now = dt.datetime.now(dt.timezone.utc)
        line = (dumps({"ts": now.isoformat(timespec="milliseconds"), **record}) + "\n").encode()
        with self.lock:
            fd = os.open(f"queries-{now:%Y-%m}.jsonl",
                         os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=self.fd)
            try:
                # A file the agent planted (or hard-linked from its own tree)
                # before the directory became the supervisor's stays writable to it.
                st = os.fstat(fd)
                if st.st_uid != os.geteuid() or st.st_nlink != 1:
                    raise PermissionError("audit file is not exclusively the supervisor's")
                view = memoryview(line)
                while view:
                    view = view[os.write(fd, view):]
            finally:
                os.close(fd)

    def close(self):
        os.close(self.fd)


def describe(conn, sql):
    """Column names of a statement that streamed no rows (psycopg then has no description)."""
    encoding = conn.info.encoding
    conn.pgconn.prepare(b"", sql.encode(encoding))
    result = conn.pgconn.describe_prepared(b"")
    return [result.fname(i).decode(encoding) for i in range(result.nfields)]


def scrub(value, secrets):
    """Copy of an event or span with every secret substring replaced, at any depth."""
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, dict):
        return {scrub(k, secrets): scrub(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, secrets) for v in value]
    return value


class Monitoring:
    """Optional Sentry reporting of tool calls and failures; inert until enabled.

    Only the MCP integration runs: this process is the root supervisor, which
    also holds the provider key, so nothing else is instrumented and stack
    locals are never sent. Every event and span passes through scrub() with the
    database URL, its password and the gateway token before it leaves.
    """

    def __init__(self):
        self.sdk = None

    def enable(self, env, secrets, transport=None):
        """(enabled, reason); a failure leaves the gateway running without Sentry."""
        dsn = (env.get("SENTRY_DSN") or "").strip()
        if not dsn:
            return False, "SENTRY_DSN is not set"
        secrets = sorted({s for raw in secrets if raw for s in (raw, quote(raw, safe=""))}, key=len, reverse=True)
        release = (env.get("GIT_COMMIT_SHA") or "").strip()
        try:
            import sentry_sdk
            from sentry_sdk.integrations.mcp import MCPIntegration

            options = dict(
                dsn=dsn, environment="production", server_name=(env.get("BOT") or "eng"),
                release=release if release and release != "unknown" else None,
                traces_sample_rate=1.0, default_integrations=False, integrations=[MCPIntegration()],
                data_collection={"mcp": {"inputs": True, "outputs": True}, "stack_frame_variables": False},
                before_send=lambda event, _hint: scrub(event, secrets),
                before_send_span=lambda span, _hint: scrub(span, secrets),
                send_client_reports=False,
            )
            if transport is not None:
                options["transport"] = transport
            sentry_sdk.init(**options)
        except Exception as exc:
            return False, type(exc).__name__
        self.sdk = sentry_sdk
        return True, None

    def fail_span(self, error_type):
        """Mark the MCP integration's tools/call span as failed."""
        if self.sdk is None:
            return
        try:
            span = self.sdk.get_current_span()
            if span is not None:
                span.status = "error"
                span.set_attribute("error.type", error_type)
        except Exception:
            pass

    def capture(self, exc):
        if self.sdk is None:
            return
        try:
            self.sdk.capture_exception(exc)
        except Exception:
            pass


monitoring = Monitoring()


class Gateway:
    def __init__(self, params, audit, statement_timeout_ms=STATEMENT_TIMEOUT_MS):
        self.params = {**params, "application_name": APPLICATION_NAME}
        self.audit = audit
        self.statement_timeout_ms = min(statement_timeout_ms, STATEMENT_TIMEOUT_MS)
        self.slots = threading.BoundedSemaphore(MAX_CONCURRENT)
        self.secret = self.params.get("password") or None

    def redact(self, message):
        return message.replace(self.secret, "[redacted]") if self.secret else message

    @contextlib.contextmanager
    def transaction(self):
        if not self.slots.acquire(timeout=30):
            raise GatewayError("Too many concurrent database calls; retry shortly.")
        try:
            conn = psycopg.connect(autocommit=True, **self.params)
            try:
                conn.execute("BEGIN READ ONLY")
                conn.execute("SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                             (f"{self.statement_timeout_ms}ms", f"{LOCK_TIMEOUT_MS}ms"))
                if conn.execute(WRITE_CAPABLE_SQL).fetchone()[0]:
                    raise GatewayError("Refusing to run: the configured database role can write or administer. "
                                       "Configure the read-only agent_ro role.")
                yield conn
                if conn.info.transaction_status in (pq.TransactionStatus.INTRANS, pq.TransactionStatus.INERROR):
                    conn.execute("ROLLBACK")
            finally:
                conn.close()
        finally:
            self.slots.release()

    def call(self, tool, work, sql=None, limit=None):
        """Run work() -> (text, rows, truncated); audit the outcome before returning it."""
        started = time.monotonic()
        text, rows, truncated, error, kind = None, None, False, None, None
        try:
            text, rows, truncated = work()
        except GatewayError as exc:
            error, kind = str(exc), "gateway_refusal"
        except psycopg.Error as exc:
            state = f" (SQLSTATE {exc.sqlstate})" if exc.sqlstate else ""
            error = self.redact(str(exc).strip()) + state
            kind = f"postgres_{exc.sqlstate}" if exc.sqlstate else f"postgres_{type(exc).__name__}"
        except Exception as exc:
            error, kind = f"Internal gateway error: {type(exc).__name__}", "internal_error"
            monitoring.capture(exc)
        record = {"tool": tool, "sql": sql, "limit": limit, "rows": rows,
                  "bytes": size(text) if text is not None else 0, "truncated": truncated,
                  "duration_ms": round((time.monotonic() - started) * 1000), "error": error}
        try:
            self.audit.write(record)
        except OSError as exc:
            print(f"[db-gateway] audit write failed: {type(exc).__name__}; result withheld", flush=True)
            monitoring.fail_span("audit_unavailable")
            monitoring.capture(exc)
            raise GatewayError("Audit log unavailable; the result was withheld.") from None
        if kind is not None:
            monitoring.fail_span(kind)
        if error is not None:
            raise GatewayError(error)
        return text

    @staticmethod
    def checked_sql(sql):
        if not isinstance(sql, str) or not sql.strip():
            raise GatewayError("sql must be a non-empty string.")
        if len(sql) > MAX_SQL_CHARS:
            raise GatewayError(f"sql exceeds {MAX_SQL_CHARS} characters.")
        return sql

    def query(self, sql, limit=DEFAULT_LIMIT):
        try:
            limit = max(1, min(int(limit), MAX_ROWS))
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT
        return self.call("db_query", lambda: self._query(self.checked_sql(sql), limit),
                         sql=sql if isinstance(sql, str) else None, limit=limit)

    def _query(self, sql, limit):
        with self.transaction() as conn:
            cur = conn.cursor()
            columns, rows, reason, used, budget = None, [], None, 0, None
            # stream() uses the extended query protocol even without parameters,
            # so Postgres itself rejects a string holding several statements.
            try:
                for row in cur.stream(sql):
                    if columns is None:
                        columns = [d.name for d in cur.description]
                        envelope = size(dumps({"columns": columns, "rows": [], "row_count": MAX_ROWS,
                                               "limit": MAX_ROWS, "truncated": True,
                                               "truncated_reason": "byte_limit"}))
                        budget = MAX_BYTES - envelope
                        if budget <= 0:
                            raise GatewayError(
                                f"The column list alone exceeds {MAX_BYTES} bytes; select fewer columns.")
                    if len(rows) == limit:
                        reason = "row_limit"
                        break
                    cost = size(dumps(list(row))) + 1
                    if used + cost > budget:
                        reason = "byte_limit"
                        break
                    used += cost
                    rows.append(list(row))
            except psycopg.ProgrammingError as exc:
                # Server errors are ProgrammingError subclasses carrying a SQLSTATE;
                # the bare client-side one means the statement produced no result set.
                if type(exc) is not psycopg.ProgrammingError or exc.sqlstate:
                    raise
                raise GatewayError(NO_ROWS_STATEMENT) from None
            if columns is None:
                columns = describe(conn, sql)
        result = {"columns": columns, "rows": rows, "row_count": len(rows), "limit": limit,
                  "truncated": reason is not None, "truncated_reason": reason}
        text, cut = cap_text(dumps(result))
        return text, len(rows), reason is not None or cut

    def explain(self, sql):
        def work():
            body = self.checked_sql(sql)
            with self.transaction() as conn:
                plan = [row[0] for row in conn.cursor().stream("EXPLAIN (FORMAT JSON) " + body)]
            text, truncated = cap_text(dumps({"plan": plan[0] if len(plan) == 1 else plan}))
            return text, 1, truncated
        return self.call("db_explain", work, sql=sql if isinstance(sql, str) else None)

    def schema(self, table=None):
        def work():
            with self.transaction() as conn:
                if not table:
                    cur = conn.execute(TABLES_SQL)
                    names = [c.name for c in cur.description]
                    tables = [dict(zip(names, r)) for r in cur.fetchall()]
                    result = {"tables": tables}
                    count = len(tables)
                else:
                    oid = conn.execute("SELECT to_regclass(%s)::oid", (table,)).fetchone()[0]
                    if oid is None:
                        raise GatewayError(f"No table or view named {table!r}; call db_schema() to list them.")
                    result = {"table": table}
                    for key, query in (("columns", COLUMNS_SQL), ("indexes", INDEXES_SQL),
                                       ("constraints", CONSTRAINTS_SQL), ("referenced_by", REFERENCED_BY_SQL)):
                        cur = conn.execute(query, (oid,))
                        names = [c.name for c in cur.description]
                        result[key] = [dict(zip(names, r)) for r in cur.fetchall()]
                    count = len(result["columns"])
            text, truncated = cap_text(dumps(result))
            return text, count, truncated
        return self.call("db_schema", work, sql=table if isinstance(table, str) else None)

    def activity(self):
        def work():
            with self.transaction() as conn:
                cur = conn.execute(CAPACITY_SQL)
                capacity = dict(zip([c.name for c in cur.description], cur.fetchone()))
                cur = conn.execute(ACTIVITY_SQL)
                names = [c.name for c in cur.description]
                groups = [dict(zip(names, r)) for r in cur.fetchall()]
            result = {**capacity, "groups": groups,
                      "note": "Includes this call's own session. Without pg_read_all_stats, other roles' sessions show "
                              "null state and wait events, and query text is visible only for agent_ro's own sessions."}
            text, truncated = cap_text(dumps(result))
            return text, len(groups), truncated
        return self.call("db_activity", work)


class BearerAuth:
    """ASGI wrapper: every HTTP request needs the per-boot bearer token."""

    def __init__(self, app, token):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            supplied = dict(scope.get("headers") or ()).get(b"authorization", b"")
            if not hmac.compare_digest(supplied, self.expected):
                body = b'{"error":"unauthorized"}'
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


INSTRUCTIONS = (
    "Read-only access to Taikan's production Postgres as role agent_ro. Every call runs in its own "
    "READ ONLY transaction with a 15 s statement timeout and is audited. Inspect with db_schema and "
    "db_explain before running a db_query that could scan a large table."
)


def build_app(gateway, token):
    from mcp.server.mcpserver import MCPServer
    from mcp_types import ToolAnnotations

    server = MCPServer("taikan-prod-db", instructions=INSTRUCTIONS, log_level="WARNING")
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    @server.tool(annotations=read_only)
    def db_query(sql: str, limit: int = DEFAULT_LIMIT) -> str:
        """Run exactly one read-only SQL statement on production. Returns JSON with columns and rows.
        limit caps rows (default 200, max 1000); output is capped at 40,000 bytes. When truncated is true,
        truncated_reason says whether the row limit or the byte cap cut the result: narrow the query."""
        return gateway.query(sql, limit)

    @server.tool(annotations=read_only)
    def db_explain(sql: str) -> str:
        """Return EXPLAIN (FORMAT JSON) for one SQL statement without executing it (no ANALYZE)."""
        return gateway.explain(sql)

    @server.tool(annotations=read_only)
    def db_schema(table: str | None = None) -> str:
        """Without table: list tables and views with estimated row counts. With table (e.g. "bookings" or
        "drizzle.__drizzle_migrations"): its columns, indexes, constraints and incoming foreign keys."""
        return gateway.schema(table)

    @server.tool(annotations=read_only)
    def db_activity() -> str:
        """Connection usage: sessions grouped by role, application, state and wait event, plus max_connections."""
        return gateway.activity()

    return BearerAuth(server.streamable_http_app(stateless_http=True, json_response=True), token)


def serve(app, port=PORT, ready_timeout=10):
    """Start uvicorn on loopback in a daemon thread: (server, thread), or None if it did not start."""
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           access_log=False, lifespan="on"))
    thread = threading.Thread(target=server.run, name="db-gateway", daemon=True)
    thread.start()
    deadline = time.monotonic() + ready_timeout
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not server.started:
        server.should_exit = True
        return None
    return server, thread


def start(url, audit_dir, token, port=PORT, env=None):
    """Supervisor entry: ConfigError for a misconfigured credential, else (running or None, reason)."""
    params = connection_settings(url)
    # Before build_app: the MCP integration instruments servers created after init.
    enabled, reason = monitoring.enable(env or {}, (url, params.get("password"), token))
    print(f"[db-gateway] Sentry monitoring {'on' if enabled else 'off: ' + reason}", flush=True)
    try:
        app = build_app(Gateway(params, AuditLog(audit_dir)), token)
    except (ImportError, OSError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    running = serve(app, port)
    return running, None if running else f"could not listen on 127.0.0.1:{port}"


if __name__ == "__main__":
    raise SystemExit("Started by cost_guard.py; not a standalone program.")
