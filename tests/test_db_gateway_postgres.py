"""The gateway against a real Postgres with a role mirroring production's agent_ro.

Skipped unless TAIKAN_DB_TEST_ADMIN_URL names a disposable server's superuser,
for example postgresql://postgres:postgres@127.0.0.1:5432/postgres.
"""

import json
import unittest

from db_gateway_driver import GatewayDriver, admin_url
from db_gateway import GatewayError, MAX_BYTES, MAX_ROWS, NO_ROWS_STATEMENT


DATABASE = "taikan_gateway_test"
ROLE = "agent_ro_test"
PASSWORD = "agent-ro-test-password"
MEMBERS = 1500


def admin_params(dbname):
    from psycopg.conninfo import conninfo_to_dict
    return {**conninfo_to_dict(admin_url()), "dbname": dbname}


def create_fixture():
    import psycopg

    with psycopg.connect(**admin_params("postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)")
        conn.execute(f"DROP ROLE IF EXISTS {ROLE}")
        conn.execute(f"CREATE DATABASE {DATABASE}")
        # Mirrors docs/runbooks/agent-db-access.md in the Taikan repository.
        conn.execute(f"CREATE ROLE {ROLE} LOGIN PASSWORD '{PASSWORD}' CONNECTION LIMIT 3")
        for setting in ("default_transaction_read_only = on", "statement_timeout = '15s'",
                        "idle_in_transaction_session_timeout = '30s'", "work_mem = '8MB'"):
            conn.execute(f"ALTER ROLE {ROLE} SET {setting}")
    with psycopg.connect(**admin_params(DATABASE), autocommit=True) as conn:
        conn.execute("""
            CREATE TABLE organizations (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name text NOT NULL);
            CREATE TABLE members (
              id serial PRIMARY KEY,
              organization_id uuid NOT NULL REFERENCES organizations(id),
              email text NOT NULL UNIQUE,
              note text,
              balance numeric(10, 2) NOT NULL DEFAULT 0,
              created_at timestamptz NOT NULL DEFAULT now()
            );
            CREATE INDEX members_organization_idx ON members (organization_id);
            CREATE SCHEMA drizzle;
            CREATE TABLE drizzle.__drizzle_migrations (id serial PRIMARY KEY, hash text NOT NULL, created_at bigint);
            INSERT INTO organizations (name) VALUES ('Gym');
            INSERT INTO members (organization_id, email, note, balance)
              SELECT (SELECT id FROM organizations), 'member' || g || '@example.com', repeat('נ', 200), g / 100.0
              FROM generate_series(1, %s) g;
            INSERT INTO drizzle.__drizzle_migrations (hash, created_at) VALUES ('abc', 1);
        """.replace("%s", str(MEMBERS)))
        for grant in (f"GRANT CONNECT ON DATABASE {DATABASE} TO {ROLE}",
                      f"GRANT USAGE ON SCHEMA public TO {ROLE}",
                      f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {ROLE}",
                      f"GRANT USAGE ON SCHEMA drizzle TO {ROLE}",
                      f"GRANT SELECT ON drizzle.__drizzle_migrations TO {ROLE}"):
            conn.execute(grant)


def drop_fixture():
    import psycopg

    with psycopg.connect(**admin_params("postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)")
        conn.execute(f"DROP ROLE IF EXISTS {ROLE}")


def read_only_params():
    return {**admin_params(DATABASE), "user": ROLE, "password": PASSWORD}


def member_count():
    import psycopg

    with psycopg.connect(**admin_params(DATABASE)) as conn:
        return conn.execute("SELECT count(*) FROM members").fetchone()[0]


@unittest.skipUnless(admin_url(), "TAIKAN_DB_TEST_ADMIN_URL is not set; no disposable Postgres")
class PostgresGatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        create_fixture()
        cls.addClassCleanup(drop_fixture)

    def setUp(self):
        self.driver = GatewayDriver(read_only_params())
        self.addCleanup(self.driver.close)

    def query(self, sql, limit=200):
        return json.loads(self.driver.gateway.query(sql, limit))

    def test_query_returns_typed_rows_and_is_audited(self):
        result = self.query("SELECT id, email, balance, created_at FROM members WHERE id <= 2 ORDER BY id")
        self.assertEqual(result["columns"], ["id", "email", "balance", "created_at"])
        self.assertEqual([r[:3] for r in result["rows"]],
                         [[1, "member1@example.com", "0.01"], [2, "member2@example.com", "0.02"]])
        self.assertFalse(result["truncated"])
        [line] = self.driver.audit_lines()
        self.assertEqual((line["tool"], line["rows"], line["truncated"], line["error"]), ("db_query", 2, False, None))
        self.assertGreater(line["bytes"], 0)

    def test_several_statements_are_refused_by_postgres(self):
        for sql in ("SELECT 1; SELECT 2", "SELECT 1; DELETE FROM members"):
            with self.subTest(sql=sql), self.assertRaises(GatewayError) as caught:
                self.query(sql)
            self.assertIn("multiple commands", str(caught.exception))
        self.assertEqual(member_count(), MEMBERS)
        self.assertTrue(all(line["error"] for line in self.driver.audit_lines()))

    def test_writes_are_refused(self):
        for sql in ("DELETE FROM members", "UPDATE members SET note = 'x'",
                    "CREATE TABLE intruder (id int)", "SELECT nextval('members_id_seq')"):
            with self.subTest(sql=sql), self.assertRaises(GatewayError):
                self.query(sql)
        self.assertEqual(member_count(), MEMBERS)

    def test_row_limit_truncates_and_never_exceeds_the_maximum(self):
        result = self.query("SELECT id FROM members ORDER BY id", limit=5)
        self.assertEqual((result["row_count"], result["truncated"], result["truncated_reason"]), (5, True, "row_limit"))
        result = self.query("SELECT id FROM members ORDER BY id", limit=50_000)
        self.assertEqual((result["row_count"], result["limit"], result["truncated_reason"]),
                         (MAX_ROWS, MAX_ROWS, "row_limit"))

    def test_byte_cap_keeps_valid_json_within_the_tool_output_limit(self):
        text = self.driver.gateway.query("SELECT id, note FROM members ORDER BY id", MAX_ROWS)
        self.assertLessEqual(len(text.encode()), MAX_BYTES)
        result = json.loads(text)
        self.assertEqual((result["truncated"], result["truncated_reason"]), (True, "byte_limit"))
        self.assertGreater(result["row_count"], 0)
        self.assertTrue(self.driver.audit_lines()[0]["truncated"])

    def test_statements_without_a_result_set_are_explained(self):
        for sql in ("SET default_transaction_read_only = off", "SET LOCAL work_mem = '4MB'"):
            with self.subTest(sql=sql), self.assertRaises(GatewayError) as caught:
                self.query(sql)
            self.assertEqual(str(caught.exception), NO_ROWS_STATEMENT)
        self.assertEqual([line["error"] for line in self.driver.audit_lines()], [NO_ROWS_STATEMENT] * 2)
        with self.assertRaises(GatewayError) as caught:
            self.query("SELEC 1")
        self.assertIn("42601", str(caught.exception))

    def test_empty_result_keeps_column_names(self):
        result = self.query("SELECT id, email FROM members WHERE false")
        self.assertEqual((result["columns"], result["rows"], result["truncated"]), (["id", "email"], [], False))

    def test_statement_timeout_stops_long_queries(self):
        driver = GatewayDriver(read_only_params(), statement_timeout_ms=200)
        self.addCleanup(driver.close)
        with self.assertRaises(GatewayError) as caught:
            driver.gateway.query("SELECT pg_sleep(5)")
        self.assertIn("57014", str(caught.exception))

    def test_explain_plans_without_executing(self):
        plan = json.loads(self.driver.gateway.explain("SELECT * FROM members WHERE email = 'a@example.com'"))["plan"]
        self.assertIn("Plan", plan[0])
        self.assertNotIn("Actual Rows", json.dumps(plan))
        with self.assertRaises(GatewayError):
            self.driver.gateway.explain("ANALYZE SELECT 1")

    def test_schema_lists_tables_and_describes_one(self):
        tables = json.loads(self.driver.gateway.schema())["tables"]
        names = {(t["schema"], t["name"]) for t in tables}
        self.assertTrue({("public", "members"), ("public", "organizations"),
                         ("drizzle", "__drizzle_migrations")} <= names)
        members = json.loads(self.driver.gateway.schema("members"))
        self.assertEqual([c["name"] for c in members["columns"]],
                         ["id", "organization_id", "email", "note", "balance", "created_at"])
        self.assertIn("members_organization_idx", {i["name"] for i in members["indexes"]})
        self.assertIn("foreign key", {c["type"] for c in members["constraints"]})
        organizations = json.loads(self.driver.gateway.schema("organizations"))
        self.assertEqual([r["table"] for r in organizations["referenced_by"]], ["members"])
        with self.assertRaises(GatewayError):
            self.driver.gateway.schema("missing_table")

    def test_activity_reports_capacity_and_this_session(self):
        result = json.loads(self.driver.gateway.activity())
        self.assertGreater(result["max_connections"], 0)
        self.assertIn("taikan-eng-db-gateway", {g["application_name"] for g in result["groups"]})

    def test_write_capable_credential_is_refused(self):
        driver = GatewayDriver(admin_params(DATABASE))
        self.addCleanup(driver.close)
        with self.assertRaises(GatewayError) as caught:
            driver.gateway.query("SELECT 1")
        self.assertIn("can write or administer", str(caught.exception))

    def test_tool_call_over_mcp_returns_rows(self):
        self.driver.start_http()
        is_error, text = self.driver.call_tool("db_query", sql="SELECT count(*) AS n FROM members")
        self.assertFalse(is_error, text)
        self.assertEqual(json.loads(text)["rows"], [[MEMBERS]])


if __name__ == "__main__":
    unittest.main()
