"""R00 offline controls for a single synthetic push job."""
import copy
from io import BytesIO
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import contributor as c
import contributor_ci as ci
import contributor_hook as hooks
import contributor_local as local
import ledger
import runner_data as data


class Handoff(unittest.TestCase):
    def setUp(self):
        self.commits = dict(topic="1"*40, merged="2"*40)
        self.publication = dict(merge_sha=self.commits["merged"], sha256=ledger.digest(b"changed guide"))
        self.report = ci.start()
        self.report.update(steps=list(ci.schedule()), topic=self.commits["topic"],
                           verified=list(ci.PHASES), checked=list(c.timeline()),
                           readbacks=dict.fromkeys(ci.PHASES, self.publication["sha256"]))

    def check(self, **changes):
        ci.complete(self.report | changes, self.publication, self.commits)

    def test_complete_with_no_execution_or_parity_credit(self):
        self.check()
        plan = hooks.start("none", publication=True, ci=True)
        self.assertEqual(plan["behavioral_passes"], 0)
        self.assertFalse(plan["paired"] or plan["ci"]["executor"])
        self.assertIn("Runner", plan["remaining"])
        self.assertIn("CI", plan["remaining"])
        self.assertEqual(len(self.report["steps"]), 38)

    def test_control_requires_ci_and_publication(self):
        for mode, enabled, publish in (("none", True, False), ("wrong-ci", False, True), ("wrong-ci", False, False)):
            with self.assertRaises(ValueError):
                hooks.start(mode, ci=enabled, publication=publish)
        self.assertNotIn("ci", hooks.start("none", publication=True))
        self.assertIn("ci", hooks.start("wrong-ci", publication=True, ci=True))

    def test_only_topic_config(self):
        self.assertIn(b'$CI_COMMIT_BRANCH == "issue-2"', ci.config("issue-2"))
        for name in ("main", "issue-0", "issue-2\n", "issue-02", "issue-2'"):
            with self.assertRaises(ValueError):
                ci.config(name)

    def test_assignment_bound_to_topic_job_and_project(self):
        row = dict(id=7, token="private", job_info=dict(name="receipt", pipeline_id=3, project_id=1),
                   git_info=dict(sha=self.commits["topic"], ref="issue-2"), dependencies=[])
        args = (1, 3, 7, self.commits["topic"], "issue-2")
        ci.binding(row, *args)
        for change in (dict(id=8), dict(token=" "), dict(dependencies=[{}]),
                       dict(git_info=dict(row["git_info"], ref="main")),
                       dict(git_info=dict(row["git_info"], sha=self.commits["merged"])),
                       dict(job_info=dict(row["job_info"], project_id=True)),
                       dict(job_info=dict(row["job_info"], pipeline_id=4))):
            with self.assertRaises(c.Handoff) as err:
                ci.binding(row | change, *args)
            self.assertNotIn("private", str(err.exception))

    def test_payload_is_the_only_member(self):
        artifact = b"selected\n"
        payload, _ = data.multipart(artifact)
        archive = data.archive(artifact)
        self.assertIn(archive, payload)
        self.assertNotEqual(archive, data.archive())
        with ZipFile(BytesIO(archive)) as zipped:
            self.assertEqual(zipped.namelist(), ["receipt.txt"])
            self.assertEqual(zipped.read("receipt.txt"), artifact)

    def test_changed_file_at_any_checkpoint(self):
        for phase in ci.PHASES:
            with self.subTest(phase=phase), self.assertRaisesRegex(c.Handoff, "artifact_to_package"):
                self.check(readbacks=self.report["readbacks"] | {phase: ledger.digest(b"base")})

    def test_healthy_job_and_release_for_different_files(self):
        with self.assertRaisesRegex(c.Handoff, "artifact_to_package"):
            self.check(readbacks=dict.fromkeys(ci.PHASES, ledger.digest(b"base")))

    def test_changed_topic_or_merge(self):
        with self.assertRaisesRegex(c.Handoff, "reviewed_revision"):
            self.check(topic=self.commits["merged"])
        self.publication["merge_sha"] = self.commits["topic"]
        with self.assertRaisesRegex(c.Handoff, "reviewed_revision"):
            self.check()

    def test_wrong_actor_or_success_after_revocation(self):
        for change in (dict(role=c.OWNER), dict(status=200, expected_status=200), dict(route=data.ROUTES["trace"]),
                       dict(status=404.0), dict(differences=["body"])):
            steps = copy.deepcopy(self.report["steps"])
            target, = (row for row in steps if row["selector"] == "after_revoked.developer")
            target.update(change)
            with self.assertRaisesRegex(c.Handoff, "ci_schedule"):
                self.check(steps=steps)

    def test_missing_duplicate_or_reordered_steps(self):
        rows = self.report["steps"]
        for steps in (rows[1:], rows[:-1], rows+rows[-1:], rows[::-1]):
            with self.assertRaisesRegex(c.Handoff, "ci_schedule"):
                self.check(steps=steps)

    def test_no_skipped_checkpoint_or_real_execution_claim(self):
        for change in (dict(verified=list(ci.PHASES[1:])), dict(checked=["initial"]), dict(executor=True),
                       dict(synthetic_result=1)):
            with self.assertRaisesRegex(c.Handoff, "ci_checkpoints"):
                self.check(**change)

    def test_default_still_forbids_jobs_and_enabled_requires_exactly_one(self):
        with patch.object(local.snapshot, "invoke", return_value=b"1|1") as pg:
            local.check_jobs({}, enabled=True)
            with self.assertRaises(c.Handoff):
                local.check_jobs({})
            for bad in (b"0|0", b"1|0", b"1|2", b"2|1", b"1|1\n1|1"):
                pg.return_value = bad
                with self.assertRaises(c.Handoff):
                    local.check_jobs({}, enabled=True)

    def test_dead_coordinator_cannot_receive_a_token(self):
        send = ci.transport("http://127.0.0.1:12345", {c.OWNER: "private"}, Mock(poll=lambda: 0))
        with patch.object(ci.runner_local.http.client, "HTTPConnection") as connection:
            with self.assertRaises(ValueError):
                send(c.OWNER, "GET", data.target("jobs", 1), None, {})
            connection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
