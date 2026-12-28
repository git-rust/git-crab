"""E8 driver controls without a database, CE instance or converter invocation."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import conversion
import ledger
import snapshot

# Independent fixture for the intentional early holes in the SQLx prefix.
ABSENT = {95, 103, 147, 149, 150, 152, 155, 156, 157, 160, 162, 166, 167,
          168, 171, 172, 173, 175, 177, 180, 181, 182, 227, 278, 282, 283, 312, 313, 314}


def records(end=320):
    expected = {v: {"sha384": f"{v:096x}"} for v in range(1, end + 1) if v not in ABSENT}
    return expected, [[v, True, item["sha384"]] for v, item in expected.items()]


class Conversion(unittest.TestCase):
    def test_driver_boundaries(self):
        expected, _ = records(383)
        table = {row["version"]: row for row in conversion.boundaries(expected)}
        self.assertEqual(list(table), [311, 312, 313, 314, 315, 320, 321, 383])
        for version in (311, 315, 320):
            self.assertIs(table[version]["prefix"], True)
        for version in (312, 313, 314, 321, 383):
            self.assertIs(table[version]["source_present"], version >= 321)
            self.assertIs(table[version]["version_allowed"], False)
            self.assertIsNone(table[version]["prefix"])

    def test_intact_history_does_not_make_a_later_schema_supported(self):
        for end in (284, 311, 315, 320, 321):
            self.assertTrue(conversion.history(*records(end))["valid"])
            self.assertIs(conversion.gate("version", end), end <= 320)
        self.assertFalse(conversion.gate("version", 283))

    def test_both_copies_missing_real_migration(self):
        for version in (42, 311, 315, 319):
            expected, rows = records()
            del expected[version]
            result = conversion.history(expected, [row for row in rows if row[0] != version])
            self.assertEqual(result["errors"], [])
            self.assertFalse(result["supported_prefix"])
            self.assertFalse(result["valid"])

    def test_wrong_bytes_failed_missing_and_unexpected(self):
        expected, rows = records(321)
        rows[0][2] = "f"*96
        rows[1][1] = False
        rows.pop(2)
        rows.append([322, True, "a"*96])
        result = conversion.history(expected, rows)
        self.assertFalse(result["valid"])
        self.assertEqual([(e["version"], e["problem"]) for e in result["errors"]],
                         [(1, "checksum"), (2, "failed"), (3, "missing"), (322, "unknown")])

    def test_malformed_records(self):
        expected, rows = records()
        for bad in ([True, True, "1"*96], [1, 1, "1"*96], [1, True, "bad"], [2, True, "0"*96]):
            with self.assertRaises(snapshot.CheckpointError):
                conversion.history(expected, [bad, *rows[1:]])
        with self.assertRaises(snapshot.CheckpointError):
            conversion.history(expected, rows[::-1])

    def test_mixed_d02_rejected_and_cached_summary_ignored(self):
        expected, rows = records()
        rows[-1][2] = "b"*96
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            meta = dict(candidate="1"*40, binary_sha256="b"*64, ce="a"*40)
            (folder/"comparison.json").write_bytes(ledger.encode(dict(
                metadata=dict(meta, driver_clean=True, driver="f"*40))))
            (folder/"migrations.json").write_bytes(ledger.encode(dict(
                rails_source={}, sqlx_expected=expected, sqlx_applied=rows, sqlx_errors=[])))
            result = conversion.d02_input(folder, meta, {}, expected)
            self.assertEqual(result["history"]["errors"][0]["problem"], "checksum")
            for key in meta:
                with self.assertRaises(snapshot.CheckpointError):
                    conversion.d02_input(folder, dict(meta, **{key: "mismatch"}), {}, expected)
            with self.assertRaises(snapshot.CheckpointError):
                conversion.d02_input(folder, meta, {"different": {}}, expected)

    def test_content_filters_and_missing_fixture(self):
        def query(sql):
            if sql.startswith("SELECT count"):
                return b"0"
            return b"t" if "resource_group_id IS NOT NULL" in sql or "migration_runs" in sql else b"f"

        old = conversion.contents(query, 301)
        self.assertEqual(old["nonreplayable"], [])
        got = conversion.contents(query, 321)
        self.assertEqual(got["beyond_supported"], {"project_daily_fetches": 0})
        self.assertEqual(got["fixture_mismatches"], ["accounts", "projects", "wiki_commits", "wiki_edits"])
        self.assertEqual([(r["table"], r["column"]) for r in got["nonreplayable"]],
                         [("migration_runs", None), ("ci_jobs", "resource_group_id")])
        self.assertEqual(got["wiki_identity"], "not_checked")

    def test_failed_checks_are_not_driver_refusals(self):
        with patch.dict(conversion.GATES, {"reverse/schema.sh": "0"*64}):
            with self.assertRaises(snapshot.CheckpointError):
                conversion.gate("version", 320)
        with self.assertRaises(snapshot.CheckpointError):
            conversion.verify_binary(Path(__file__), "0"*64)

    def test_supported_source_still_requires_checkpoint(self):
        with tempfile.TemporaryDirectory() as folder:
            args = SimpleNamespace(binary=Path(__file__), candidate="a"*40, native=False,
                     binary_sha256=snapshot.digest(Path(__file__).read_bytes()), d02=folder, ce_source=folder)
            with (patch.object(conversion.schema, "sources", return_value=(b"", {conversion.MARKER: {}}, records()[0])),
                  patch.object(conversion.schema, "git", return_value=b"a"*40),
                  patch.object(conversion, "verify_drivers"), patch.object(conversion, "gate", return_value=True),
                  patch.object(conversion, "d02_input", return_value={"history": {"valid": True}}),
                  patch.object(conversion, "importer", return_value=True)):
                result = conversion.preflight(args)
        self.assertEqual(result["paired_prerequisites"], "needs_checkpoint")
        self.assertEqual(set(result["execution"].values()), {"not_run"})
        self.assertEqual(len(result["execution"]), 6)
        self.assertEqual(result["forward"]["installed_marker"], "unknown")


if __name__ == "__main__":
    unittest.main()
