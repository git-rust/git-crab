"""Offline checks for disposable services used by the original GitLab QA."""
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import services
else:
    import services


CID = "a" * 64
SMOCKER = "smocker-service-abcdef123456"
HOST = "172.20.0.2"


class Services(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.containers = {}
        docker = patch.object(services, "docker", side_effect=self.command)
        self.addCleanup(docker.stop)
        self.docker = docker.start()

    def command(self, *args):
        if args[:2] == ("network", "inspect"):
            return json.dumps([dict(Internal=True, Containers=self.containers,
                                    IPAM=dict(Config=[dict(Gateway="172.20.0.1")]))])
        if args[0] == "run":
            self.containers[CID] = dict(Name=args[args.index("--name") + 1], IPv4Address=HOST + "/16")
            return CID
        if args[0] == "rm":
            del self.containers[args[-1]]
            return CID
        if args[0] in ("tag", "push") or args[:2] == ("image", "rm"):
            self.assertTrue(args[-1].startswith("127.0.0.1:"))
            return ""
        if args[:2] not in (("network", "create"), ("network", "rm"), ("image", "inspect")):
            self.fail(f"unexpected command: {args[:2]}")
        return ""

    def test_ordinary_needs_no_daemon(self):
        with services.services(self.root, "gitcrab", "ordinary") as cfg:
            self.assertEqual(cfg, dict(ce_network=None, ce_config="", forge_env={}, qa_env={}))
        self.docker.assert_not_called()

    def test_readiness_retries_and_retains_the_transport_error(self):
        with patch.object(services, "HTTPConnection") as http, patch.object(services.time, "sleep") as pause:
            client = http.return_value
            client.request.side_effect = ConnectionRefusedError()
            with self.assertRaisesRegex(ValueError, "smtp failed readiness check") as error:
                services.wait_ready(HOST, "smtp")
            self.assertIsInstance(error.exception.__cause__, ConnectionRefusedError)
            self.assertEqual((client.close.call_count, pause.call_count), (50, 50))

    def test_smtp_is_shared_by_the_product_and_qa_and_removed_on_failure(self):
        def run_case(target, profile):
            with services.services(self.root, target, profile) as cfg:
                self.assertEqual(cfg["qa_env"]["MAILHOG_HOSTNAME"], HOST)
                self.assertIn(HOST, cfg["qa_env"]["no_proxy"])
                if target == "gitlab":
                    self.assertIn(f"smtp_address'] = '{HOST}'", cfg["ce_config"])
                else:
                    self.assertTrue(os.access(cfg["forge_env"]["FORGE_SENDMAIL"], os.X_OK))
                    self.assertEqual(cfg["forge_env"]["FORGE_E2E_SMTP_HOST"], HOST)
                if profile == "migrations":
                    self.assertEqual(cfg["qa_env"]["QA_ALLOW_LOCAL_REQUESTS"], "true")
                raise RuntimeError("qa failed")

        for target in ("gitlab", "gitcrab"):
            for profile in ("smtp", "migrations"):
                with self.subTest(target=target, profile=profile), patch.object(services, "wait_ready") as ready:
                    self.assertRaisesRegex(RuntimeError, "qa failed", run_case, target, profile)
                    ready.assert_called_once_with(HOST, "smtp")
                    self.assertFalse(self.containers)
                    self.assertEqual(self.docker.call_args.args[:2], ("network", "rm"))
        for call in self.docker.call_args_list:
            if call.args[:2] == ("network", "create"):
                self.assertIn("--internal", call.args)
            if call.args[0] == "run":
                self.assertIn("--pull=never", call.args)
                self.assertIn("mailhog/mailhog:v1.0.0", call.args)
                self.assertNotIn("--privileged", call.args)
                self.assertNotIn("-p", call.args)

    def test_mail_transport_preserves_message(self):
        raw = b"From: gitlab@example.invalid\r\nTo: QA <qa@example.invalid>\r\nSubject: Hello\r\n\r\nHi\r\n"
        with patch("smtplib.SMTP") as smtp:
            smtp.return_value.__enter__.return_value.sendmail.return_value = {}
            services.sendmail(HOST, io.BytesIO(raw.replace(b"\r\n", b"\n")))
            smtp.return_value.__enter__.return_value.sendmail.assert_called_once_with(
                "gitlab@example.invalid", ["qa@example.invalid"], raw)

    def test_smocker_hosts_only_publish_loopback_and_live_service(self):
        hosts = self.root / "hosts"
        loopback = "127.0.0.1 localhost\n"
        self.containers["other"] = dict(Name="unrelated", IPv4Address="172.20.0.3/16")
        with patch.object(services, "Path") as system_path:
            system_path.return_value.read_text.return_value = loopback + "192.0.2.1 runner.example.invalid\n"
            services.write_hosts("qa-test", hosts)
            self.assertEqual(hosts.read_text(), loopback)
            with hosts.open() as previous:
                self.containers[CID] = dict(Name=SMOCKER, IPv4Address=HOST + "/16")
                services.write_hosts("qa-test", hosts)
                self.assertEqual(previous.read(), loopback)
                self.assertEqual(hosts.read_text(), f"{loopback}{HOST} {SMOCKER}.qa-test\n")
            del self.containers[CID]
            services.write_hosts("qa-test", hosts)
            self.assertEqual(hosts.read_text(), loopback)
            system_path.return_value.read_text.assert_not_called()

    def test_webhooks_resolve_only_real_smocker_and_teardown_its_container(self):
        @contextmanager
        def watch(network, path):
            self.containers[CID] = dict(Name=SMOCKER, IPv4Address=HOST + "/16")
            services.write_hosts(network, path)
            yield

        with patch.object(services, "watch_smocker", watch), patch.object(services, "nss_library", return_value="lib"):
            with services.services(self.root, "gitlab", "webhooks") as cfg:
                env = cfg["qa_env"]
                network = env["QA_DOCKER_NETWORK"]
                self.assertEqual(cfg["ce_network"], network)
                self.assertNotIn("PATH", env)
                hosts = Path(env["NSS_WRAPPER_HOSTS"])
                self.assertIn(f"{HOST} {SMOCKER}.{network}", hosts.read_text())
                self.assertIn(network, env["NO_PROXY"])
            self.assertFalse(self.containers)
            self.assertFalse(hosts.exists())

    def test_interrupted_qa_cleans_up_only_owned_containers(self):
        with services.bridge() as name:
            self.containers.update({"1": dict(Name="runner-for-project"),
                                    "2": dict(Name="qa-runner-abcdef12"),
                                    "3": dict(Name=f"{name}-registry"),
                                    "4": dict(Name="unrelated-service")})
        self.assertEqual(list(self.containers), ["4"])

    def test_service_ping_and_metrics_apply_the_omnibus_config(self):
        for profile, expected in (("metrics", ["8082", "8083"]),
                                  ("service_ping_disabled", ["usage_ping_enabled'] = false"])):
            with services.services(self.root, "gitlab", profile) as cfg:
                for setting in expected:
                    self.assertIn(setting, cfg["ce_config"])
        self.docker.assert_not_called()

    def test_runner_network_and_registry_are_disposable(self):
        env = dict(GITLAB_E2E_TRUSTED_RUNNER="1", RUNNER_ENVIRONMENT="github-hosted",
                   GITHUB_EVENT_NAME="schedule", GITHUB_REF="refs/heads/main", GITHUB_REPOSITORY="git-rust/git-crab")

        @contextmanager
        def relay(host, destination):
            self.assertIn(destination, [("127.0.0.1", 8765), (HOST, 5000)])
            yield f"{host}:4321"

        with (patch.dict(os.environ, env), patch.object(services, "relay", relay),
              patch.object(services, "wait_ready") as ready):
            with services.runner(self.root, "gitlab", "ordinary", "http://127.0.0.1:8765", "synthetic") as qa:
                self.assertEqual(qa["QA_RUNNER_GITLAB_URL"], "http://172.20.0.1:4321")
                self.assertEqual(qa["QA_RUNNER_CLONE_URL"], qa["QA_RUNNER_GITLAB_URL"])
                self.assertEqual(qa["QA_CONTAINER_REGISTRY_HOST"], "127.0.0.1:4321")
                self.assertEqual(qa["QA_RUNNER_CONTAINER_IMAGE"], "gitlab-runner:alpine-v19.6.0")
                self.assertNotIn("synthetic", qa.values())
            self.assertFalse(self.containers)
            ready.assert_called_once_with(HOST, "registry")
            self.docker.assert_any_call("image", "rm", "127.0.0.1:4321/" + services.IMAGES["runner"])

    def test_runner_not_permitted_on_pull_request_or_untrusted_push(self):
        for event, ref in [("pull_request", "refs/heads/main"), ("push", "refs/heads/cleanup/gitlab-e2e")]:
            with patch.dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_REF=ref, RUNNER_ENVIRONMENT="github-hosted",
                            GITHUB_REPOSITORY="git-rust/git-crab", GITLAB_E2E_TRUSTED_RUNNER="1"), self.assertRaises(ValueError):
                with services.runner(self.root, "gitlab", "ordinary", "http://127.0.0.1:2345", "synthetic"):
                    self.fail("untrusted runner accepted")
        self.docker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
