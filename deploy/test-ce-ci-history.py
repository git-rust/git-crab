"""Offline negative controls for isolated CI history capture and replay."""
from contextlib import nullcontext
from copy import deepcopy
import gzip
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import ce_ci_history as history


def fixture():
    archive = {"id": 14, "type": 1, "store": 1, "accessibility": 0, "size": 6,
               "sha256": sha256(b"sample").hexdigest()}
    job = {"id": 10, "status": "success", "tag": True, "ref": history.TAG, "artifacts": [archive]}
    return {"project_id": 8, "partition_id": 100, "id": 11, "iid": 2, "tag": True, "sha": "a" * 40,
            "ref": history.TAG, "status": "success", "jobs": [job]}


def missing_archive_example():
    return {"reason": "missing_artifact", "source_id": 14, "artifact_type": 1, "store": 1, "access": 0, "size": 6}


def trace_metadata():
    return dict(file_type="trace", file_format="raw", filename="job.log", size=len(history.TRACE))


def upload_metadata():
    return [
        dict(file_type="archive", file_format="zip", filename="artifacts.zip", size=len(b"sample")),
        dict(file_type="junit", file_format="gzip", filename="junit.xml.gz", size=len(history.JUNIT)),
    ]


def junit_fixture():
    source = fixture()
    source["jobs"][0]["artifacts_expire_at"] = "2026-01-06T03:04:06Z"
    source["jobs"][0]["tag_list"] = ["synthetic"]
    source["jobs"][0]["runner_id"] = 12
    archive, = source["jobs"][0]["artifacts"]
    archive["locked"] = 77
    archive["expires_at"] = "2026-01-05T03:04:05.123456Z"
    source["jobs"][0]["artifacts"].append({
        "id": 15, "type": 4, "format": 3, "store": 1, "locked": 77, "expires_at": "2026-01-06T03:04:06Z",
        "size": len(history.JUNIT), "sha256": sha256(history.JUNIT).hexdigest(),
    })
    return source


class ProjectInventory(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.directory = Path(self.home.name)
        self.completed = junit_fixture()
        self.completed["jobs"][0]["unarchived_trace"] = {"job_id": 10}
        self.export = deepcopy(self.completed)
        self.export["jobs"][0].pop("unarchived_trace")
        self.pending = dict(project_id=8, partition_id=100, id=12, iid=3, tag=True, sha="a"*40,
                            ref="inventory-only", status="pending", finished_at=None, jobs=[
                                dict(type="Ci::Build", id=21, status="pending", artifacts=[]),
                                dict(type="Ci::Bridge", id=22, status="manual", artifacts=[])])
        self.rows = [self.export, self.pending]
        self.counts = dict(pipelines=1, jobs=1, new_pipelines=1, artifacts=2, variable_snapshots=1,
                           unarchived_traces=1, locked_artifacts=2)
        self.full = self.counts | dict(pipelines=2, jobs=3, bridges=1, variable_snapshots=2)
        self.reasons = dict(invalid_pipeline_record=1, nonterminal_pipeline=1, unsupported_job_state=2,
                            missing_or_unexpected_bridge_definition=1)

    def test_incomplete_project_requires_both_variables_calls_before_publishing(self):
        for fault in (None, {}, [{"key": "omitted", "value": "hidden"}]):
            with self.subTest(fault=type(fault)), self.assertRaises(ValueError):
                history.capture_variables(self.directory, Mock(side_effect=[[], fault]), *self.rows)
            self.assertFalse((self.directory / "variables.json").exists())
        api = Mock(side_effect=[[], []])
        history.capture_variables(self.directory, api, *self.rows)
        self.assertEqual([c.args[0] for c in api.call_args_list],
                         [f"/projects/8/pipelines/{n}/variables" for n in (11, 12)])
        output = self.directory / "variables.json"
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual([r["pipeline_id"] for r in json.loads(output.read_text())], [11, 12])

    def test_capture_waits_for_manual_bridge_and_rejects_source_drift(self):
        from ce_ci_inventory import capture

        def wait(read, description):
            return read() or read()

        raw = "".join(json.dumps(row) + "\n" for row in self.rows)
        for drift in (True, False):
            root = self.directory / str(drift)
            root.mkdir()
            api = Mock(side_effect=[{}, [{"id": 12}], {"status": "pending"},
                                    [{"id": 21, "status": "pending"}], [{"id": 22, "status": "created"}],
                                    [{"id": 22, "status": "manual", "downstream_pipeline": None}], [], []])
            reads = [raw, "{}", raw.replace("manual", "pending") if drift else raw]
            with patch.dict(sys.modules, {"ci_deployments": SimpleNamespace(wait_for=wait)}), \
                    patch("ce_ci_inventory.run", side_effect=reads) as query, patch("ce_import.stage"), \
                    self.assertRaises(ValueError) if drift else nullcontext():
                capture(root, api, "private", self.completed, history.capture_variables)
            self.assertEqual(query.call_count, 3)
            for attempt, script in zip(query.call_args_list, ("project-ci-history", "ci-inventory", "project-ci-history")):
                self.assertNotIn("pipeline_id=", " ".join(attempt.args))
                self.assertEqual(attempt.kwargs["data"], (history.ROOT / f"scripts/export-{script}.sql").read_bytes())
            output = root / "full/ci.ndjson"
            self.assertEqual(output.exists(), not drift)
            if not drift:
                self.assertEqual([json.loads(r) for r in output.read_text().splitlines()], [self.completed, self.pending])

    def test_changed_pipeline_identity_or_job_rejected_even_when_counts_match(self):
        from ce_ci_inventory import reconcile

        def check(rows):
            return reconcile(self.completed, rows, 12, 21, 22)
        check(self.rows)
        for key, value in (("id", 11), ("tag", False), ("sha", "b"*40), ("project_id", 9),
                           ("finished_at", "2026-01-03T20:00:00Z")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                check([self.export, self.pending | {key: value}])
        for index, key, value in ((0, "id", 21.0), (0, "status", "running"), (0, "artifacts", [{}]),
                                  (1, "id", 21), (1, "type", "Ci::Build"), (1, "trigger", {})):
            rows = deepcopy(self.rows)
            rows[1]["jobs"][index][key] = value
            with self.subTest(index=index, key=key), self.assertRaises(ValueError):
                check(rows)
        self.export["jobs"][0]["artifacts"][0]["locked"] = 1
        with self.assertRaises(ValueError):
            check(self.rows)

    def test_full_project_controls_are_independent_and_read_only(self):
        from ce_ci_inventory import preview
        filtered = dict(pipeline_inventory_mismatch=1, build_inventory_mismatch=1, bridge_inventory_mismatch=1)
        reports = [(self.full, self.reasons),
                   (self.full | dict(variable_snapshots=1), self.reasons | dict(missing_variable_snapshot=1)),
                   (self.counts, filtered)]

        def invoke(entries, state):
            def command(*args, **kwargs):
                self.assertIn("--preflight", args)
                self.assertFalse(kwargs["check"])
                counts, blockers = entries.pop(0)
                data = dict(passed=False, counts=counts, blockers=blockers)
                return SimpleNamespace(returncode=1, stdout=json.dumps(data))
            history_args = ["import-ci-history", "--source", self.directory / "ci.ndjson",
                            "--variables-snapshot", self.directory / "variables.json",
                            "--project-inventory", self.directory / "inventory.json"]
            return preview(self.directory, history_args, command, state, self.counts)

        self.assertEqual(invoke(list(reports), lambda: b"same")["rejected_jobs"], 2)
        for field in ("pipelines", "artifacts", "locked_artifacts", "bridges", "jobs", "variable_snapshots"):
            bad = deepcopy(reports)
            bad[0][0][field] -= 1
            with self.subTest(field=field), self.assertRaises(ValueError):
                invoke(bad, lambda: b"same")
        bad = deepcopy(reports)
        bad[0][1]["build_inventory_mismatch"] = 1
        with self.assertRaises(ValueError):
            invoke(bad, lambda: b"same")
        with self.assertRaises(ValueError):
            invoke(list(reports), Mock(side_effect=[b"same", b"changed"]))


class Capture(unittest.TestCase):
    def stage(self, source, directory, body=b"sample"):
        return history.stage_files(source, directory, 8, "a" * 40, 10, body, history.TRACE)

    def test_require_native_regression_before_starting_ce(self):
        summary = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 90 filtered out\n"
        with patch.object(history, "run", return_value=summary) as run, patch("builtins.print"):
            history.baseline()
        self.assertEqual(run.call_args.args[:8], (
            "cargo", "test", "--offline", "--locked", "--package", "forge-server", "--test", "server"))
        for bad in ("", summary * 2, summary.replace("1 passed", "0 passed"), summary.replace("0 ignored", "1 ignored")):
            with patch.object(history, "run", return_value=bad), self.assertRaises(ValueError):
                history.baseline()

    def test_tag_claim_retries_queue_conflicts_only_within_the_original_deadline(self):
        with patch.dict(sys.modules), patch.object(sys, "path", [str(history.ROOT / "tests/compat"), *sys.path]):
            import ci_deployments
            import runner_execution as runner

        args = ("http://127.0.0.1:1", "fixture", "s_123456789abc")
        for statuses in ((409, 204, 201), (409, 409, 409), (409, 403), (422,), (429,)):
            replies = [(code, b'{"id":10}' if code == 201 else b"private") for code in statuses]
            with self.subTest(statuses=statuses), patch.object(ci_deployments, "time") as clock, \
                    patch.object(runner.smoke, "api", side_effect=replies) as api:
                clock.monotonic.side_effect = (0, 0, 1, 2, 30)
                if statuses[-1] == 201:
                    self.assertEqual(runner.claim_job(*args, retry_conflict=True), {"id": 10})
                else:
                    error = "coordinator did not issue a job assignment" if statuses[-1] == 409 else str(statuses[-1])
                    with self.assertRaisesRegex(AssertionError, "^" + error + "$"):
                        runner.claim_job(*args, retry_conflict=True)
                self.assertEqual(api.call_args_list, [api.call_args_list[0]] * len(statuses))
        with patch.object(runner.smoke, "api", return_value=(409, b"private")) as api, self.assertRaises(AssertionError):
            runner.claim_job(*args)
        api.assert_called_once()

    def test_coordinator_advertises_multiple_uploads_only_for_reports(self):
        with patch.dict(sys.modules), patch.object(sys, "path", [str(history.ROOT / "tests/compat"), *sys.path]):
            import runner_execution as runner

        args = ("http://127.0.0.1:1", "fixture", "s_123456789abc")
        for options in ({}, {"upload_multiple_artifacts": False}, {"upload_multiple_artifacts": True}):
            with self.subTest(options=options), patch.object(runner.smoke, "api", return_value=(201, b'{"id":10}')) as api:
                self.assertEqual(runner.claim_job(*args, **options), {"id": 10})
                info = api.call_args.args[-1]["info"]
                if options.get("upload_multiple_artifacts"):
                    self.assertIs(info["features"]["upload_multiple_artifacts"], True)
                else:
                    self.assertNotIn("features", info)

    def test_tag_capture_reports_only_confirmed_steps_and_retires_the_runner(self):
        private = {"FORGE_TEST_CE_URL": "http://127.0.0.1:1", "QA_TOKEN": "fixture-owner"}
        sha = "a" * 40
        claim = {"id": 10, "git_info": {"sha": sha}, "token": "fixture-job"}
        steps = ["lab-ready", "actor-ready", "project-ready", "ref-created", "pipeline-found", "job-found",
                 "runner-created", "job-claimed", "trace-uploaded", "zip-uploaded", "junit-uploaded",
                 "completion-accepted", "tag"]
        for case, junit, listed_id, assignment, uploads, finish, last in (
                ("float job ID", True, 10.0, claim, [400], 200, "pipeline-found"),
                ("zero job ID", True, 0, claim | {"id": 0}, [400], 200, "pipeline-found"),
                ("float claim ID", True, 10, claim | {"id": 10.0}, [400], 200, "runner-created"),
                ("branch SHA", True, 10, claim | {"git_info": {"sha": "b" * 40}}, [400], 200, "runner-created"),
                ("ZIP rejected", True, 10, claim, [400], 200, "trace-uploaded"),
                ("JUnit rejected", True, 10, claim, [201, 400], 200, "zip-uploaded"),
                ("completion rejected", True, 10, claim, [201, 201], 400, "junit-uploaded"),
                ("ZIP and JUnit", True, 10, claim, [201, 201], 202, "tag"),
                ("wrong SQL tags", False, 10, claim, [201], 200, "tag"),
                ("wrong SQL runner", False, 10, claim, [201], 200, "tag"),
                ("ZIP only", False, 10, claim, [201], 200, "tag")):
            replies = iter([{"id": 5}, {"id": 8, "default_branch": "main", "visibility": "private"},
                            {"commit": {"id": "b" * 40}}, {"id": sha}, {}, [{"id": 11}], [{"id": listed_id}],
                            {"id": 12, "token": "fixture-runner"}, {"status": "success"}])
            retired = []
            exported = {"runner_id": 13 if case == "wrong SQL runner" else 12}

            def wire(base, token, path, method="GET", *args, **kwargs):
                if path == "/user/runners":
                    exported["tag_list"] = ["changed"] if case == "wrong SQL tags" else args[0]["tag_list"]
                if method == "DELETE":
                    retired.append((path, kwargs["expected"]))
                    return None
                if path.endswith("/artifacts"):
                    if junit:
                        raise RuntimeError("end of tag control")
                    return modules["ci_job_protocol"].upload_archive.call_args.args[3]
                if path.endswith("/trace"):
                    return history.TRACE
                return next(replies)

            coordinator = SimpleNamespace(open=Mock(return_value=nullcontext(SimpleNamespace(status=202))))
            smoke = SimpleNamespace(api=Mock(side_effect=[(finish, b""), (404, b"")]))
            snapshot = Mock(return_value={"id": 11, "user_id": 5, "jobs": [exported]})
            modules = {
                "ci_deployments": SimpleNamespace(wait_for=lambda read, _: read()),
                "ci_job_protocol": SimpleNamespace(upload_archive=Mock(side_effect=uploads)),
                "ci_migration_drain": SimpleNamespace(WIRE=coordinator, smoke=smoke, snapshot=snapshot, wire=wire),
                "runner_execution": SimpleNamespace(claim_job=Mock(return_value=assignment)),
            }
            with self.subTest(case), tempfile.TemporaryDirectory() as work, \
                    patch.dict(sys.modules, modules), patch.object(history, "run", return_value='{"id":5}'), \
                    patch.object(history, "stage_files", side_effect=RuntimeError("end of tag control")) as stage, \
                    patch("builtins.print") as output:
                with self.assertRaises((RuntimeError, ValueError)) as failure:
                    history.capture(Path(work), private, "a" * 64, {}, with_junit=junit)
                reached_end = last == "tag" and case not in ("wrong SQL tags", "wrong SQL runner")
                self.assertIs(type(failure.exception), RuntimeError if reached_end else ValueError)
                if not junit:
                    self.assertTrue(snapshot.called)
                    self.assertEqual(stage.called, reached_end)
                if last in ("pipeline-found", "runner-created"):
                    coordinator.open.assert_not_called()
                    modules["ci_job_protocol"].upload_archive.assert_not_called()
                    smoke.api.assert_not_called()
                claim_job = modules["runner_execution"].claim_job
                if last == "pipeline-found":
                    claim_job.assert_not_called()
                    self.assertEqual(retired, [])
                else:
                    self.assertEqual(claim_job.call_args.kwargs, {
                        "retry_conflict": True, "upload_multiple_artifacts": junit,
                    })
                    self.assertEqual(retired, [("/runners/12", 204)])
                self.assertEqual([json.loads(call.args[0]) for call in output.call_args_list], [
                    {"stage": "ce." + name, "confirmed": 1}
                    for name in steps[:steps.index(last) + 1] if junit or name != "junit-uploaded"
                ])

    def test_only_a_successful_empty_variables_response_can_be_staged(self):
        source = junit_fixture()
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "variables.json"
            for body in (None, {}, False, [{"key": "unexpected", "value": "not part of this tag"}]):
                with self.subTest(body=type(body)), self.assertRaises(ValueError):
                    history.capture_variables(Path(work), Mock(return_value=body), source)
                self.assertFalse(path.exists())
            # A missing CE variables file is an error even for a tag with no expected variables.
            with self.assertRaises(AssertionError):
                history.capture_variables(Path(work), Mock(side_effect=AssertionError(404)), source)
            self.assertFalse(path.exists())
            api = Mock(return_value=[])
            history.capture_variables(Path(work), api, source)
            api.assert_called_once_with("/projects/8/pipelines/11/variables", expected=200)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_bytes()), [
                dict(project_id=8, partition_id=100, pipeline_id=11, sha=source["sha"], variables=[])
            ])
            with self.assertRaises(FileExistsError):
                history.capture_variables(Path(work), api, source)

    def test_require_exact_tag_job_and_bytes(self):
        for change in ({"tag": False}, {"id": -1}, {"sha": "b" * 40}, {"project_id": 9}, {"jobs": []},
                       {"jobs": fixture()["jobs"] * 2}, {"status": "pending"}):
            with tempfile.TemporaryDirectory() as work, self.assertRaises(ValueError):
                self.stage(fixture() | change, Path(work))
        for body in (b"", b"tamper"):
            with tempfile.TemporaryDirectory() as work, self.assertRaises(ValueError):
                self.stage(fixture(), Path(work), body)

    def test_pending_trace_and_archived_trace_are_exclusive(self):
        with tempfile.TemporaryDirectory() as work:
            folder, source = Path(work), fixture()
            self.assertEqual(self.stage(source, folder), 14)
            job = source["jobs"][0]
            self.assertEqual((folder / "10.log").read_bytes(), history.TRACE)
            self.assertFalse((folder / "14.bin").exists())
            self.assertEqual(job["unarchived_trace"]["pipeline_id"], source["id"])
        with tempfile.TemporaryDirectory() as work:
            folder, source = Path(work), fixture()
            job = source["jobs"][0]
            job["artifacts"].append({"id": 15, "type": 3, "store": 1, "size": len(history.TRACE),
                                     "sha256": sha256(history.TRACE).hexdigest()})
            self.stage(source, folder)
            self.assertEqual((folder / "15.bin").read_bytes(), history.TRACE)
            self.assertNotIn("unarchived_trace", job)

    def test_source_inventory_allows_trace_archival_between_reads(self):
        source = junit_fixture()
        job, = source["jobs"]
        archive, junit = job["artifacts"]
        archive.update(format=2, filename="artifacts.zip")
        junit.update(filename="junit.xml.gz")
        job["unarchived_trace"] = {"size": len(history.TRACE)}
        index = dict(file_type="metadata", file_format="gzip", filename="metadata.gz", size=42)
        trace = trace_metadata() | {"file_format": None}
        basic = dict(id=10, pipeline={"id": 11}, status="success", tag=True, tag_list=["synthetic"], runner={"id": 12})
        legacy = dict(filename="artifacts.zip", size=6)
        pending = dict(basic, artifacts=upload_metadata(), artifacts_file=legacy)
        deleted = dict(basic, artifacts=[])
        # SQL, list, detail, DELETE, list, detail. A successful job may still have a live log.
        for at in range(5):
            replies = [deepcopy(row) for row in (pending, pending, deleted, deleted)]
            for row in replies[at:]:
                row["artifacts"].insert(0, trace)
            api = Mock(side_effect=[[replies[0]], replies[1], [replies[2]], replies[3]])
            seen = history.check_source_jobs(api, source)
            history.check_source_jobs(api, source, deleted=True, trace=seen)
            self.assertEqual([call.args[0] for call in api.call_args_list],
                             ["/projects/8/pipelines/11/jobs?include_retried=true", "/projects/8/jobs/10"] * 2)

        # The default pipeline list hides previous attempts. The SQL export must account for all of them.
        jobs = "/projects/8/pipelines/11/jobs"
        previous = dict(basic, id=9, status="failed", artifacts=[trace_metadata()])
        for row, removed in ((pending, False), (deleted, True)):
            for inventory in ([], [row, previous]):
                replies = {jobs: [row], jobs + "?include_retried=true": inventory, "/projects/8/jobs/10": row}
                with self.subTest(deleted=removed, attempts=len(inventory)), self.assertRaises(ValueError):
                    history.check_source_jobs(replies.__getitem__, source, deleted=removed)

        archived = dict(pending, artifacts=[trace_metadata(), *upload_metadata()])
        seen = history.check_source_jobs(Mock(side_effect=[[pending], archived]), source)
        with self.assertRaises(ValueError):
            history.check_source_jobs(Mock(side_effect=[[archived], pending]), source)
        with self.assertRaises(ValueError):
            history.check_source_jobs(Mock(side_effect=[[deleted], deleted]), source, deleted=True, trace=seen)

        job.pop("unarchived_trace")
        job["artifacts"].extend([
            dict(type=2, format=3, filename="metadata.gz", size=42),
            dict(type=3, format=None, filename="job.log", size=len(history.TRACE)),
        ])
        zip_file, report = upload_metadata()
        full = dict(pending, artifacts=[trace, report, index, zip_file])
        kept = dict(deleted, artifacts=[trace])
        seen = history.check_source_jobs(Mock(side_effect=[[full], full]), source)
        history.check_source_jobs(Mock(side_effect=[[kept], kept]), source, deleted=True, trace=seen)
        for endpoint in ("list", "detail"):
            def reader(good, bad, endpoint=endpoint):
                return Mock(side_effect=[[bad], good] if endpoint == "list" else [[good], bad])

            for row, removed in ((full, False), (kept, True)):
                for change in ({"tag_list": []}, {"runner": None}, {"runner": {"id": 13}}):
                    with self.subTest(endpoint=endpoint, deleted=removed, change=change), self.assertRaises(ValueError):
                        history.check_source_jobs(reader(row, row | change), source, deleted=removed)
            for artifacts in ([report, index, zip_file], [trace, report, zip_file], full["artifacts"] + [trace],
                              [trace, index, zip_file], full["artifacts"] + [report],
                              [trace, report | {"size": len(gzip.decompress(history.JUNIT))}, index, zip_file],
                              [trace | {"size": float(len(history.TRACE))}, report, index, zip_file],
                              [trace, report | {"file_format": "zip"}, index, zip_file],
                              [trace, report, index | {"size": 43}, zip_file],
                              [trace, report, index, zip_file | {"filename": "wrong.zip"}],
                              [trace | {"file_format": "gzip"}, report, index, zip_file]):
                with self.subTest(endpoint=endpoint, artifacts=artifacts), self.assertRaises(ValueError):
                    history.check_source_jobs(reader(full, dict(full, artifacts=artifacts)), source)
            for change in ({"id": 10.0}, {"pipeline": {"id": 9}}, {"artifacts_file": legacy | {"size": 5}}):
                with self.assertRaises(ValueError):
                    history.check_source_jobs(reader(full, full | change), source)
            for bad in (deleted, dict(kept, artifacts_file=legacy), dict(kept, artifacts=[trace, report])):
                with self.assertRaises(ValueError):
                    history.check_source_jobs(reader(kept, bad), source, deleted=True, trace=seen)

    def test_junit_must_match_the_export_and_stay_separate_from_the_missing_archive(self):
        def stage(source, folder, body=history.JUNIT):
            windows = {
                1: (history.instant("2026-01-02T03:04:05Z"), history.instant("2026-01-02T03:04:05.5Z")),
                4: (history.instant("2026-01-02T04:04:05.8+01:00"), history.instant("2026-01-02T03:04:06Z")),
            }
            return history.stage_files(source, folder, 8, "a" * 40, 10, b"sample", history.TRACE,
                                       junit=body, upload_windows=windows)

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            self.assertEqual(stage(junit_fixture(), folder), 14)
            self.assertFalse((folder / "14.bin").exists())
            self.assertEqual((folder / "15.bin").read_bytes(), history.JUNIT)
            self.assertIn(b'<testcase ', gzip.decompress(history.JUNIT))
            with self.assertRaises(ValueError):
                stage(fixture(), folder)
            with self.assertRaises(ValueError):
                stage(junit_fixture(), folder, history.JUNIT[:-1] + b"!")
            for bad in ({"format": 2}, {"sha256": "0" * 64}, {"id": 14}, {"expires_at": None}, {"expires_at": True},
                        {"expires_at": "2026-01-05T03:04:05.123456Z"}):
                source = junit_fixture()
                source["jobs"][0]["artifacts"][1].update(bad)
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    stage(source, folder)

            rounded = junit_fixture()
            job, = rounded["jobs"]
            job["artifacts"][0]["expires_at"] = "2026-01-05T03:04:04.999999Z"
            job["artifacts_expire_at"] = job["artifacts"][1]["expires_at"] = "2026-01-06T03:04:06.000001Z"
            self.assertEqual(stage(rounded, folder), 14)

            for index, expiry in ((0, "2026-01-02T06:04:05Z"), (0, "2026-01-05T03:04:05.500002Z"),
                                  (1, "2026-01-06T03:04:05.7Z"), (1, "2026-01-06T03:04:06.000002Z")):
                source = junit_fixture()
                job, = source["jobs"]
                job["artifacts"][index]["expires_at"] = expiry
                job["artifacts_expire_at"] = job["artifacts"][1]["expires_at"]
                with self.subTest(index=index, expiry=expiry), self.assertRaises(ValueError):
                    stage(source, folder)
            for expiry in (None, "2026-01-05T03:04:05.123456Z"):
                source = junit_fixture()
                source["jobs"][0]["artifacts_expire_at"] = expiry
                with self.subTest(job_expiry=expiry), self.assertRaises(ValueError):
                    stage(source, folder)

    def test_coordinator_upload_keeps_the_archive_and_report_formats_distinct(self):
        with patch.dict(sys.modules, smoke=SimpleNamespace()), \
                patch.object(sys, "path", [str(history.ROOT / "tests"), *sys.path]):
            from ci_job_protocol import upload_archive

        for junit, payload, name, mime in (
            (True, history.JUNIT, b'junit.xml.gz', b'application/gzip'),
            (False, b'sample', b'artifacts.zip', b'application/zip'),
        ):
            with patch("urllib.request.urlopen", return_value=nullcontext(SimpleNamespace(status=201))) as send:
                self.assertEqual(upload_archive("http://127.0.0.1:1", 10, "fixture", payload, junit=junit), 201)
                request, = send.call_args.args
                self.assertIn(b'filename="' + name + b'"\r\nContent-Type: ' + mime + b'\r\n\r\n' + payload,
                              request.data)

    def test_missing_archive_control_requires_only_the_expected_numeric_fields(self):
        for fault in ("extra_field", "non_integer"):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self.exercise_target(fault)

    def test_missing_or_different_blocker_is_not_a_valid_control(self):
        expected = {"jobs": 1, "pipelines": 1, "artifacts": 2, "new_pipelines": 1,
                    "unarchived_traces": 1, "locked_artifacts": 2}
        failed = {"passed": False, "counts": expected,
                  "blockers": {"missing_artifact": 1}, "examples": [missing_archive_example()]}
        archive, = fixture()["jobs"][0]["artifacts"]
        history.check_preflight(failed, 1, archive, expected)
        for key in ("source_id", "artifact_type", "store", "access", "size"):
            for value in (None, 42, False):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    report = failed | {"examples": [missing_archive_example() | {key: value}]}
                    history.check_preflight(report, 1, archive, expected)
        for key, value in (("passed", True), ("examples", []), ("blockers", {"wrong_source_project": 1}),
                           ("blockers", {"missing_artifact": True}), ("counts", {"jobs": 0})):
            with self.assertRaises(ValueError):
                history.check_preflight(failed | {key: value}, 1, archive, expected)
        accepted = failed | {"passed": True, "blockers": {}, "examples": []}
        history.check_preflight(accepted, 0, None, expected)
        with self.assertRaises(ValueError):
            history.check_preflight(accepted, 1, None, expected)

    def test_lock_codes_are_distinct_integers_and_artifact_locks_are_not_booleans(self):
        def counts(lock, held=1, released=0):
            job, = junit_fixture()["jobs"]
            job["unarchived_trace"] = {}
            for file in job["artifacts"]:
                file["locked"] = lock
            return history.preflight_counts(job, {"locked": held, "unlocked": released})

        self.assertEqual(counts(1)["locked_artifacts"], 2)
        self.assertEqual(counts(0)["unlocked_artifacts"], 2)
        for args in ((True,), (False,), (1.0,), (1, True), (0, 1, False), (1, 1, 1)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                counts(*args)

    def test_preflight_matches_trace_metadata_and_retention_with_the_export(self):
        codes = {"locked": 77, "unlocked": 1}
        job, = junit_fixture()["jobs"]
        job["artifacts"].extend([{"type": 2}, {"type": 3}])
        expected = {"jobs": 1, "pipelines": 1, "new_pipelines": 1, "artifacts": 4,
                    "archived_traces": 1, "skipped_metadata": 1, "locked_artifacts": 2}
        self.assertEqual(history.preflight_counts(job, codes), expected)
        report = {"passed": True, "counts": expected, "blockers": {}, "examples": []}
        history.check_preflight(report, 0, None, expected)
        for change in ({"jobs": True}, {"archived_traces": 0}, {"unarchived_traces": 1},
                       {"skipped_metadata": 0}, {"locked_artifacts": 1}, {"new_pipelines": 0}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                history.check_preflight(report | {"counts": expected | change}, 0, None, expected)
        job["artifacts"][0]["locked"] = 1
        with self.assertRaises(ValueError):
            history.preflight_counts(job, codes)
        job["artifacts"][1]["locked"] = 1
        job["artifacts"] = job["artifacts"][:2]
        job["unarchived_trace"] = {}
        self.assertEqual(history.preflight_counts(job, codes), {
            "jobs": 1, "pipelines": 1, "new_pipelines": 1, "artifacts": 2,
            "unarchived_traces": 1, "unlocked_artifacts": 2,
        })

    def test_receipt_must_keep_source_ids_and_exact_counts(self):
        source = fixture()
        row = {"source_id": 11, "target_id": 11, "action": "matched", "jobs": {"10": 10}}
        report = {"pipelines": [row], "skipped_junit": 0, "skipped_metadata": 0}
        history.receipt(source, report, "matched")
        with self.assertRaises(ValueError):
            history.receipt(junit_fixture(), report | {"skipped_junit": 1}, "matched")
        for field in ("skipped_junit", "skipped_metadata"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                history.receipt(source, report | {field: False}, "matched")
        for field in ("jobs", "target_id", "source_id", "action"):
            edited = deepcopy(report)
            edited["pipelines"][0][field] = None
            with self.assertRaises(ValueError):
                history.receipt(source, edited, "matched")
        for change in ({"source_id": 11.0}, {"target_id": 11.0}, {"jobs": {"10": 10.0}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                history.receipt(source, report | {"pipelines": [row | change]}, "matched")

    def test_expiry_rows_require_integer_job_ids(self):
        job, = junit_fixture()["jobs"]
        job["id"] = 1
        archive, junit = job["artifacts"]
        rows = [[1, "archive", archive["expires_at"], True, False],
                [1, "junit", junit["expires_at"], True, False]]
        history.check_expiry(job, rows, True)
        for bad in (True, 1.0):
            rows[1][0] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                history.check_expiry(job, rows, True)

    def exercise_target(self, fault=None):
        # The simulated importer can repair a damaged snapshot. A check only
        # after a matched receipt would miss each of these restore failures.
        source = junit_fixture()
        source["jobs"][0]["unarchived_trace"] = {}
        timestamp = "2026-01-02T03:04:05Z"
        source.update(created_at=timestamp, updated_at=timestamp, started_at=timestamp, finished_at=timestamp)
        job, = source["jobs"]
        for file in job["artifacts"]:
            file["filename"] = {1: "artifacts.zip", 4: "junit.xml.gz"}[file["type"]]
        job.update(name="proof", stage="test", created_at=timestamp, started_at=timestamp,
                   finished_at=timestamp, artifacts_expire_at="2026-01-06T03:04:06Z")
        pipeline = {key: value for key, value in source.items() if key != "jobs"}
        phase = None
        deleted = False
        self.events = []

        def cli(command, *args, **kwargs):
            nonlocal phase
            if command == "psql":
                if "encrypted_variable_snapshot" in args[-1]:
                    bad = {"lost_snapshot": b"8|100|11|11|f", "wrong_partition": b"8|101|11|11|t"}
                    output = bad.get(fault) if phase == "restored" and isinstance(fault, str) else None
                    return SimpleNamespace(stdout=output or b"8|100|11|11|t")
                if "ci_job_artifacts" in args[-1]:
                    rows = [[10, "archive", "2026-01-05T04:04:05.123456+01:00", True, False],
                            [10, "junit", "2026-01-06T03:04:06+00:00", True, False]]
                    if fault == ("missing_junit", phase, self.events.count("matched")):
                        rows = [row for row in rows if row[1] != "junit"]
                    if phase == "restored" and fault == "lost_lock":
                        rows[0][3] = False
                    if phase == "restored" and fault == "released":
                        rows[1][4] = True
                    if phase == "restored" and fault == "archive_expiry":
                        rows[0][2] = "2026-01-05T03:04:05.123455Z"
                    if phase == "restored" and fault == "junit_expiry":
                        rows[1][2] = None
                    return SimpleNamespace(stdout=json.dumps(rows))
                counts = dict.fromkeys(("ci_pipelines", "ci_jobs", "gitlab_ci_pipeline_imports"), int(bool(phase)))
                if fault == "premature_receipt" and not phase and (Path(work) / "files/14.bin").exists():
                    counts["gitlab_ci_pipeline_imports"] = 1
                if phase == "matched" and isinstance(fault, str):
                    counts[fault] = counts.get(fault, 0) + 1
                tables = re.findall(r"FROM (\w+)", args[-1])
                return SimpleNamespace(stdout="|".join(str(counts.get(table, 0)) for table in tables).encode())
            if args[0] == "import-ci-history":
                self.assertEqual(args[args.index("--variables-snapshot") + 1], Path(work) / "variables.json")
                self.assertEqual(args[args.index("--project-inventory") + 1], Path(work) / "inventory.json")
            if args[0] == "create-user":
                return SimpleNamespace(stdout=args[1].encode())
            if args[0] == "restore":
                phase = "restored"
            elif args[0] == "import-ci-history" and "--preflight" in args:
                ready = (Path(work) / "files/14.bin").exists()
                counts = {"jobs": 1, "pipelines": 1, "new_pipelines": 1, "artifacts": 2,
                          "unarchived_traces": 1, "locked_artifacts": 2, "variable_snapshots": 1}
                report = {"passed": ready, "counts": counts, "blockers": {} if ready else {"missing_artifact": 1},
                          "examples": [] if ready else [missing_archive_example()]}
                if not ready and fault == "extra_field":
                    report["examples"][0]["filename"] = "unused"
                if not ready and fault == "non_integer":
                    report["examples"][0]["source_id"] = 14.0
                return SimpleNamespace(stdout=json.dumps(report), returncode=0 if ready else 1)
            elif args[0] == "import-ci-history":
                phase = "matched" if phase else "imported"
                self.events.append(phase)
                row = {"source_id": 11, "target_id": 11, "action": phase, "jobs": {"10": 10}}
                report = {"pipelines": [row], "skipped_junit": 0, "skipped_metadata": 0}
                return SimpleNamespace(stdout=json.dumps(report))
            return SimpleNamespace(stdout=b'{"snapshot_sha256":"fixture"}', returncode=0)

        def wire(base, token, path, **kwargs):
            nonlocal deleted
            if kwargs.get("method") == "DELETE":
                self.assertTrue(path.endswith("/jobs/10/artifacts"))
                self.assertEqual(kwargs.get("expected"), 204)
                self.events.append("delete")
                deleted = True
                return None
            if deleted and "/artifacts" in path:
                self.assertEqual(kwargs.get("expected"), 404)
                if fault == "resurrected" and self.events.count("matched") == 3 and path.endswith("junit"):
                    raise ValueError("report reappeared")
                self.events.append("gone-" + path.split("/")[-1])
                return b""
            if path.endswith("/artifacts?file_type=junit"):
                return b"incorrect" if phase == "restored" and fault == "junit" else history.JUNIT
            if path.endswith("/artifacts"):
                return b"corrupt" if phase == "restored" and fault == "archive" else b"sample"
            if path.endswith("/trace"):
                if deleted:
                    self.events.append("trace-retained")
                    return b"" if fault == "lost_trace" else history.TRACE
                return b"" if phase == "restored" and fault == "trace" else history.TRACE
            if path.endswith(("/jobs", "/jobs/10")):
                listing = path.endswith("/jobs")
                endpoint = "list" if listing else "detail"
                assignment = {"runner": None, "runner_manager": None}
                if fault == ("runner_" + endpoint, self.events[-1], self.events.count("matched")):
                    assignment["runner" if listing else "runner_manager"] = {"id": 12}
                tags = ["synthetic"]
                if fault == ("tags_" + endpoint, self.events[-1], self.events.count("matched")):
                    tags = [] if listing else ["changed"]
                traces = [trace_metadata()]
                if phase == "restored" and isinstance(fault, tuple) and fault[:2] == ("trace_metadata", endpoint):
                    traces = fault[2]
                artifacts = upload_metadata()
                legacy = {"filename": "artifacts.zip", "size": len(b"sample")}
                if phase == "restored" and isinstance(fault, tuple) and fault[:2] == ("upload_metadata", endpoint):
                    artifacts, legacy = fault[2:]
                if listing:
                    artifacts = artifacts[::-1]
                if deleted:
                    self.assertEqual(token, "owner")
                    replays = self.events.count("matched")
                    artifacts = [file for file in artifacts if fault == (endpoint, replays, file["file_type"])]
                    if fault == (endpoint, replays, "missing_trace"):
                        traces = []
                saved = job | {"pipeline": pipeline, "artifacts": artifacts + traces}
                if (not deleted and legacy is not None) or (deleted and fault == (endpoint, replays, "artifacts_file")):
                    saved["artifacts_file"] = legacy
                if listing:
                    return [saved | assignment | {"tag_list": tags}]
                return saved | assignment | {"id": 11 if phase == "restored" and fault == "job_detail" else 10,
                                             "tag_list": tags}
            if path == "/projects/8/pipelines/11/variables":
                self.assertEqual(token, "owner")
                unexpected = fault == ("variables", self.events[-1], self.events.count("matched"))
                return [{"key": "unexpected"}] if unexpected else []
            if path.startswith("/projects/8/pipelines/11/test_report"):
                self.assertEqual(token, "owner")
                endpoint = path.rsplit("/", 1)[-1]
                self.assertIn(endpoint, ("test_report", "test_report_summary"))
                broken = fault == (endpoint, self.events[-1], self.events.count("matched"))
                count = int(not deleted)
                duration = 0.125 * count
                suites = []
                stats = dict(total_time=duration, total_count=count, success_count=count,
                             error_count=0, failed_count=0, skipped_count=0)
                if count or broken:
                    suites.append(dict(stats, name="proof", suite_error=None))
                if endpoint == "test_report":
                    if suites:
                        case = dict(name="retained", classname="Proof", status="success", execution_time=0.125)
                        suites[0]["test_cases"] = [] if broken else [case]
                    return dict(stats, test_suites=suites)
                if suites:
                    suites[0]["build_ids"] = [11 if broken else 10]
                total = dict(time=duration, count=count, success=count, error=0, failed=0, skipped=0, suite_error=None)
                if fault == "wrong_count_type":
                    total["count"] = bool(count)
                if fault == "stale_duration" and deleted:
                    total["time"] = 0.125
                return dict(total=total, test_suites=suites)
            self.events.append("read-" + phase)
            return pipeline | {"iid": 99} if phase == "restored" and fault == "identity" else pipeline

        def api(base, path, auth=None, method="GET"):
            if path == "/api/v4/user":
                self.assertIsNotNone(auth)
                if phase == "restored" and fault == "invalid_outsider":
                    return 401, b""
                if phase == "restored" and fault == "wrong_outsider":
                    return 200, b'{"username":"owner"}'
                return 200, b'{"username":"outsider"}'
            unexpected = {
                ("GET", False, ""): "outsider",
                ("GET", False, "/artifacts?file_type=junit"): "outsider_junit",
                ("GET", True, "/trace"): "anonymous_trace",
                ("GET", True, "/artifacts"): "anonymous_zip",
                ("GET", True, "/artifacts?file_type=junit"): "anonymous_junit",
                ("POST", False, "/play"): "play",
            }
            key = method, auth is None, path.removeprefix("/api/v4/projects/8/jobs/10")
            if method == "GET" and path.startswith("/api/v4/projects/8/pipelines/11/"):
                actor = "anonymous" if auth is None else "outsider"
                if auth is not None:
                    self.assertEqual(auth, "Bearer outsider")
                endpoint = path.rsplit("/", 1)[-1]
                if fault == (endpoint, actor, self.events[-1], self.events.count("matched")):
                    return 200, b"[]"
            if deleted and method == "GET" and path.endswith("/trace"):
                actor = "anonymous" if auth is None else "outsider"
                if fault == (actor, self.events.count("trace-retained")):
                    return 200, history.TRACE
            if phase == "restored" and fault and unexpected.get(key) == fault:
                return 200, b"unexpected access"
            if auth is None:
                return 401, b""
            return (404, b"") if method == "GET" else (403, b"Imported CI history cannot be executed")

        smoke = SimpleNamespace(run=cli, api=api, cluster=lambda *_: nullcontext("fixture"),
                                application=lambda *_: nullcontext("fixture"))
        with tempfile.TemporaryDirectory() as work, patch("builtins.print"), \
                patch.dict(sys.modules, ci_migration_drain=SimpleNamespace(smoke=smoke, wire=wire)):
            (Path(work) / "files").mkdir()
            (Path(work) / "files/artifact-locks.json").write_text('{"locked":77,"unlocked":1}')
            history.target(Path(work), {}, source, 14, b"sample")

    def test_inspect_before_replay_and_after_each_restart(self):
        self.exercise_target()
        absent = ["gone-artifacts", "gone-artifacts?file_type=junit", "trace-retained"]
        self.assertEqual(self.events, ["imported", "read-imported", "matched", "read-matched",
                                       "read-restored", "matched", "read-matched", "delete", *absent, "matched", *absent])
        for fault in ("identity", "job_detail", "archive", "trace", "outsider", "play", "junit", "outsider_junit",
                      "anonymous_junit", "anonymous_zip", "anonymous_trace", "invalid_outsider", "wrong_outsider",
                      "archive_expiry", "junit_expiry", "lost_lock", "released"):
            with self.subTest(fault=fault):
                with self.assertRaises(ValueError):
                    self.exercise_target(fault)
                self.assertEqual(self.events[-1], "read-restored")
                self.assertEqual(self.events.count("matched"), 1)
        for fault in ("resurrected", "lost_trace"):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self.exercise_target(fault)
            self.assertIn("delete", self.events)

    def test_trace_metadata_must_match_on_restore_before_replay_even_when_bytes_match(self):
        trace = trace_metadata()
        for endpoint in ("list", "detail"):
            for rows in ([], [trace, trace], [trace | {"filename": "other.log"}], [trace | {"file_format": "gzip"}],
                         [trace | {"size": 0}], [trace | {"size": float(len(history.TRACE))}]):
                with self.subTest(endpoint=endpoint, rows=rows):
                    with self.assertRaises(ValueError):
                        self.exercise_target(("trace_metadata", endpoint, rows))
                    self.assertEqual(self.events[-1], "read-restored")
                    self.assertEqual(self.events.count("matched"), 1)

    def test_restored_upload_metadata_must_match_even_when_downloads_work(self):
        archive, junit = upload_metadata()
        files = [archive, junit]
        legacy = {"filename": archive["filename"], "size": archive["size"]}
        for endpoint in ("list", "detail"):
            for rows, header in (
                ([archive], legacy), ([junit], legacy), ([archive, archive], legacy), (files + [junit], legacy),
                ([archive | {"filename": "other.zip"}, junit], legacy),
                ([archive, junit | {"file_format": "raw"}], legacy),
                ([archive, junit | {"size": float(junit["size"])}], legacy),
                (files, None), (files, legacy | {"filename": "other.zip"}), (files, legacy | {"size": 0}),
            ):
                with self.subTest(endpoint=endpoint, rows=rows, header=header):
                    with self.assertRaises(ValueError):
                        self.exercise_target(("upload_metadata", endpoint, rows, header))
                    self.assertEqual(self.events[-1], "read-restored")
                    self.assertEqual(self.events.count("matched"), 1)

    def test_deleted_job_inventory_keeps_only_the_trace_before_and_after_replay(self):
        for replays in (2, 3):
            for endpoint in ("list", "detail"):
                for fault in ("archive", "junit", "artifacts_file", "missing_trace"):
                    with self.subTest(replays=replays, endpoint=endpoint, fault=fault):
                        with self.assertRaises(ValueError):
                            self.exercise_target((endpoint, replays, fault))
                        self.assertEqual(self.events[-1], "trace-retained")
                        self.assertEqual(self.events.count("matched"), replays)

    def test_missing_junit_row_fails_even_when_the_download_still_matches(self):
        for phase, replays in (("imported", 0), ("matched", 1), ("restored", 1), ("matched", 2)):
            with self.subTest(phase=phase, replays=replays):
                with self.assertRaises(ValueError):
                    self.exercise_target(("missing_junit", phase, replays))
                self.assertEqual(self.events[-1], "read-" + phase)
                self.assertEqual(self.events.count("matched"), replays)

    def test_parsed_junit_and_private_pipeline_reads_at_each_checkpoint(self):
        checkpoints = (("read-imported", 0), ("read-matched", 1), ("read-restored", 1),
                       ("read-matched", 2), ("trace-retained", 2), ("trace-retained", 3))
        for event, replays in checkpoints:
            for endpoint in ("test_report", "test_report_summary", "variables", "tags_list", "tags_detail",
                             "runner_list", "runner_detail"):
                with self.subTest(endpoint=endpoint, event=event, replays=replays):
                    with self.assertRaises(ValueError):
                        self.exercise_target((endpoint, event, replays))
                    self.assertEqual(self.events[-1], event)
                    self.assertEqual(self.events.count("matched"), replays)
            for actor in ("outsider", "anonymous"):
                for endpoint in ("jobs", "test_report", "test_report_summary", "variables"):
                    with self.subTest(actor=actor, endpoint=endpoint, event=event, replays=replays):
                        with self.assertRaises(ValueError):
                            self.exercise_target((endpoint, actor, event, replays))

    def test_empty_api_response_cannot_mask_a_lost_variable_snapshot(self):
        for failure in ("lost_snapshot", "wrong_partition"):
            with self.subTest(failure=failure), self.assertRaises(ValueError):
                self.exercise_target(failure)
            self.assertEqual(self.events.count("matched"), 1)
            self.assertNotIn("read-restored", self.events)
        with self.assertRaises(ValueError):
            self.exercise_target("ci_pipeline_variables")
        with self.assertRaises(ValueError):
            self.exercise_target("premature_receipt")
        self.assertEqual(self.events, [])

    def test_report_totals_require_integer_counts_and_clear_after_deletion(self):
        for fault, event in (("wrong_count_type", "read-imported"), ("stale_duration", "trace-retained")):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self.exercise_target(fault)
            self.assertEqual(self.events[-1], event)

    def test_retained_trace_is_private_after_artifact_deletion_and_replay(self):
        for actor in ("outsider", "anonymous"):
            for read in (1, 2):
                with self.subTest(actor=actor, read=read):
                    with self.assertRaises(ValueError):
                        self.exercise_target((actor, read))
                    self.assertEqual(self.events.count("trace-retained"), read)

    def test_matched_receipt_cannot_hide_new_work_or_a_completed_delivery(self):
        for table in ("ci_pipelines", "ci_jobs", "ci_pipeline_schedules", "push_events",
                      "pipeline_webhook_deliveries", "system_webhook_deliveries", "integration_deliveries",
                      "project_webhook_events", "system_webhook_events", "integration_hook_logs", "delivery_effects"):
            with self.subTest(table=table):
                with self.assertRaises(ValueError):
                    self.exercise_target(table)
                self.assertEqual(self.events, ["imported", "read-imported", "matched"])

    def test_api_must_preserve_job_parent_dates_and_expiry(self):
        created = "2026-01-02T03:04:05.123456+00:00"
        finished = "2026-01-02T03:04:07Z"
        source = fixture() | {"created_at": created, "updated_at": finished, "started_at": None,
                              "finished_at": finished}
        job, = source["jobs"]
        job.update(name="proof", stage="test", created_at=created, started_at=created,
                   finished_at=finished, artifacts_expire_at="2026-02-01T03:04:07Z")
        pipeline = {key: value for key, value in source.items() if key != "jobs"}
        saved = deepcopy(job) | {"pipeline": deepcopy(pipeline)}
        pipeline["created_at"] = "2026-01-02T04:04:05.123456+01:00"
        history.check_history(source, pipeline, saved)
        for key in ("project_id", "id", "iid"):
            changed = pipeline | {key: float(pipeline[key])}
            with self.subTest(record="pipeline", key=key), self.assertRaises(ValueError):
                history.check_history(source, changed, saved)
            with self.subTest(record="job.pipeline", key=key), self.assertRaises(ValueError):
                history.check_history(source, pipeline, saved | {"pipeline": changed})
        with self.assertRaises(ValueError):
            history.check_history(source, pipeline, saved | {"id": float(job["id"])})
        for field, value in (("iid", 3), ("project_id", 9), ("tag", 1), ("started_at", created),
                             ("created_at", "2026-01-02T03:04:05.123455Z"), ("updated_at", created)):
            with self.assertRaises(ValueError):
                history.check_history(source, pipeline | {field: value}, saved)
        for field, value in (("status", "running"), ("started_at", None), ("artifacts_expire_at", None),
                             ("finished_at", "2026-01-02T03:04:07"), ("pipeline", pipeline | {"id": 13})):
            with self.assertRaises(ValueError):
                history.check_history(source, pipeline, saved | {field: value})
        job["artifacts_expire_at"] = None
        history.check_history(source, pipeline, saved | {"artifacts_expire_at": None})
        with self.assertRaises(ValueError):
            history.check_history(source, pipeline, saved)


if __name__ == "__main__":
    unittest.main()
