"""Offline negative controls for isolated CI history capture and replay."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ce_ci_history as history


def fixture():
    archive = {"id": 14, "type": 1, "store": 1, "size": 6, "sha256": sha256(b"sample").hexdigest()}
    job = {"id": 10, "status": "success", "tag": True, "ref": history.TAG, "artifacts": [archive]}
    return {"project_id": 8, "partition_id": 100, "id": 11, "iid": 2, "tag": True, "sha": "a" * 40,
            "ref": history.TAG, "status": "success", "jobs": [job]}


class Capture(unittest.TestCase):
    def stage(self, source, directory, body=b"sample"):
        return history.stage_files(source, directory, 8, "a" * 40, 10, body, history.TRACE)

    def test_require_native_regression_before_starting_ce(self):
        summary = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 90 filtered out\n"
        with patch.object(history, "run", return_value=summary), patch("builtins.print"):
            history.baseline()
        for bad in ("", summary * 2, summary.replace("1 passed", "0 passed"), summary.replace("0 ignored", "1 ignored")):
            with patch.object(history, "run", return_value=bad), self.assertRaises(ValueError):
                history.baseline()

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

    def test_missing_or_different_blocker_is_not_a_valid_control(self):
        failed = {"passed": False, "counts": {"jobs": 1, "pipelines": 1, "artifacts": 1},
                  "blockers": {"missing_artifact": 1}, "examples": [{"reason": "missing_artifact", "source_id": 14}]}
        history.check_preflight(failed, 1, 14, 1)
        for key, value in (("passed", True), ("examples", []), ("blockers", {"wrong_source_project": 1}),
                           ("counts", {"jobs": 0})):
            with self.assertRaises(ValueError):
                history.check_preflight(failed | {key: value}, 1, 14, 1)
        accepted = failed | {"passed": True, "blockers": {}, "examples": []}
        history.check_preflight(accepted, 0, None, 1)
        with self.assertRaises(ValueError):
            history.check_preflight(accepted, 1, None, 1)

    def test_receipt_must_keep_source_ids_and_exact_counts(self):
        source = fixture()
        row = {"source_id": 11, "target_id": 11, "action": "matched", "jobs": {"10": 10}}
        report = {"pipelines": [row], "skipped_junit": 0, "skipped_metadata": 0}
        history.receipt(source, report, "matched")
        for field in ("jobs", "target_id", "source_id", "action"):
            edited = deepcopy(report)
            edited["pipelines"][0][field] = None
            with self.assertRaises(ValueError):
                history.receipt(source, edited, "matched")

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
