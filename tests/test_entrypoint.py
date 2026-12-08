import json
import stat
import subprocess
import unittest

from entrypoint_driver import EntrypointDriver


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        self.driver = EntrypointDriver()
        self.addCleanup(self.driver.close)

    def test_agent_stays_off_until_owner_enables_it(self):
        result = self.driver.run(TAIKAN_AGENT_ENABLED=None)
        self.assertEqual(result.returncode, 0)
        self.assertIn("Agent disabled", result.stdout)
        self.assertFalse(self.driver.launched())
        self.assertFalse(self.driver.state_exists(".env"))

    def test_slack_starts_and_loads_git_assets(self):
        result = self.driver.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.driver.launched())
        self.assertEqual(self.driver.read_state("SOUL.md"), self.driver.source_asset("souls/eng.md"))
        self.assertTrue(self.driver.config_matches_asset())
        self.assertNotIn("fake-provider", self.driver.read_state(".env"))
        for secret in ("fake-provider", "fake-slack-bot", "fake-slack-app"):
            self.assertNotIn(secret, result.stdout + result.stderr)

    def test_legacy_credentials_cannot_enable_other_platforms(self):
        self.driver.given_state(".env", "TELEGRAM_BOT_TOKEN=fake-old-token\n")
        result = self.driver.run(
            TELEGRAM_BOT_TOKEN="fake-old-token",
            DISCORD_BOT_TOKEN="fake-discord",
            WHATSAPP_ENABLED="true",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in self.driver.environment_names():
            self.assertFalse(name.startswith(("TELEGRAM_", "DISCORD_", "WHATSAPP_")))
        for prefix in ("TELEGRAM_", "DISCORD_", "WHATSAPP_"):
            self.assertNotIn(prefix, self.driver.read_state(".env"))
        self.assertIn("SLACK_BOT_TOKEN", self.driver.environment_names())

    def test_restart_preserves_agent_state_but_refreshes_identity(self):
        persisted = {
            "memories/MEMORY.md": "remember this",
            "sessions/session.json": "existing session",
            "cron/jobs.json": "existing schedules",
            "state.db": "existing state",
            "auth.json": "existing auth",
            "mcp-tokens/sentry.json": "existing Sentry OAuth",
            ".initialized": "original initialization",
        }
        for path, content in persisted.items():
            self.driver.given_state(path, content)
        self.driver.given_state("SOUL.md", "stale identity")
        self.driver.given_state("config.yaml", "stale config")
        result = self.driver.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path, content in persisted.items():
            self.assertEqual(self.driver.read_state(path), content)
        self.assertEqual(self.driver.read_state("SOUL.md"), self.driver.source_asset("souls/eng.md"))

    def test_stored_provider_credentials_cannot_bypass_the_guard(self):
        guarded = {"source": "env:ANTHROPIC_API_KEY", "access_token": "taikan-local-old",
                   "base_url": "http://127.0.0.1:40000"}
        self.driver.given_state("auth.json", json.dumps({
            "version": 1,
            "providers": {"nous": {"access_token": "stored-oauth"}},
            "credential_pool": {
                "anthropic": [guarded,
                              {"source": "manual", "access_token": "sk-ant-stored", "base_url": "https://api.anthropic.com"},
                              {"source": "env:ANTHROPIC_API_KEY", "access_token": "sk-ant-pre-guard",
                               "base_url": "https://api.anthropic.com"}],
                "openrouter": [{"source": "manual", "access_token": "sk-or-stored"}],
            },
        }))
        self.driver.given_state("mcp-tokens/sentry.json", "existing Sentry OAuth")
        result = self.driver.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        store = json.loads(self.driver.read_state("auth.json"))
        self.assertEqual(store["credential_pool"], {"anthropic": [guarded]})
        self.assertEqual(store["providers"], {})
        self.assertEqual(self.driver.read_state("mcp-tokens/sentry.json"), "existing Sentry OAuth")

    def test_incomplete_slack_setup_is_rejected_without_fallback(self):
        cases = [
            {"SLACK_BOT_TOKEN": None},
            {"SLACK_APP_TOKEN": None},
            {"SLACK_BOT_TOKEN": None, "SLACK_APP_TOKEN": None, "TELEGRAM_BOT_TOKEN": "fake-old-token"},
        ]
        for settings in cases:
            with self.subTest(settings=settings):
                result = self.driver.run(**settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Slack requires both", result.stderr)
                self.assertFalse(self.driver.launched())

    def test_missing_or_empty_owner_allowlist_is_rejected(self):
        for value in (None, "", " , "):
            with self.subTest(value=value):
                result = self.driver.run(SLACK_ALLOWED_USERS=value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Set SLACK_ALLOWED_USERS", result.stderr)
                self.assertFalse(self.driver.launched())

    def test_allow_all_cannot_override_owner_restriction(self):
        for name in ("GATEWAY_ALLOW_ALL_USERS", "SLACK_ALLOW_ALL_USERS"):
            with self.subTest(name=name):
                result = self.driver.run(**{name: "true"})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("allow-all must be disabled", result.stderr)
                self.assertFalse(self.driver.launched())

    def test_release_bot_keeps_its_credential_boundary(self):
        result = self.driver.run(
            BOT="release", TAIKAN_RELEASE_API_URL="https://example.invalid",
            TAIKAN_RELEASE_ASSISTANT_TOKEN="fake-release", GITHUB_TOKEN="fake-github",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("release bot refuses unexpected privileged variable GITHUB_TOKEN", result.stderr)
        self.assertFalse(self.driver.launched())
        self.assertNotIn("fake-github", result.stdout + result.stderr)

    MOBILE = {
        "BOT": "mobile",
        "TAIKAN_MOBILE_GITHUB_TOKEN": "fake-mobile-github",
        "TAIKAN_MOBILE_ASC_KEY_ID": "fake-asc-key-id",
        "TAIKAN_MOBILE_ASC_ISSUER_ID": "fake-asc-issuer",
        "TAIKAN_MOBILE_ASC_KEY_P8_BASE64": "ZmFrZS1wOA==",
        "TAIKAN_MOBILE_PLAY_SERVICE_ACCOUNT_JSON_BASE64": "e30=",
    }

    def test_mobile_bot_requires_every_scoped_credential(self):
        for name in self.MOBILE.keys() - {"BOT"}:
            with self.subTest(name=name):
                result = self.driver.run(**(self.MOBILE | {name: None}))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"mobile bot requires {name}", result.stderr)
                self.assertFalse(self.driver.launched())

    def test_mobile_bot_refuses_broader_credentials(self):
        for name in ("GITHUB_TOKEN", "EXPO_TOKEN", "ASC_KEY_ID", "TAIKAN_RELEASE_ASSISTANT_TOKEN",
                     "TAIKAN_AGENT_KEY"):
            with self.subTest(name=name):
                result = self.driver.run(**self.MOBILE, **{name: "fake-broad"})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"mobile bot refuses unexpected privileged variable {name}", result.stderr)
                self.assertFalse(self.driver.launched())
                self.assertNotIn("fake-broad", result.stdout + result.stderr)

    def test_release_bot_refuses_mobile_credentials(self):
        result = self.driver.run(
            BOT="release", TAIKAN_RELEASE_API_URL="https://example.invalid",
            TAIKAN_RELEASE_ASSISTANT_TOKEN="fake-release", TAIKAN_MOBILE_GITHUB_TOKEN="fake-mobile",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("release bot refuses unexpected privileged variable TAIKAN_MOBILE_GITHUB_TOKEN", result.stderr)
        self.assertFalse(self.driver.launched())

    def test_mobile_bot_starts_with_credentials_available_to_its_client(self):
        result = self.driver.run(**self.MOBILE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.driver.launched())
        env = self.driver.read_state(".env").splitlines()
        for name, value in self.MOBILE.items():
            if name != "BOT":
                self.assertIn(f"{name}={value}", env)
                self.assertNotIn(value, result.stdout + result.stderr)
        self.assertEqual(self.driver.read_state("SOUL.md"), self.driver.source_asset("souls/mobile.md"))

    DB_URL = "postgresql://agent_ro:fake-db-secret@db.example.com:5432/taikan?sslmode=verify-full&sslrootcert=system"

    def test_database_credential_stays_with_the_supervisor(self):
        result = self.driver.run(TAIKAN_DB_READONLY_URL=self.DB_URL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.driver.launched())
        names = self.driver.environment_names()
        self.assertNotIn("TAIKAN_DB_READONLY_URL", names)
        self.assertIn("TAIKAN_DB_MCP_TOKEN", names)
        self.assertNotIn("fake-db-secret", self.driver.read_state(".env"))
        self.assertNotIn("fake-db-secret", result.stdout + result.stderr)

    def test_narrow_bots_refuse_the_database_credential(self):
        release = {"BOT": "release", "TAIKAN_RELEASE_API_URL": "https://example.invalid",
                   "TAIKAN_RELEASE_ASSISTANT_TOKEN": "fake-release"}
        for settings in (release, self.MOBILE):
            with self.subTest(bot=settings["BOT"]):
                result = self.driver.run(**settings, TAIKAN_DB_READONLY_URL=self.DB_URL)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Only the eng bot may carry TAIKAN_DB_READONLY_URL", result.stderr)
                self.assertFalse(self.driver.launched())
                self.assertNotIn("fake-db-secret", result.stdout + result.stderr)

    def test_sentry_dsn_reaches_eng_and_narrow_bots_refuse_it(self):
        dsn = "https://fake-public-key@o0.ingest.de.sentry.io/1"
        result = self.driver.run(SENTRY_DSN=dsn)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SENTRY_DSN", self.driver.environment_names())
        self.assertNotIn(dsn, result.stdout + result.stderr)
        release = {"BOT": "release", "TAIKAN_RELEASE_API_URL": "https://example.invalid",
                   "TAIKAN_RELEASE_ASSISTANT_TOKEN": "fake-release"}
        for settings in (release, self.MOBILE):
            with self.subTest(bot=settings["BOT"]):
                result = self.driver.run(**settings, SENTRY_DSN=dsn)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("refuses unexpected privileged variable SENTRY_DSN", result.stderr)

    def test_github_token_reaches_gh_and_git_and_is_revoked_when_removed(self):
        # Hermes strips GITHUB_TOKEN from terminal commands; gh/git need a stored copy.
        hosts = self.driver.home / ".config/gh/hosts.yml"
        result = self.driver.run(GITHUB_TOKEN="fake-github")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("oauth_token: fake-github", hosts.read_text())
        self.assertEqual(stat.S_IMODE(hosts.stat().st_mode), 0o600)
        helpers = subprocess.run(
            ["git", "config", "--file", str(self.driver.home / ".gitconfig"),
             "--get-all", "credential.https://github.com.helper"],
            capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        self.assertEqual(helpers, ["!gh auth git-credential"])
        self.assertNotIn("fake-github", result.stdout + result.stderr)

        result = self.driver.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(hosts.exists())
