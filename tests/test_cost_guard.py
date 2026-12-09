import concurrent.futures
import os
import stat
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from cost_guard_driver import CostGuardDriver
import cost_guard
from cost_guard import Denied, child_environment, hand_over_volume, private_directory, start_db_gateway, usage_cost


class CostGuardTests(unittest.TestCase):
    def setUp(self):
        self.driver = CostGuardDriver()
        self.addCleanup(self.driver.close)

    def test_completed_call_is_relayed_and_accounted(self):
        status, body, _ = self.driver.post()
        self.assertEqual(status, 200)
        self.assertIn('"text": "test"', body)
        self.assertEqual(self.driver.rows(), [("claude-sonnet-5", 3000)])

    def test_model_discovery_lists_reviewed_models_without_provider_calls(self):
        status, body = self.driver.get("/v1/models?limit=1000")
        self.assertEqual(status, 200)
        self.assertEqual({m["id"] for m in body["data"]},
                         {"claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"})
        self.assertFalse(body["has_more"])
        self.assertEqual(self.driver.upstream.requests, [])
        self.assertEqual(self.driver.rows(), [])

    def test_model_discovery_requires_local_credential_and_rejects_other_routes(self):
        for token in ("", "wrong"):
            self.assertEqual(self.driver.get(token=token)[0], 401)
        self.assertEqual(self.driver.get("/v1/other")[0], 404)
        self.assertEqual(self.driver.upstream.requests, [])

    def test_stream_usage_is_accounted(self):
        status, body, headers = self.driver.post({"stream": True})
        self.assertEqual(status, 200)
        self.assertIn("message_stop", body)
        self.assertEqual(headers["content-type"], "text/event-stream")
        self.assertEqual(self.driver.rows(), [("claude-sonnet-5", 3000)])

    def test_opus_uses_reviewed_rates_including_cache(self):
        self.driver.upstream.usage.update(cache_creation_input_tokens=1000, cache_read_input_tokens=10001)
        self.assertEqual(self.driver.post({"model": "claude-opus-5"})[0], 200)
        # 1000*$5 input + 100*$25 output + 1000*$10 unattributed write at the 1h rate
        # + 10001*$0.50 read, per million tokens, rounded up to a microdollar.
        self.assertEqual(self.driver.rows(), [("claude-opus-5", 22501)])

    # Eng's first Opus call of a Slack message on a 5-minute cache, as the
    # provider reported it; Sentry priced that call at $0.17394125.
    COLD_5M_USAGE = {
        "cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 26877},
        "cache_creation_input_tokens": 26877, "cache_read_input_tokens": 0, "inference_geo": "global",
        "input_tokens": 2, "output_tokens": 238, "output_tokens_details": {"thinking_tokens": 145},
        "service_tier": "standard", "speed": "standard",
    }

    def test_five_minute_cache_writes_are_priced_at_one_and_a_quarter_input(self):
        self.assertEqual(usage_cost("claude-opus-5", self.COLD_5M_USAGE), Decimal("0.17394125"))
        self.driver.upstream.usage = self.COLD_5M_USAGE
        self.assertEqual(self.driver.post({"model": "claude-opus-5"})[0], 200)
        self.assertEqual(self.driver.rows(), [("claude-opus-5", 173942)])

    def test_one_hour_cache_writes_are_priced_at_twice_input(self):
        usage = {**self.COLD_5M_USAGE, "cache_creation": {"ephemeral_1h_input_tokens": 26877,
                                                          "ephemeral_5m_input_tokens": 0}}
        # 2*$5 + 26877*$10 + 238*$25 per million tokens.
        self.assertEqual(usage_cost("claude-opus-5", usage), Decimal("0.27473"))
        # Haiku: 2*$1 + 238*$5 + 200*$1.25 (5m) + (100 + 50 unattributed)*$2 (1h).
        mixed = {**usage, "cache_creation_input_tokens": 350,
                 "cache_creation": {"ephemeral_1h_input_tokens": 100, "ephemeral_5m_input_tokens": 200}}
        self.assertEqual(usage_cost("claude-haiku-4-5", mixed), Decimal("0.001742"))

    # Hermes's first Opus request of a Slack message with prompt_caching.cache_ttl
    # "1h" (pinned Hermes, native Anthropic adapter), text and tools shortened.
    ONE_HOUR = {"type": "ephemeral", "ttl": "1h"}
    ONE_HOUR_CACHE_REQUEST = {
        "model": "claude-opus-5", "max_tokens": 16384, "stream": True,
        "thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "high"},
        "tool_choice": {"type": "auto"},
        "tools": [{"name": "terminal", "description": "Execute shell commands.",
                   "input_schema": {"type": "object", "properties": {"command": {"type": "string"}},
                                    "required": ["command"]}}],
        "system": [{"type": "text", "text": "# eng\n\nYou are eng.", "cache_control": ONE_HOUR},
                   {"type": "text", "text": "Conversation started: Wednesday", "cache_control": ONE_HOUR}],
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "Is checkout healthy?", "cache_control": ONE_HOUR}]}],
    }

    def test_one_hour_cache_request_is_forwarded_unchanged_and_accounted(self):
        self.driver.upstream.usage = {**self.COLD_5M_USAGE, "cache_creation": {
            "ephemeral_1h_input_tokens": 26877, "ephemeral_5m_input_tokens": 0}}
        status, _, _ = self.driver.post(self.ONE_HOUR_CACHE_REQUEST)
        self.assertEqual(status, 200)
        [body] = self.driver.generation_calls()
        self.assertEqual(body, {**self.ONE_HOUR_CACHE_REQUEST, "service_tier": "standard_only"})
        self.assertEqual(self.driver.rows(), [("claude-opus-5", 274730)])

    def test_output_is_clamped_and_standard_tier_forced(self):
        self.assertEqual(self.driver.post({"max_tokens": 100000})[0], 200)
        self.assertEqual(self.driver.generation_calls()[0]["max_tokens"], 16384)
        self.assertEqual(self.driver.generation_calls()[0]["service_tier"], "standard_only")

    # What Hermes's session-title generator sends through the guard (pinned
    # Hermes, auxiliary title_generation on Haiku), prompt text shortened.
    TITLE_REQUEST = {
        "model": "claude-haiku-4-5", "max_tokens": 16384, "temperature": 0.3, "stream": True,
        "system": "You name chat sessions. Reply with JSON only: {\"title\": \"...\"}",
        "messages": [{"role": "user", "content": "Why is checkout failing after the deploy?"}],
        "output_config": {"format": {"type": "json_schema", "schema": {
            "type": "object", "properties": {"title": {"type": "string"}},
            "required": ["title"], "additionalProperties": False}}},
    }

    def test_title_generation_with_a_json_schema_format_is_forwarded_and_accounted(self):
        status, _, _ = self.driver.post(self.TITLE_REQUEST)
        self.assertEqual(status, 200)
        [body] = self.driver.generation_calls()
        self.assertEqual(body["output_config"], self.TITLE_REQUEST["output_config"])
        self.assertEqual(self.driver.rows(), [("claude-haiku-4-5", 1500)])

    def test_other_output_configurations_are_refused(self):
        schema = self.TITLE_REQUEST["output_config"]["format"]["schema"]
        for config in ({"format": {"type": "text"}}, {"format": {"type": "json_schema"}},
                       {"format": {"type": "json_schema", "schema": schema, "extra": 1}},
                       {"format": "json"}, {"effort": "high", "task_budget": 1000}, "high"):
            with self.subTest(config=config):
                status, body, _ = self.driver.post({**self.TITLE_REQUEST, "output_config": config})
                self.assertEqual(status, 400)
                self.assertIn("Unsupported output configuration", body)
        self.assertEqual(self.driver.post({"output_config": {"effort": "high"}})[0], 200)
        self.assertEqual(len(self.driver.generation_calls()), 1)

    def test_unknown_model_paid_tools_and_api_routes_are_blocked(self):
        for updates in ({"model": "unreviewed-model"}, {"speed": "fast"},
                        {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
                        {"service_tier": "priority"}, {"max_tokens": -1}):
            with self.subTest(updates=updates):
                self.assertEqual(self.driver.post(updates)[0], 400)
        self.assertEqual(self.driver.post(path="/v1/messages/batches")[0], 400)
        self.assertEqual(self.driver.post(token="wrong")[0], 400)
        self.assertEqual(self.driver.generation_calls(), [])

    def test_provider_overload_is_relayed_for_retry_and_does_not_block_later_calls(self):
        self.driver.upstream.status = 529
        self.driver.upstream.headers = [("content-type", "application/json"), ("retry-after", "3"),
                                        ("x-should-retry", "true")]
        status, body, headers = self.driver.post()
        self.assertEqual(status, 529)
        self.assertIn("overloaded_error", body)
        self.assertEqual((headers["retry-after"], headers["x-should-retry"]), ("3", "true"))
        self.assertEqual(self.driver.rows(), [])
        self.driver.upstream.status = 200
        self.assertEqual(self.driver.post()[0], 200)
        self.assertEqual(self.driver.rows(), [("claude-sonnet-5", 3000)])

    def test_transport_failure_is_retryable_and_does_not_block_later_calls(self):
        self.driver.upstream.error = ConnectionResetError()
        status, body, _ = self.driver.post()
        self.assertEqual(status, 502)
        self.assertIn("api_error", body)
        self.driver.upstream.error = None
        self.assertEqual(self.driver.post()[0], 200)

    def test_interrupted_stream_records_best_known_usage_and_keeps_serving(self):
        self.driver.upstream.complete = False
        self.assertEqual(self.driver.post({"stream": True})[0], 200)
        # message_start usage only: 1000 input + 1 output on Sonnet 5.
        self.assertEqual(self.driver.rows(), [("claude-sonnet-5", 2010)])
        self.driver.upstream.complete = True
        self.assertEqual(self.driver.post()[0], 200)

    def test_concurrent_calls_are_all_served(self):
        self.driver.upstream.hold = True
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(self.driver.post) for _ in range(3)]
            deadline = time.monotonic() + 5
            while len(self.driver.generation_calls()) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            in_flight = len(self.driver.generation_calls())
            self.driver.upstream.release.set()
            statuses = [f.result()[0] for f in futures]
        self.assertEqual(in_flight, 3)
        self.assertEqual(statuses, [200, 200, 200])
        self.assertEqual(len(self.driver.rows()), 3)

    def test_images_are_forwarded(self):
        status, _, _ = self.driver.post({"messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}
        ]}]})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.driver.generation_calls()), 1)

    def test_broken_ledger_does_not_stop_the_agent(self):
        Path(self.driver.ledger.path).write_bytes(b"invalid sqlite file")
        self.assertEqual(self.driver.post()[0], 200)

    def test_real_key_and_overrides_are_not_inherited_by_hermes(self):
        env = child_environment({"ANTHROPIC_API_KEY": "real-secret", "LLM_MODEL": "claude-opus-5",
                                 "HERMES_MAX_ITERATIONS": "9999"}, "local-token", 12345)
        self.assertNotIn("real-secret", str(env))
        self.assertNotIn("HERMES_MAX_ITERATIONS", env)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:12345")
        self.assertNotIn("LLM_MODEL", env)
        for name in ("OPENROUTER_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
            with self.subTest(name=name), self.assertRaises(Denied):
                child_environment({name: "alternate-secret"}, "local-token", 12345)


DB_URL = "postgresql://agent_ro:fake-db-secret@db.example.com:5432/taikan?sslmode=verify-full&sslrootcert=system"


class DatabaseBoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cost-guard-db-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_database_credential_never_reaches_hermes(self):
        inherited = {"TAIKAN_DB_READONLY_URL": DB_URL, "TAIKAN_DB_MCP_TOKEN": "stale-token"}
        env = child_environment(inherited, "local-token", 12345, {"TAIKAN_DB_MCP_TOKEN": "issued-token"})
        self.assertNotIn("TAIKAN_DB_READONLY_URL", env)
        self.assertNotIn("fake-db-secret", str(env))
        self.assertEqual(env["TAIKAN_DB_MCP_TOKEN"], "issued-token")
        self.assertNotIn("TAIKAN_DB_MCP_TOKEN", child_environment(inherited, "local-token", 12345))

    def test_only_eng_may_carry_the_database_credential(self):
        for bot in ("release", "mobile", "product", None):
            with self.subTest(bot=bot), self.assertRaises(Denied) as caught:
                start_db_gateway({"TAIKAN_DB_READONLY_URL": DB_URL, "BOT": bot}, self.root)
            self.assertNotIn("fake-db-secret", str(caught.exception))

    def test_misconfigured_credential_refuses_startup_and_absent_one_disables_tools(self):
        with self.assertRaises(Denied):
            start_db_gateway({"TAIKAN_DB_READONLY_URL": DB_URL.replace("verify-full", "require"), "BOT": "eng"},
                             self.root)
        self.assertEqual(start_db_gateway({"BOT": "eng"}, self.root), {})

    def test_private_directory_is_owner_only_and_replaces_a_planted_link(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir(mode=0o755)
        audit = self.root / "db-audit"
        audit.symlink_to(elsewhere)
        private_directory(audit)
        self.assertFalse(audit.is_symlink())
        self.assertEqual(stat.S_IMODE(audit.stat().st_mode), 0o700)
        self.assertEqual(audit.stat().st_uid, os.geteuid())
        self.assertEqual(stat.S_IMODE(elsewhere.stat().st_mode), 0o755)

    def test_hand_over_skips_supervisor_directories(self):
        files = [".hermes/state.db", "workspace/notes.md", "cost-guard/usage.sqlite3", "db-audit/queries-2026-12.jsonl"]
        for name in files:
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_text("x")
        keep = (self.root / "cost-guard", self.root / "db-audit")
        with mock.patch.object(cost_guard.os, "chown") as chown:
            hand_over_volume(self.root, os.getuid() + 1, os.getgid() + 1, keep=keep)
        changed = {Path(c.args[0]) for c in chown.call_args_list}
        for name in (".hermes", ".hermes/state.db", "workspace/notes.md"):
            self.assertIn(self.root / name, changed)
        for path in changed:
            self.assertFalse(any(path == k or k in path.parents for k in keep), path)


if __name__ == "__main__":
    unittest.main()
