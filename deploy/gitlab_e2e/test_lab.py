"""Disposable QA provisioning, without a real database, Docker or HTTP."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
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
        for item in ("chromedriver", "ruby/bin/bundle", "ruby/bin/ruby", "forge-server",
                     "source/qa/Gemfile"):
            path = self.root / item
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(mode=0o700)
        (self.root / "gems").mkdir()
        env = patch.dict(os.environ, FORGE_BIN=str(self.root / "forge-server"),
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
