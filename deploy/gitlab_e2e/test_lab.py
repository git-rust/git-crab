"""Disposable QA provisioning, without a real database, Docker or HTTP."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import lab
else:
    import lab


ORIGIN = "http://127.0.0.1:12345"


class Lab(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for item in ("qa-browser/bin/chromedriver", "qa-browser/bin/chrome", "ruby/bin/bundle", "ruby/bin/ruby", "forge-server",
                     "source/qa/Gemfile"):
            path = self.root / item
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(mode=0o700)
        (self.root / "chromedriver").symlink_to(self.root / "qa-browser/bin/chromedriver")
        (self.root / "gems").mkdir()
        env = patch.dict(os.environ, GITHUB_ACTIONS="true", RUNNER_TEMP=str(self.root),
                         FORGE_BIN=str(self.root / "forge-server"),
                         QA_RSPEC_DRY_RUN="true", SPEC_OPTS="--dry-run", RSPEC_OPTS="--dry-run",
                         GITHUB_TOKEN="not-for-qa", DATABASE_URL="not-the-lab")
        env.start()
        self.addCleanup(env.stop)
        self.config = dict(ce_network=None, ce_config="", forge_env={}, qa_env={})
        self.mock(lab.integrations, "services", return_value=nullcontext(self.config))
        self.runner = self.mock(lab.integrations, "runner", return_value=nullcontext({"QA_RUNNER": "yes"}))
        self.api = self.mock(lab.native, "api", side_effect=self.provision)
        self.command = self.mock(lab.ce_lab, "run", side_effect=self.cli)
        self.private = {
            "FORGE_TEST_CE_URL": ORIGIN, "QA_PEER_USERNAME": "rollbackpeer",
            "QA_PEER_PASSWORD": "peer-password", "QA_PEER_TOKEN": "peer-token",
            "QA_TOKEN": "bootstrap-token",
        }
        self.real_disposable = lab.ce_lab.disposable
        self.ce = self.mock(lab.ce_lab, "disposable", return_value=nullcontext((self.private, "target")))
        self.cluster = self.mock(lab.native.smoke, "cluster", return_value=nullcontext("fresh-db"))
        self.app = self.mock(lab.native.smoke, "application", return_value=nullcontext(ORIGIN))

    def mock(self, module, name, **options):
        replacement = patch.object(module, name, **options)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def provision(self, url, token, path, method="GET", payload=None):
        if path == "/user":
            self.assertEqual((url, token, method), (ORIGIN, "admin-token", "GET"))
            return 200, dict(username="qaadmin", is_admin=True)
        self.assertEqual((url, method), (ORIGIN, "POST"))
        if path == "/groups":
            self.assertEqual((token, payload["visibility"]), ("peer-token", "public"))
            return 201, payload
        self.assertEqual(token, "bootstrap-token")
        if path == "/users":
            self.assertTrue(payload["admin"])
            return 201, dict(id=9, username="qaadmin", is_admin=True)
        self.assertEqual(path, "/users/9/personal_access_tokens")
        return 201, {"token": "admin-token"}

    def cli(self, binary, command, *args, **kwargs):
        if command == "--version":
            return "postgres (PostgreSQL) 16.4"
        self.assertEqual(Path(binary), self.root / "forge-server")
        self.assertEqual(kwargs["env"]["DATABASE_URL"], "fresh-db")
        if command == "create-user":
            return "admin-token" if args == ("qaadmin",) else "peer-token"
        if command == "set-password":
            self.assertTrue(kwargs["data"].endswith(b"\n"))
        return ""

    def check_qa(self, url, env):
        self.assertEqual((url, env["QA_GITLAB_URL"]), (ORIGIN, ORIGIN))
        self.assertEqual((env["GITLAB_USERNAME"], env["GITLAB_ADMIN_USERNAME"]), ("rollbackpeer", "qaadmin"))
        self.assertEqual((env["GITLAB_QA_ACCESS_TOKEN"], env["GITLAB_QA_ADMIN_ACCESS_TOKEN"]),
                         ("peer-token", "admin-token"))
        self.assertNotEqual(env["GITLAB_PASSWORD"], env["GITLAB_ADMIN_PASSWORD"])
        self.assertTrue(env["GITLAB_SANDBOX_NAME"])
        self.assertEqual((env["QA_NO_ADMIN_ENV"], env["QA_CREATE_UNIQUE_TEST_USERS"]), ("false", "false"))
        self.assertEqual((env["QA_BROWSER"], env["WEBDRIVER_HEADLESS"]), ("chrome", "true"))
        self.assertEqual(env["SE_BROWSER_PATH"], str(self.root / "qa-browser/bin/chrome"))
        self.assertEqual(env["CHROME_BIN"], env["SE_BROWSER_PATH"])
        self.assertIn(str(self.root / "qa-browser/bin"), env["PATH"].split(os.pathsep))
        self.assertNotIn("SE_CHROMEDRIVER", env)
        self.assertEqual(env["BUNDLE_GEMFILE"], str(self.root / "source/qa/Gemfile"))
        for key in ("QA_RSPEC_DRY_RUN", "SPEC_OPTS", "RSPEC_OPTS", "DATABASE_URL", "GITHUB_TOKEN"):
            self.assertNotIn(key, env)
        self.assertNotIn("bootstrap-token", env.values())

    def test_gitcrab_uses_temporary_pg_and_separate_accounts_each_time(self):
        homes = []
        for _ in range(2):
            with lab.lab(self.root, "gitcrab", "ordinary", "chrome") as (url, env):
                self.check_qa(url, env)
                homes.append(Path(env["HOME"]))
                self.assertTrue(homes[-1].is_dir())
            self.assertFalse(homes[-1].exists())
        self.assertNotEqual(*homes)
        self.assertEqual(self.cluster.call_count, 2)
        self.assertEqual(self.app.call_count, 2)
        self.assertEqual(sum(call.args[1] == "grant-instance-admin" for call in self.command.call_args_list), 2)
        self.runner.assert_not_called()
        self.ce.assert_not_called()

    def test_ce_retry_uses_the_new_lab_tempdir(self):
        self.ce.side_effect = self.real_disposable
        self.mock(lab.ce_lab, "empty", return_value=True)
        relay = self.mock(lab.ce_lab, "Lab")
        relay.return_value.__enter__.return_value.server_address = ("127.0.0.1", 12345)
        private = {k: v for k, v in self.private.items() if k != "FORGE_TEST_CE_URL"}
        setup = self.mock(lab.ce_lab, "setup", return_value=(private, "target"))
        config = {"services": {"gitlab": {"image": lab.ce_lab.PIN, "volumes": [{"type": "volume"}],
                                          "environment": {"GITLAB_OMNIBUS_CONFIG": ""}}}}
        self.command.side_effect = [json.dumps(config), "", ""] * 2
        with patch.object(tempfile, "tempdir", None):
            for _ in range(2):
                with lab.lab(self.root, "gitlab", "webhooks", "chrome") as (_, env):
                    overlay = Path(setup.call_args.args[0][-1])
                    self.assertTrue(overlay.is_file())
                    self.assertEqual(overlay.parent.parent, Path(env["TMPDIR"]))
                self.assertFalse(overlay.parent.parent.exists())
            self.assertIsNone(tempfile.tempdir)

    def test_lab_restores_the_host_tempdir_after_failure(self):
        def interrupted_attempt():
            with lab.lab(self.root, "gitcrab", "ordinary", "chrome") as (_, env):
                self.assertEqual(tempfile.gettempdir(), env["TMPDIR"])
                raise RuntimeError("interrupted")

        with patch.object(tempfile, "tempdir", str(self.root)):
            self.assertRaisesRegex(RuntimeError, "^interrupted$", interrupted_attempt)
            self.assertEqual(tempfile.tempdir, str(self.root))

    def test_gitlab_no_host_db_and_explicit_runner(self):
        self.config.update(ce_network="internal-test", ce_config="smtp", qa_env={"QA_SERVICE": "local"})
        with lab.lab(self.root, "gitlab", "smtp", "chrome", services=["runner"]) as (url, env):
            self.check_qa(url, env)
            self.assertEqual((env["QA_SERVICE"], env["QA_RUNNER"]), ("local", "yes"))
            self.assertEqual(self.runner.call_args.args[-2:], (ORIGIN, "admin-token"))
        self.assertEqual(self.ce.call_args.kwargs["ce_network"], "internal-test")
        self.assertEqual(self.ce.call_args.kwargs["ce_config"], "smtp")
        self.cluster.assert_not_called()
        self.app.assert_not_called()

    def test_runner_gate_receives_host_metadata_but_qa_does_not(self):
        host = dict(GITLAB_E2E_TRUSTED_RUNNER="1", GITHUB_EVENT_NAME="schedule",
                    RUNNER_ENVIRONMENT="github-hosted", GITHUB_REF="refs/heads/main",
                    GITHUB_REPOSITORY="git-rust/git-crab")
        with patch.dict(os.environ, host), lab.lab(
            self.root, "gitcrab", "ordinary", "chrome", services=["privileged_runner"]
        ) as (_, env):
            self.assertTrue(lab.integrations.runner_allowed())
            self.assertTrue(set(host).isdisjoint(env))
            server = self.app.call_args.args[1]
            self.assertTrue(set(host).isdisjoint(server))
            self.assertNotIn("DOCKER_HOST", server)
            self.assertEqual(env["QA_RUNNER"], "yes")

    def test_invalid_pg_version_aborts_before_db_creation(self):
        self.command.side_effect = None
        self.command.return_value = "postgres (PostgreSQL) 15.4"
        with self.assertRaises(ValueError), lab.lab(self.root, "gitcrab", "ordinary", "chrome"):
            self.fail("unexpected server")
        self.cluster.assert_not_called()
        self.assertEqual(os.environ["DATABASE_URL"], "not-the-lab")

    def test_missing_paired_chrome_fails_before_provisioning(self):
        (self.root / "qa-browser/bin/chrome").unlink()
        with self.assertRaises(ValueError), lab.lab(self.root, "gitlab", "ordinary", "chrome"):
            self.fail("unexpected system browser")
        self.ce.assert_not_called()

    def test_webhook_chrome_keeps_nss_for_qa_only(self):
        driver = self.root / "qa-browser/bin/chromedriver"
        driver.write_text("""#!/bin/sh
set -eu
test -z "${LD_PRELOAD+x}${NSS_WRAPPER_HOSTS+x}"
test "$#" -eq 3
test "$1" = "--port=4567"
test "$2" = 'a b *'
test -z "$3"
test "$CHROME_BIN" = "$SE_BROWSER_PATH"
""")
        self.config["qa_env"].update(LD_PRELOAD="", NSS_WRAPPER_HOSTS="synthetic-hosts")
        for target in ("gitlab", "gitcrab"):
            with self.subTest(target=target), lab.lab(self.root, target, "webhooks", "chrome") as (url, env):
                self.check_qa(url, env)
                launcher = Path(env["HOME"]) / "webdriver/chromedriver"
                self.assertEqual(shutil.which("chromedriver", path=env["PATH"]), str(launcher))
                self.assertEqual(launcher.stat().st_mode & 0o777, 0o700)
                check = subprocess.run(["chromedriver", "--port=4567", "a b *", ""], env=env,
                                       capture_output=True, timeout=5)
                self.assertEqual((check.returncode, check.stdout, check.stderr), (0, b"", b""))
                self.assertEqual(env["NSS_WRAPPER_HOSTS"], "synthetic-hosts")
                self.assertIn("LD_PRELOAD", env)
            self.assertFalse(launcher.exists())
        with lab.lab(self.root, "gitlab", "ordinary", "chrome") as (_, env):
            self.assertEqual(shutil.which("chromedriver", path=env["PATH"]), str(driver))

    def test_local_chromium_path_is_explicit(self):
        (self.root / "qa-browser/bin/chrome").unlink()
        chromium = self.root / "chromium"
        chromium.touch(mode=0o700)
        with patch.dict(os.environ, PATH=str(self.root), GITHUB_ACTIONS="false"), \
                lab.lab(self.root, "gitlab", "ordinary", "chrome") as (_, env):
            self.assertEqual(env["SE_BROWSER_PATH"], str(chromium))

    def test_external_address_is_rejected_before_provisioning(self):
        self.private["FORGE_TEST_CE_URL"] = "https://example.invalid"
        with self.assertRaises(ValueError), lab.lab(self.root, "gitlab", "ordinary", "chrome"):
            self.fail("unexpected server")
        self.api.assert_not_called()

    def test_metrics_use_two_local_relays_for_the_verified_container(self):
        self.command.side_effect = None
        self.command.return_value = '[{"NetworkSettings":{"Networks":{"n":{"IPAddress":"172.17.0.4"}}}}]'
        relay = self.mock(lab.ce_lab, "Lab")
        self.mock(lab.ce_lab.threading, "Thread")
        with lab.lab(self.root, "gitlab", "metrics", "chrome") as (url, env):
            self.check_qa(url, env)
        self.assertEqual({call.args[0] for call in relay.call_args_list},
                         {("127.0.0.1", 8082), ("127.0.0.1", 8083)})
        self.assertEqual(relay.return_value.__enter__.return_value.shutdown.call_count, 2)

    def test_repository_storage_has_two_local_gitaly_paths_and_real_log_access(self):
        with lab.lab(self.root, "gitlab", "repository_storage", "chrome") as (url, env):
            self.check_qa(url, env)
            self.assertEqual(env["QA_GITALY_NON_CLUSTER_STORAGE"], "default")
            self.assertEqual(env["QA_ADDITIONAL_REPOSITORY_STORAGE"], "secondary")
            self.assertNotIn("QA_PRAEFECT_REPOSITORY_STORAGE", env)
            self.assertEqual(env["DOCKER_HOST"], "unix:///var/run/docker.sock")
        options = self.ce.call_args.kwargs
        self.assertTrue(options["repository_storage"])
        self.assertIsNone(options["ce_network"])
        config = options["ce_config"]
        self.assertNotIn("praefect", config.lower())
        self.assertIn("listen_addr: '127.0.0.1:8075'", config)
        for storage, directory in (("default", "gitaly"), ("secondary", "secondary")):
            self.assertIn(f"name: '{storage}'", config)
            self.assertIn(f"/var/opt/gitlab/git-data/{directory}/repositories", config)

    def test_storage_never_inspects_docker_for_gitcrab(self):
        with self.assertRaises(ValueError), lab.lab(self.root, "gitcrab", "repository_storage", "chrome"):
            self.fail("unexpected server")
        self.ce.assert_not_called()
        self.command.assert_not_called()

    def test_import_uses_a_separate_private_ce_source_and_shared_fixture(self):
        self.config["ce_network"] = "import-test"
        self.ce.side_effect = [nullcontext((self.private, cid)) for cid in ("target", "source")]
        self.command.side_effect = None
        self.command.return_value = '[{"NetworkSettings":{"Networks":{"n":{"IPAddress":"172.17.0.8"}}}}]'
        with lab.lab(self.root, "gitlab", "migrations", "chrome") as (url, env):
            self.check_qa(url, env)
            self.assertEqual(env["QA_IMPORT_SOURCE_URL"], "http://172.17.0.8:8080")
            self.assertIn("172.17.0.8", env["no_proxy"])
        self.assertEqual(self.ce.call_count, 2)
        self.assertEqual([call.kwargs["ce_network"] for call in self.ce.call_args_list], ["import-test"] * 2)
        cmd, = [call for call in self.command.call_args_list if "exec" in call.args]
        self.assertIn("source", cmd.args)
        self.assertNotIn("admin-token", str(cmd.args))
        self.assertEqual(cmd.kwargs["data"], b"admin-token")
        self.api.assert_any_call(ORIGIN, "admin-token", "/user")


class Browser(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.qa = self.root / "source/qa"
        self.qa.mkdir(parents=True)
        (self.qa / "Gemfile").touch()
        (self.root / "gems").mkdir()
        self.bin = self.root / "qa-browser/bin"
        self.bin.mkdir(parents=True)
        for driver in ("chromedriver", "geckodriver"):
            (self.root / driver).symlink_to(self.bin / driver)
        (self.root / "ruby/bin").mkdir(parents=True)
        self.script(self.root / "timeout", 'shift 2; exec "$@"')
        self.script(self.bin / "chrome", "exit 1")
        self.script(self.bin / "chromedriver", 'echo "ChromeDriver 138.0.7204.183 (build)"')
        self.script(self.bin / "geckodriver", "exit 1")
        self.script(self.root / "ruby/bin/bundle", """
[[ $1 == exec && $2 == ruby && $3 == */ce_qa_browser.rb ]]
[[ $BUNDLE_GEMFILE == "$PWD/Gemfile" && $BUNDLE_FROZEN == true && $SE_OFFLINE == true ]]
[[ $HOME == "$TMPDIR" && -z ${QA_TOKEN:-}${SE_CHROMEDRIVER:-} ]]
if [[ $QA_BROWSER == chrome ]]; then
    [[ $SE_BROWSER_PATH == "$CHROME_BIN" && -x $SE_BROWSER_PATH ]]
    [[ -x "$(command -v chromedriver)" ]]
else
    [[ -x $SE_GECKODRIVER && -z ${SE_BROWSER_PATH:-} ]]
fi
echo hidden-diagnostic >&2
exec ruby "$3"
""")
        (self.qa / "qa.rb").write_text("""
module QA; end
module QA::Runtime
  def self.define(*args); end
  def self.configure!; end
  def self.browser; ENV.fetch('QA_BROWSER').to_sym; end
  Scenario = Browser = Env = self
end
module Capybara
  class Session
    attr_reader :driver, :current_url
    def initialize(browser)
      version, driver_version = File.read('versions').split
      caps = Struct.new(:browser_name, :browser_version, :chrome).new(
        browser.to_s, version, { 'chromedriverVersion' => "#{driver_version} (build)" })
      webdriver = Struct.new(:browser, :capabilities).new(browser, caps)
      @driver = Struct.new(:browser) { def quit; end }.new(webdriver)
    end
    def visit(url); @current_url = url; end
    def reset!; File.write('reset', 'done'); end
  end
end
""")

    def script(self, path, body):
        path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
        path.chmod(0o700)

    def probe(self, chrome, driver, browser="chrome", actions="true"):
        (self.qa / "versions").write_text(chrome + " " + driver)
        result = subprocess.run(["bash", lab.ROOT / "deploy/check-gitlab-qa-browser.sh", self.root],
                                env=dict(os.environ, PATH=f"{self.root}:/usr/bin:/bin", QA_BROWSER=browser,
                                         GITHUB_ACTIONS=actions, RUNNER_TEMP=str(self.root),
                                         QA_TOKEN="private", SE_CHROMEDRIVER="system", SE_BROWSER_PATH="system"),
                                capture_output=True, timeout=10)
        self.assertNotIn(b"hidden-diagnostic", result.stdout + result.stderr)
        return result.returncode

    def test_reset_requires_matching_capabilities(self):
        version = "138.0.7204.183"
        for chrome, driver in (("158.0.0.0", version), (version, "138.0.0.0")):
            self.assertNotEqual(self.probe(chrome, driver), 0)
            self.assertFalse((self.qa / "reset").exists())
        self.assertEqual(self.probe(version, version), 0)
        self.assertEqual((self.qa / "reset").read_text(), "done")

    def test_firefox_does_not_require_chrome(self):
        (self.bin / "chrome").unlink()
        self.assertEqual(self.probe("140.0", "0.37", browser="firefox"), 0)

    def test_local_chromium_must_match_driver_and_cannot_replace_the_ci_pair(self):
        version = "140.0.1.2"
        self.script(self.bin / "chromedriver", f'echo "ChromeDriver {version} (build)"')
        self.assertNotEqual(self.probe(version, version), 0)
        (self.bin / "chrome").unlink()
        self.script(self.root / "chromium", "exit 1")
        self.assertEqual(self.probe(version, version, actions="false"), 0)
        self.assertNotEqual(self.probe("141.0.1.2", version, actions="false"), 0)


class Network(unittest.TestCase):
    def test_reserved_gitlab_name_is_checked_before_creating_any_resources(self):
        with patch.object(lab.ce_lab, "run", return_value="occupied") as command, \
                patch.object(lab.ce_lab, "Lab") as relay:
            with self.assertRaises(ValueError), lab.disposable_ce(repository_storage=True):
                self.fail("unexpected CE setup")
            command.assert_called_once_with("docker", "ps", "-aq", "--filter", "name=^/gitlab$")
            relay.assert_not_called()

    def test_storage_uses_fixed_name_only_inside_the_disposable_project(self):
        config = {"services": {"gitlab": {"image": lab.ce_lab.PIN, "volumes": [{"type": "volume"}],
                                          "environment": {"GITLAB_OMNIBUS_CONFIG": ""}}}}
        with patch.object(lab.ce_lab, "run", side_effect=["", json.dumps(config), "", ""]) as command, \
                patch.object(lab.ce_lab, "Lab") as relay, patch.object(lab.ce_lab, "empty", return_value=True), \
                patch.object(lab.ce_lab, "setup", return_value=({}, "target")) as setup:
            relay.return_value.__enter__.return_value.server_address = ("127.0.0.1", 12345)
            with lab.disposable_ce(repository_storage=True):
                compose = setup.call_args.args[0]
                project = compose[compose.index("-p") + 1]
                self.assertEqual(setup.call_args.kwargs["named_project"], project)
                overlay = json.loads(Path(compose[-1]).read_text())
                self.assertEqual(overlay["networks"], {"default": {"internal": True}})
                self.assertEqual(overlay["services"]["gitlab"]["container_name"], "gitlab")
                self.assertNotIn("ports", overlay["services"]["gitlab"])
            self.assertEqual(command.call_args.args, (*compose, "down", "-v", "--timeout", "30"))

    def test_foreign_name_or_project_is_rejected_before_setup(self):
        cid = "a" * 64
        for name, project in (("/gitlab", "other"), ("/other", "ours")):
            container = {"Name": name, "Config": {"Labels": {"com.docker.compose.project": project}}}
            with self.subTest(name=name), patch.object(lab.ce_lab, "run",
                                                        side_effect=[cid, json.dumps([container])]) as commands:
                with self.assertRaises(ValueError):
                    lab.ce_lab.setup(["docker", "compose"], None, False, False, named_project="ours")
                self.assertEqual(commands.call_count, 2)

    def test_ce_cannot_start_on_a_public_service_network(self):
        with patch.object(lab.ce_lab, "run", return_value='[{"Internal": false}]') as command:
            with self.assertRaises(ValueError), lab.ce_lab.disposable(ce_network="internal-test"):
                self.fail("unexpected server")
            command.assert_called_once_with("docker", "--host", "unix:///var/run/docker.sock",
                                            "network", "inspect", "internal-test")


if __name__ == "__main__":
    unittest.main()
