"""F04. Local Git objects and synthetic role responses for checkpoint controls."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import fixtures
import fixtures_push as push
import fixtures_restore as restore
import fixtures_restore_git as cycle
import git_ops
import ledger
import test_fixtures_restore


class CheckpointGit(unittest.TestCase):
    def setUp(self):
        self.graph = graph = fixtures.plan(35)
        self.root = root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = git_ops._environment(root)
        git_ops._local(root, env, "init", "--template=", "-b", "main")
        prefix = graph["groups"]["root"]["path"]
        (root/fixtures.RECREATED).write_bytes(fixtures.binary(prefix, fixtures.RECREATED, 2, 1024))
        git_ops._local(root, env, "add", "--", fixtures.RECREATED)
        git_ops._local(root, env, "commit", "-m", "baseline")
        tip = git_ops._local(root, env, "rev-parse", "HEAD").decode().strip()
        paths = dict(private=prefix + "/division/team/private", personal=graph["users"]["owner"] + "/personal")
        lease = SimpleNamespace(base="http://127.0.0.1:8123")
        self.tenant = SimpleNamespace(graph=graph, paths=paths, origin=SimpleNamespace(lease=lease), commits=[tip]*3)
        git_ops._local(root, env, "branch", "point-000")
        self.marker = restore.BRANCH
        self.phases = restore.transitions("source", "restored")
        self.histories = {restore.BRANCH: {}, restore.RESTORED: {}}
        for alias in ("personal", *self.histories):
            git_ops._local(root, env | {"GIT_ALLOW_PROTOCOL": "file"}, "clone", "--bare", "--template=",
                           "--no-local", str(root), str(root/alias))
            if alias != "personal":
                git_ops._local(root/alias, env, "branch", alias, tip)
        self.fault = None
        self.attempts = []
        self.enterContext(patch.object(push.Session, "remote", autospec=True, side_effect=self.remote))

    def remote(self, session, role, command, *args):
        alias, = (key for key, url in session.urls.items() if url in args)
        url = session.urls[alias]
        repo = self.root/("personal" if alias == "personal" else self.marker)
        local = [str(repo) if arg == url else arg for arg in args]

        def execute():
            result = git_ops._git(session.root, session.env | {"GIT_ALLOW_PROTOCOL": "file"}, command, *local)
            result.stdout = result.stdout.replace(str(repo).encode(), url.encode())
            return result

        if role == "owner":
            self.assertIn(command, ("ls-remote", "fetch"))
            return execute()
        self.assertEqual(alias, "private")
        self.attempts.append((role, command))
        if self.phase[role]["branch"] == 404:
            if self.fault == "leak" and command == "fetch":
                self.assertEqual(execute().returncode, 0)
            error = f"fatal: repository '{url}/' not found"
            return SimpleNamespace(returncode=128, stdout=b"", stderr=error.encode())
        if command == "push":
            if role == "reporter":
                if self.fault == "denied_write":
                    self.assertEqual(execute().returncode, 0)
                error = f"fatal: unable to access '{url}/': The requested URL returned error: 403"
                return SimpleNamespace(returncode=128, stdout=b"", stderr=error.encode())
            if self.fault == "lost":
                output = f"To {url}\n*\t{args[-1]}\t[new branch]\nDone\n"
                return SimpleNamespace(returncode=0, stdout=output.encode(), stderr=b"")
            if self.fault == "fork":
                git_ops._local(self.root/"personal", session.env, "branch", "leaked", "main")
        return execute()

    def probe(self, phase):
        self.phase = self.phases[phase]
        self.marker = self.phase["marker"]
        return cycle.probe(self.tenant, phase, self.marker, self.histories[self.marker])

    def test_fsck_can_pass_only_because_the_source_pool_is_available(self):
        env = git_ops._environment(self.root)
        store = self.root/"receiver"
        store.mkdir()
        repo = store/"personal.git"
        (self.root/"personal").rename(repo)
        git_ops._local(repo, env, "remote", "remove", "origin")
        git_ops._local(repo, env, "fsck", "--full", "--strict")
        restore.tree(store)
        pool = self.root/"source-only"
        (repo/"objects").rename(pool)
        info = repo/"objects/info"
        info.mkdir(parents=True)
        (info/"alternates").write_text(str(pool)+"\n")
        git_ops._local(repo, env, "fsck", "--full", "--strict")
        git_ops._local(repo, env, "cat-file", "-e", "HEAD^{commit}")
        with self.assertRaisesRegex(ValueError, "external Git"):
            restore.tree(store)
        pool.rename(self.root/"unavailable")
        self.assertNotEqual(git_ops._git(repo, env, "cat-file", "-e", "HEAD^{commit}").returncode, 0)

    def test_six_phases_with_real_objects_and_distinct_source_and_restored_histories(self):
        rows = {key: self.probe(key) for key in self.phases}
        self.assertEqual(rows, cycle.expected(self.graph, self.phases))
        self.assertEqual(set(rows["source_restart"]["after"]["writes"]), {"written", "direct_removed"})
        self.assertEqual(set(rows["restored_restart"]["after"]["writes"]), {"restored", "restored_restart"})
        self.assertEqual(rows["restored"]["before"]["writes"], {})
        self.assertEqual(rows["direct_removed"]["reads"]["reporter"], dict(status="hidden"))
        for role in ("reporter", "developer"):
            for action in ("push", "fetch"):
                self.assertEqual(self.attempts.count((role, action)), 6)

    def test_success_without_ref_change_is_rejected(self):
        self.fault = "lost"
        with self.assertRaisesRegex(ValueError, "heads"):
            self.probe("written")

    def test_denial_with_side_effect_blocks_next_push(self):
        self.fault = "denied_write"
        with self.assertRaisesRegex(ValueError, "heads"):
            self.probe("written")
        self.assertNotIn(("developer", "push"), self.attempts)

    def test_hidden_fetch_that_transferred_objects_is_rejected(self):
        self.fault = "leak"
        with self.assertRaisesRegex(ValueError, "objects"):
            self.probe("both_removed")
        self.assertNotIn(("reporter", "push"), self.attempts)

    def test_unrelated_fork_changed(self):
        self.fault = "fork"
        with self.assertRaisesRegex(ValueError, "heads"):
            self.probe("written")

    def test_owner_checks_actual_payload_even_for_successful_push_and_expected_tip(self):
        with patch.object(cycle, "payload", side_effect=[b"denied", b"sent", b"expected"]):
            with self.assertRaisesRegex(ValueError, "wrong checkpoint bytes"):
                self.probe("written")

    def test_existing_object_cannot_substitute_for_checkpoint_payload(self):
        self.probe("written")
        self.histories[restore.BRANCH]["written"] = self.tenant.commits[-1]
        git_ops._local(self.root/restore.BRANCH, git_ops._environment(self.root), "update-ref",
                       "refs/heads/" + cycle.branch("written", "developer"), self.tenant.commits[-1])
        with self.assertRaisesRegex(ValueError, "wrong checkpoint history"):
            self.probe("direct_removed")


class Replay(unittest.TestCase):
    def setUp(self):
        self.rest = test_fixtures_restore.Restore().result()
        self.rows = cycle.expected(fixtures.plan(35), self.rest["transitions"])
        self.result = self.rest | dict(format_version=7, git_cycle=self.rows)

    def test_explicit_mode_and_complete_receipt_required(self):
        self.assertEqual(restore.replay(self.result, 35, "small", "b"*64, git_cycle=True), self.result)
        for data, mode in ((self.result, False), (self.rest, True), (self.rest | dict(git_cycle=None), True),
                           (self.result | dict(format_version=3), True)):
            with self.assertRaises(ValueError):
                restore.replay(data, 35, "small", "b"*64, git_cycle=mode)

    def test_rehashed_claims_cannot_replay_stale_writes_or_rights(self):
        for phase in self.rows:
            for field, value in (("after", self.rows["source_restart"]["after"] if phase.startswith("restored")
                                  else self.rows["restored_restart"]["after"]), ("reads", {}), ("pushes", {})):
                row = deepcopy(self.result)
                row["git_cycle"][phase][field] = value
                data = ledger.encode(row)
                self.assertNotEqual(ledger.digest(data), ledger.digest(ledger.encode(self.result)))
                with self.subTest(phase=phase, field=field), self.assertRaises(ValueError):
                    restore.replay(ledger.decode(data), 35, "small", "b"*64, git_cycle=True)
