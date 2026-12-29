"""T01 checks for the native full QA catalog. No QA installation needed."""
from pathlib import Path
import tempfile
import unittest

import ledger
import rspec_modules as modules


class QaModules(unittest.TestCase):
    def test_exact_dependencies_and_versions_only(self):
        names = {"alpha", "beta"}
        lines = ["  alpha (1.2) sha256="+"1"*64, "  beta (2.1) sha256="+"2"*64]
        pins = modules.pins(lines, names)
        self.assertEqual(pins, {"alpha-1.2": "1"*64, "beta-2.1": "2"*64})
        for altered in (lines[:1], lines+lines[:1], lines+[lines[0].replace("1.2", "1.3")],
                        [lines[0], lines[1][:-1]], [lines[0], lines[1].replace("beta", "../beta")]):
            with self.assertRaises(ValueError):
                modules.pins(altered, names)

    def test_cache_is_checked_before_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pin = {"native-1.0": ledger.digest(b"original")}
            path = root/"native-1.0.gem"
            with self.assertRaises(ValueError):
                modules.packages(root, pin)
            path.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                modules.packages(root, pin)
            path.write_bytes(b"original")
            self.assertEqual(modules.packages(root, pin), {"native-1.0": b"original"})

    def test_file_markers_cannot_stand_in_for_native_discovery(self):
        with self.assertRaises(ValueError):
            modules.check_catalog([], set())
        with self.assertRaises(ValueError):
            modules.check_catalog([dict(id="spec[1]")]*368, {"spec[1]"})

    def test_filter_projection_preserves_every_other_field(self):
        rows = [dict(id="a", tags=["smoke"], selection="ready"), dict(id="b", tags=[], selection="ready")]
        filtered = [rows[0], dict(rows[1], selection="filtered")]
        modules.check_filter(rows, filtered, "smoke")
        for changed in (rows, filtered[:1], filtered[::-1], [rows[0], dict(filtered[1], title="extra")]):
            with self.assertRaises(ValueError):
                modules.check_filter(rows, changed, "smoke")

    def test_zero_selection_keeps_ids(self):
        rows = [dict(id="a", tags=[], selection="ready")]
        modules.check_filter(rows, [dict(rows[0], selection="filtered")], "no_match")
        with self.assertRaises(ValueError):
            modules.check_filter(rows, [], "no_match")

    def test_separate_definition_and_declaration_blobs(self):
        bindings = {"./spec.rb": "a"*40, "./context.rb": "b"*40}
        row = dict(id="./spec.rb[1]", file="./context.rb", line=3, included=["./spec.rb:2"])
        origin = modules.locations(row, bindings, {"./spec.rb": 2, "./context.rb": 3})
        self.assertEqual(origin["definition_blob"], "b"*40)
        self.assertEqual(origin["declaration_blob"], "a"*40)
        self.assertEqual(origin["inclusion_blobs"], ["a"*40])
        for change in (dict(line=4), dict(file="./other.rb"), dict(included=["./spec.rb:3"])):
            with self.assertRaises(ValueError):
                modules.locations(dict(row, **change), bindings, {"./spec.rb": 2, "./context.rb": 3})

    def test_staged_inputs_cannot_skip_a_helper(self):
        with self.assertRaises(ValueError):
            modules.check_sources({})
        with self.assertRaises(ValueError):
            modules.check_sources(dict.fromkeys(modules.HELPERS, b"wrong"))
