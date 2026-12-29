"""Exercise the joined D02/D03 publisher with retained startup evidence."""
import csv
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import direct_b
import ledger
import schema
import schema_receiver
import test_joined_report
import test_reproduce
import test_schema_receiver


class JoinedStartup(unittest.TestCase):
    def setUp(self):
        self.bundle = test_joined_report.JoinedReport()
        self.bundle.setUp()
        self.addCleanup(self.bundle.doCleanups)
        self.bundle.prepare(serial=False)
        self.args = self.bundle.args
        self.out = self.bundle.out
        self.d02 = self.bundle.home / "d02"
        self.d02.mkdir()
        self.d03 = self.bundle.home / "d03.json"
        self.ce = self.bundle.home / "source"
        self.ce.mkdir()
        fixture = test_schema_receiver.Receiver()
        fixture.setUp()
        self.report = fixture.report
        self.report["control"].update(first_read_ns=1_000_000_001, startup_ns=1_000_000_002)
        for i, attempt in enumerate(self.report["attempts"]):
            attempt.update(startup_ns=200_100_000 + i, private_label="internal-host.invalid")
        meta = dict(ce=schema.CE, structure_sha256=schema.STRUCTURE, version="19.6.2",
                    candidate=self.args["source"], binary_sha256=self.args["binary"],
                    driver_clean=True, driver="a"*40)
        files = [schema.HERE / n for n in ("schema.py", "schema_inventory.sql", "snapshot.py")]
        comparison = dict(metadata=dict(meta, migrations_tree="2"*40,
                                        driver_files={p.name: ledger.digest(p.read_bytes()) for p in files}),
                          sql_shapes=schema.PROBES, read_only_prepare={
                              side: dict.fromkeys(schema.PROBES, "prepared") for side in ("ce", "rust")})
        files.extend([Path(direct_b.__file__), Path(direct_b.exchange.__file__)])
        self.report["metadata"] = dict(meta, driver_files={p.name: ledger.digest(p.read_bytes()) for p in files})
        (self.d02 / "comparison.json").write_bytes(ledger.encode(comparison))
        (self.d02 / "ce.jsonl").write_bytes(test_schema_receiver.catalog(False))
        (self.d02 / "rust.jsonl").write_bytes(test_schema_receiver.catalog(True))
        (self.d02 / "migrations.json").write_bytes(ledger.encode(fixture.archive))
        self.args.update(startup_ce_source=self.ce, startup_d02=self.d02, startup_d03=self.d03)
        self.enterContext(patch.object(schema, "git", return_value=b"2"*40))
        self.sources = self.enterContext(patch.object(schema, "sources", return_value=(None, {}, fixture.expected)))
        self.save()

    def save(self):
        self.d03.write_bytes(ledger.encode(self.report))
        entries = [(name, self.d02 / name) for name in schema_receiver.FILES] + [("direct_b.json", self.d03)]
        raw = "".join(f"{ledger.digest(path.read_bytes())}  {name}\n" for name, path in entries)
        self.args["startup_receipt"] = ledger.digest(raw.encode())

    def ready(self):
        for item in self.report["attempts"]:
            item.update(state="ready_empty_list", listener=True, first_read_ns=item["startup_ns"])
            del item["failure"], item["exit"]
        self.report.update(outcome="ready_ddl_only", issue_249="not_applicable", exit=0)
        self.save()

    def add_serial(self):
        run = ledger.decode((self.args["ledger"] / "run.json").read_bytes())
        self.args.update(test_reproduce.series(run, self.bundle.home, 10, count=400))

    def test_one_archive_read_per_independent_rebuild(self):
        with patch.object(schema_receiver, "evidence", wraps=schema_receiver.evidence) as read:
            summary = self.bundle.command()
            read.assert_called_once_with(self.d02, self.d03, self.args["startup_receipt"])
            read.reset_mock()
            self.assertEqual(self.bundle.command("verify"), summary)
            read.assert_called_once_with(self.d02, self.d03, self.args["startup_receipt"])

    def test_publisher_projects_only_verified_public_fields(self):
        checked = schema_receiver.check

        def extended(pins):
            return dict(checked(pins), private_label="internal-host.invalid")

        with patch.object(schema_receiver, "check", side_effect=extended):
            startup = self.bundle.command()["startup"]
        self.assertEqual(set(startup), {"receipt", "outcome", "sqlx_rows", "project_id_guard_refusal",
                                       "phase_b", "behavioral_passes", "profile", "driver", "attempts",
                                       "blocked", "ready"})
        self.assertNotIn(b"internal-host.invalid", ledger.encode(startup))

    def test_refusal_prevents_a_complete_bundle_without_transferring_the_native_read(self):
        self.add_serial()
        summary = self.bundle.command()
        self.sources.assert_called_once_with(self.ce, self.args["source"])
        self.assertEqual(self.bundle.command("verify"), summary)
        self.assertEqual(summary["version"], 6)
        self.assertIs(summary["supported_subset_current"], False)
        self.assertIs(summary["swap"]["supported_subset_current"], True)
        self.assertIs(summary["http"]["decisions"]["compatibility"], True)
        control = summary["startup"]
        self.assertEqual(control["receipt"], self.args["startup_receipt"])
        self.assertEqual(control["driver"], self.report["metadata"]["driver"])
        self.assertEqual(control["sqlx_rows"], 1)
        self.assertEqual(control["outcome"], "refusal_unchanged")
        self.assertIs(control["project_id_guard_refusal"], True)
        self.assertEqual(control["blocked"], len(direct_b.STEPS))
        self.assertEqual(control["behavioral_passes"], 0)
        raw = (self.out / "startup.csv").read_bytes()
        self.assertEqual(summary["artifacts"]["startup.csv"], ledger.digest(raw))
        rows = list(csv.DictReader(raw.decode().splitlines()))
        self.assertEqual([row["target"] for row in rows], ["native", *direct_b.COPIES])
        self.assertEqual([row["state"] for row in rows], ["ready_empty_list", "exited", "exited"])
        self.assertEqual([row["startup_ns"] for row in rows], ["1000000002", "200100000", "200100001"])
        self.assertEqual([row["empty_list_read_ns"] for row in rows], ["1000000001", "unverified", "unverified"])
        for row in rows:
            self.assertEqual((row["first_write_ns"], row["downtime_ns"]), ("unverified", "unverified"))
        self.assertIn("startup.csv", (self.out / "compat_report.md").read_text())
        for file in self.out.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"internal-host.invalid", file.read_bytes())

    def test_empty_list_reads_cover_neither_direct_leg(self):
        self.ready()
        self.add_serial()
        summary = self.bundle.command(expected=0)
        self.assertEqual(self.bundle.command("verify", 0), summary)
        self.assertIs(summary["direct_verified"], False)
        self.assertEqual(summary["startup"]["phase_b"], "not_exercised")
        self.assertEqual(summary["startup"]["attempts"][2]["empty_list_read_ns"], 200_100_001)
        for key in ("verified_reads", "verified_writes", "downtime"):
            self.assertIn(key, summary["pending"])
        for row in csv.DictReader((self.out / "transfer.csv").read_text().splitlines()):
            self.assertEqual((row["time_to_verified_read_ns"], row["time_to_verified_write_ns"], row["downtime_ns"]),
                             ("unverified",)*3)

    def test_rehashed_native_read_after_observation_rejected(self):
        self.report["control"]["first_read_ns"] += 2
        self.save()
        self.bundle.command(expected=2)
        self.assertIs(self.out.exists(), False)

    def test_refusal_with_changes_stays_distinct(self):
        self.report["attempts"][1]["repository_changed"] = True
        self.report.update(outcome="refusal_with_changes")
        self.save()
        startup = self.bundle.command()["startup"]
        self.assertEqual(startup["outcome"], "refusal_with_changes")
        self.assertIs(startup["ready"], False)

    def test_verified_control_does_not_override_an_earlier_blocker(self):
        self.ready()
        summary = self.bundle.command()
        self.assertIs(summary["startup"]["ready"], True)
        self.assertIsNone(summary["serial_budget_met"])
        self.assertIs(summary["supported_subset_current"], False)

    def test_rehashed_copy_read_after_observation_rejected(self):
        self.ready()
        self.report["attempts"][1]["first_read_ns"] += 1
        self.save()
        self.bundle.command(expected=2)

    def test_missing_and_invalid_intervals_on_a_refusal(self):
        attempt = self.report["attempts"][0]
        del attempt["startup_ns"]
        self.save()
        self.bundle.command(expected=2)
        for invalid in (None, 0, True, 0.5, -1, "1234", 2**63):
            with self.subTest(invalid=invalid):
                attempt["startup_ns"] = invalid
                self.save()
                self.bundle.command(expected=2)

    def test_control_cannot_exit_and_read(self):
        for key, value in (("exit", 1), ("failure", {"stage": "startup"})):
            self.report["control"][key] = value
            self.save()
            self.bundle.command(expected=2)
            del self.report["control"][key]

    def test_partial_inputs_are_not_ignored(self):
        for key in ("startup_ce_source", "startup_d02", "startup_d03", "startup_receipt"):
            saved = self.args.pop(key)
            self.bundle.command(expected=2)
            self.args[key] = saved
        self.assertIs(self.out.exists(), False)

    def test_rehashed_wrong_build_or_revision_is_rejected(self):
        for key in ("candidate", "binary_sha256"):
            saved = self.report["metadata"][key]
            self.report["metadata"][key] = "d"*len(saved)
            self.save()
            self.bundle.command(expected=2)
            self.report["metadata"][key] = saved

    def test_failed_local_source_replay(self):
        for error in (schema_receiver.snapshot.CheckpointError("read"), subprocess.TimeoutExpired("git", 90)):
            self.sources.side_effect = error
            self.bundle.command(expected=2)
        self.assertIs(self.out.exists(), False)

    def test_private_artifact_change_without_updated_receipt(self):
        self.d03.write_bytes(self.d03.read_bytes() + b"\n")
        self.bundle.command(expected=2)

    def test_edited_csv_and_self_consistent_public_digest_are_rejected(self):
        summary = self.bundle.command()
        path = self.out / "startup.csv"
        raw = path.read_bytes().replace(b"200100001", b"200100000")
        path.write_bytes(raw)
        self.bundle.command("verify", 2)
        summary["artifacts"]["startup.csv"] = ledger.digest(raw)
        (self.out / "summary.json").write_bytes(ledger.encode(summary))
        self.bundle.command("verify", 2)

    def test_output_must_be_outside_input_directories(self):
        for path in (self.d02, self.ce):
            self.args["out"] = path / "generated"
            self.bundle.command(expected=2)
            self.assertIs(self.args["out"].exists(), False)


if __name__ == "__main__":
    unittest.main()
