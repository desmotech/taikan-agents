"""Run the real database gateway: loopback MCP over HTTP and a private audit directory.

Postgres-backed tests read TAIKAN_DB_TEST_ADMIN_URL, a superuser URL for a
disposable server; the fixture creates its own database and agent_ro role.
"""

import asyncio
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cost_guard import private_directory
from db_gateway import AuditLog, Gateway, build_app, monitoring, serve


ADMIN_URL_ENV = "TAIKAN_DB_TEST_ADMIN_URL"
# Nothing listens on port 1: every connection fails immediately.
UNREACHABLE = {"host": "127.0.0.1", "port": "1", "dbname": "taikan", "user": "agent_ro",
               "password": "fake-db-secret", "sslmode": "disable", "connect_timeout": "2"}
UNREACHABLE_URL = "postgresql://agent_ro:fake-db-secret@127.0.0.1:1/taikan?sslmode=disable"


class GatewayDriver:
    def __init__(self, params=None, **options):
        self.temp = tempfile.TemporaryDirectory(prefix="db-gateway-test-")
        self.audit_dir = Path(self.temp.name) / "db-audit"
        private_directory(self.audit_dir)
        self.audit = AuditLog(self.audit_dir)
        self.gateway = Gateway(params or UNREACHABLE, self.audit, **options)
        self.token = "test-gateway-token"
        self.running = None
        self.sentry = None

    def enable_sentry(self):
        """Sentry with a capturing transport; call before start_http, as start() does."""
        from sentry_driver import CaptureTransport, FAKE_DSN

        self.sentry = CaptureTransport()
        return monitoring.enable({"SENTRY_DSN": FAKE_DSN, "BOT": "eng"},
                                 (UNREACHABLE_URL, UNREACHABLE["password"], self.token), transport=self.sentry)

    def close(self):
        if self.running:
            server, thread = self.running
            server.should_exit = True
            thread.join(5)
        if self.sentry is not None:
            from sentry_driver import reset_sentry

            monitoring.sdk = None
            reset_sentry()
        self.audit.close()
        self.temp.cleanup()

    def start_http(self):
        self.running = serve(build_app(self.gateway, self.token), port=0)
        server, _ = self.running
        self.port = server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"

    def post_raw(self, token=None):
        """HTTP status of an MCP initialize request with the given bearer token (None: no header)."""
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", "/mcp", body, headers)
            return conn.getresponse().status
        finally:
            conn.close()

    async def _session(self, action):
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        headers = {"Authorization": f"Bearer {self.token}"}
        async with httpx2.AsyncClient(headers=headers, timeout=30) as client:
            async with streamable_http_client(self.url, http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    return await action(session)

    def tool_names(self):
        async def action(session):
            return sorted(t.name for t in (await session.list_tools()).tools)
        return asyncio.run(self._session(action))

    def call_tool(self, name, **arguments):
        """(is_error, text) for one tool call over MCP."""
        async def action(session):
            result = await session.call_tool(name, arguments)
            return result.is_error, "".join(c.text for c in result.content)
        return asyncio.run(self._session(action))

    def audit_files(self):
        return sorted(self.audit_dir.glob("queries-*.jsonl"))

    def audit_lines(self):
        return [json.loads(line) for path in self.audit_files() for line in path.read_text().splitlines()]

    def given_audit_file(self, name):
        (self.audit_dir / name).write_text("{}\n")

    def given_current_audit_file_linked_elsewhere(self):
        """A hard link outside the audit directory, as an agent could plant one."""
        path = self.audit_dir / f"queries-{dt.datetime.now(dt.timezone.utc):%Y-%m}.jsonl"
        path.write_text("")
        os.link(path, Path(self.temp.name) / "agent-copy.jsonl")


def admin_url():
    return os.environ.get(ADMIN_URL_ENV, "")
