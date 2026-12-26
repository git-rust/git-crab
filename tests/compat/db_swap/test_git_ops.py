"""Git workload regressions using only ephemeral local repositories."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import git_ops


class GitWorkload(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.env = git_ops._environment(self.root)
        self.path = "swap-lab/sample"
        self.client = Mock(base="http://127.0.0.1:8123", ssh_port=None, user="owner", reader="reporter",
                           token="synthetic-owner", reader_token="synthetic-reader")
        self.remote = git_ops._remote(self.client.base, self.path)

    def test_isolation(self):
        for origin in ("http://example.test:80", "http://127.0.0.1:70000", "http://a@127.0.0.1:80",
                       "http://127.0.0.1:80/extra", "http://127.0.0.1:80?x"):
            with self.assertRaises(ValueError):
                git_ops._remote(origin, self.path)
        for path in ("../sample", "a//b", "a/%2e%2e/b", "a/b?c", "a/b#c"):
            with self.assertRaises(ValueError):
                git_ops._remote(self.client.base, path)
        with patch.dict(os.environ, GIT_TRACE="1", GIT_DIR="unrelated", http_proxy="invalid"):
            env = git_ops._environment(self.root)
        self.assertFalse({"GIT_TRACE", "GIT_DIR", "http_proxy"} & env.keys())
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")

    def test_seed_replay_and_ref_loss(self):
        # Substitute a local bare destination only in this test. All commits, clones,
        # pushes, fetches and readbacks use real Git and independent working trees.
        bare = self.root / "bare"
        git_ops._local(self.root, self.env, "init", "--bare", "-b", "main", bare)
        git = git_ops._git
        reporter = git_ops._auth(self.client.reader, self.client.reader_token)
        owner = git_ops._auth(self.client.user, self.client.token)

        def substitute(cwd, env, *args):
            for value in (self.client.token, self.client.reader_token,
                          owner["GIT_CONFIG_VALUE_0"], reporter["GIT_CONFIG_VALUE_0"]):
                self.assertNotIn(value, str(args))
            if args[0] == "clone":
                self.assertEqual(env["GIT_CONFIG_VALUE_0"], reporter["GIT_CONFIG_VALUE_0"])
            if args[0] == "push" and env["GIT_CONFIG_VALUE_0"] == reporter["GIT_CONFIG_VALUE_0"]:
                return subprocess.CompletedProcess(args, 128, b"", b"returned error: 403")
            local = [str(bare) if arg == self.remote else arg for arg in args]
            return git(cwd, env | {"GIT_ALLOW_PROTOCOL": "file"}, *local)

        with patch.object(git_ops, "_git", substitute), patch.object(git_ops, "_api", return_value=True):
            for phase in ("seed", "replay"):
                self.assertTrue(git_ops.exercise(self.client, self.root, self.path, phase))
                self.assertEqual(list(self.root.iterdir()), [bare])
            self.assertTrue(all(call.args[1] for call in self.client.git.call_args_list))
            self.assertTrue(all(call.args[1] for call in self.client.check.call_args_list))
            self.assertEqual(git_ops._local(bare, self.env, "show", "replay:docs/guide.txt"), git_ops.REPLAY)
            self.assertFalse(git_ops.exercise(self.client, self.root, self.path, "seed"))
            self.client.check.assert_called_with("git.http.initially_empty", False)
            self.client.git.reset_mock()
            self.assertTrue(git_ops.exercise(self.client, self.root, self.path, "replay"))
            self.client.check.assert_called_with("git.http.new_branch", False)
            self.client.git.assert_called_once()
            git_ops._local(bare, self.env, "update-ref", "refs/heads/topic", "main")
            self.client.git.reset_mock()
            self.assertFalse(git_ops.exercise(self.client, self.root, self.path, "replay"))
            self.client.check.assert_any_call("git.http.topic", False)
            self.assertEqual([call.args[0] for call in self.client.git.call_args_list], ["git.http.reader_clone"])

    def test_transport_error_is_not_permission_denial(self):
        failure = subprocess.CompletedProcess([], 128, b"", b"connect to port 4030 failed")
        with patch.object(git_ops, "_git", return_value=failure):
            result = git_ops._transport(self.client, "denied", self.root, self.env, "push", denied=True)
        self.assertIsNone(result)
        self.assertEqual(self.client.git.call_args.args[:2], ("git.denied", False))

    def test_http_success_with_missing_data(self):
        self.client.api.return_value = (200, {"diffs": [None], "commit": None})
        self.assertFalse(git_ops._api(self.client, self.path, "a", "b"))
        self.assertEqual(self.client.check.call_count, 5)
        self.assertTrue(all(call.args[1] is False for call in self.client.check.call_args_list))

    def test_ssh_unavailable(self):
        git_ops._ssh(self.client, self.root, self.path, "seed", self.env, "a", "b")
        self.client.skip.assert_called_once()
        self.client.api.assert_not_called()

    def test_ssh_revokes_own_key_after_clone_failure(self):
        self.client.ssh_port = 2222
        public = "ssh-ed25519 synthetic"
        (self.root / "identity.pub").write_text(public)
        self.client.api.return_value = (201, {"id": 4, "key": public})
        with patch("shutil.which", return_value="ssh"), patch("subprocess.run"), \
                patch.object(git_ops, "_transport", return_value=None):
            git_ops._ssh(self.client, self.root, self.path, "seed", self.env, "a", "b")
        self.client.api.assert_called_with("git.ssh.revoke", "DELETE", "/user/keys/4", expect=(204,))


if __name__ == "__main__":
    unittest.main()
