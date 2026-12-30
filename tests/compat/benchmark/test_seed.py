"""Offline controls for the single-sided disposable diagnostic."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ledger
import seed

import test_samples


def record():
    trial = test_samples.Series().trial()
    schemas = seed.driver.upstream.SCHEMAS
    cases = {k: {"kind": "check", "ok": True} for k in seed.expected()}
    for k in cases.keys() & schemas.keys():
        cases[k].update(kind="rest", upstream_schema="public_api/v4/" + schemas[k] + ".json", status=200)
    trial["raw"]["target"] = "rust"
    return dict(target="rust", started=True, phase="seed", errors=[], cases=cases, performance=trial)


class Seed(unittest.TestCase):
    def test_exact_manifest_is_only_diagnostic(self):
        result = seed.assess(record(), 8)
        self.assertTrue(result["seed_ok"])
        self.assertFalse(result["paired"])
        self.assertFalse(result["release_verified"])
        self.assertEqual((result["expected"], result["schemas_checked"]), (130, 12))

    def test_mismatch_and_skips(self):
        for key, value in (("kind", "skip"), ("ok", 1), ("ok", False),
                           ("schema_errors", ["sensitive"]), ("upstream_schema", "not-a-tag")):
            item = record()
            item["cases"]["git.api.tag"][key] = value
            result = seed.assess(item, 8)
            self.assertFalse(result["seed_ok"])
            self.assertEqual(result["invalid"], ["git.api.tag"])

    def test_omissions_and_extra_rows_are_not_offset(self):
        item = record()
        item["cases"]["sensitive"] = item["cases"].pop("git.api.tag")
        result = seed.assess(item, 8)
        self.assertEqual(result["missing"], ["git.api.tag"])
        self.assertEqual(result["unexpected"], 1)
        self.assertFalse(result["seed_ok"])
        self.assertNotIn("sensitive", json.dumps(result))

    def test_runner_errors_and_raw_payloads_stay_private(self):
        item = record()
        item["errors"].append("sensitive")
        item["cases"]["git.api.tag"]["body"] = {"credential": "sensitive"}
        result = seed.assess(item, 8)
        self.assertFalse(result["seed_ok"])
        self.assertNotIn("sensitive", json.dumps(result))

    def test_missing_and_relabelled_timings(self):
        item = record()
        with self.assertRaises(ValueError):
            seed.assess(item, 100)
        item["performance"]["raw"]["target"] = "ce"
        with self.assertRaises(ValueError):
            seed.assess(item, 8)
        del item["performance"]
        self.assertFalse(seed.assess(item, 8)["seed_ok"])

    def test_wrong_side_and_startup(self):
        item = record()
        item["started"] = 1
        self.assertFalse(seed.assess(item, 8)["seed_ok"])
        item["target"] = "B"
        with self.assertRaises(ValueError):
            seed.assess(item, 8)


class Focus(unittest.TestCase):
    def pin(self, *names):
        output = io.StringIO()
        with redirect_stdout(output):
            args = [arg for name in names for arg in ("--focus", name)]
            self.assertEqual(seed.driver.main(["plan", "--samples", "4", *args]), 0)
        return ledger.digest(output.getvalue().encode())

    def test_requires_the_external_preview_for_this_selection_and_sample_count(self):
        pin = self.pin("mr.branches", "auth.reader")
        plan = seed.focus(4, ["auth.reader", "mr.branches"], pin)
        self.assertEqual(plan["requested"], ["auth.reader", "mr.branches"])
        self.assertIsNone(seed.focus(4, None, None))
        for samples, names, digest in ((8, plan["requested"], pin), (4, ["mr.branches"], pin),
                                       (4, plan["requested"], None), (4, None, pin),
                                       (4, ["perf.success"], self.pin("perf.success"))):
            with self.subTest(names=names), self.assertRaises(ValueError):
                seed.focus(samples, names, digest)

    def test_local_replay_is_distinct_from_seed_and_exchange_legs(self):
        plan = seed.driver.focus_plan(4, ["fixture.ids"])
        item = dict(phase="replay", target="native_replay", errors=[], started=True,
                    cases={"fixture.ids": dict(kind="check", ok=True)})
        report = seed.assess_focus(item, plan)
        self.assertIs(report["replay_ok"], True)
        self.assertEqual(report["schemas_expected"], 0)
        with self.assertRaises(ValueError):
            seed.assess(item, 4)
        for wrong in (dict(target="B"), dict(target="C"), dict(phase="seed"), dict(performance={})):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                seed.assess_focus(dict(item, **wrong), plan)

    def test_selected_cases_require_their_dependencies_and_all_matching_schemas(self):
        plan = seed.driver.focus_plan(4, ["issues.note.preserved"])
        cases = {name: dict(kind="check", ok=True) for block in plan["replay"] for name in block["cases"]}
        for name, schema in plan["schemas"].items():
            cases[name] = dict(kind="rest", status=200, ok=True, upstream_schema=f"public_api/v4/{schema}.json")
        item = dict(phase="replay", target="native_replay", errors=[], started=True, cases=cases)
        self.assertIs(seed.assess_focus(item, plan)["replay_ok"], True)
        cases["sensitive"] = cases.pop("projects.ci.disabled")
        del cases["issues.note.list"]["upstream_schema"]
        report = seed.assess_focus(item, plan)
        self.assertIs(report["replay_ok"], False)
        self.assertEqual(report["missing"], ["projects.ci.disabled"])
        self.assertEqual(report["invalid"], ["issues.note.list"])
        self.assertEqual(report["unexpected"], 1)
        self.assertNotIn("sensitive", json.dumps(report))

    def test_mail_never_leaves_the_disposable_fixture(self):
        with tempfile.TemporaryDirectory() as directory:
            adapter = seed.mail_sink(Path(directory))
            for recipient, status in ((b"swapreader@example.org", 0), (b"swapowner@example.org", 0),
                                      (b"other@example.org", 65), (b"swapreader@example.org\nBcc: other", 65),
                                      (b"swapowner@example.org\nTo: other", 65)):
                with self.subTest(recipient=recipient):
                    body = b"To: " + recipient + b"\nAuto-Submitted: auto-generated\n\nsensitive"
                    result = subprocess.run([adapter, "-i", "-t"], input=body, capture_output=True, timeout=5)
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (status, b"", b""))
            self.assertEqual(list(Path(directory).iterdir()), [adapter])

    def test_mail_receipts_must_be_complete_before_replay(self):
        with patch.object(seed.driver.runtime_probe, "query", side_effect=[b"6|5\n", b"6|6\n"]):
            with patch.object(seed.time, "sleep"):
                self.assertEqual(seed.mail_receipts({}), 6)
        for row in (b"6|5\n", b"0|0\n"):
            with patch.object(seed.driver.runtime_probe, "query", return_value=row), patch.object(seed.time, "sleep"):
                with self.subTest(row=row), self.assertRaises(TimeoutError):
                    seed.mail_receipts({})


if __name__ == "__main__":
    unittest.main()
