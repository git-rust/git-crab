"""Offline controls for the source-only RSpec declaration catalog."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import rails_sources as rails


SPEC = "spec/models/note_spec.rb"
SHARED = "spec/support/shared_examples/note.rb"
HELPER = "spec/support/helper.rb"
OTHER = "spec/fixtures/input.rb"
BLOB = "a" * 40
FILES = {SPEC: BLOB, SHARED: "b" * 40, HELPER: "c" * 40, OTHER: "d" * 40}


def outputs():
    # Line, column, declaration name, parent site, block present, inside another block.
    return {
        SPEC: [[1, 7, "describe", 0, True, False], [2, 3, "context", 1, True, False],
               [3, 5, "it", 2, True, False], [4, 5, "it_behaves_like", 2, False, False],
               [6, 3, "xit", 1, False, False]],
        SHARED: [[1, 1, "shared_examples", 0, True, False], [2, 3, "specify", 1, True, True]],
        HELPER: [],
    }


class RailsSources(unittest.TestCase):
    def test_examples_and_inclusions_are_distinct(self):
        data = rails.report(FILES, outputs())
        self.assertEqual(data["sites"], dict(group=2, example=3, shared=1, include=1))
        self.assertEqual(data["selection"], dict(spec=1, support=2, outside=1))
        self.assertEqual(data["under_other_block"], 1)
        self.assertEqual(data["without_block"], 1)
        self.assertIsNone(data["native_collected"])
        self.assertEqual((data["product_attempts"], data["behavioral_passes"]), (0, 0))
        self.assertEqual(data["files"][OTHER]["selection"], "outside")
        self.assertNotIn("sites", data["files"][OTHER])
        self.assertEqual(data["files"][HELPER]["sites"], [])
        self.assertEqual(data["files"][SHARED]["sites"], outputs()[SHARED])

    def test_missing_and_unexpected_inputs(self):
        for name in outputs():
            data = outputs()
            del data[name]
            with self.assertRaises(ValueError):
                rails.report(FILES, data)
        with self.assertRaises(ValueError):
            rails.report(FILES, outputs() | {OTHER: []})

    def test_duplicate_or_reordered_site(self):
        for line in (1, 3):
            data = outputs()
            data[SPEC][3][0] = line
            with self.assertRaises(ValueError):
                rails.report(FILES, data)

    def test_bad_columns_names_or_flags(self):
        for index, value in ((0, True), (1, 0), (1, 4.5), (2, "puts"), (3, False), (3, -1),
                             (4, 1), (5, "dynamic")):
            data = outputs()
            data[SPEC][2][index] = value
            with self.assertRaises(ValueError):
                rails.report(FILES, data)

    def test_no_forward_reference_or_example_parent(self):
        for parent in (3, 4, 7):
            data = outputs()
            data[SPEC][3][3] = parent
            with self.assertRaises(ValueError):
                rails.report(FILES, data)

    def test_stale_parent_after_leaving_a_context(self):
        data = outputs()
        data[SPEC].append([9, 3, "it", 2, True, False])
        with self.assertRaises(ValueError):
            rails.report(FILES, data)

    def test_preserve_existing_files_and_reject_indirect_or_stale_evidence(self):
        data = rails.report(FILES, outputs())
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "report.json"
            receipt = rails.persist("write", path, data)
            self.assertEqual(rails.persist("verify", path, data), receipt)
            with self.assertRaises(FileExistsError):
                rails.persist("write", path, data)
            link = Path(root) / "other.json"
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                rails.persist("verify", link, data)
            with self.assertRaises(ValueError):
                rails.persist("verify", path, data | dict(product_attempts=1))

    def test_binding_all_inventory_paths(self):
        rows = [dict(kind="ce_spec", id=path, ce_blob=blob, ce_source=path+"#L1", suite="T01")
                for path, blob in FILES.items()]
        rails.match(rows, FILES)
        for key in ("ce_source", "ce_blob", "id", "suite", "kind"):
            with self.assertRaises(ValueError):
                rails.match(rows[1:] + [rows[0] | {key: "other"}], FILES)
        with self.assertRaises(ValueError):
            rails.match(rows + rows[:1], FILES)

    def test_projection_detects_changed_anchor_and_missing_support(self):
        data = rails.report(FILES, outputs())
        digest = rails.ledger.digest(rails.ledger.encode(data))
        for target in ("line", "path", "blob", "credit"):
            changed = deepcopy(data)
            if target == "line":
                changed["files"][SPEC]["sites"][0][0] += 1
            elif target == "path":
                del changed["files"][HELPER]
            elif target == "blob":
                changed["files"][SPEC]["blob"] = FILES[SHARED]
            else:
                changed["behavioral_passes"] = 1
            with self.assertRaises(ValueError):
                rails.check(changed, digest)


if __name__ == "__main__":
    unittest.main()
