"""Private W07R archive state transitions. No executable, account or service."""

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import ledger
import pipelines_local
import runner_data as d
import runner_protocol
import runner_retention as r

NOW = datetime(2026, 12, 31, 23, 59, 58, tzinfo=timezone.utc)
MEDIA = {"content-type": "application/json"}


def job(label="producer", state="fresh"):
    first = label == "producer"
    payload = d.RECEIPT if first else d.SHORT
    result = dict(
        id=14 if first else 15,
        name=label,
        status="success",
        ref="main",
        pipeline=dict(id=21, sha="a" * 40),
        runner=dict(id=5),
        erased_at=None,
        artifacts=[],
        artifacts_expire_at=None,
    )
    if state == "erased":
        return dict(result, erased_at=(NOW + timedelta(seconds=6)).isoformat())
    if state != "kept":
        result["artifacts_expire_at"] = (NOW + timedelta(seconds=300 if first else 5)).isoformat()
    if state == "expired":
        return result
    meta = dict(filename="artifacts.zip", size=len(d.archive(payload)))
    result["artifacts"].append(dict(meta, file_type="archive", file_format="zip"))
    if first:
        result["artifacts"].append(
            dict(filename="job.log", size=14, file_type="trace", file_format="raw")
        )
    if state != "released":
        result["artifacts_file"] = meta
    return result


class Retention(unittest.TestCase):
    def setUp(self):
        self.lab = runner_protocol.Lab(self.http, 7, "a" * 40)
        self.lab.producer, self.lab.consumer, self.lab.pipeline, self.lab.runner = 14, 15, 21, 5
        self.now = NOW
        self.case = r.Lifecycle(self.lab, clock=lambda: self.now)
        self.calls, self.edits, self.bodies = [], {}, {}
        self.producer = self.consumer = "fresh"
        self.lab.resume = self.resume
        self.enterContext(patch.object(r.time, "sleep", side_effect=self.advance))

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        if self.now >= NOW + timedelta(seconds=5):
            self.consumer = "released"

    def resume(self, *, consumer_archive):
        self.lab.completed = consumer_archive("synthetic-value")

    def http(self, actor, method, path, body, headers):
        name = self.lab.row["selector"]
        self.calls.append(name)
        if name in self.bodies:
            return 200, {}, self.bodies[name]
        if name == "short.upload":
            self.assertEqual(headers["JOB-TOKEN"], "synthetic-value")
            self.assertEqual(body, d.multipart(d.SHORT)[0])
            return 201, {}, b""
        if name in ("short.archive", "short.file"):
            return 200, {}, d.archive(d.SHORT) if name.endswith("archive") else d.SHORT
        if name in ("keep.reporter", "erase.reporter"):
            return 403, MEDIA, b"{}"
        if name in ("keep.outsider", "erase.outsider", "keep.expired", "expiry.keep"):
            return 404, MEDIA, b"{}"
        if name == "expiry.collected":
            if self.calls.count(name) == 1:
                return 200, {}, d.archive(d.SHORT)
            self.consumer = "expired"
            return 404, MEDIA, b"{}"
        if name in ("erase.unchanged.archive", "erase.unchanged.trace"):
            return 200, {}, d.archive() if name.endswith("archive") else d.HEAD + d.TAIL
        if name.endswith(".empty"):
            return 200, {}, b""
        if name.endswith((".file", ".tree", ".archive", ".owner", ".hidden")) and method == "GET":
            return 404, MEDIA, b"{}"
        if name in ("keep.owner", "keep.repeat"):
            self.producer = "kept"
        if name == "erase.owner":
            self.producer = "erased"
        primary, other = job("producer", self.producer), job("consumer", self.consumer)
        data = (
            [primary, other]
            if path.endswith("/jobs")
            else other
            if path.endswith("/15")
            else primary
        )
        if name in self.edits:
            self.edits[name](data)
        return (201 if name == "erase.owner" else 200), MEDIA, ledger.encode(data)

    def series(self):
        self.case.resume()
        self.case.verify("initial.verify")
        self.case.verify("restart.verify")
        self.case.erase()
        self.case.verify("erase.verify", erased=True)
        self.case.verify("reopen.verify", erased=True)
        return {row["selector"]: row for row in self.lab.rows}

    def test_retention_and_erasure_across_restarts(self):
        rows = self.series()
        self.assertTrue(self.case.ready)
        self.assertEqual(pipelines_local.drift(self.lab.rows), [])
        self.assertEqual(rows["expiry.collected"]["whole_before_collection"], 1)
        self.assertEqual(rows["expiry.collected"]["first_status"], 200)
        self.assertEqual(rows["expiry.collected"]["status"], 404)
        self.assertEqual(rows["reopen.verify.empty"]["status"], 200)
        for text in (b"2026-", b"2027-", b"synthetic-value", b"receipt.txt"):
            self.assertNotIn(text, ledger.encode(self.lab.rows))

    def test_expired_collection_cannot_hide_a_different_zip(self):
        self.lab.http = lambda *_: (200, {}, d.archive())
        self.lab.ask("bad", "archive", 7, 15, status=404, collecting=True)
        self.assertIn("unexpected_pending_archive", self.lab.row["differences"])
        self.assertNotIn("sha256", self.lab.row)

    def test_collection_does_not_allow_download_after_metadata_deletion(self):
        self.edits["expiry.released"] = lambda row: row.update(artifacts=[])
        self.assertIn("deleted_archive_returned", self.series()["expiry.collected"]["differences"])

    def test_consumer_bytes_cannot_be_substituted(self):
        self.bodies["short.archive"] = d.archive()
        rows = self.series()
        self.assertIn("bytes", rows["short.archive"]["differences"])
        self.assertNotIn("sha256", rows["short.archive"])
        self.assertNotIn("keep.owner", self.calls)

    def test_empty_trace_status_must_match_body(self):
        self.bodies["reopen.verify.empty"] = d.HEAD + d.TAIL
        self.assertIn("bytes", self.series()["reopen.verify.empty"]["differences"])

    def test_collection_timeout_even_if_final_status_is_404(self):
        self.lab.http = lambda *_: (404, {}, b"")
        with patch.object(r.time, "monotonic", side_effect=[0, 40.1]):
            self.lab.ask("slow", "archive", 7, 15, status=404, collecting=True)
        self.assertIn("collection_deadline", self.lab.row["differences"])

    def test_collection_attempts_are_bounded(self):
        self.lab.http = lambda *_: (200, {}, d.archive(d.SHORT))
        self.lab.ask("forever", "archive", 7, 15, status=404, collecting=True)
        self.assertEqual(self.lab.row["whole_before_collection"], 41)
        self.assertIn("status", self.lab.row["differences"])

    def test_unexpected_expiry_blocks_all_mutations(self):
        self.edits["consumer.fresh"] = lambda row: row.update(
            artifacts_expire_at=(NOW + timedelta(days=4)).isoformat()
        )
        rows = self.series()
        self.assertIn("expiry_window", rows["consumer.fresh"]["differences"])
        self.assertNotIn("keep.owner", self.calls)
        self.assertNotIn("erase.owner", self.calls)

    def test_denial_requires_unchanged_expiry(self):
        self.edits["keep.unchanged"] = lambda row: row.update(artifacts_expire_at=None)
        self.assertIn("changed_expiry", self.series()["keep.unchanged"]["differences"])
        self.assertNotIn("keep.owner", self.calls)

    def test_missing_null_is_not_retention(self):
        self.edits["keep.owner"] = lambda row: row.pop("artifacts_expire_at")
        self.assertIn("expiry_not_cleared", self.series()["keep.owner"]["differences"])

    def test_legacy_download_metadata_disappears_after_release(self):
        self.edits["expiry.released"] = lambda row: row.update(artifacts_file={})
        self.assertIn("artifact_inventory", self.series()["expiry.released"]["differences"])

    def test_swapped_job_after_restart_cannot_authorize_erasure(self):
        self.edits["restart.verify.producer"] = lambda row: row.update(id=15)
        rows = self.series()
        self.assertIn("job_binding", rows["restart.verify.producer"]["differences"])
        self.assertNotIn("erase.owner", self.calls)
        self.assertEqual(rows["erase.owner"]["status"], "blocked")

    def test_stale_list_cannot_override_absence_in_detail(self):
        self.edits["restart.verify.inventory.pipeline_jobs"] = lambda rows: rows[1].update(
            job("consumer", "released")
        )
        self.assertIn(
            "artifact_inventory",
            self.series()["restart.verify.inventory.pipeline_jobs"]["differences"],
        )

    def test_keep_must_survive_restart(self):
        self.edits["restart.verify.producer"] = lambda row: row.update(
            artifacts_expire_at=NOW.isoformat()
        )
        self.assertIn("expiry_not_cleared", self.series()["restart.verify.producer"]["differences"])
        self.assertNotIn("erase.owner", self.calls)

    def test_erase_requires_a_fresh_aware_timestamp(self):
        self.edits["erase.owner"] = lambda row: row.update(erased_at="2027-01-01T00:00:04")
        self.assertIn("erase_window", self.series()["erase.owner"]["differences"])

    def test_erase_timestamp_must_survive_restart(self):
        self.edits["reopen.verify.producer"] = lambda row: row.update(erased_at=NOW.isoformat())
        self.assertIn("erasure_time", self.series()["reopen.verify.producer"]["differences"])

    def test_trace_or_archive_reappearing_after_restart_is_rejected(self):
        self.edits["reopen.verify.inventory.jobs"] = lambda rows: rows[0].update(
            artifacts=job()["artifacts"]
        )
        self.assertIn(
            "artifact_inventory", self.series()["reopen.verify.inventory.jobs"]["differences"]
        )

    def test_unfinished_transfer_never_reaches_retention_writes(self):
        self.lab.resume = lambda **kwargs: None
        rows = self.series()
        self.assertFalse(self.calls)
        self.assertTrue(all(row["status"] == "blocked" for row in rows.values()))


if __name__ == "__main__":
    unittest.main()
