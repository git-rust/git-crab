"""D05. Reject inconsistent retained preflight and synthetic checkpoint evidence."""
from contextlib import redirect_stdout
import copy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import conversion
import conversion_readiness as readiness
import ledger
import schema


class Readiness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        versions = [int(p.name.split("_")[0]) for p in (schema.ROOT / "migrations").glob("*.sql")]
        cls.versions = sorted(v for v in versions if v <= 383)
        cls.baselines = readiness.projections(cls.versions)

    def setUp(self):
        history = dict(last=383, rows=332, valid=True, supported_prefix=True, errors=[])
        driver = "b"*40
        inputs = dict(candidate="a"*40, binary_sha256="1"*64, ce=schema.CE,
                      migrations_tree="2"*40, structure_sha256=schema.STRUCTURE, version="19.6.2")
        d02 = dict(driver=driver, history=history, comparison_sha256="3"*64, migrations_sha256="4"*64)
        first = dict(version=321, source="migrations/0321_project_daily_fetches.sql",
                     created_tables=["project_daily_fetches"])
        boundaries = [dict(version=313, source_present=False, version_allowed=False, prefix=None)]
        self.source = dict(inputs=inputs, d02=d02, first=first, boundaries=boundaries,
                           versions=self.versions, postgres="170012", source_max=conversion.MARKER, candidate_schema=False,
                           native_driver="5"*64, controls_driver="6"*64)
        common = dict(driver=driver, gates=conversion.GATES, execution=dict.fromkeys(conversion.PHASES, "not_run"))
        contents = dict(nonreplayable=[], fixture_counts=dict(accounts=1, projects=0, wiki_edits=0, wiki_commits=0),
                        fixture_mismatches=list(conversion.COUNTS), beyond_supported={"project_daily_fetches": 0},
                        complete_shape="not_checked", wiki_identity="not_checked")
        native = dict(contents=contents, history=history, postgres="170012")
        forward = dict(importer_preflight=True, installed_marker="unknown", checkpoint="not_checked",
                       source_max=conversion.MARKER, expected_max=conversion.MARKER)
        reverse = dict(candidate_schema=False, first_beyond_supported=first, source_boundaries=boundaries,
                       source_end=383, checkpoint="not_checked")
        self.pre = copy.deepcopy(dict(common, kind="e8_preflight", inputs=inputs, implementation_sha256="5"*64,
                                      fresh_native=native, d02=d02, forward=forward, reverse=reverse,
                                      failures=["reverse_schema"], paired_prerequisites="blocked"))
        self.controls = copy.deepcopy(dict(
            common, kind="e8_checkpoint_predicates", implementation_sha256="6"*64,
            synthetic=True, binary="not_run", ce_target=schema.CE, postgres="170012",
            forward_marker=conversion.MARKER, controls_match=True, candidate=inputs["candidate"],
            candidate_schema=False, first_unsupported=first, boundaries=boundaries, source_end=383,
            installed_history="not_examined", checkpoint_eligibility="unverified", behavioral_passes=0,
            forward=self.baselines[0], reverse=self.baselines[1]))

    def evaluate(self):
        return readiness.assess(self.source, self.pre, self.controls)

    def reject(self, changes):
        for obj, key, value in changes:
            with self.subTest(key=key):
                original = obj[key]
                obj[key] = value
                with self.assertRaises(ValueError):
                    self.evaluate()
                obj[key] = original

    def test_refusal_retains_separate_forward_status(self):
        result = self.evaluate()
        self.assertEqual(result["forward"]["status"], "needs_checkpoint")
        self.assertEqual(result["forward"]["source_max"], conversion.MARKER)
        self.assertIs(result["forward"]["importer_preflight"], True)
        self.assertEqual(result["reverse"]["history"]["rows"], 332)
        self.assertEqual(result["reverse"]["fixture_counts"]["projects"], 0)
        self.assertEqual(result["reverse"]["blockers"], ["reverse_schema"])
        self.assertEqual(result["reverse"]["first_unsupported"]["version"], 321)
        self.assertEqual(result["reverse"]["fixture_mismatches"], list(conversion.COUNTS))
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(result["execution"], dict.fromkeys(conversion.PHASES, "not_run"))

    def test_independent_failures_survive_paired_refusal(self):
        self.pre["forward"]["importer_preflight"] = False
        self.pre["fresh_native"]["contents"]["nonreplayable"] = [
            dict(version=315, table="ci_pipelines", column="name")]
        self.pre["failures"].extend(["importer_cli", "native_contents"])
        result = self.evaluate()
        self.assertEqual(result["forward"]["blockers"], ["importer_cli"])
        self.assertEqual(result["reverse"]["blockers"], ["reverse_schema", "native_contents"])

    def test_gap_and_checksum_refusals_are_not_interchangeable(self):
        checksum, gap = self.controls["reverse"][-2:]
        self.assertEqual(checksum["history"]["errors"][0]["problem"], "checksum")
        self.assertEqual(gap["history"]["rows"], 290)
        checksum["history"], gap["history"] = gap["history"], checksum["history"]
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_reject_duplicate_missing_or_misclassified_controls(self):
        rows = self.controls["reverse"]
        self.assertEqual(len(rows), 10)
        self.reject([(self.controls, "reverse", rows[:-1]), (self.controls, "reverse", rows[:-1]+rows[:1]),
                     (rows[2], "gate", "unsupported"), (rows[4]["history"], "last", 382),
                     (rows[6], "nonreplayable", []), (rows[7], "nonreplayable", rows[6]["nonreplayable"]),
                     (rows[3]["beyond_supported"], "project_daily_fetches", 1),
                     (rows[0]["fixture_counts"], "accounts", 1)])

    def test_independent_marker_and_profile_controls(self):
        marker, links = self.controls["forward"][1:]
        self.reject([(marker, "marker_matches", True), (marker, "profile_matches", False),
                     (links, "profile_matches", True), (links, "marker_matches", 1)])

    def test_no_historical_control_or_wrong_binary(self):
        self.reject([(self.controls, "driver", "a"*40), (self.controls, "candidate", "0"*40),
                     (self.controls, "implementation_sha256", "0"*64), (self.controls, "postgres", "170010"),
                     (self.pre["inputs"], "binary_sha256", "0"*64), (self.pre["d02"], "driver", "c"*40),
                     (self.pre["d02"], "migrations_sha256", "0"*64)])

    def test_matching_reports_cannot_override_d02_server_version(self):
        self.pre["fresh_native"]["postgres"] = self.controls["postgres"] = "170010"
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_version_counts_follow_files_including_source_gaps(self):
        baseline = self.controls["reverse"][:5]
        self.assertEqual([(r["version"], r["history"]["rows"]) for r in baseline],
                         [(311, 285), (315, 286), (320, 291), (321, 292), (383, 332)])
        self.assertEqual([r["gate"] for r in baseline], ["accepted"]*3 + ["unsupported"]*2)

    def test_native_data_cannot_be_promoted_or_concealed(self):
        native = self.pre["fresh_native"]
        data = native["contents"]
        self.reject([(self.pre, "fresh_native", None), (native, "history", dict(native["history"], rows=331)),
                     (data["fixture_counts"], "accounts", True), (data["fixture_counts"], "projects", -1),
                     (data["beyond_supported"], "project_daily_fetches", False),
                     (data, "fixture_mismatches", []), (data, "complete_shape", "verified"),
                     (data, "nonreplayable", [dict(version=315, table="other", column="name")])])

    def test_derived_status_and_e8_gate_must_agree(self):
        self.reject([(self.pre["reverse"], "candidate_schema", True), (self.pre, "failures", []),
                     (self.pre, "paired_prerequisites", "needs_checkpoint"),
                     (self.controls["boundaries"][0], "version_allowed", True),
                     (self.controls["first_unsupported"], "created_tables", []),
                     (self.pre["forward"], "importer_preflight", 1),
                     (self.pre["forward"], "installed_marker", conversion.MARKER)])

    def test_no_direct_or_converted_credit(self):
        self.reject([(self.controls, "behavioral_passes", False), (self.controls, "synthetic", False),
                     (self.controls, "checkpoint_eligibility", "verified"),
                     (self.controls["execution"], "converted_round_b", "pass"),
                     (self.pre["execution"], "direct_b", "refused")])

    def test_matching_receipts_still_reject_private_bad_data_without_echoing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = []
            self.controls["reverse"][-2]["history"]["errors"][0]["problem"] = "private-input"
            for name, payload in (("preflight", self.pre), ("controls", self.controls)):
                path = Path(directory) / name
                raw = ledger.encode(payload)
                path.write_bytes(raw)
                reports.extend(["--"+name, str(path), "--"+name+"-sha256", ledger.digest(raw)])
            argv = ["readiness", "--ce-source", directory, "--d02", directory, "--receipt", "a"*64,
                    "--candidate", "b"*40, "--binary-sha256", "c"*64, *reports]
            output = io.StringIO()
            with (patch("sys.argv", argv), patch.object(readiness, "reference", return_value=self.source),
                  redirect_stdout(output)):
                status = readiness.main()
            self.assertEqual(status, 2)
            self.assertEqual(ledger.decode(output.getvalue()),
                             dict(kind="conversion_readiness", error="inconclusive_input"))

    def test_receipt_is_independent_and_json_is_unambiguous(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report"
            raw = b'{"ok":true}'
            path.write_bytes(raw)
            self.assertEqual(readiness.load(path, ledger.digest(raw)), {"ok": True})
            path.write_bytes(b'{"ok":true,"ok":true}')
            for digest in (ledger.digest(raw), ledger.digest(path.read_bytes())):
                with self.assertRaises(ValueError):
                    readiness.load(path, digest)


if __name__ == "__main__":
    unittest.main()
