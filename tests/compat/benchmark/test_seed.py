"""Offline controls for the single-sided disposable diagnostic."""
import json
import unittest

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


if __name__ == "__main__":
    unittest.main()
