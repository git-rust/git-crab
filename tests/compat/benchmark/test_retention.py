"""Issue and verify temporary HTTP reports with a fixed clock. No server, publishing or upload."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import unittest
import zipfile
from unittest.mock import patch

import ledger
import retention
import test_ledger
import test_publication
import test_reproduce


class Retention(unittest.TestCase):
    def prepare(self, name="local-trial", outcome="match", *, blocked_serial=False):
        fixture = test_publication.Publication()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        inputs = test_ledger.fixture()
        inputs[0]["run_id"] = name
        with patch.object(test_ledger, "fixture", return_value=inputs):
            fixture.prepare([outcome])
        if blocked_serial:
            run = ledger.decode((fixture.home / "ledger/run.json").read_bytes())
            serial = test_reproduce.series(run, fixture.home, memory=12, block="C")
            for key, value in serial.items():
                fixture.args.extend(["--" + key.replace("_", "-"), str(value)])
        fixture.command("write", 0 if outcome == "match" and not blocked_serial else 1)
        options = dict(zip(fixture.args[::2], fixture.args[1::2]))
        options["--report"] = options.pop("--out")
        run = ledger.read_file(Path(options["--ledger"]), "run.json")
        options.update({"--run-sha256": ledger.digest(run), "--issued-at": "1000", "--expires-at": "2000",
                        "--manifest": str(fixture.home / "retention.json")})
        return options

    def execute(self, args, *, receipt=None, at=1000, end=None, invalid=False, expected=0):
        argv = ["issue"] if receipt is None else ["verify", "--manifest-sha256", receipt]
        if "--metadata" in args:
            argv[0] = "verify-store"
        for key, value in args.items():
            argv.extend([key, value])
        times = [at, at if end is None else end]
        with patch.object(retention, "now", side_effect=times), redirect_stdout(io.StringIO()) as stream:
            code = retention.main(argv)
        data = json.loads(stream.getvalue())
        self.assertEqual(code, 2 if invalid else expected)
        self.assertFalse(data["release"])
        if invalid:
            self.assertEqual(data, dict(current=False, release=False))
            return None
        self.assertTrue(data["current"])
        self.assertIs(data.get("store_verified", False), "--metadata" in args)
        if "--serial" in args:
            self.assertFalse(data["capacity_verified"])
            self.assertFalse(data["serial_budget_met"])
            self.assertTrue(data["compatible"])
        return data["manifest_sha256"]

    def artifact(self, args):
        home = Path(args["--ledger"]).parent
        revision = ledger.decode((Path(args["--ledger"]) / "run.json").read_bytes())["gitcrab_sha"]
        archive = home / "report.zip"
        with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED) as bundle:
            for file in Path(args["--report"]).iterdir():
                bundle.write(file, file.name)
        record = dict(id=29, name="http-report", expired=False, created_at="1970-01-01T00:16:40Z",
                      expires_at="1970-01-01T00:33:20Z", size_in_bytes=archive.stat().st_size,
                      digest="sha256:" + ledger.digest(archive.read_bytes()),
                      workflow_run=dict(id=7, head_sha=revision, repository_id=42, head_repository_id=42))
        metadata = home / "metadata.json"
        metadata.write_bytes(ledger.encode(record))
        return {**args, "--metadata": str(metadata), "--archive": str(archive), "--artifact-id": "29",
                "--artifact-name": "http-report", "--repository-id": "42", "--workflow-run-id": "7",
                "--archive-sha256": ledger.digest(archive.read_bytes())}

    def test_artifact_store_round_trip_and_expiry(self):
        args = self.prepare()
        receipt = self.execute(args)
        store = self.artifact(args)
        self.assertEqual(self.execute(store, receipt=receipt, at=1999), receipt)
        self.execute(store, receipt=receipt, at=1999, end=2000, invalid=True)
        self.execute(store, receipt=receipt, at=2000, invalid=True)

    def test_retained_serial_blocker_survives_the_store_round_trip(self):
        args = self.prepare(blocked_serial=True)
        receipt = self.execute(args, expected=1)
        data = ledger.decode(Path(args["--manifest"]).read_bytes())
        self.assertEqual((data["version"], data["scope"]), (2, "http-with-serial"))
        self.assertEqual(data["serial_lock_sha256"], args["--serial-lock"])
        self.assertEqual(data["serial_receipt_sha256"], args["--serial-receipt"])
        self.assertEqual(len(data["members"]), 8)
        self.assertIn("performance.csv", data["members"])
        self.assertNotIn("series", data["members"])
        store = self.artifact(args)
        self.assertEqual(self.execute(store, receipt=receipt, expected=1), receipt)
        self.execute(store, receipt=receipt, at=2000, invalid=True)
        Path(args["--report"], "performance.csv").write_bytes(b"")
        self.execute(store, receipt=receipt, invalid=True)

    def test_no_downgrade_or_substituted_serial_inputs(self):
        args = self.prepare(blocked_serial=True)
        receipt = self.execute(args, expected=1)
        for key in ("--serial-lock", "--serial-receipt"):
            self.execute(args | {key: "9"*64}, receipt=receipt, invalid=True)
        self.execute({k: v for k, v in args.items() if not k.startswith("--serial")}, receipt=receipt, invalid=True)
        series = Path(args["--serial"])
        data = ledger.decode(series.read_bytes())
        data["results"]["A"].pop()
        series.write_bytes(ledger.encode(data))
        self.execute(args | {"--serial-receipt": ledger.digest(series.read_bytes())}, receipt=receipt, invalid=True)

    def test_rehashed_seven_file_zip_cannot_replace_the_serial_archive(self):
        args = self.prepare(blocked_serial=True)
        receipt = self.execute(args, expected=1)
        store = self.artifact(args)
        archive, metadata = (Path(store[key]) for key in ("--archive", "--metadata"))
        with zipfile.ZipFile(archive, "w") as bundle:
            for path in Path(args["--report"]).iterdir():
                if path.name != "performance.csv":
                    bundle.write(path, path.name)
        digest = ledger.digest(archive.read_bytes())
        record = ledger.decode(metadata.read_bytes())
        record.update(size_in_bytes=archive.stat().st_size, digest="sha256:" + digest)
        metadata.write_bytes(ledger.encode(record))
        self.execute(store | {"--archive-sha256": digest}, receipt=receipt, invalid=True)

    def test_unrelated_workflow_cannot_supply_a_valid_archive(self):
        args = self.prepare()
        receipt = self.execute(args)
        store = self.artifact(args)
        path = Path(store["--metadata"])
        data = ledger.decode(path.read_bytes())
        for field, value in (("id", 8), ("head_sha", "f" * 40), ("repository_id", 99),
                             ("head_repository_id", 99), ("id", 7.0)):
            with self.subTest(field=field, value=value):
                path.write_bytes(ledger.encode(data | {"workflow_run": data["workflow_run"] | {field: value}}))
                self.execute(store, receipt=receipt, invalid=True)

    def test_store_policy_and_identity_are_checked_separately(self):
        args = self.prepare()
        receipt = self.execute(args)
        store = self.artifact(args)
        path = Path(store["--metadata"])
        data = ledger.decode(path.read_bytes())
        for field, value in (("name", "older"), ("expired", True), ("expired", 0), ("id", 30),
                             ("expires_at", "1970-01-01T00:33:21Z"), ("created_at", "1970-01-01T00:16:39Z"),
                             ("expires_at", "1970-01-01T00:33:20"), ("size_in_bytes", 1),
                             ("digest", "sha256:" + "f" * 64)):
            with self.subTest(field=field):
                path.write_bytes(ledger.encode(data | {field: value}))
                self.execute(store, receipt=receipt, invalid=True)

    def test_archive_digest_cannot_substitute_for_member_checks(self):
        args = self.prepare()
        receipt = self.execute(args)
        store = self.artifact(args)
        archive, metadata = (Path(store[key]) for key in ("--archive", "--metadata"))
        original = ledger.decode(metadata.read_bytes())
        report = Path(args["--report"])
        for change in ("missing", "extra", "modified", "duplicate", "symlink", "corrupt"):
            with self.subTest(change=change):
                with zipfile.ZipFile(archive, "w") as bundle:
                    for member in report.iterdir():
                        if member.name != "summary.json":
                            bundle.write(member, member.name)
                    target = report / "summary.json"
                    if change == "extra":
                        bundle.writestr("../private.txt", "not a report")
                    if change == "modified":
                        bundle.writestr(target.name, b"x" * target.stat().st_size)
                    elif change == "symlink":
                        info = zipfile.ZipInfo(target.name)
                        info.external_attr = 0o120777 << 16
                        bundle.writestr(info, target.read_bytes())
                    elif change != "missing":
                        bundle.write(target, target.name)
                        if change == "duplicate":
                            with self.assertWarns(UserWarning):
                                bundle.write(target, target.name)
                if change == "corrupt":
                    archive.write_bytes(b"not a zip")
                updated = ledger.digest(archive.read_bytes())
                metadata.write_bytes(ledger.encode(original | dict(size_in_bytes=archive.stat().st_size,
                                                                  digest="sha256:" + updated)))
                self.execute(store | {"--archive-sha256": updated}, receipt=receipt, invalid=True)

    def test_store_check_requires_original_digest_and_direct_files(self):
        args = self.prepare()
        receipt = self.execute(args)
        store = self.artifact(args)
        self.execute(store | {"--archive-sha256": "c" * 64}, receipt=receipt, invalid=True)
        for option in ("--archive", "--metadata"):
            path = Path(store[option])
            link = path.with_suffix(".link")
            link.symlink_to(path)
            self.execute(store | {option: str(link)}, receipt=receipt, invalid=True)

    def test_round_trip_lists_every_sanitized_member(self):
        args = self.prepare()
        result = self.execute(args)
        self.assertEqual(self.execute(args, receipt=result, at=1999), result)
        data = Path(args["--manifest"]).read_bytes()
        self.assertEqual(ledger.digest(data), result)
        self.assertEqual(ledger.decode(data)["scope"], "http-report-only")
        self.assertEqual(ledger.decode(data)["version"], 1)
        expected = {p.name: dict(bytes=p.stat().st_size, sha256=ledger.digest(p.read_bytes()))
                    for p in Path(args["--report"]).iterdir()}
        self.assertEqual(ledger.decode(data)["members"], expected)
        self.assertIn("compat_report.md", expected)
        self.assertNotIn(b"local-trial", data)

    def test_expiry_exclusive_and_no_future_issue(self):
        args = self.prepare()
        for at in (999, 2000, 2001):
            self.execute(args, at=at, invalid=True)
        self.execute(args, at=1999, end=2000, invalid=True)
        self.assertFalse(Path(args["--manifest"]).exists())
        receipt = self.execute(args)
        self.execute(args, receipt=receipt, at=2000, invalid=True)
        self.execute(args, receipt=receipt, at=1200, end=1100, invalid=True)
        self.execute(args, receipt=receipt, at=1999, end=2000, invalid=True)

    def test_earlier_success_on_identical_build_cannot_replace_current(self):
        previous = self.prepare("run-before")
        current = self.prepare("run-now", "difference")
        before = self.execute(previous)
        after = self.execute(current)

        def revision(options):
            return ledger.decode(Path(options["--ledger"], "run.json").read_bytes())["gitcrab_sha"]

        self.assertEqual(revision(previous), revision(current))
        self.assertNotEqual(before, after)
        # Even the previous complete and internally consistent bundle has the wrong run identity.
        swapped = {**previous, "--run-sha256": current["--run-sha256"]}
        self.execute(swapped, receipt=before, invalid=True)
        self.execute(current, receipt=before, invalid=True)
        swapped = {**current, "--report": previous["--report"]}
        self.execute(swapped, receipt=after, invalid=True)

    def test_changed_expiry_or_manifest_without_a_new_trusted_receipt(self):
        args = self.prepare()
        receipt = self.execute(args)
        path = Path(args["--manifest"])
        raw = ledger.decode(path.read_bytes())
        raw["expires_at"] += 1000
        path.write_bytes(ledger.encode(raw))
        self.execute(args, receipt=receipt, invalid=True)
        self.execute(args, receipt=ledger.digest(path.read_bytes()), invalid=True)
        self.execute({**args, "--expires-at": "3000"}, receipt=receipt, at=2100, invalid=True)

    def test_extra_file_missing_or_edited_report_fails(self):
        args = self.prepare()
        report = Path(args["--report"])
        receipt = self.execute(args)
        extra = report / "private.txt"
        extra.write_text("synthetic-private")
        self.execute(args, receipt=receipt, invalid=True)
        extra.unlink()
        summary = report / "summary.json"
        data = summary.read_bytes()
        summary.unlink()
        self.execute(args, receipt=receipt, invalid=True)
        summary.write_bytes(data + b" ")
        self.execute(args, receipt=receipt, invalid=True)

    def test_missing_raw_evidence_blocks_a_previously_valid_report(self):
        args = self.prepare()
        receipt = self.execute(args)
        next(Path(args["--ledger"], "artifacts").iterdir()).unlink()
        self.execute(args, receipt=receipt, invalid=True)

    def test_blocked_record_preserved_without_public_disclosure(self):
        args = self.prepare(outcome="blocked")
        receipt = self.execute(args)
        self.execute(args, receipt=receipt)
        manifest = Path(args["--manifest"]).read_bytes()
        self.assertNotIn(b"canary", manifest)
        self.assertNotIn(b"@", manifest)
        self.assertFalse(ledger.decode(manifest)["release"])

    def test_manifest_must_remain_separate_and_fresh(self):
        args = self.prepare()
        for key in ("--ledger", "--report"):
            bad = {**args, "--manifest": str(Path(args[key], "extra.json"))}
            self.execute(bad, invalid=True)
            self.assertFalse(Path(bad["--manifest"]).exists())
        receipt = self.execute(args)
        self.execute(args, invalid=True)
        self.execute(args, receipt=receipt)
        path = Path(args["--manifest"])
        link = path.with_suffix(".link")
        link.symlink_to(path)
        self.execute({**args, "--manifest": str(link)}, receipt=receipt, invalid=True)

    def test_missing_or_changed_pins(self):
        args = self.prepare()
        for flag in ("--run-sha256", "--lock", "--receipt"):
            self.execute({**args, flag: "d"*64}, invalid=True)
        self.assertFalse(Path(args["--manifest"]).exists())


if __name__ == "__main__":
    unittest.main()
