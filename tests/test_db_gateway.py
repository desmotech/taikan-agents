import json
import stat
import unittest

from db_gateway_driver import GatewayDriver
from db_gateway import (AuditLog, CA_BUNDLE, ConfigError, GatewayError, MAX_ROWS, MAX_SQL_CHARS, Monitoring,
                        cap_text, connection_settings)


URL = "postgresql://agent_ro:fake-db-secret@db.example.com:5432/taikan?sslmode=verify-full&sslrootcert=system"


class ConnectionSettingsTests(unittest.TestCase):
    def test_system_roots_resolve_to_the_image_bundle(self):
        params = connection_settings(URL)
        self.assertEqual(params["sslrootcert"], CA_BUNDLE)
        self.assertEqual(params["sslmode"], "verify-full")
        self.assertEqual((params["host"], params["user"], params["dbname"]), ("db.example.com", "agent_ro", "taikan"))

    def test_explicit_root_certificate_is_kept(self):
        params = connection_settings(URL.replace("sslrootcert=system", "sslrootcert=/etc/custom-ca.pem"))
        self.assertEqual(params["sslrootcert"], "/etc/custom-ca.pem")

    def test_unverified_tls_or_malformed_credentials_are_misconfiguration(self):
        for url in (URL.replace("verify-full", "require"), URL.split("?")[0],
                    "postgresql://agent_ro:fake-db-secret@/taikan?sslmode=verify-full",
                    "host=db.example.com password='fake-db-secret"):
            with self.subTest(url=url.replace("fake-db-secret", "***")), self.assertRaises(ConfigError) as caught:
                connection_settings(url)
            self.assertNotIn("fake-db-secret", str(caught.exception))


class GatewayHttpTests(unittest.TestCase):
    def setUp(self):
        self.driver = GatewayDriver()
        self.addCleanup(self.driver.close)
        self.driver.start_http()

    def test_requests_without_the_boot_token_are_rejected(self):
        for token in (None, "", "wrong-token", "test-gateway-token-suffix"):
            with self.subTest(token=token):
                self.assertEqual(self.driver.post_raw(token), 401)
        self.assertEqual(self.driver.post_raw(self.driver.token), 200)
        self.assertEqual(self.driver.audit_lines(), [])

    def test_mcp_client_discovers_only_read_tools(self):
        self.assertEqual(self.driver.tool_names(), ["db_activity", "db_explain", "db_query", "db_schema"])

    def test_failed_call_is_audited_and_reported_without_the_credential(self):
        is_error, text = self.driver.call_tool("db_query", sql="SELECT 1", limit=5)
        self.assertTrue(is_error)
        self.assertIn("connection", text.lower())
        self.assertNotIn("fake-db-secret", text)
        [line] = self.driver.audit_lines()
        self.assertEqual({k: line[k] for k in ("tool", "sql", "limit", "rows", "bytes", "truncated")},
                         {"tool": "db_query", "sql": "SELECT 1", "limit": 5, "rows": None, "bytes": 0,
                          "truncated": False})
        self.assertTrue(line["error"])
        self.assertIsInstance(line["duration_ms"], int)
        self.assertIn("ts", line)
        self.assertNotIn("fake-db-secret", json.dumps(line))


class GatewayValidationTests(unittest.TestCase):
    def setUp(self):
        self.driver = GatewayDriver()
        self.addCleanup(self.driver.close)

    def test_invalid_sql_is_refused_before_connecting_and_audited(self):
        for sql in ("", "   ", "SELECT 1 " + "x" * MAX_SQL_CHARS):
            with self.subTest(length=len(sql)), self.assertRaises(GatewayError) as caught:
                self.driver.gateway.query(sql)
            self.assertNotIn("connection", str(caught.exception).lower())
        self.assertEqual(len(self.driver.audit_lines()), 3)
        self.assertTrue(all(line["error"] for line in self.driver.audit_lines()))

    def test_limit_is_clamped_to_the_row_maximum(self):
        with self.assertRaises(GatewayError):
            self.driver.gateway.query("SELECT 1", 50_000)
        self.assertEqual(self.driver.audit_lines()[0]["limit"], MAX_ROWS)

    def test_audit_files_are_private_and_monthly(self):
        with self.assertRaises(GatewayError):
            self.driver.gateway.activity()
        [path] = self.driver.audit_files()
        self.assertRegex(path.name, r"^queries-\d{4}-\d{2}\.jsonl$")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.driver.audit_dir.stat().st_mode), 0o700)

    def test_only_the_newest_months_are_kept(self):
        for month in range(1, 13):
            self.driver.given_audit_file(f"queries-2025-{month:02d}.jsonl")
        self.driver.given_audit_file("queries-2026-01.jsonl")
        self.driver.given_audit_file("notes.txt")
        AuditLog(self.driver.audit_dir, keep_months=12).close()
        names = {p.name for p in self.driver.audit_dir.iterdir()}
        self.assertNotIn("queries-2025-01.jsonl", names)
        self.assertIn("queries-2025-02.jsonl", names)
        self.assertIn("queries-2026-01.jsonl", names)
        self.assertIn("notes.txt", names)

    def test_result_is_withheld_when_the_audit_file_is_not_exclusively_the_supervisors(self):
        self.driver.given_current_audit_file_linked_elsewhere()
        with self.assertRaises(GatewayError) as caught:
            self.driver.gateway.query("SELECT 1")
        self.assertIn("Audit log unavailable", str(caught.exception))
        self.assertEqual(self.driver.audit_lines(), [])

    def test_oversized_unstructured_output_is_cut_to_the_cap(self):
        text, truncated = cap_text("é" * 40_000)
        self.assertTrue(truncated)
        self.assertLessEqual(len(text.encode()), 40_000)
        self.assertIn("truncated", text)


class GatewayMonitoringTests(unittest.TestCase):
    def setUp(self):
        self.driver = GatewayDriver()
        self.addCleanup(self.driver.close)
        self.assertEqual(self.driver.enable_sentry(), (True, None))
        self.driver.start_http()

    def test_tool_call_is_traced_and_failure_marked_without_credentials(self):
        is_error, _ = self.driver.call_tool("db_query", sql="SELECT 'fake-db-secret'", limit=5)
        self.assertTrue(is_error)
        [span] = [s for s in self.driver.sentry.spans() if s["name"] == "tools/call db_query"]
        self.assertEqual(span["attributes"]["gen_ai.tool.name"], "db_query")
        self.assertEqual(span["status"], "error")
        self.assertTrue(span["attributes"]["error.type"].startswith("postgres_"), span["attributes"]["error.type"])
        self.assertIn("[redacted]", span["attributes"]["mcp.request.argument.sql"])
        sent = self.driver.sentry.sent_text()
        self.assertNotIn("fake-db-secret", sent)
        self.assertNotIn(self.driver.token, sent)
        self.assertEqual(len(self.driver.audit_lines()), 1)


class MonitoringConfigurationTests(unittest.TestCase):
    def test_without_a_dsn_monitoring_stays_off(self):
        monitoring = Monitoring()
        self.assertEqual(monitoring.enable({"BOT": "eng"}, ("secret",)), (False, "SENTRY_DSN is not set"))
        monitoring.fail_span("ignored")
        monitoring.capture(RuntimeError("ignored"))


if __name__ == "__main__":
    unittest.main()
