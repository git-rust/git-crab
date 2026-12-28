"""Direct transfer report controls use one synthetic raw archive per test."""
import contextlib
import csv
import io
from pathlib import Path
import tempfile
import unittest

import ledger
import swap_report
import test_direct_b_objects
import test_direct_c_objects


class Handoffs(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.raw = test_direct_b_objects.fixture()
        c = test_direct_c_objects.ObjectEvidence()
        c.setUp()
        self.raw["runs"].update(c.archive["runs"])
        self.source = self.raw["gitcrab"]
        self.binary = self.raw["binary_sha256"]
        self.out = self.home / "report"
        self.path = self.home / "results.json"

    def produce(self, **overrides):
        raw = ledger.encode(self.raw)
        opts = dict(raw=raw, receipt=ledger.digest(raw), source=self.source, binary=self.binary,
                    requested_source=self.source, requested_binary=self.binary)
        return swap_report.render(**(opts | overrides))

    def test_complete_records_remain_unverified(self):
        files = self.produce()
        info = ledger.decode(files["summary.json"])
        self.assertIs(info["supported_subset_current"], True)
        self.assertIs(info["direct_verified"], False)
        self.assertIs(info["release"], False)
        self.assertEqual(info["behavioral_passes"], 0)
        rows = list(csv.DictReader(files["replay.csv"].decode().splitlines()))
        self.assertEqual(len(files["seeds.csv"].splitlines()), 261)
        self.assertEqual(len(rows), 240)
        self.assertEqual(len({(r["leg"], r["selector"]) for r in rows}), 240)
        self.assertEqual(len(files["objects.csv"].splitlines()), 17)
        self.assertEqual(files, self.produce())

    def test_revision_and_binary_drift_are_historical(self):
        for drift in (dict(requested_source="7"*40), dict(requested_binary="3"*64)):
            with self.subTest(drift=drift):
                files = self.produce(**drift)
                self.assertIs(ledger.decode(files["summary.json"])["supported_subset_current"], False)
                for name in ("compat_report.md", "replay.csv", "objects.csv"):
                    self.assertIn(b"historical only", files[name])

    def test_reject_substituted_receipt_binary_and_image(self):
        for drift in (dict(receipt="7"*64), dict(source="7"*40), dict(binary="7"*64)):
            with self.assertRaises(ValueError):
                self.produce(**drift)
        self.raw["image"] = "unreviewed"
        with self.assertRaises(ValueError):
            self.produce()

    def test_separate_boot_failures_hide_raw_messages(self):
        b, c = self.raw["runs"]["B"], self.raw["runs"]["C"]
        b.update(started=False, cases={}, errors=["canary@example.org"])
        c.update(started=False, cases={}, http=502, errors=["PG::UndefinedTable", "canary@example.org"])
        c["probes"]["read"] = ["PG::UndefinedColumn", "SQLSTATE 42703", "canary@example.org"]
        files = self.produce()
        info = ledger.decode(files["summary.json"])
        for leg in ("B", "C"):
            self.assertEqual(info["directions"][leg]["counts"], {"blocked": 120})
        self.assertIn(b"PG::UndefinedColumn", files["compat_report.md"])
        self.assertIn(b"42703", files["compat_report.md"])
        self.assertIn(b"rust_started", files["compat_report.md"])
        self.assertFalse(any(b"canary" in content for content in files.values()))

    def test_contradictory_c_origin_blocks_replay_and_objects_only_in_c(self):
        seed, replay = self.raw["runs"]["rust"], self.raw["runs"]["C"]
        for source, target, reason in (("ce", "C", "seed_identity"), ("rust", "B", "receiver_identity"),
                                       ("rust", "converted_reverse", "receiver_identity")):
            with self.subTest(source=source, target=target):
                seed["target"], replay["target"] = source, target
                files = self.produce()
                info = ledger.decode(files["summary.json"])
                self.assertIs(info["supported_subset_current"], False)
                self.assertEqual(info["directions"]["C"]["receiver_gate"], reason)
                self.assertIn(reason.encode(), files["compat_report.md"])
                self.assertEqual(info["directions"]["B"]["counts"], {"observed": 120})
                self.assertEqual(info["directions"]["C"]["counts"], {"blocked": 120})
                seed_state = "blocked" if reason == "seed_identity" else "observed"
                self.assertEqual(info["directions"]["C"]["seed_counts"], {seed_state: 130})
                for name, state, total in (("seeds.csv", seed_state, 130), ("replay.csv", "blocked", 120)):
                    rows = csv.DictReader(files[name].decode().splitlines())
                    self.assertEqual([r["state"] for r in rows if r["leg"] == "C"], [state]*total)
                records = list(csv.DictReader(files["objects.csv"].decode().splitlines()))
                self.assertEqual([(r["seed"], r["receiver"], r["reason"]) for r in records if r["leg"] == "C"],
                                 [(seed_state, "blocked", reason)]*8)

    def test_missing_direction_never_borrows_a_sibling(self):
        del self.raw["runs"]["B"]
        info = ledger.decode(self.produce()["summary.json"])
        self.assertEqual(info["directions"]["B"]["counts"], {"blocked": 120})
        self.assertEqual(info["directions"]["C"]["counts"], {"observed": 120})
        self.assertIs(info["supported_subset_current"], False)

    def test_same_revision_object_drift_stays_visible(self):
        self.raw["runs"]["C"]["cases"]["issues.page.2"]["body"][0]["title"] = "canary"
        files = self.produce()
        self.assertIn(b"difference", files["objects.csv"])
        self.assertIs(ledger.decode(files["summary.json"])["supported_subset_current"], False)
        self.assertNotIn(b"canary", files["objects.csv"])

    def test_bad_reference_schema_cannot_be_a_candidate_difference(self):
        self.raw["runs"]["ce"]["cases"]["mr.read"]["schema_errors"] = ["canary"]
        files = self.produce()
        self.assertIn(b"Seed exceptions for B", files["compat_report.md"])
        self.assertIn(b"B,mr.read,failed", files["seeds.csv"])
        self.assertFalse(any(b"canary" in content for content in files.values()))
        self.assertEqual(ledger.decode(files["summary.json"])["directions"]["B"]["counts"], {"blocked": 120})

    def test_verify_recomputes_all_outputs(self):
        self.path.write_bytes(ledger.encode(self.raw))
        args = ["--results", str(self.path), "--out", str(self.out),
                "--receipt", ledger.digest(self.path.read_bytes()), "--source", self.source,
                "--binary", self.binary, "--requested-source", self.source, "--requested-binary", self.binary]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(swap_report.main(["write", *args]), 0)
            self.assertEqual(swap_report.main(["write", *args]), 2)
            self.assertEqual(swap_report.main(["verify", *args]), 0)
            for path in self.out.iterdir():
                data = path.read_bytes()
                path.write_bytes(data + b" ")
                self.assertEqual(swap_report.main(["verify", *args]), 2)
                path.write_bytes(data)


if __name__ == "__main__":
    unittest.main()
