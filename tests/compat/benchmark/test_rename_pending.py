"""Private handoff controls with colocated pending jobs at the same commit."""
from collections import Counter
from copy import deepcopy
from io import StringIO
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import pipelines_local
import rename
import rename_data as data
import rename_local
import rename_pending as pending


def run(fault=False, change=None, *, reclaimed=False, wrong_jobs=False):
    j = rename.Journey(Mock(base="http://fixture"), {"owner": 3})
    j.pid, j.copy, j.head = 8, 9, "a"*40
    j.tracked.update(pipeline=28, job=88)

    def reply(verb, path, actor, body, media):
        if media or not path.startswith("/api/v4/projects/"):
            raise AssertionError("unexpected pending request")
        key = path.split("/")[4]
        post = j.prefix in ("reclaimed.initial", "reclaimed.restart")
        if post:
            if verb != "GET" or actor != "owner" or body is not None or path.split("/")[5:] not in (["jobs"], ["pipelines"]):
                raise AssertionError("unexpected post-claim mutation or detail read")
            pid = {"8": 8, "9": 9, "10": 10, "qa-target%2Frenamed": 8,
                   "swap-lab%2Fprivate-copy": 9, "qa-source%2Forigin": 10}[key]
        else:
            pid = int(key)
        fork = pid == 9
        if pid not in (8, 9) and not (post and pid == 10):
            raise AssertionError("unexpected project")
        prefix = f"/api/v4/projects/{key}"
        project = data.FORK if fork else (data.FINAL if post else pending.STAGES[j.prefix])
        url = f"http://fixture/{project}/-/"
        pipeline = dict(id=pid+20, iid=1, project_id=pid, sha=j.head, ref="main", source="api" if fork else "push",
                        status="pending", web_url=f"{url}pipelines/{pid+20}")
        job = dict(id=pid+80, name="pending", stage="test", status="pending", ref="main",
                   web_url=f"{url}jobs/{pid+80}", pipeline=pipeline, commit=dict(id=j.head),
                   runner=None, started_at=None, finished_at=None, user=dict(id=3), artifacts=[])
        if pid == 10:
            result = dict(status=200, body=[])
        elif verb == "POST":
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
        result["location"] = None
        if change:
            change(j.prefix, path, actor, result)
        return result

    j.client.request.side_effect = reply
    pending.seed(j)
    for j.prefix in pending.STAGES:
        j.record("pipelines", "W07", 200, data.ROUTES["pipelines"], 200)
        j.record("jobs", "W07R", 200, data.ROUTES["jobs"], 200)
        pending.observe(j, fault)
    if reclaimed:
        j.tracked["replacement"] = 10
        for j.prefix in ("reclaimed.initial", "reclaimed.restart"):
            pending.observe_claim(j, wrong_jobs)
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


class ReclaimedCI(TestCase):
    def test_both_names_and_ids_are_checked_across_the_second_restart(self):
        j = run(reclaimed=True)
        self.assertEqual(pending.check(j.rows, False, reclaimed=True), [])
        self.assertFalse(any(row["differences"] for row in j.rows))
        self.assertEqual(j.client.request.call_count, 106)
        self.assertEqual(sum(c.args[0] == "POST" for c in j.client.request.call_args_list), 1)
        for stage in ("initial", "restart"):
            rows = [r for r in j.rows if r["selector"].startswith(f"reclaimed.{stage}.")]
            self.assertEqual(Counter(r["domain"] for r in rows), {"W07": 6, "W07R": 6})
            self.assertEqual(Counter(r["requested_project"] for r in rows), {"source": 4, "fork": 4, "replacement": 4})
            self.assertEqual(Counter(r["lookup"] for r in rows), {"id": 6, "path": 6})
        self.assertNotIn(b"fixture", ledger.encode(j.rows))
        self.assertNotIn(j.head.encode(), ledger.encode(j.rows))

    def test_control_requires_the_original_job_instead_of_an_empty_response(self):
        rows = run(reclaimed=True, wrong_jobs=True).rows
        self.assertEqual(pending.check(rows, False, reclaimed=True, wrong_jobs=True),
                         ["claim_ci.replacement.path.jobs"])
        row, = [r for r in rows if r["differences"]]
        self.assertEqual((row["selector"], row["requested_project"], row["status"], row["differences"]),
                         ("reclaimed.restart.claim_ci.replacement.path.jobs", "source", 200, ["empty"]))
        with self.assertRaises(ValueError):
            pending.check(rows, False, reclaimed=True)
        with self.assertRaises(ValueError):
            pending.check(run(reclaimed=True).rows, False, reclaimed=True, wrong_jobs=True)

    def test_missing_duplicate_redirected_or_unrelated_job_invalidates_control(self):
        for mode in ("empty", "duplicate", "redirect", "wrong_project", "runner", "status"):
            def wrong(stage, path, actor, reply):
                if stage == "reclaimed.restart" and path.endswith("qa-target%2Frenamed/jobs"):
                    if mode == "redirect":
                        reply["location"] = "/other"
                    elif mode == "wrong_project":
                        reply["body"][0]["pipeline"]["project_id"] = 9
                    elif mode == "runner":
                        reply["body"][0]["runner"] = dict(id=12)
                    elif mode == "status":
                        reply["status"] = 404
                    else:
                        reply["body"] *= 0 if mode == "empty" else 2

            with self.subTest(mode=mode), self.assertRaises(ValueError):
                run(change=wrong, reclaimed=True, wrong_jobs=True)

    def test_replacement_requires_an_empty_array_even_when_both_processes_agree(self):
        for key in ("10", "qa-source%2Forigin"):
            for route, result in (("jobs", None), ("jobs", {}), ("pipelines", [{"status": "skipped"}])):
                def wrong(stage, path, actor, reply):
                    if path == f"/api/v4/projects/{key}/{route}":
                        reply["body"] = result

                with self.subTest(key=key, result=result):
                    rows = run(change=wrong, reclaimed=True).rows
                    self.assertEqual(pending.check(rows, False, reclaimed=True), [])
                    self.assertEqual([r["differences"] for r in rows if r["differences"]], [["empty"]] * 2)

    def test_wrong_source_and_fork_lists_fail_even_when_replacement_is_empty(self):
        for key, field, value in (("8", "source", "api"), ("swap-lab%2Fprivate-copy", "project_id", 8),
                                  ("9", "id", 28), ("qa-target%2Frenamed", "web_url", "/old")):
            def wrong(stage, path, actor, reply):
                if stage == "reclaimed.restart" and path == f"/api/v4/projects/{key}/pipelines":
                    reply["body"][0][field] = value

            with self.subTest(key=key):
                rows = run(change=wrong, reclaimed=True).rows
                self.assertEqual(len(pending.check(rows, False, reclaimed=True)), 1)
                self.assertEqual([r["differences"] for r in rows if r["differences"]], [["identity"]])
                with self.assertRaises(ValueError):
                    pending.check(run(change=wrong, reclaimed=True, wrong_jobs=True).rows, False,
                                  reclaimed=True, wrong_jobs=True)

    def test_schedule_rejects_missing_duplicate_or_misbound_queries(self):
        rows = run(reclaimed=True).rows
        for damaged in (rows[:-1], rows + rows[-1:], rows[:-12], rows[:-2] + rows[-2:][::-1]):
            with self.assertRaises(ValueError):
                pending.check(damaged, False, reclaimed=True)
        for edit in (dict(role="reporter"), dict(domain="W07"), dict(route=None), dict(lookup="id"),
                     dict(requested_project="source"), dict(status=True), dict(status=404)):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                pending.check(rows[:-1] + [rows[-1] | edit], False, reclaimed=True)
        with self.assertRaises(ValueError):
            pending.check(rows, False)
        with self.assertRaises(ValueError):
            pending.check(run().rows, False, wrong_jobs=True)

    def test_cli_missing_preconditions_stop_before_startup(self):
        args = ["rename_local.py", "--source-sha", "rev", "--binary-sha256", "digest",
                "--binary", "bin", "--scope", "lock", "--ce-source", "ce", "--out", "out"]
        for options in (["--reclaim-ci", "--pending-ci"], ["--reclaim-ci", "--reclaim-path"],
                        ["--fault", "wrong-reclaimed-jobs"]):
            with self.subTest(options=options), patch("sys.argv", args + options), patch("sys.stderr", StringIO()) as err:
                with self.assertRaises(SystemExit) as result:
                    rename_local.main()
                self.assertEqual(result.exception.code, 2)
                self.assertIn("requires", err.getvalue())
