"""T05 offline controls. Git storage stays inside a per-test temporary directory."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import clients
import clients_git as driver
import git_ops


class Matrix(unittest.TestCase):
    def setUp(self):
        self.raw = clients.MATRIX.read_bytes()
        self.rows = clients.matrix(self.raw)

    def test_exact_matrix_and_obligations(self):
        self.assertEqual(len(self.rows), 32)
        self.assertEqual(sum(name.startswith("packages.") for name in self.rows), 17)
        for key in ("git.http", "git.ssh", "git.lfs", "cli.glab", "sdk.python", "runner.shell", "oci.index",
                    "packages.npm", "editor.vscode", "feeds.issues", "transfer.project"):
            row = self.rows[key]
            self.assertGreater(len(row["roles"]), 0)
            self.assertGreater(len(row["dependencies"]), 0)
            self.assertEqual(row["data_states"], ["fresh", "warm"])
            self.assertIn("rollback", row["required_legs"])
            self.assertRegex(row["source"], r"\.md#L[1-9]\d*$")

    def test_changed_pin_and_omitted_client(self):
        for changed in (self.raw.replace(b"git=2.56.1", b"git=2.0.0"), self.raw.split(b"transfer.group")[0]):
            with self.assertRaises(ValueError):
                clients.matrix(changed)

    def test_missing_unknown_or_incompatible_tool(self):
        row = self.rows["git.http"]
        for tool, state in ((None, "missing_tool"), (dict(version=None), "version_unknown"),
                            (dict(version="2.0.0"), "unsupported_version"), (dict(version="2.56.1"), "local_driver")):
            with self.subTest(state):
                self.assertEqual(clients.readiness(row, {"git": tool})["state"], state)
        self.assertEqual(clients.readiness(self.rows["feeds.issues"],
                                          {"feedparser": dict(version="6.0.11")})["state"], "no_driver")

    def test_both_states_survive_missing_ssh(self):
        self.rows["git.http"]["state"] = "local_driver"
        self.rows["git.ssh"]["state"] = "missing_tool"
        planned = driver.planned(dict(clients=self.rows))
        self.assertEqual([(r["id"], r["data_state"], r["status"]) for r in planned],
                         [("git.http", "fresh", "blocked"), ("git.ssh", "fresh", "missing_tool"),
                          ("git.http", "warm", "blocked"), ("git.ssh", "warm", "missing_tool")])


class GitControls(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.env = git_ops._environment(self.root)
        self.repo = self.root / "client"
        self.remote = "http://127.0.0.1:8000/benchowner/probe-http.git"
        self.credentials = {"owner": "owner-token", "reporter": "unused"}

    def fixture(self):
        main, topic = git_ops._fixture(self.repo, self.env)
        for branch in ("main", "topic"):
            git_ops._local(self.repo, self.env, "update-ref", "refs/remotes/origin/" + branch, branch)
        git_ops._local(self.repo, self.env, "switch", "main")
        return main, topic

    def test_stale_warm_fetch_and_content(self):
        main, topic = self.fixture()
        driver.content(self.repo, self.env, main, topic)
        git_ops._local(self.repo, self.env, "update-ref", "refs/remotes/origin/replay", "topic")
        with self.assertRaisesRegex(driver.Difference, "stale_fetch"):
            driver.content(self.repo, self.env, main, topic, topic)

    def test_missing_object_despite_exit_zero(self):
        success = subprocess.CompletedProcess([], 0, b"", b"")
        with patch.object(git_ops, "_git", return_value=success):
            with self.assertRaisesRegex(driver.Difference, "seed_object"):
                driver.content(self.repo, self.env, "a"*40, "b"*40)

    def test_incorrect_tag(self):
        main, topic = self.fixture()
        git_ops._local(self.repo, self.env, "tag", "-f", "v1.0", "topic")
        with self.assertRaisesRegex(driver.Difference, "seed_object"):
            driver.content(self.repo, self.env, main, topic)

    def test_rewritten_fetch_or_push_remote(self):
        self.fixture()
        git_ops._local(self.repo, self.env, "remote", "add", "origin", self.remote)
        driver.check_origin(self.repo, self.env, self.remote)
        for key, value in (("remote.origin.pushurl", "https://example.invalid/elsewhere"),
                           ("url.https://example.invalid/.insteadOf", "http://127.0.0.1:8000/")):
            git_ops._local(self.repo, self.env, "config", key, value)
            with self.assertRaisesRegex(driver.Difference, "origin_changed"):
                driver.check_origin(self.repo, self.env, self.remote)
            git_ops._local(self.repo, self.env, "config", "--unset", key)

    def test_rogue_advertised_origin(self):
        project = dict(id=17, visibility="private", path_with_namespace="benchowner/probe-http",
                       http_url_to_repo="https://example.invalid/benchowner/probe-http.git")
        with patch.object(driver, "api", return_value=project):
            with self.assertRaisesRegex(driver.Difference, "advertised_remote"):
                driver.discover(None, (8000, 8001), "", "http", 17)

    def test_denial_requires_protocol_signal_and_failed_exit(self):
        for scheme, hint in (("http", b"returned error: 403"), ("ssh", b"exec request failed on channel 0")):
            self.assertTrue(driver.denial(subprocess.CompletedProcess([], 128, b"", hint), scheme))
            self.assertFalse(driver.denial(subprocess.CompletedProcess([], 0, b"", hint), scheme))
            self.assertFalse(driver.denial(subprocess.CompletedProcess([], 128, b"", b"connection refused"), scheme))

    def test_warm_ssh_does_not_accept_new_host(self):
        with self.assertRaises(RuntimeError):
            driver.environment(self.root, "ssh", "owner", self.credentials)
        (self.root / "known_hosts").touch()
        env = driver.environment(self.root, "ssh", "owner", self.credentials)
        self.assertIn("StrictHostKeyChecking=yes", env["GIT_SSH_COMMAND"])
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "ssh")
        self.assertNotIn("owner-token", str(env))
        self.assertNotIn("SSH_AUTH_SOCK", env)


if __name__ == "__main__":
    unittest.main()
