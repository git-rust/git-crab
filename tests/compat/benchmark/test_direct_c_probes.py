"""Offline D04 producer and receiver controls, including replay when B cannot start."""

import contextlib
import csv
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import direct_b_objects
import direct_c
import direct_c_objects
import ledger
import swap_report
import test_direct_b_objects
import test_direct_c
import test_direct_c_objects

# direct_c registers the DB Swap package.
import bench  # noqa: E402


COMPLETE = b"PROBE read completed\nPROBE write completed\n"
PATH_ERROR = (b"PROBE read ActiveRecord::StatementInvalid PG::UndefinedColumn "
              b"SQLSTATE 42703 column projects.path does not exist canary\n")
AUTHOR_ERROR = (b"PROBE write ActiveModel::UnknownAttributeError NilClass "
                b"unknown attribute 'author_id' for SwapIssue canary\n")
SETTINGS_ERROR = (b'PG::UndefinedTable: relation "application_settings" does not exist\n'
                  b'SQLSTATE 42P01\ncanary@example.invalid')


def extract(data, module=direct_c):
    raw = ledger.encode(data)
    return module.extract(raw, ledger.digest(raw), test_direct_c.REVISION)


def fixture():
    source = test_direct_c.RailsEvidence()
    source.setUp()
    source.raw["runs"]["rust"]["target"] = "rust"
    source.c["target"] = "C"
    test_direct_c_objects.populate(source.raw["runs"]["rust"]["cases"], False)
    test_direct_c_objects.populate(source.c["cases"], True)
    return source.raw


class ProbeControls(unittest.TestCase):
    def setUp(self):
        self.data = fixture()
        self.c = self.data["runs"]["C"]

    def blocked(self, report, stage):
        self.assertEqual(report["first_failed_requirement"], stage)
        self.assertFalse(report["supported_evidence_complete"])
        self.assertEqual(report["selectors"], dict.fromkeys(direct_c.EXPECTED["replay"], "blocked"))
        self.assertEqual(report["counts"], {"blocked": 120})
        self.assertFalse(report["stages"]["replay"])
        self.assertFalse(any(report["application_readback"].values()))
        self.assertFalse(report["phase_c_verified"])
        self.assertEqual(report["behavioral_passes"], 0)
        self.assertEqual(report["component_votes"], 0)
        self.assertNotIn("canary", json.dumps(report))

    def test_strict_probes_gate_every_otherwise_matching_selector(self):
        ok = ["transaction completed"]
        for pair, stage in (
            (None, "read_probe"), ({"read": ok}, "write_probe"), ({"write": ok}, "read_probe"),
            (dict(read=ok, write=["probe error"]), "write_probe"),
            (dict(read=ok, write=ok+ok), "write_probe"),
            (dict(read=["SQLSTATE 42703"], write=ok), "read_probe"),
            (dict(read=ok, write=ok, canary=ok), "probe_pair"),
        ):
            with self.subTest(stage=stage, pair=pair):
                self.c.pop("probes", None)
                if pair is not None:
                    self.c["probes"] = pair
                report = extract(self.data)
                self.blocked(report, stage)
                self.assertTrue(report["stages"]["rails_ready"])
                self.assertEqual(report["recorded_selectors"], dict.fromkeys(direct_c.EXPECTED["replay"], "observed"))
                objects = extract(self.data, direct_c_objects)
                self.assertEqual(objects["receiver_gate"], stage)
                self.assertEqual(objects["object_states"], {"blocked": 8})
                self.assertEqual(objects["replay_selectors"], {"blocked": 120})

    def test_every_seed_and_replay_selector_is_individually_required(self):
        for label, phase, count in (("rust", "seed", 130), ("C", "replay", 120)):
            cases = self.data["runs"][label]["cases"]
            self.assertEqual(len(cases), count)
            for name in direct_c.EXPECTED[phase]:
                with self.subTest(phase=phase, name=name):
                    removed = cases.pop(name)
                    report = extract(self.data)
                    cases[name] = removed
                    self.assertFalse(report["supported_evidence_complete"])
                    states = report["seed_selectors" if label == "rust" else "selectors"]
                    self.assertEqual(states, dict.fromkeys(direct_c.EXPECTED[phase], "observed") | {name: "missing"})
                    if phase == "replay":
                        self.assertEqual(report["first_failed_requirement"], "replay")
                    elif name == "perf.success":
                        self.assertEqual(report["first_failed_requirement"], "complete_seed")
                    else:
                        self.assertEqual(report["first_failed_requirement"], "rust_seed_workload")
                        self.assertEqual(report["counts"], {"blocked": 120})

    def test_blocked_records_preserve_failures_and_missing_attempts_without_credit(self):
        cases = self.c["cases"]
        del cases["issues.read"]
        cases["issues.next"] = dict(kind="skip", reason="canary")
        cases["git.http.fetch_replay"]["ok"] = False
        cases["projects.read"]["status"] = 302
        self.c["metrics"]["failures"] = 1
        self.c["probes"]["write"] = ["probe error"]
        report = extract(self.data)
        self.blocked(report, "write_probe")
        expected = dict.fromkeys(direct_c.EXPECTED["replay"], "observed")
        expected.update({"issues.read": "missing", "issues.next": "skipped", "git.http.fetch_replay": "failed",
                         "projects.read": "invalid", "perf.success": "invalid"})
        self.assertEqual(report["recorded_selectors"], expected)

    def test_rolled_back_application_change_cannot_hide_behind_probe_success(self):
        # A 201 envelope remains, but the new issue is absent on the third page.
        self.c["cases"]["issues.page.3"]["body"] = []
        report = extract(self.data)
        self.assertEqual(report["write_probe"]["state"], "update_rolled_back")
        self.assertEqual(report["counts"], {"observed": 120})
        self.assertEqual(report["first_failed_requirement"], "application_readback")
        self.assertFalse(report["application_readback"]["new_issue"])
        self.assertFalse(report["supported_evidence_complete"])
        self.assertIn("committed_database_transaction", report["unproven"])

    def test_missing_c_cannot_borrow_b_and_failed_c_does_not_invalidate_b(self):
        self.data["runs"].update(test_direct_b_objects.fixture()["runs"])
        b = extract(self.data, direct_b_objects)
        self.assertTrue(b["supported_evidence_complete"])
        self.c["probes"]["write"] = ["canary"]
        self.blocked(extract(self.data), "write_probe")
        self.assertTrue(extract(self.data, direct_b_objects)["supported_evidence_complete"])
        raw = ledger.encode(self.data)
        sha, binary = self.data["gitcrab"], self.data["binary_sha256"]
        files = swap_report.render(raw, ledger.digest(raw), sha, binary, sha, binary)
        rows = list(csv.DictReader(files["replay.csv"].decode().splitlines()))
        for leg, state in (("B", "observed"), ("C", "blocked")):
            self.assertEqual([(r["selector"], r["state"]) for r in rows if r["leg"] == leg],
                             [(name, state) for name in direct_c.EXPECTED["replay"]])
        self.assertFalse(any(b"canary" in content for content in files.values()))
        del self.data["runs"]["C"]
        self.blocked(extract(self.data), "copy")
        self.data["runs"]["C"] = self.data["runs"]["B"]
        self.blocked(extract(self.data), "copy")

    def test_fixed_schema_type_and_decoder_signatures_never_echo_values(self):
        self.c["errors"] = bench.exchange.signatures(
            'ActiveRecord::SchemaCache PG::DatatypeMismatch PG::IndeterminateDatatype '
            'ActiveRecord::SerializationTypeMismatch invalid input syntax for type uuid: "canary" '
            'deserialization error on canary PG::canary SQLSTATE 42804')
        report = extract(self.data)
        self.assertEqual(report["first_failed_requirement"], "receiver_errors_clear")
        self.assertEqual(report["diagnostics"]["sqlstates"], ["42804"])
        self.assertEqual(report["diagnostics"]["classes"],
                         ["ActiveRecord::SchemaCache", "ActiveRecord::SerializationTypeMismatch",
                          "PG::DatatypeMismatch", "PG::IndeterminateDatatype"])
        self.assertEqual(report["diagnostics"]["signals"], ["deserialization", "invalid_type_input"])
        self.assertNotIn("canary", json.dumps(report))

    def exercise(self, probes, *, http=200, logs=b"", b_credentials=True):
        """Use bench.run, run_c, active_record and signatures with all service I/O replaced."""
        data = fixture()
        runs = data["runs"]
        replay = runs.pop("C")
        runs.update(ce=bench.record("seed"), B=bench.record("replay"), C=dict(bench.record("replay"), target="C"))
        ce = Mock(url="fixture", ssh=0)
        events = []

        def command(*args, **kwargs):
            events.append("probes")
            return probes

        def restart(*args):
            events.append("restart")
            return http

        ce.cmd.side_effect = command

        def traffic(target, *_):
            if target is runs["C"]:
                events.append("traffic")
                for key in ("cases", "metrics", "latency_ms"):
                    target[key] = replay[key]

        def unavailable(*_):
            events.append("B")
            raise RuntimeError("unavailable")

        def copy(*_):
            events.append("C")
            return replay["witness"]

        with (contextlib.redirect_stdout(io.StringIO()), patch.object(bench, "save"),
              patch.object(bench.client, "token_set", return_value={"origin": "ce"} if b_credentials else None),
              patch.object(bench.runtime_probe, "separate", return_value="2"*64),
              patch.object(bench.smoke, "cluster", return_value=contextlib.nullcontext("fixture")),
              patch.object(bench.smoke, "run", return_value=Mock(stdout=b"fixture")),
              patch.object(bench, "rust_run", return_value={"origin": "rust"}),
              patch.object(bench, "puma"), patch.object(bench, "exercise", side_effect=traffic),
              patch.object(bench.exchange, "fence"), patch.object(bench, "run_b", side_effect=unavailable),
              patch.object(bench.exchange, "copy_rust", side_effect=copy),
              patch.object(bench.exchange, "log_offsets", return_value={}),
              patch.object(bench.exchange, "restart_ce", side_effect=restart),
              patch.object(bench.exchange, "rails_tail", return_value=logs)):
            bench.run(ce, None, "fixture", 4, data)
        self.assertTrue(runs["B"]["errors"])
        expected = (["B"] if b_credentials else []) + ["C", "probes", "restart"]
        self.assertEqual(events, expected + (["traffic"] if http == 200 else []))
        ce.cmd.assert_called_once()
        self.assertEqual(ce.cmd.call_args.kwargs["stdin"], bench.exchange.PROBES.encode())
        return extract(data)

    def test_fenced_c_repeats_without_b_credentials_or_after_b_failure(self):
        expected = extract(self.data)
        for credentials in (True, False):
            with self.subTest(credentials=credentials):
                report = self.exercise(COMPLETE, b_credentials=credentials)
                self.assertTrue(report["supported_evidence_complete"])
                self.assertFalse(report["phase_c_verified"])
                self.assertEqual(report["behavioral_passes"], 0)
                self.assertEqual(report["component_votes"], 0)
                self.assertEqual(report, expected | {"input_sha256": report["input_sha256"]})

    def test_missing_application_settings_is_a_startup_failure_after_good_probes(self):
        report = self.exercise(COMPLETE, http=502, logs=SETTINGS_ERROR)
        self.blocked(report, "rails_ready")
        self.assertEqual(report["diagnostics"]["objects"], ["application_settings"])
        self.assertEqual(report["diagnostics"]["classes"], ["PG::UndefinedTable"])
        self.assertEqual(report["diagnostics"]["sqlstates"], ["42P01"])
        self.assertTrue(report["stages"]["probe_pair"])
        self.assertEqual(set(report["recorded_selectors"].values()), {"missing"})

    def test_path_and_author_fail_independently_and_before_unready_rails(self):
        read = self.exercise(PATH_ERROR + b"PROBE write completed\n")
        self.blocked(read, "read_probe")
        self.assertEqual(read["read_probe"]["diagnostics"]["objects"], ["projects.path"])
        self.assertEqual(read["read_probe"]["diagnostics"]["sqlstates"], ["42703"])
        self.assertEqual(read["write_probe"]["state"], "update_rolled_back")
        write = self.exercise(b"PROBE read completed\n" + AUTHOR_ERROR)
        self.blocked(write, "write_probe")
        self.assertEqual(write["read_probe"]["state"], "read_completed")
        self.assertEqual(write["write_probe"]["diagnostics"]["objects"], ["issues.author_id"])
        both = self.exercise(PATH_ERROR + AUTHOR_ERROR, http=502, logs=SETTINGS_ERROR)
        self.blocked(both, "read_probe")
        self.assertEqual(both["read_probe"], read["read_probe"])
        self.assertEqual(both["write_probe"], write["write_probe"])
        self.assertEqual(both["diagnostics"]["objects"], ["application_settings"])

    def test_rollback_confirmation_and_exact_pair_are_required_in_producer(self):
        for output, stage in ((b"PROBE read completed\nPROBE write RuntimeError rollback failed\n", "write_probe"),
                              (b"PROBE read completed\n", "read_probe"), (COMPLETE + COMPLETE, "read_probe")):
            with self.subTest(stage=stage):
                self.blocked(self.exercise(output), stage)

    def test_cli_separates_success_failed_probe_and_invalid_receipt(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "results.json"
            base = [sys.executable, "-B", str(Path(direct_c.__file__)), str(path),
                    "--candidate", test_direct_c.REVISION, "--sha256"]
            for status in (0, 1, 2):
                if status:
                    self.c["probes"]["write"] = ["canary"]
                raw = ledger.encode(self.data)
                path.write_bytes(raw)
                pin = ("471ce8138cdfcf71e0f171d5a16f6f6e674039733c4cdc0e1e3e8678d27cc031",
                       "986879ce8ed1f509470d92e8dc7c6b85a68111b55ed6513a99936d178d73648e",
                       "f"*64)[status]
                result = subprocess.run([*base, pin], capture_output=True, check=False, timeout=15)
                self.assertEqual(result.returncode, status)
                self.assertNotIn(b"canary", result.stderr + result.stdout)
                if status == 1:
                    self.blocked(ledger.decode(result.stdout), "write_probe")
                elif status == 2:
                    self.assertEqual(result.stdout, b"")
                else:
                    self.assertEqual(ledger.decode(result.stdout)["counts"], {"observed": 120})


if __name__ == "__main__":
    unittest.main()
