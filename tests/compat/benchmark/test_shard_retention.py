"""Reproduce HTTP publications from actual private shard files under a fixed retention clock."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import ingest
import ledger
import publication
import retention
import shard_retention as tool
import shards
import test_publication


class ShardRetention(unittest.TestCase):
    def prepare(self, outcomes=("match", "match"), *, previous=False, attempt="run-1"):
        source = test_publication.Publication()
        source.setUp()
        self.addCleanup(source.doCleanups)
        original = test_publication.test_ledger.fixture()
        original[0]["run_id"] = attempt
        with patch.object(test_publication.test_ledger, "fixture", return_value=original):
            source.prepare(outcomes, old=previous)
        args = dict(zip(source.args[::2], source.args[1::2]))
        root = source.home
        bundle = root / "ledger"
        run, scope, profile, observations = ledger.verify(bundle, args["--receipt"])
        bindings = {}
        for index, case in enumerate(profile):
            bindings[case["case_id"]] = dict(needs=[profile[index-1]["case_id"]] if index else [],
                                            inputs=[f"src/{index}.rs"], issues=[890], attempts=1, timeout_s=10)
        (root / "bindings.json").write_bytes(ledger.encode(bindings))
        plan = shards.schedule(run, scope, profile, bindings)
        incoming = root / "incoming"
        incoming.mkdir()
        for case in reversed(profile):
            key = case["case_id"]
            rows = [(e, data) for e, data in observations if e["case_id"] == key]
            envelope = shards.envelope(plan, key, ingest.shard(run, case["driver"], rows))
            (incoming / (publication.alias(key) + ".json")).write_bytes(ledger.encode(envelope))
        return dict(run=bundle / "run.json", profile=bundle / "profile.json", scope=root,
                    rules=root / "rules", bindings=root / "bindings.json", incoming=incoming,
                    out=root / "retained", parallel=3, schedule_sha256=shards.digest(plan),
                    lock=args["--lock"], issued_at=1000, expires_at=2000)

    def execute(self, args, expected=0, *, receipt=None, now=1000):
        argv = ["issue"] if receipt is None else ["verify", "--index-sha256", receipt]
        for key, value in args.items():
            argv.extend(["--" + key.replace("_", "-"), str(value)])
        with patch.object(retention, "now", return_value=now), redirect_stdout(io.StringIO()) as out:
            code = tool.main(argv)
        self.assertEqual(code, expected, out.getvalue())
        text = out.getvalue().encode()
        for raw in (b"canary", b"private", b"historical", b"@example.org"):
            self.assertNotIn(raw, text)
        result = ledger.decode(text)
        self.assertIs(result["release"], False)
        self.assertIs(result["store_verified"], False)
        return result

    def test_round_trip_links_every_delivery_to_ledger_and_public_directory(self):
        args = self.prepare()
        result = self.execute(args)
        self.assertTrue(result["current"] and result["compatible"])
        self.assertEqual(result["shards"], 2)
        root = args["out"]
        index = (root / "index.json").read_bytes()
        self.assertEqual(ledger.digest(index), result["index_sha256"])
        self.assertEqual(len(ledger.decode(index)["deliveries"]), 2)
        self.assertEqual(ledger.digest((root / "retention.json").read_bytes()), result["manifest_sha256"])
        self.assertEqual(len(list((root / "report").iterdir())), 7)
        self.assertEqual(len(ledger.verify(root / "ledger", result["ledger_sha256"])[3]), 4)
        self.assertEqual(self.execute(args, receipt=result["index_sha256"], now=1999), result)
        self.execute(args, 2)
        self.assertEqual((root / "index.json").read_bytes(), index)

    def test_missing_jobs_have_private_aliases_and_prerequisite_diagnostics(self):
        args = self.prepare()
        for path in args["incoming"].iterdir():
            path.unlink()
        result = self.execute(args, 1)
        self.assertFalse(result["current"])
        first, second = [publication.alias(f"canary-{i}") for i in range(2)]
        self.assertEqual(result["missing"], [
            dict(wave=1, case=first, expected_observations=2, missing_prerequisites=[]),
            dict(wave=2, case=second, expected_observations=2, missing_prerequisites=[first]),
        ])
        self.assertFalse(args["out"].exists())

    def test_retained_difference_or_blocked_attempt_is_not_a_pass(self):
        for status in ("difference", "blocked"):
            args = self.prepare(["match", status])
            result = self.execute(args, 1)
            self.assertTrue(result["current"])
            self.assertFalse(result["compatible"])
            self.assertEqual(self.execute(args, 1, receipt=result["index_sha256"]), result)
            for path in (args["out"] / "report").iterdir():
                self.assertNotIn(b"canary", path.read_bytes())

    def test_old_green_cannot_replace_the_new_release_or_its_attempt(self):
        old = self.prepare(previous=True)
        success = self.execute(old)["index_sha256"]
        current = self.prepare(["match", "difference"])
        self.execute(dict(current, incoming=old["incoming"]), 2)
        self.execute(dict(current, out=old["out"]), 2, receipt=success)
        self.execute(dict(current, out=old["out"], incoming=old["incoming"]), 2, receipt=success)
        result = self.execute(current, 1)
        self.execute(current, 2, receipt=success)
        self.assertFalse(result["compatible"])

    def test_green_from_same_revision_does_not_cover_a_new_attempt(self):
        old = self.prepare()
        success = self.execute(old)["index_sha256"]
        retry = self.prepare(["blocked", "match"], attempt="run-2")
        self.assertEqual(ingest.read(old["run"])["gitcrab_sha"], ingest.read(retry["run"])["gitcrab_sha"])
        self.execute(dict(retry, incoming=old["incoming"]), 2)
        self.execute(dict(retry, out=old["out"]), 2, receipt=success)

    def test_new_delivery_digest_cannot_cover_different_primary_observations(self):
        args = self.prepare()
        self.execute(args)
        path = next(args["incoming"].iterdir())
        batch = ingest.read(path)
        batch["batch"]["records"][1]["observation"]["body"]["ok"] = False
        path.write_bytes(ledger.encode(batch))
        index = args["out"] / "index.json"
        changed = ingest.read(index)
        changed["deliveries"][path.name] = ledger.digest(path.read_bytes())
        index.write_bytes(ledger.encode(changed))
        self.execute(args, 2, receipt=ledger.digest(index.read_bytes()))

    def test_real_clock_cli_retains_a_standard_http_manifest(self):
        now = int(time.time())
        args = dict(self.prepare(), issued_at=now - 60, expires_at=now + 600)

        def invoke(script, mode, **kwargs):
            command = [sys.executable, "-B", script.__file__, mode]
            for key, value in kwargs.items():
                command.extend(["--" + key.replace("_", "-"), str(value)])
            return ledger.decode(subprocess.check_output(command))

        issued = invoke(tool, "issue", **args)
        verified = invoke(tool, "verify", **args, index_sha256=issued["index_sha256"])
        self.assertEqual(verified, issued)
        out = args["out"]
        record = invoke(retention, "verify", ledger=out / "ledger", scope=args["scope"], rules=args["rules"],
                        report=out / "report", manifest=out / "retention.json",
                        run_sha256=ledger.digest(args["run"].read_bytes()), lock=args["lock"],
                        receipt=issued["ledger_sha256"], manifest_sha256=issued["manifest_sha256"],
                        issued_at=args["issued_at"], expires_at=args["expires_at"])
        self.assertTrue(record["current"])
        self.assertFalse(record["release"])

    def test_mix_environment_schedule_or_attempt_budget(self):
        args = self.prepare()
        path = next(args["incoming"].iterdir())
        original = ingest.read(path)
        for name in ("machine_sha256", "binary_sha256", "fixture_sha256", "run_id", "schedule", "partial"):
            changed = deepcopy(original)
            if name == "schedule":
                changed["schedule_sha256"] = "b"*64
            elif name == "partial":
                changed["batch"]["records"].pop()
            else:
                run = dict(ingest.read(args["run"]), **{name: "9"*64})
                changed["batch"]["run_sha256"] = shards.digest(run)
            path.write_bytes(ledger.encode(changed))
            with self.subTest(name=name):
                self.execute(args, 2)
                self.assertFalse(args["out"].exists())

    def test_expiry_policy_and_clock_change(self):
        args = self.prepare()
        self.execute(args, 2, now=999)
        result = self.execute(args)
        receipt = result["index_sha256"]
        self.execute(args, 2, receipt=receipt, now=2000)
        self.execute(dict(args, expires_at=3000), 2, receipt=receipt, now=2000)
        self.execute(dict(args, parallel=4), 2, receipt=receipt)
        self.execute(dict(args, lock="a"*64), 2, receipt=receipt)

    def test_expiry_during_reconstruction_never_commits_a_receipt(self):
        args = self.prepare()
        original = publication.rebuild
        clock = [1000]

        def delayed(*a, **kw):
            clock[0] = 2000
            return original(*a, **kw)

        with patch.object(publication, "rebuild", side_effect=delayed), \
                patch.object(retention, "now", side_effect=lambda: clock[0]), redirect_stdout(io.StringIO()):
            argv = ["issue"]
            for key, value in args.items():
                argv.extend(["--" + key.replace("_", "-"), str(value)])
            self.assertEqual(tool.main(argv), 2)
        self.assertFalse(args["out"].exists())

    def test_changed_ledger_retention_or_report_member(self):
        args = self.prepare()
        receipt = self.execute(args)["index_sha256"]
        root = args["out"]
        for path in (root / "index.json", root / "retention.json", root / "report/summary.json",
                     next((root / "ledger/artifacts").iterdir()), next(args["incoming"].iterdir())):
            raw = path.read_bytes()
            with self.subTest(file=path.name):
                path.write_bytes(raw + b" ")
                self.execute(args, 2, receipt=receipt)
                path.write_bytes(raw)
        for folder in (args["incoming"], root, root / "ledger", root / "ledger/artifacts", root / "report"):
            extra = folder / "private.log"
            extra.write_bytes(b"canary")
            self.execute(args, 2, receipt=receipt)
            extra.unlink()

    def test_renamed_indirect_or_deleted_input(self):
        args = self.prepare()
        receipt = self.execute(args)["index_sha256"]
        first, second = args["incoming"].iterdir()
        saved = args["scope"] / "saved"
        first.rename(saved)
        first.symlink_to(saved)
        self.execute(args, 2, receipt=receipt)
        first.unlink()
        first.write_bytes(second.read_bytes())
        self.execute(args, 2, receipt=receipt)
        first.unlink()
        result = self.execute(args, 1, receipt=receipt)
        self.assertEqual(result["missing"][0]["case"], first.stem)
