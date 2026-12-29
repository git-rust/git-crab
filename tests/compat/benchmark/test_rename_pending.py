"""Private handoff controls with colocated pending jobs at the same commit."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import pipelines_local
import rename
import rename_data as data
import rename_local
import rename_pending as pending


def run(fault=False, change=None):
    j = rename.Journey(Mock(base="http://fixture"), {"owner": 3})
    j.pid, j.copy, j.head = 8, 9, "a"*40
    j.tracked.update(pipeline=28, job=88)

    def reply(verb, path, actor, body, media):
        if media or not path.startswith("/api/v4/projects/"):
            raise AssertionError("unexpected pending request")
        pid = int(path.split("/")[4])
        fork = pid == 9
        if pid not in (8, 9):
            raise AssertionError("unexpected project")
        prefix = f"/api/v4/projects/{pid}"
        project = data.FORK if fork else pending.STAGES[j.prefix]
        url = f"http://fixture/{project}/-/"
        pipeline = dict(id=pid+20, iid=1, project_id=pid, sha=j.head, ref="main", source="api" if fork else "push",
                        status="pending", web_url=f"{url}pipelines/{pid+20}")
        job = dict(id=pid+80, name="pending", stage="test", status="pending", ref="main",
                   web_url=f"{url}jobs/{pid+80}", pipeline=pipeline, commit=dict(id=j.head),
                   runner=None, started_at=None, finished_at=None, user=dict(id=3), artifacts=[])
        if verb == "POST":
            if actor != "owner" or path != "/api/v4/projects/9/pipeline" or body != dict(ref="main"):
                raise AssertionError("unexpected mutation")
            result = dict(status=201, body=pipeline)
        else:
            if verb != "GET" or body is not None:
                raise AssertionError("unexpected mutation")
            targets = {
                prefix + "/pipelines": [pipeline],
                prefix + "/jobs": [job],
                prefix + f"/pipelines/{pid+20}": pipeline,
                prefix + f"/pipelines/{pid+20}/jobs": [job],
                prefix + f"/jobs/{pid+80}": job,
            }
            inherited = "reporter" if j.prefix == "before" else "maintainer"
            if path in targets and (actor == "owner" or (not fork and actor == inherited)):
                result = dict(status=200, body=targets[path])
            else:
                result = dict(status=404, body={"message": "404 Not Found"})
        if change:
            change(j.prefix, path, actor, result)
        return result

    j.client.request.side_effect = reply
    pending.seed(j)
    for j.prefix in pending.STAGES:
        j.record("pipelines", "W07", 200, data.ROUTES["pipelines"], 200)
        j.record("jobs", "W07R", 200, data.ROUTES["jobs"], 200)
        pending.observe(j, fault)
    return j


class Pending(TestCase):
    def test_complete_source_and_fork_after_transfer_and_restart(self):
        j = run()
        pending.check(j.rows, False)
        self.assertEqual(j.client.request.call_count, 82)
        self.assertEqual(sum(call.args[0] == "POST" for call in j.client.request.call_args_list), 1)
        self.assertFalse(any(row["differences"] for row in j.rows))
        self.assertEqual(pipelines_local.drift(j.rows), [])
        self.assertNotIn(b"fixture", ledger.encode(j.rows))
        self.assertNotIn(j.head.encode(), ledger.encode(j.rows))

    def test_valid_same_commit_job_from_other_project_is_not_a_match(self):
        j = run(True)
        pending.check(j.rows, True)
        row, = [r for r in j.rows if r["differences"]]
        self.assertEqual((row["selector"], row["domain"], row["status"]), (pending.CONTROL, "W07R", 200))
        self.assertEqual(row["differences"], ["identity"])
        self.assertEqual(pipelines_local.drift(j.rows), ["pending.fork.job"])

    def test_wrong_seed_or_unbound_identity_stops_before_transfer(self):
        for key, value in (("iid", True), ("id", 0), ("source", "push"), ("project_id", 8),
                           ("sha", "0"*40), ("status", "running"), ("web_url", "other")):
            def wrong(stage, path, actor, result):
                if stage == "seed" and path.endswith("/pipeline"):
                    result["body"][key] = value

            with self.subTest(field=key), self.assertRaises(ValueError):
                run(change=wrong)

    def test_creation_is_not_repeated_after_an_unreadable_response(self):
        j = rename.Journey(Mock(base="http://fixture"), {"owner": 3})
        j.pid, j.copy, j.head = 8, 9, "a"*40
        j.client.request.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            pending.seed(j)
        with self.assertRaises(ValueError):
            pending.seed(j)
        self.assertEqual(j.client.request.call_count, 1)

    def test_fork_and_source_must_be_distinct_even_with_one_commit(self):
        for key in ("pipeline", "job"):
            j = run()
            j.tracked[key] = j.tracked["fork_" + key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                pending.observe(j, False)

    def test_selector_without_the_observed_rejection_cannot_be_replayed(self):
        for field, value in (("status", 404.0), ("status", 200), ("differences", None)):
            rows = run().rows
            row = next(r for r in rows if r["selector"] == "restart.verify.pending.source.foreign_job")
            row[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                pending.check(rows, False)

    def test_stale_nested_pipeline_in_fork_job_is_detected(self):
        def wrong(stage, path, actor, result):
            if stage == "restart.verify" and path == "/api/v4/projects/9/jobs/89" and actor == "owner":
                result["body"]["pipeline"]["project_id"] = 8

        j = run(change=wrong)
        self.assertEqual(pipelines_local.drift(j.rows), ["pending.fork.job"])
        self.assertEqual([r["differences"] for r in j.rows if r["differences"]], [["identity"]])

    def test_pending_requires_original_actor_commit_and_no_runner_effects(self):
        for key, value in (("user", {"id": 5}), ("commit", {"id": "b"*40}), ("runner", {"id": 5}),
                           ("artifacts", [1]), ("started_at", "today"), ("finished_at", "today"),
                           ("name", "replacement"), ("stage", "build"), ("id", True), ("status", "running")):
            def wrong(stage, path, actor, result):
                if stage == "restart.verify" and path == "/api/v4/projects/8/jobs/88" and actor == "owner":
                    result["body"][key] = value

            with self.subTest(field=key):
                self.assertEqual(pipelines_local.drift(run(change=wrong).rows), ["pending.source.job"])
                with self.assertRaises(ValueError):
                    run(True, wrong)

    def test_duplicate_or_missing_jobs_cannot_hide_behind_detail(self):
        for number in (0, 2):
            def wrong(stage, path, actor, result):
                if stage == "restart.verify" and path == "/api/v4/projects/9/pipelines/29/jobs":
                    result["body"] *= number

            with self.subTest(number=number):
                self.assertEqual(pipelines_local.drift(run(change=wrong).rows), ["pending.fork.pipeline_jobs"])

    def test_denial_with_job_data_and_changed_membership_fail(self):
        def leak(stage, path, actor, result):
            if stage == "restart.verify" and path == "/api/v4/projects/8/jobs/89" and actor == "owner":
                result["body"]["id"] = 89
            if stage == "restart.verify" and path == "/api/v4/projects/8/jobs/88" and actor == "reporter":
                result["status"] = 200

        j = run(change=leak)
        self.assertEqual(len(pipelines_local.drift(j.rows)), 2)
        with self.assertRaises(ValueError):
            pending.check(run(True, leak).rows, True)

    def test_no_missing_or_duplicate_routes_even_on_both_processes(self):
        rows = run().rows
        edited = [row for row in rows if not row["selector"].endswith(".pending.fork.job")]
        for altered in (edited, rows + rows[-1:], rows[::-1]):
            with self.assertRaises(ValueError):
                pending.check(altered, False)

    def test_schedule_is_pinned_to_route_actor_and_requested_identity(self):
        for field, value in (("role", "outsider"), ("domain", "W04"), ("route", data.ROUTES["get"]),
                             ("expected_status", True), ("requested_project", "source")):
            rows = deepcopy(run().rows)
            next(r for r in rows if r["selector"] == pending.CONTROL)[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                pending.check(rows, False)

    def test_only_the_requested_control_is_accepted(self):
        rows = run(True).rows
        with self.assertRaises(ValueError):
            pending.check(rows, False)
        with self.assertRaises(ValueError):
            pending.check(run().rows, True)
        next(r for r in rows if r["selector"] == pending.CONTROL)["differences"] = []
        with self.assertRaises(ValueError):
            pending.check(rows, True)

    def test_handoff_runs_pending_after_the_source_lists(self):
        j = Mock()
        with patch.object(pending, "observe") as probe:
            rename_local.verify_stage(j, dict(control="wrong-pending-job", pending_ci=True,
                                               git_access=False), "restart.verify", 2)
            j.verify.assert_called_once_with("restart.verify", 2)
            probe.assert_called_once_with(j, True)
