"""Issue and verify temporary HTTP reports with a fixed clock. No server, publishing or upload."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import ledger
import retention
import test_ledger
import test_publication


class Retention(unittest.TestCase):
    def prepare(self, name="local-trial", outcome="match"):
        fixture = test_publication.Publication()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        inputs = test_ledger.fixture()
        inputs[0]["run_id"] = name
        with patch.object(test_ledger, "fixture", return_value=inputs):
            fixture.prepare([outcome])
        fixture.command("write", 0 if outcome == "match" else 1)
        options = dict(zip(fixture.args[::2], fixture.args[1::2]))
        options["--report"] = options.pop("--out")
        run = ledger.read_file(Path(options["--ledger"]), "run.json")
        options.update({"--run-sha256": ledger.digest(run), "--issued-at": "1000", "--expires-at": "2000",
                        "--manifest": str(fixture.home / "retention.json")})
        return options

    def execute(self, args, *, receipt=None, at=1000, end=None, invalid=False):
        argv = ["issue"] if receipt is None else ["verify", "--manifest-sha256", receipt]
        for key, value in args.items():
            argv.extend([key, value])
        times = [at, at if end is None else end]
        with patch.object(retention, "now", side_effect=times), redirect_stdout(io.StringIO()) as stream:
            code = retention.main(argv)
        data = json.loads(stream.getvalue())
        self.assertEqual(code, 2 if invalid else 0)
        self.assertFalse(data["release"])
        if invalid:
            self.assertEqual(data, dict(current=False, release=False))
            return None
        self.assertTrue(data["current"])
        return data["manifest_sha256"]

    def test_round_trip_lists_every_sanitized_member(self):
        args = self.prepare()
        result = self.execute(args)
        self.assertEqual(self.execute(args, receipt=result, at=1999), result)
        data = Path(args["--manifest"]).read_bytes()
        self.assertEqual(ledger.digest(data), result)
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
