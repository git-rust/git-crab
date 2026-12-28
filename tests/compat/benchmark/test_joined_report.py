"""Exercise the joined HTTP and DB Swap publisher through the public CLI."""
import contextlib
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest

import joined_report
import ledger
import test_direct_b_objects
import test_direct_c_objects
import test_publication_export
import test_reproduce


class JoinedReport(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.home / "report"
        self.raw = test_direct_b_objects.fixture()
        other = test_direct_c_objects.ObjectEvidence()
        other.setUp()
        self.raw["runs"].update(other.archive["runs"])
        self.args = {"out": self.out}

    def prepare(self, mode="pass", *, history=False, serial=True):
        run, inputs = test_publication_export.fixture(self.home / "current", mode)
        self.args.update(inputs, source=run["gitcrab_sha"], binary=run["binary_sha256"])
        if history:
            _, prior = test_publication_export.fixture(self.home / "previous", "pass", previous=True)
            self.args.update({"previous_" + k: v for k, v in prior.items()})
        if serial:
            self.args.update(test_reproduce.series(run, self.home, 10, count=400,
                                                   block="C" if mode == "missing" else None))
        raw = ledger.encode(self.raw)
        path = self.home / "private.json"
        path.write_bytes(raw)
        self.args.update(swap=path, swap_receipt=ledger.digest(raw))

    def command(self, mode="write", expected=1):
        args = [mode]
        for name, value in self.args.items():
            args.extend(["--" + name.replace("_", "-"), str(value)])
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            status = joined_report.main(args)
        result = json.loads(stream.getvalue())
        self.assertEqual(status, expected, result)
        self.assertFalse(result["release"])
        self.assertEqual(result["verified"], expected != 2)
        if expected != 2:
            summary = json.loads((self.out / "summary.json").read_bytes())
            self.assertEqual(result["complete"], summary["supported_subset_current"])
            return summary
        return None

    def test_scoped_success_has_two_independent_populations(self):
        self.prepare(history=True)
        summary = self.command(expected=0)
        self.assertEqual(summary, self.command("verify", 0))
        self.assertFalse(summary["release"])
        self.assertFalse(summary["direct_verified"])
        self.assertTrue(summary["serial_budget_met"])
        self.assertTrue(summary["http"]["history"]["unchanged_scope_pass"])
        self.assertEqual(summary["swap"]["behavioral_passes"], 0)
        self.assertEqual(summary["http"]["full"]["N"], 3)
        table = (self.out / "transfer.csv").read_text().splitlines()
        replay = list(csv.DictReader((self.out / "swap/replay.csv").read_text().splitlines()))
        self.assertEqual(len(table), 3)
        for row in csv.DictReader(table):
            recorded = sum(r["leg"] == row["leg"] and r["state"] == "observed" for r in replay)
            self.assertEqual(recorded, int(row["observed"]))
            self.assertEqual(row["time_to_verified_write_ns"], "unverified")
        self.assertTrue((self.out / "http/performance.csv").is_file())
        self.assertIn(b"historical", (self.out / "http/history.csv").read_bytes())
        self.assertIn(b"unverified", (self.out / "compat_report.md").read_bytes())
        for relative, expected in summary["artifacts"].items():
            self.assertEqual(ledger.digest((self.out / relative).read_bytes()), expected)

    def test_reject_unrequested_http_revision_or_build(self):
        self.prepare(serial=False)
        for name in ("source", "binary"):
            original = self.args[name]
            self.args[name] = "7" * len(original)
            self.command(expected=2)
            self.assertFalse(self.out.exists())
            self.args[name] = original

    def test_transfer_on_another_source_is_historical(self):
        self.raw["gitcrab"] = "9" * 40
        self.prepare()
        self.assertEqual(self.command()["swap"]["status"], "historical only")
        self.assertIn(b"historical only", (self.out / "transfer.csv").read_bytes())

    def test_same_revision_different_binary_is_historical(self):
        self.raw["binary_sha256"] = "8" * 64
        self.prepare()
        self.assertFalse(self.command()["swap"]["supported_subset_current"])

    def test_refused_receiver_does_not_change_http_passes(self):
        self.raw["runs"]["B"].update(started=False, cases={}, errors=["secret@canary.invalid"])
        self.prepare()
        summary = self.command()
        self.assertTrue(summary["http"]["decisions"]["compatibility"])
        self.assertEqual(summary["swap"]["directions"]["B"]["counts"], {"blocked": 120})
        for path in self.out.rglob("*"):
            if path.is_file():
                for marker in (*test_publication_export.MARKERS, "secret@canary.invalid"):
                    self.assertNotIn(marker.encode(), path.read_bytes())

    def test_mixed_http_has_its_own_decision(self):
        self.prepare("mixed")
        summary = self.command()
        self.assertTrue(summary["swap"]["supported_subset_current"])
        self.assertFalse(summary["http"]["decisions"]["compatibility"])

    def test_missing_budget_never_passes(self):
        self.prepare(serial=False)
        self.assertIsNone(self.command()["serial_budget_met"])
        self.assertIn("not evaluated", (self.out / "compat_report.md").read_text())

    def test_blocked_series_not_omitted(self):
        self.prepare("missing")
        self.assertFalse(self.command()["serial_budget_met"])
        self.assertIn("transfer_failed", (self.out / "http/performance.csv").read_text())

    def test_reject_unpinned_or_changed_input_before_publication(self):
        self.prepare()
        for name in ("receipt", "swap_receipt", "serial_lock", "lock"):
            original = self.args[name]
            self.args[name] = "a" * 64
            self.command(expected=2)
            self.assertFalse(self.out.exists())
            self.args[name] = original

    def test_cross_check_all_files_and_reject_unexpected_extras(self):
        self.prepare()
        self.command(expected=0)
        for name in ("transfer.csv", "http/details.html", "swap/replay.csv", "summary.json"):
            path = self.out / name
            original = path.read_bytes()
            path.write_bytes(original + b"\n")
            self.command("verify", 2)
            path.write_bytes(original)
        (self.out / "private").write_bytes(b"")
        self.command("verify", 2)

    def test_refuse_output_inside_the_ledger(self):
        self.prepare(serial=False)
        self.args["out"] = self.args["ledger"] / "export"
        self.command(expected=2)
        self.assertFalse(self.args["out"].exists())

    def test_output_is_exclusive(self):
        self.prepare(serial=False)
        self.command()
        before = (self.out / "summary.json").read_bytes()
        self.command(expected=2)
        self.assertEqual((self.out / "summary.json").read_bytes(), before)

    def test_prior_receipt_is_mandatory_when_prior_bundle_present(self):
        self.prepare(history=True, serial=False)
        del self.args["previous_receipt"]
        self.command(expected=2)
        self.assertFalse(self.out.exists())

    def test_symlink_input_or_output_is_rejected(self):
        self.prepare()
        link = self.home / "link"
        link.symlink_to(self.args["swap"])
        original = self.args["swap"]
        self.args["swap"] = link
        self.command(expected=2)
        self.args["swap"] = original
        self.command(expected=0)
        dest = self.out / "swap"
        dest.rename(self.home / "old")
        dest.symlink_to(self.home / "old", target_is_directory=True)
        self.command("verify", 2)


if __name__ == "__main__":
    unittest.main()
