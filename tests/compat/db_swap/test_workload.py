"""Offline behavior checks for the two phases of the REST workload."""

from contextlib import nullcontext
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import bench
import workload


class Fixture:
    user = "swapowner"
    reader = "swapreader"
    token, reader_token, temporary_token = object(), object(), object()

    def __init__(self):
        self.calls = {}
        self.checks = {}
        self.skips = {}
        self.responses = {}
        for role, name, uid in (("owner", self.user, 1), ("reader", self.reader, 2)):
            user = {"username": name, "id": uid}
            self.responses["auth." + role] = user
            self.responses["users." + role] = [user]
            self.responses[f"auth.{role}.self"] = {
                "id": uid + 10, "user_id": uid, "active": True, "revoked": False, "scopes": ["api"],
            }
        self.responses.update({
            "auth.temporary": {"id": 13, "user_id": 1},
            "auth.revoked.read": {"id": 13, "revoked": True, "active": False},
            "users.missing": [],
            "groups.create": {"id": 5},
            "groups.read": {"id": 5, "full_path": "swap-lab", "visibility": "private"},
            "groups.members": [{"id": 1, "access_level": 50}],
            "projects.create": {"id": 6},
            "projects.read": {"id": 6, "path_with_namespace": "swap-lab/sample", "visibility": "private",
                              "description": workload.DESCRIPTION, "builds_access_level": "disabled"},
            "projects.allowed": {"id": 6},
            "projects.repeat": {"id": 6, "description": workload.DESCRIPTION},
            "projects.grant": {"id": 2, "access_level": 20, "created_by": {"id": 1, "username": self.user}},
            "projects.members": [{"id": 2, "access_level": 20, "created_by": {"id": 1, "username": self.user}},
                                 {"id": 1, "access_level": 50}],
            "labels.create": {"id": 7},
            "labels.read": {"id": 7, "name": workload.LABEL, "color": "#336699"},
            "issues.next": {"id": 32, "iid": 2},
            "issues.page.1": [{"iid": 1}],
            "issues.page.2": [{"id": 32, "iid": 2}],
            "issues.page.3": [],
        })
        for case in ("projects.create", "projects.read", "projects.allowed", "projects.repeat"):
            self.responses[case].update(builds_access_level="disabled", jobs_enabled=False)
        for key, title in (("issues", "Verify guide"), ("mr", "Review guide")):
            item = {"id": 31, "iid": 1, "title": title, "project_id": 6, "state": "opened",
                    "labels": [workload.LABEL], "source_branch": "topic", "target_branch": "main"}
            for op in ("create", "read", "repeat", "reopen"):
                self.responses[key + "." + op] = item.copy()
            if key == "mr":
                self.responses["mr.read"]["author"] = self.responses["auth.owner"].copy()
            self.responses[key + ".close"] = {"state": "closed"}
            note = {"id": 72, "body": "Confirmed before exchange", "author": {"username": self.reader}}
            self.responses[key + ".note.add"] = note
            self.responses[key + ".note.list"] = [note]
            self.responses[key + ".note.inherited"] = [note]

    def api(self, case, method, path, *, body=None, actor="owner", expect=(200,)):
        assert case not in self.calls, case
        self.calls[case] = (method, path, body, actor, expect)
        return expect[0], self.responses.get(case)

    def check(self, case, ok):
        self.checks[case] = ok

    def skip(self, case, reason):
        self.skips[case] = reason


class TestWorkload(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workdir = Path(directory.name)
        self.client = Fixture()
        git = patch.object(workload, "exercise", return_value=True)
        self.git = git.start()
        self.addCleanup(git.stop)

    def seed(self):
        workload.run(self.client, self.workdir, "seed")

    def test_seed_pair_shares_pat_expiry_across_utc_midnight(self):
        dates = {"ce": [], "rust": []}

        def provision(base, admin, method, path, body, timeout):
            if path == "/users":
                return 201, {}, {"id": 1, "username": body["username"]}
            dates[base].append(body["expires_at"])
            return 201, {}, {"token": body["name"]}

        def application(root, env, with_process, *, guard):
            self.assertIs(guard, bench.native_guard)
            (root / "app.log").write_text("SSH listening on 127.0.0.1:22\n")
            return nullcontext(("rust", Mock()))

        before = datetime(2027, 12, 31, 23, 59, tzinfo=timezone.utc)
        after = datetime(2028, 1, 1, tzinfo=timezone.utc)
        data = {"runs": {label: bench.record(phase) for phase, labels in bench.compare.PAIRS.items()
                         for label in labels}}
        with (patch("client.datetime.datetime") as clock, patch("client.request", provision),
              patch("bench.smoke.cluster", return_value=nullcontext("dsn")),
              patch("bench.smoke.run", return_value=Mock(stdout=b"seed")),
              patch("bench.smoke.application", application), patch("bench.puma"), patch("bench.exercise"),
              patch("bench.runtime_probe.separate", return_value="2"*64), patch("bench.runtime_probe.native", return_value={}),
              patch("bench.runtime_probe.repository_host_key", return_value="a"*64) as key,
              patch("bench.runtime_probe.workers") as workers,
              patch("bench.save"), patch("bench.exchange.fence"), patch("bench.run_b"), patch("bench.run_c")):
            clock.now.side_effect = [before, after]
            bench.run(Mock(url="ce"), self.workdir, "seed", 4, data)
        self.assertEqual(key.call_count, 2)
        self.assertEqual(data["runs"]["rust"]["runtime"]["repository_host_key_sha256"], "a"*64)
        workers.assert_called_once_with("rust", "rust", "seed")
        self.assertEqual(dates, {"ce": ["2028-01-02"] * 3, "rust": ["2028-01-02"] * 3})

    def test_failed_native_worker_check_stops_before_identity_creation(self):
        target = bench.record("seed")
        (self.workdir / "app.log").write_text("SSH listening on 127.0.0.1:2200\n")
        with (patch("bench.smoke.application", return_value=nullcontext(("rust", Mock()))),
              patch("bench.runtime_probe.native", return_value={}),
              patch("bench.runtime_probe.repository_host_key", return_value="a"*64) as key,
              patch("bench.runtime_probe.workers", side_effect=TimeoutError),
              patch("bench.client.token_set") as token, patch("bench.exercise") as exercise,
              self.assertRaises(TimeoutError)):
            bench.rust_run(target, self.workdir, {}, self.workdir, 4, admin="seed")
        key.assert_called_once()
        token.assert_not_called()
        exercise.assert_not_called()
        self.assertNotIn("workers", target["runtime"])

    def test_shared_database_fails_before_any_workload_writes(self):
        data = {"runs": {label: bench.record(phase) for phase, labels in bench.compare.PAIRS.items()
                         for label in labels}}
        with (patch("bench.smoke.cluster", return_value=nullcontext("dsn")),
              patch("bench.runtime_probe.separate", side_effect=ValueError("shared database")) as verify,
              patch("bench.client.token_set") as token, patch("bench.smoke.run") as create,
              patch("bench.exchange.fence") as fence, patch("bench.save")):
            bench.run(Mock(url="ce"), self.workdir, "seed", 4, data)
        verify.assert_called_once()
        token.assert_not_called()
        create.assert_not_called()
        fence.assert_not_called()
        self.assertTrue(data["runs"]["rust"]["errors"])

    def test_database_switch_blocks_exchange(self):
        data = {"runs": {label: bench.record(phase) for phase, labels in bench.compare.PAIRS.items()
                         for label in labels}}
        with (patch("bench.smoke.cluster", return_value=nullcontext("dsn")),
              patch("bench.runtime_probe.separate", side_effect=["2"*64, ValueError("changed")]) as verify,
              patch("bench.smoke.run", return_value=Mock(stdout=b"seed")), patch("bench.client.token_set"),
              patch("bench.puma"), patch("bench.exercise"), patch("bench.rust_run"),
              patch("bench.run_b") as phase_b, patch("bench.run_c") as phase_c,
              patch("bench.exchange.fence") as fence, patch("bench.save")):
            bench.run(Mock(url="ce"), self.workdir, "seed", 4, data)
        self.assertEqual(verify.call_args.kwargs["expected"], "2"*64)
        fence.assert_not_called()
        phase_b.assert_not_called()
        phase_c.assert_not_called()
        for phase in ("B", "C"):
            self.assertTrue(data["runs"][phase]["errors"])

    def test_seed_and_replay(self):
        self.seed()
        self.git.assert_called_once_with(self.client, self.workdir, "swap-lab/sample", "seed")
        self.assertEqual(self.client.skips, {})
        self.assertEqual([k for k, v in self.client.checks.items() if not v], [])
        manifest = self.workdir / "fixture-ids.json"
        saved = manifest.read_bytes()
        self.assertTrue(all(type(v) is int for v in json.loads(saved).values()))
        calls = list(self.client.calls)
        self.assertLess(calls.index("projects.outsider"), calls.index("projects.grant"))
        self.assertLess(calls.index("projects.grant"), calls.index("projects.allowed"))
        self.assertEqual(self.client.calls["auth.revoke"],
                         ("DELETE", "/personal_access_tokens/self", None, "temporary", (204,)))
        replay = Fixture()
        replay.responses["issues.next"] = {"iid": 3}
        replay.responses["issues.page.3"] = [{"iid": 3}]
        replay.responses["issues.page.4"] = []
        for key in ("issues", "mr"):
            added = {"id": 73, "body": "Confirmed after exchange", "author": {"username": replay.reader}}
            replay.responses[key + ".note.add"] = added
            replay.responses[key + ".note.list"].append(added)
        workload.run(replay, self.workdir, "replay")
        self.assertEqual(replay.skips, {})
        self.assertEqual([k for k, v in replay.checks.items() if not v], [])
        self.assertIn("auth.revoked.denied", replay.calls)
        self.assertFalse({"groups.create", "projects.grant", "auth.revoke", "issues.create"} & replay.calls.keys())

        # Simulate a replacement row with the original project IID.
        replaced = Fixture()
        replaced.responses.update(replay.responses)
        replaced.responses["issues.page.2"] = [{"id": 99, "iid": 2}]
        workload.run(replaced, self.workdir, "replay")
        self.assertEqual(replaced.calls, replay.calls)
        self.assertEqual([k for k, v in replaced.checks.items() if not v], ["issues.page.2.iid"])
        self.assertEqual(replaced.skips, {})
        self.assertEqual(manifest.read_bytes(), saved)

    def test_replay_flags_corruption_and_continues(self):
        self.client.responses["projects.grant"]["created_by"] = None
        self.seed()
        self.assertFalse(self.client.checks["projects.grant.creator"])
        self.assertTrue(self.client.checks["projects.reporter.creator"])
        replay = Fixture()
        replay.responses["projects.members"][0]["created_by"] = {"id": 2, "username": replay.reader}
        replay.responses["projects.members"][1]["created_by"] = None
        replay.responses["issues.read"]["id"] = 32
        replay.responses["mr.note.inherited"] = []
        replay.responses["issues.page.2"] = [{"iid": 1}]
        workload.run(replay, self.workdir, "replay")
        self.assertFalse(replay.checks["projects.reporter.creator"])
        self.assertFalse(replay.checks["projects.owner.inherited"])
        self.assertFalse(replay.checks["issues.inherited"])
        self.assertFalse(replay.checks["mr.note.preserved"])
        self.assertFalse(replay.checks["issues.page.2.iid"])
        self.assertFalse(replay.checks["issues.sequence"])
        self.assertIn("mr.repeat", replay.calls)

    def test_mr_reader_cannot_replace_the_owner_as_author(self):
        reader_id = self.client.responses["auth.reader"]["id"]
        self.client.responses["mr.read"]["author"]["id"] = reader_id
        self.seed()
        self.assertEqual(self.client.calls["mr.read"][3], "reader")
        self.assertEqual([k for k, v in self.client.checks.items() if not v], ["mr.inherited"])
        for author in ({"id": reader_id, "username": self.client.user},
                       {"id": True, "username": self.client.user},
                       {"id": 1, "username": self.client.reader}, None):
            replay = Fixture()
            replay.responses["mr.read"]["author"] = author
            workload.run(replay, self.workdir, "replay")
            self.assertFalse(replay.checks["mr.inherited"])
            self.assertTrue(replay.checks["issues.inherited"])
            self.assertTrue(replay.checks["mr.persisted"])

    def test_missing_manifest_is_not_a_new_seed(self):
        workload.run(self.client, self.workdir, "replay")
        self.assertFalse(self.client.checks["fixture.ids"])
        self.assertIn("projects.read", self.client.calls)
        self.assertTrue(all(call[0] == "GET" for call in self.client.calls.values()))
        self.assertIn("issues", self.client.skips)
        self.git.assert_not_called()

    def test_never_revoke_participant(self):
        self.client.temporary_token = self.client.reader_token
        self.seed()
        self.assertNotIn("auth.revoke", self.client.calls)
        self.assertIn("auth.revoke", self.client.skips)

    def test_no_git_if_ci_is_enabled(self):
        self.client.responses["projects.read"]["builds_access_level"] = "enabled"
        self.seed()
        self.git.assert_not_called()
        self.assertIn("git", self.client.skips)

    def test_disabled_jobs_must_be_explicit_for_every_project_response(self):
        for phase in ("seed", "replay"):
            for case in ("projects.create", "projects.read", "projects.allowed", "projects.repeat"):
                if case == "projects.create" and phase == "replay":
                    continue
                for value in ("absent", True, None, 0, "false"):
                    with self.subTest(phase=phase, case=case, value=value):
                        client = Fixture()
                        if value == "absent":
                            del client.responses[case]["jobs_enabled"]
                        else:
                            client.responses[case]["jobs_enabled"] = value
                        ids = {"auth.owner": 1, "auth.reader": 2, "groups.id": 5, "projects.id": 6}
                        self.assertIsNone(workload.project(client, ids, phase))
                        self.assertFalse(client.checks["projects.ci.disabled"])

    def test_missing_topic_does_not_skip_issues(self):
        self.git.return_value = False
        self.seed()
        self.assertIn("issues.repeat", self.client.calls)
        self.assertIn("mr.create", self.client.skips)

    def test_focused_replay_keeps_omitted_mutations_out_of_the_call_trace(self):
        self.seed()
        for extra in ((), ("accounts",), ("accounts", "project", "issues"), ("accounts", "project", "git", "mr")):
            with self.subTest(extra=extra):
                self.git.reset_mock()
                replay = Fixture()
                workload.run(replay, self.workdir, "replay", replay_blocks={"fixture", *extra})
                self.assertIs(replay.checks["fixture.ids"], True)
                self.assertEqual("auth.reader" in replay.calls, "accounts" in extra)
                self.assertEqual("projects.denied" in replay.calls, "project" in extra)
                self.assertEqual("issues.next" in replay.calls, "issues" in extra)
                self.assertEqual("mr.note.add" in replay.calls, "mr" in extra)
                self.assertEqual(self.git.call_count, int("git" in extra))

    def test_focus_cannot_reduce_seed_or_write_without_the_saved_fixture(self):
        client = Fixture()
        blocks = {"fixture", "accounts", "project", "git", "issues", "mr"}
        with self.assertRaises(ValueError):
            workload.run(client, self.workdir, "seed", replay_blocks=blocks)
        workload.run(client, self.workdir, "replay", replay_blocks=blocks)
        self.assertEqual(client.checks, {"fixture.ids": False})
        self.assertEqual(client.calls, {})
        self.git.assert_not_called()

    def test_malformed_data_never_becomes_an_id(self):
        self.client.responses["groups.create"] = {"id": "not-an-id"}
        self.seed()
        self.assertIn("projects.create", self.client.skips)
        self.git.assert_not_called()
        self.assertNotIn("not-an-id", (self.workdir / "fixture-ids.json").read_text())


if __name__ == "__main__":
    unittest.main()
