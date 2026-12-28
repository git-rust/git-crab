"""Offline Runner protocol controls. No executable, socket or live account required."""

from io import BytesIO
import unittest
from zipfile import ZipFile

import inventory
import ledger
import runner_data as d
import runner_protocol as p


class TestRunner(unittest.TestCase):
    def test_registered(self):
        base, _ = inventory.catalogs({})
        self.assertLessEqual(set(d.ROUTES.values()), set(base["rest"]))
        self.assertEqual(len(set(d.ROUTES.values())), len(d.ROUTES))

    def test_synthetic_target(self):
        self.assertEqual(d.target("file", 7, 1), "/api/v4/projects/7/jobs/1/artifacts/receipt.txt")
        for args in ((True,), (-2,), ("abc",), (2, 3)):
            with self.assertRaises(ValueError):
                d.target("detail", *args)

    def test_archive_uses_exact_fixture(self):
        self.assertEqual(d.archive(), d.archive())
        with ZipFile(BytesIO(d.archive())) as z:
            self.assertEqual(z.namelist(), ["receipt.txt"])
            self.assertEqual(z.read("receipt.txt"), d.RECEIPT)
        body, media = d.multipart()
        self.assertIn(d.archive(), body)
        self.assertIn(b'filename="artifacts.zip"', body)
        self.assertIn("boundary=", media)

    def test_running_claim_has_exact_binding(self):
        claim = dict(
            id=14,
            token="PRIVATE",
            job_info=dict(name="producer", pipeline_id=21, project_id=7),
            git_info=dict(sha="a" * 40, ref="main"),
            dependencies=[],
        )

        def check(row):
            return d.assigned(row, 7, 21, "a" * 40, 14, "producer")

        self.assertTrue(check(claim))
        for bad in (
            dict(id=True),
            dict(token=""),
            dict(git_info={}),
            dict(job_info=dict(claim["job_info"], pipeline_id=22)),
        ):
            self.assertFalse(check(dict(claim, **bad)))

    def test_dependency_links(self):
        dep = dict(
            id=14,
            token="PRIVATE",
            artifacts_file=dict(filename="artifacts.zip", size=len(d.archive())),
        )
        self.assertTrue(d.dependency([dep], 14, "PRIVATE"))
        for bad in (
            [],
            [dep, dep],
            [dict(dep, id=2)],
            [dict(dep, token="other")],
            [dict(dep, artifacts_file={})],
        ):
            self.assertFalse(d.dependency(bad, 14, "PRIVATE"))

    def test_trace_ack(self):
        h = {"range": "0-10", "job-status": "running", "x-gitlab-trace-update-interval": "3"}
        self.assertTrue(d.ack(h, 10))
        for key in h:
            self.assertFalse(d.ack(h | {key: None}, 10))
        self.assertFalse(d.ack(h, 11))

    def test_ledger_is_sanitized(self):
        lab = p.Lab(lambda *_: (500, {}, b"PRIVATE"), 7, "a" * 40)
        self.assertIsNone(lab.ask("read", "jobs", 7))
        self.assertNotIn(b"PRIVATE", ledger.encode(lab.rows))
        self.assertEqual(lab.rows[0]["differences"], ["status"])
        with self.assertRaises(ValueError):
            lab.ask("read", "jobs", 7)

    def test_blocked_dependency_never_posts(self):
        lab = p.Lab(lambda *_: self.fail("unavailable dependency reached HTTP"), 7, "a" * 40)
        self.assertIsNone(lab.ask("blocked", "detail", None))
        self.assertEqual(lab.rows[0]["status"], "blocked")

    def test_false_success_rejected(self):
        for result in (b"", d.archive()[:-1], d.archive() + b"X"):
            lab = p.Lab(lambda *_: (200, {}, result), 7, "a" * 40)
            lab.download("receipt", "archive", 7, 14, expected=d.archive())
            self.assertIn("bytes", lab.rows[0]["differences"])
            self.assertNotIn(b"receipt.txt", ledger.encode(lab.rows))

    def test_duplicate_jobs_cannot_pass(self):
        item = dict(id=14, name="producer", status="success", runner={"id": 5})

        def reply(_role, _method, path, _data, _headers):
            if path.endswith("/jobs"):
                return 200, {"content-type": "application/json"}, ledger.encode([item, item])
            return 500, {}, b""

        lab = p.Lab(reply, 7, "a" * 40)
        lab.completed = True
        lab.producer, lab.consumer, lab.pipeline, lab.runner = 14, 15, 21, 5
        lab.verify("stage")
        mismatches = [row for row in lab.rows if "unique-jobs" in row["differences"]]
        self.assertEqual(len(mismatches), 2)

    def test_full_archive_is_not_a_range(self):
        lab = p.Lab(lambda *_: (200, {}, d.archive()), 7, "a" * 40)
        self.assertFalse(
            lab.download("range", "archive", 7, 14, expected=d.archive()[2:9], status=206)
        )
        self.assertEqual(lab.rows[0]["range_result"], "whole-archive")
        self.assertEqual(lab.rows[0]["differences"], ["status"])

    def test_failure_blocks_readback(self):
        lab = p.Lab(lambda *_: self.fail("unavailable dependency reached HTTP"), 7, "a" * 40)
        lab.resume()
        lab.verify("stage")
        self.assertEqual([row["status"] for row in lab.rows], ["blocked", "blocked"])

    def test_opaque_claim_never_recorded(self):
        data = ledger.encode(dict(id=9, token="PRIVATE", steps=[dict(script=["PRIVATE"])]))
        lab = p.Lab(lambda *_: (201, {"content-type": "application/json"}, data), 7, "a" * 40)
        lab.ask("receipt", "poll", status=201, data={"token": "PRIVATE"})
        self.assertNotIn(b"PRIVATE", ledger.encode(lab.rows))


if __name__ == "__main__":
    unittest.main()
