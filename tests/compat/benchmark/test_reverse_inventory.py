"""Offline checks for D05 migration impact and its retained D02 evidence."""
from hashlib import sha384
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import ledger
import reverse_inventory as reverse
import schema
import snapshot

ABSENT = {95, 103, 147, 149, 150, 152, 155, 156, 157, 160, 162, 166, 167, 168, 171, 172, 173,
          175, 177, 180, 181, 182, 227, 278, 282, 283, 312, 313, 314}


def history(end):
    expected = {n: dict(source=f"migrations/{n:04d}_control.sql", sha384=f"{n:096x}")
                for n in range(1, min(320, end) + 1) if n not in ABSENT}
    for item in reverse.review():
        if item["version"] <= end:
            expected[item["version"]] = {k: item[k] for k in ("source", "sha384")}
    archive = dict(rails_source={}, sqlx_errors=[], sqlx_expected={str(n): r for n, r in expected.items()},
                   sqlx_applied=[[n, True, r["sha384"]] for n, r in expected.items()])
    return expected, archive


def keys():
    return {(kind, "public", rel, name) for item in reverse.review()
            for _, kind, rel, name in item["objects"]}


class ReverseInventory(unittest.TestCase):
    def test_pinned_targets_have_distinct_catalog_keys_and_source_lines(self):
        rows = reverse.review()
        self.assertEqual(len(rows), 41)
        self.assertEqual(len(keys()), 100)
        self.assertEqual({row["source"] for row in rows},
                         {str(p.relative_to(schema.ROOT)) for p in (schema.ROOT / "migrations").glob("*.sql")
                          if 320 < int(p.name.split("_")[0]) <= 383})
        self.assertEqual(len(keys()), sum(len(item["objects"]) for item in rows))
        for item in rows:
            path = schema.ROOT / item["source"]
            self.assertEqual(path.parent, schema.ROOT / "migrations")
            self.assertEqual(int(path.name.split("_")[0]), item["version"])
            sql = path.read_bytes()
            self.assertEqual(sha384(sql).hexdigest(), item["sha384"])
            lines = sql.decode().splitlines()
            for line, kind, rel, name in item["objects"]:
                self.assertGreater(line, 0)
                self.assertIn((name or rel).split("(")[0], lines[line - 1])

    def test_supported_prefixes_and_first_unsupported(self):
        for version in (311, 315, 320):
            result = reverse.inspect(*history(version), {}, set(), True)
            self.assertEqual(result["impact"], [])
            self.assertIsNone(result["first_unsupported"])
            self.assertEqual(result["behavioral_passes"], 0)
            self.assertEqual(set(result["execution"].values()), {"not_run"})
        result = reverse.inspect(*history(321), {}, keys(), False)
        self.assertEqual(result["first_unsupported"], 321)
        self.assertEqual(result["impact"][0]["objects"], [[1, "table", "project_daily_fetches", ""]])

    def test_all_later_migrations_including_index_only_changes(self):
        result = reverse.inspect(*history(383), {}, keys(), False)
        impact = {item["version"]: item for item in result["impact"]}
        self.assertEqual(list(impact), sorted(impact))
        self.assertEqual(len(impact), 41)
        self.assertIn([2, "index", "reviews", "reviews_project_author"], impact[367]["objects"])
        self.assertEqual(impact[383]["objects"], [[2, "column", "user_preferences", "projects_sort"]])
        self.assertEqual(len(result["without_file"]), 22)
        self.assertIn(329, result["without_file"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(set(result["execution"].values()), {"not_run"})

    def test_missing_source_and_matching_missing_row(self):
        for target in (317, 338):
            expected, archive = history(383)
            del expected[target], archive["sqlx_expected"][str(target)]
            archive["sqlx_applied"] = [r for r in archive["sqlx_applied"] if r[0] != target]
            with self.assertRaises(ValueError):
                reverse.inspect(expected, archive, {}, keys(), False)

    def test_modified_migration_even_when_archive_agrees(self):
        expected, archive = history(383)
        expected[383]["sha384"] = archive["sqlx_applied"][-1][2] = "f"*96
        with self.assertRaises(ValueError):
            reverse.inspect(expected, archive, {}, keys(), False)

    def test_invalid_sqlx_history_and_stale_summaries(self):
        expected, archive = history(383)
        applied = archive["sqlx_applied"]
        altered = [383, True, "0"*96]
        for rows in (applied[::-1], applied[:-1], applied + [applied[-1]],
                     [*applied[:-1], altered], [*applied[:-1], [383, False, applied[-1][2]]]):
            with self.assertRaises((ValueError, snapshot.CheckpointError)):
                reverse.inspect(expected, archive | dict(sqlx_applied=rows), {}, keys(), False)
        for override in (dict(sqlx_errors=[{}]), dict(rails_source={"1": {}}), dict(sqlx_expected={})):
            with self.assertRaises(ValueError):
                reverse.inspect(expected, archive | override, {}, keys(), False)

    def test_unreviewed_tail_and_contradictory_gate(self):
        expected, archive = history(383)
        with self.assertRaises(ValueError):
            reverse.inspect(expected, archive, {}, keys(), True)
        expected[384] = archive["sqlx_expected"]["384"] = dict(source="migrations/0384_new.sql", sha384="a"*96)
        archive["sqlx_applied"].append([384, True, "a"*96])
        with self.assertRaises(ValueError):
            reverse.inspect(expected, archive, {}, keys(), False)

    def test_exact_native_target_required(self):
        target = ("column", "public", "user_preferences", "projects_sort")
        for replacement in (("column", "other", *target[2:]), ("column", "public", "other", target[-1]),
                            ("index", *target[1:])):
            with self.assertRaises(ValueError):
                reverse.inspect(*history(383), {}, keys() - {target} | {replacement}, False)

    def test_duplicate_catalog_key_or_missing_history_table(self):
        entry = ledger.encode(["table", "public", "_sqlx_migrations", "", {}])
        self.assertEqual(len(reverse.catalog(entry)), 1)
        for bad in (b"", entry + entry, entry + ledger.encode(["table", "public", "projects", "", False])):
            with self.assertRaises(ValueError):
                reverse.catalog(bad)

    def test_d02_identity_and_historical_driver_blobs(self):
        args = SimpleNamespace(candidate="1"*40, binary_sha256="b"*64)
        driver = "2"*40
        files = ("schema.py", "schema_inventory.sql", "snapshot.py")
        meta = dict(candidate=args.candidate, binary_sha256=args.binary_sha256, migrations_tree="3"*40,
                    driver_clean=True, driver=driver, ce=schema.CE, structure_sha256=schema.STRUCTURE,
                    version="19.6.2", driver_files={p: ledger.digest((schema.HERE / p).read_bytes()) for p in files})

        def git(repo, command, argument, path=None):
            if command == "rev-parse":
                return b"3"*40
            return (schema.HERE / Path(path).name).read_bytes() if path.startswith(driver+":") else b"old"

        with patch.object(schema, "git", git):
            reverse.bind(args, meta)
            for key, wrong in (("driver", "f"*40), ("driver_files", {}), ("driver_clean", 1),
                               ("ce", "a"*40), ("version", "19.6.3"), ("structure_sha256", "0"*64),
                               ("candidate", "0"*40), ("binary_sha256", "f"*64), ("migrations_tree", "a"*40)):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    reverse.bind(args, meta | {key: wrong})

    def test_receipt_rejects_replaced_or_indirect_inputs(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            content = {n: n.encode() for n in reverse.FILES}
            for file, raw in content.items():
                (folder / file).write_bytes(raw)
            receipt = ledger.digest(b"".join(f"{ledger.digest(v)}  {k}\n".encode() for k, v in content.items()))
            self.assertEqual(reverse.evidence(folder, receipt), content)
            target = folder / "migrations.json"
            target.write_bytes(b"{}")
            with self.assertRaises(ValueError):
                reverse.evidence(folder, receipt)
            target.unlink()
            target.symlink_to(folder / "comparison.json")
            with self.assertRaises(ValueError):
                reverse.evidence(folder, receipt)

    def test_review_pin_rejects_drift(self):
        with patch.object(reverse, "REVIEW_SHA256", "0"*64), self.assertRaises(ValueError):
            reverse.review()


if __name__ == "__main__":
    unittest.main()
