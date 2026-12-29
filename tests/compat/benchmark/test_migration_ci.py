"""D06. Import receipt, trace and job linkage controls without a database."""
from collections import Counter
from copy import deepcopy
import gzip
import io
import unittest
from unittest.mock import patch
import zipfile

import ledger
import migration_ci as ci
import snapshot

TIPS = {"refs/heads/main": "a"*40, "refs/heads/feature-02": "b"*40}
USERS = {"owner": 2, "reporter": 3}


class History(unittest.TestCase):
    def setUp(self):
        self.rows, self.files = ci.fixture(TIPS)
        self.initial = ci.receipt(self.rows, "imported")

    def test_equal_size_distinct_payloads_include_the_pending_trace_and_two_junit_members(self):
        one, two = self.rows
        self.assertEqual(len(self.files), 6)
        self.assertEqual([x["type"] for x in one["jobs"][0]["artifacts"]], [1, 3, 4])
        self.assertEqual([x["type"] for x in two["jobs"][0]["artifacts"]], [1, 4])
        self.assertEqual(two["jobs"][0]["unarchived_trace"], dict(project_id=42, partition_id=100,
                         pipeline_id=52, job_id=72, size=len(self.files["72.log"]),
                         sha256=ledger.digest(self.files["72.log"])))
        for a, b in (("101.bin", "201.bin"), ("103.bin", "72.log"), ("104.bin", "204.bin")):
            self.assertEqual(len(self.files[a]), len(self.files[b]))
            self.assertNotEqual(self.files[a], self.files[b])
        for i in (1, 2):
            with zipfile.ZipFile(io.BytesIO(self.files[f"{i}01.bin"])) as archive:
                self.assertEqual(archive.read("proof.txt"), f"result for run {i}\n".encode())
            self.assertEqual(gzip.decompress(self.files[f"{i}04.bin"]).count(b"</testsuite>"), 2)

    def test_receipt_requires_fresh_ids_scope_and_the_exact_job_target(self):
        for key, value in (("source_id", 52), ("target_id", True), ("target_id", 51), ("action", "matched"),
                           ("jobs", {"72": 1}), ("jobs", {"71": 2}), ("jobs", {"71": 1.0})):
            observed = deepcopy(self.initial)
            observed["pipelines"][0][key] = value
            with self.subTest(key=key), self.assertRaises(snapshot.CheckpointError):
                ci.verify_receipt(observed, self.rows, "imported")
        with self.assertRaises(snapshot.CheckpointError):
            ci.verify_receipt(self.initial, self.rows, "matched")

    def test_preview_requires_the_selected_blocker_and_source_id(self):
        clean = dict(counts=dict(archived_traces=1, artifacts=5, jobs=2, pipelines=2,
                                 unarchived_traces=1, matched_receipts=2), passed=True, blockers={}, examples=[])
        ci.check_preview(clean, True)
        reason = "invalid_artifact_bytes"
        blocked = dict(clean, passed=False, blockers={reason: 1}, examples=[dict(reason=reason, source_id=101)])
        ci.check_preview(blocked, True, (reason, 101))
        for bad in (clean, dict(blocked, blockers={reason: 2}),
                    dict(blocked, examples=[dict(reason=reason, source_id=201)]), dict(blocked, passed=0)):
            with self.assertRaises(snapshot.CheckpointError):
                ci.check_preview(bad, True, (reason, 101))
        with self.assertRaises(snapshot.CheckpointError):
            ci.check_preview(clean, False)

    def test_sql_projection_includes_history_actor_git_and_receipt(self):
        row = ci.expected(self.rows[0], 1)
        for group, items in row.items():
            for i in range(len(items)):
                changed = deepcopy(row)
                changed[group][i] = "different"
                with self.subTest(group=group, index=i), self.assertRaises(snapshot.CheckpointError):
                    ci.verify_row(changed, self.rows[0], 1)

    def test_sibling_swap_breaks_binding_even_with_matching_cached_digests(self):
        for fault in ci.SWAPS:
            for i, row in enumerate(self.rows, 1):
                changed = ci.expected(row, i, fault)
                with self.subTest(kind=fault, index=i), self.assertRaises(snapshot.CheckpointError):
                    ci.verify_row(changed, row, i)
                ci.verify_row(changed, row, i, fault)
                with self.assertRaises(snapshot.CheckpointError):
                    ci.verify_row(ci.expected(row, i), row, i, fault)

    def test_paused_or_busy_worker_cannot_be_idle(self):
        normal = dict(depth=0, last_success_unix_seconds=5)
        body = dict(phase="serving", workers_paused=False, queues=dict(ci=normal, schedule=normal))
        self.assertIs(ci.idle(body), True)
        pending = dict(normal, last_success_unix_seconds=None)
        self.assertIs(ci.idle(dict(body, queues=dict(ci=normal, schedule=pending))), False)
        for changed in (dict(body, workers_paused=True), dict(body, phase="starting"),
                        dict(body, queues=dict(schedule=normal, ci=dict(normal, depth=1)))):
            with self.assertRaises(snapshot.CheckpointError):
                ci.idle(changed)

    def test_downloads_require_authorized_bytes_and_both_denials(self):
        payload = ci.payloads(1)
        tokens = dict(reporter="allowed", outsider="unrelated")
        for fault in (None, "sibling", "leak", "anonymous", "forbidden"):
            def request(origin, token, method, path, body):
                if token == "allowed":
                    return (403 if fault == "forbidden" else 200), {}, (
                        ci.payloads(2)["trace"] if fault == "sibling" else payload["trace"])
                if token:
                    return 404, {}, payload["trace"] if fault == "leak" else b'{"message":"Not found"}'
                return (404 if fault == "anonymous" else 401), {}, b'{"message":"Credentials required"}'

            with patch.object(ci.client, "resource_exchange", side_effect=request) as transport:
                if fault is None:
                    ci.download(None, tokens, "/jobs/1/trace", payload["trace"], Counter())
                    self.assertEqual(transport.call_count, 3)
                else:
                    with self.subTest(fault=fault), self.assertRaises(snapshot.CheckpointError):
                        ci.download(None, tokens, "/jobs/1/trace", payload["trace"], Counter())

    def test_retry_refusal_requires_the_history_reason(self):
        for code, body in ((403, b"Forbidden"), (200, b"Imported CI history cannot be executed")):
            with patch.object(ci.client, "resource_exchange", return_value=(code, {}, body)):
                with self.assertRaises(snapshot.CheckpointError):
                    ci.deny_actions(None, None, "pipeline", "job", Counter())

    def test_per_file_receipts_never_hide_equal_count_swaps(self):
        for fault in (None, *ci.SWAPS):
            observed = {(i, kind): ledger.digest(ci.payloads(3-i if fault == kind else i)[kind])
                        for i in (1, 2) for kind in ci.SWAPS}
            report = ci.dispositions(self.rows, observed)
            self.assertEqual(len(report), 6)
            changed = [item["kind"] for item in report if item["disposition"] != "restored"]
            self.assertEqual(changed, [fault]*2 if fault else [])
            for text in (b"historical run", b"proof.txt", b"owner", b"reporter"):
                self.assertNotIn(text, ledger.encode(report))

    def test_one_missing_digest_or_a_switched_job_fails(self):
        observations = {(i, kind): ledger.digest(data)
                        for i in (1, 2) for kind, data in ci.payloads(i).items()}
        for digest in (None, "", "0"*63):
            changed = observations | {(1, "trace"): digest}
            with self.assertRaises(ValueError):
                ci.dispositions(self.rows, changed)
        with self.assertRaises(snapshot.CheckpointError):
            ci.dispositions(self.rows, observations | {(3, "trace"): "f"*64})

    def test_junit_totals_cannot_replace_the_actual_cases_and_build_link(self):
        cases = [dict(name="1-test"), dict(name="1-unit")]
        detail = dict(total_count=2, success_count=2, total_time=.375, error_count=0, failed_count=0,
                      skipped_count=0, test_suites=[dict(test_cases=cases, suite_error=None)])
        summary = dict(total=dict(success=2, time=.375), test_suites=[dict(build_ids=[1])])
        responses = {"run/test_report": detail, "run/test_report_summary": summary}
        ci.report(responses.__getitem__, "run", 1, 1)
        for job, case in ((2, 1), (1, 2)):
            with self.assertRaises(snapshot.CheckpointError):
                ci.report(responses.__getitem__, "run", job, case)
        detail["test_suites"][0]["suite_error"] = "invalid"
        with self.assertRaises(snapshot.CheckpointError):
            ci.report(responses.__getitem__, "run", 1, 1)

    def test_http_identity_and_parent_are_validated_in_both_job_views(self):
        path = ci.PROJECT+"/pipelines/1"
        source = self.rows[0]
        parent = dict(id=1, iid=17, project_id=42, sha=source["sha"], ref=ci.REF, status="success", source="api")
        common = dict(id=1, tag=False, ref=ci.REF, status="success", user=dict(username="owner", id=2),
                      created_at=ci.START, started_at=ci.START, finished_at=ci.END)
        job = dict(common, pipeline=parent, name="verify", runner=None, runner_manager=None,
                   tag_list=["alpha", "zeta"], stage="test")
        responses = {path: dict(common | parent, before_sha=source["before_sha"]),
                     ci.PROJECT+"/jobs/1": deepcopy(job), path+"/jobs": [deepcopy(job)]}

        def read():
            with patch.object(ci, "report"):
                return ci.check_job(responses.__getitem__, source, 1, USERS, 1)

        self.assertEqual(read(), (path, ci.PROJECT+"/jobs/1"))
        for row in (responses[ci.PROJECT+"/jobs/1"], responses[path+"/jobs"][0]):
            for key, value in (("pipeline", dict(parent, id=2)), ("user", dict(username="owner", id=11)),
                               ("status", "running"), ("tag_list", ["zeta", "alpha"]), ("runner", {"id": 2})):
                initial = row[key]
                row[key] = value
                with self.subTest(key=key), self.assertRaises(snapshot.CheckpointError):
                    read()
                row[key] = initial

    def test_action_and_download_totals_come_from_the_observed_requests(self):
        totals = Counter()
        denial = (403, {}, b"Imported CI history cannot be executed")
        with patch.object(ci.client, "resource_exchange", return_value=denial):
            ci.deny_actions(None, None, "pipeline", "job", totals)
        denied = (404, {}, b'{"message":"Not found"}')
        with patch.object(ci.client, "resource_exchange", side_effect=[(200, {}, b"artifact"), denied, denied]):
            ci.download(None, dict(reporter=1, outsider=2), "archive", b"artifact", totals)
        self.assertEqual(totals, dict(execution_denials=4, downloads=1, download_denials=2))
