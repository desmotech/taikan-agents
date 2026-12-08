import stat
import sys
import unittest

from autodeploy_driver import SLACK_TOKEN, TOKEN, AutodeployDriver


BUILD = ["compose", "build", "eng"]


def up(bot):
    return ["compose", "up", "-d", "--no-build", "--force-recreate", bot]


@unittest.skipUnless(sys.platform.startswith("linux"), "the box script targets the Linux box")
class AutodeployRunTests(unittest.TestCase):
    def setUp(self):
        self.driver = AutodeployDriver()
        self.addCleanup(self.driver.close)
        self.deployed = self.driver.commit()
        self.driver.given_deployed(self.deployed)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for secret in (TOKEN, SLACK_TOKEN):
            self.assertNotIn(secret, result.stdout + result.stderr)

    def test_main_without_green_ci_deploys_nothing(self):
        self.driver.given_bot("eng")
        for status, conclusion in (("in_progress", None), ("completed", "failure")):
            with self.subTest(conclusion=conclusion):
                head = self.driver.commit(self.deployed, {"souls/eng.md": f"new soul {status}\n"})
                self.driver.given_main(head, status, conclusion)
                result = self.driver.run("run")
                self.assert_ok(result)
                self.assertEqual(self.driver.docker_actions(), [])
                self.assertEqual(self.driver.repo_file("souls/eng.md"), "eng soul\n")
                self.assertEqual(self.driver.state("deployed-sha"), self.deployed)
                self.assertFalse(any("/tarball/" in c["url"] for c in self.driver.github_calls()))

    def test_already_staged_main_is_a_no_op(self):
        self.driver.given_bot("eng")
        self.driver.given_main(self.deployed)
        result = self.driver.run("run")
        self.assert_ok(result)
        self.assertEqual(self.driver.docker_calls(), [])
        self.assertEqual([c["bearer"] for c in self.driver.github_calls()], [[TOKEN]])

    def test_docs_only_change_is_recorded_without_build_or_restart(self):
        self.driver.given_bot("eng")
        head = self.driver.commit(self.deployed, {"docs/RUNBOOK.md": "new runbook\n", "README.md": "new readme\n",
                                                  "docs/NEW.md": "added\n"})
        self.driver.given_main(head)
        result = self.driver.run("run")
        self.assert_ok(result)
        self.assertEqual(self.driver.docker_actions(), [])
        self.assertEqual(self.driver.state("deployed-sha"), head)
        self.assertEqual(self.driver.state("staged-sha"), head)
        self.assertEqual(self.driver.repo_file("docs/RUNBOOK.md"), "new runbook\n")

    def test_soul_change_rebuilds_and_restarts_idle_bot(self):
        self.driver.given_bot("eng", slack=True)
        head = self.driver.commit(self.deployed, {"souls/eng.md": "new soul\n", "docs/RUNBOOK.md": "new runbook\n"})
        self.driver.given_main(head)
        result = self.driver.run("run")
        self.assert_ok(result)
        self.assertEqual(self.driver.docker_actions(), [BUILD, up("eng")])
        self.assertEqual(self.driver.docker_shas(), {head})
        self.assertEqual(self.driver.state("deployed-sha"), head)
        self.assertEqual(self.driver.repo_file("souls/eng.md"), "new soul\n")
        self.assertIsNone(self.driver.state("pending"))
        [notice] = self.driver.slack_messages()
        self.assertEqual(notice["bearer"], [SLACK_TOKEN])
        self.assertIn(head[:12], notice["body"])
        self.assertEqual(self.driver.leftovers(), [])

    def test_disabled_bots_are_built_but_never_started(self):
        self.driver.given_bot("eng", enabled=False, running=False)
        self.driver.given_bot("product", enabled=False, running=True)
        head = self.driver.commit(self.deployed, {"Dockerfile": "FROM python:3.12-slim\n"})
        self.driver.given_main(head)
        result = self.driver.run("run")
        self.assert_ok(result)
        self.assertEqual(self.driver.docker_actions(), [BUILD, ["compose", "stop", "product"]])
        self.assertEqual(self.driver.state("deployed-sha"), head)

    def test_enabled_but_stopped_bot_stays_stopped(self):
        self.driver.given_bot("eng", enabled=True, running=False)
        head = self.driver.commit(self.deployed, {"souls/eng.md": "new soul\n"})
        self.driver.given_main(head)
        result = self.driver.run("run")
        self.assert_ok(result)
        self.assertEqual(self.driver.docker_actions(), [BUILD])
        self.assertIn("never starts a bot", result.stdout)

    def test_busy_bot_is_deferred_then_restarted_after_the_deferral_limit(self):
        self.driver.given_bot("eng", busy=True)
        head = self.driver.commit(self.deployed, {"souls/eng.md": "new soul\n"})
        self.driver.given_main(head)

        self.assert_ok(self.driver.run("run"))
        self.assertEqual(self.driver.docker_actions(), [BUILD])
        self.assertEqual(self.driver.state("pending"), "eng")
        self.assertEqual(self.driver.state("staged-sha"), head)
        self.assertEqual(self.driver.state("deployed-sha"), self.deployed)

        result = self.driver.run("run")
        self.assert_ok(result)
        self.assertEqual(self.driver.docker_actions(), [BUILD], "a deferred restart must not rebuild")
        self.assertIn("restart deferred", result.stdout)

        self.driver.given_pending_since_minutes_ago(61)
        result = self.driver.run("run")
        self.assert_ok(result)
        self.assertEqual(self.driver.docker_actions(), [BUILD, up("eng")])
        self.assertEqual(self.driver.state("deployed-sha"), head)
        self.assertIsNone(self.driver.state("pending"))

    def test_deferred_bot_restarts_as_soon_as_it_is_idle(self):
        self.driver.given_bot("eng", busy=True)
        head = self.driver.commit(self.deployed, {"souls/eng.md": "new soul\n"})
        self.driver.given_main(head)
        self.assert_ok(self.driver.run("run"))
        self.driver.given_busy("eng", False)
        self.assert_ok(self.driver.run("run"))
        self.assertEqual(self.driver.docker_actions(), [BUILD, up("eng")])
        self.assertEqual(self.driver.state("deployed-sha"), head)

    def test_docs_commit_on_top_of_a_pending_restart_keeps_the_restart(self):
        self.driver.given_bot("eng", busy=True)
        code = self.driver.commit(self.deployed, {"souls/eng.md": "new soul\n"})
        self.driver.given_main(code)
        self.assert_ok(self.driver.run("run"))
        docs = self.driver.commit(code, {"docs/RUNBOOK.md": "new runbook\n"})
        self.driver.given_main(docs)
        self.driver.given_busy("eng", False)
        self.assert_ok(self.driver.run("run"))
        self.assertEqual(self.driver.docker_actions(), [BUILD, BUILD, up("eng")])
        self.assertEqual(self.driver.state("deployed-sha"), docs)

    def test_held_lock_skips_the_run(self):
        self.driver.given_bot("eng")
        self.driver.given_main(self.driver.commit(self.deployed, {"souls/eng.md": "new soul\n"}))
        self.driver.given_lock_held()
        result = self.driver.run("run")
        self.assert_ok(result)
        self.assertIn("another deploy holds", result.stdout)
        self.assertEqual(self.driver.github_calls(), [])
        self.assertEqual(self.driver.docker_calls(), [])

    def test_failed_download_leaves_the_deployed_tree_untouched(self):
        self.driver.given_bot("eng", slack=True)
        self.driver.given_main(self.driver.commit(self.deployed, {"souls/eng.md": "new soul\n"}))
        self.driver.given_download_fails()
        for _ in range(2):
            result = self.driver.run("run")
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(TOKEN, result.stdout + result.stderr)
        self.assertEqual(self.driver.repo_file("souls/eng.md"), "eng soul\n")
        self.assertEqual(self.driver.state("staged-sha"), self.deployed)
        self.assertEqual(self.driver.leftovers(), [])
        self.assertEqual(self.driver.docker_calls(), [])
        self.assertEqual(len(self.driver.slack_messages()), 1, "a repeated failure is reported once")

    def test_failed_build_is_retried_on_the_next_run(self):
        self.driver.given_bot("eng")
        head = self.driver.commit(self.deployed, {"souls/eng.md": "new soul\n"})
        self.driver.given_main(head)
        (self.driver.shims / "fail_build").touch()
        self.assertNotEqual(self.driver.run("run").returncode, 0)
        self.assertIsNone(self.driver.state("staged-sha"))
        (self.driver.shims / "fail_build").unlink()
        self.assert_ok(self.driver.run("run"))
        self.assertEqual(self.driver.docker_actions(), [BUILD, BUILD, up("eng")])
        self.assertEqual(self.driver.state("deployed-sha"), head)

    def test_manual_deploy_restarts_its_bot_now_and_queues_busy_others(self):
        self.driver.given_bot("eng", busy=True)
        self.driver.given_bot("product", busy=True)
        head = self.driver.commit(self.deployed, {"souls/eng.md": "new soul\n"})
        result = self.driver.run("deploy", "--sha", head, "--bot", "eng",
                                 "--tar", str(self.driver.shipped_archive(head)))
        self.assert_ok(result)
        self.assertEqual(self.driver.docker_actions(), [BUILD, up("eng")])
        self.assertEqual(self.driver.state("pending"), "product")
        self.assertEqual(self.driver.state("staged-sha"), head)
        self.assertEqual(self.driver.state("deployed-sha"), self.deployed)
        self.assertEqual(self.driver.github_calls(), [])

        self.driver.given_main(head)
        self.driver.given_busy("product", False)
        self.assert_ok(self.driver.run("run"))
        self.assertEqual(self.driver.docker_actions(), [BUILD, up("eng"), up("product")])
        self.assertEqual(self.driver.state("deployed-sha"), head)

    def test_manual_deploy_settles_an_earlier_pending_restart_of_its_bot(self):
        self.driver.given_bot("eng", busy=True)
        queued = self.driver.commit(self.deployed, {"souls/eng.md": "new soul\n"})
        self.driver.given_main(queued)
        self.assert_ok(self.driver.run("run"))
        self.assertEqual(self.driver.state("pending"), "eng")
        head = self.driver.commit(queued, {"config/eng.yaml": "timezone: Asia/Jerusalem\n# changed\n"})
        result = self.driver.run("deploy", "--sha", head, "--bot", "eng",
                                 "--tar", str(self.driver.shipped_archive(head)))
        self.assert_ok(result)
        self.assertEqual(self.driver.docker_actions(), [BUILD, BUILD, up("eng")])
        self.assertIsNone(self.driver.state("pending"))
        self.assertIsNone(self.driver.state("pending-since"))
        self.assertEqual(self.driver.state("deployed-sha"), head)


@unittest.skipUnless(sys.platform.startswith("linux"), "the box script targets the Linux box")
class AutodeployInstallTests(unittest.TestCase):
    def setUp(self):
        self.driver = AutodeployDriver()
        self.addCleanup(self.driver.close)
        (self.driver.root / "autodeploy.env").unlink()

    def test_install_stores_token_privately_and_leaves_timer_off(self):
        result = self.driver.run("install", stdin=TOKEN + "\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        config = self.driver.root / "autodeploy.env"
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        self.assertEqual(config.read_text(), f"AUTODEPLOY_GITHUB_TOKEN={TOKEN}\n")
        service = (self.driver.systemd / "taikan-agents-autodeploy.service").read_text()
        self.assertIn(f"ExecStart={self.driver.root}/autodeploy/autodeploy.sh run", service)
        self.assertTrue((self.driver.systemd / "taikan-agents-autodeploy.timer").exists())
        self.assertTrue((self.driver.state_dir / "autodeploy.sh").exists())
        self.assertEqual(self.driver.systemctl_calls(), [["daemon-reload"]])

    def test_reinstall_with_enable_keeps_token_and_starts_timer(self):
        self.assertEqual(self.driver.run("install", stdin=TOKEN + "\n").returncode, 0)
        result = self.driver.run("install", "--enable", stdin="\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.driver.root / "autodeploy.env").read_text(), f"AUTODEPLOY_GITHUB_TOKEN={TOKEN}\n")
        self.assertEqual(self.driver.systemctl_calls()[-1], ["enable", "--now", "taikan-agents-autodeploy.timer"])

    def test_enable_without_token_is_refused(self):
        result = self.driver.run("install", "--enable", stdin="\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(["enable", "--now", "taikan-agents-autodeploy.timer"], self.driver.systemctl_calls())


if __name__ == "__main__":
    unittest.main()
