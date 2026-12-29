"""T01. Native registration checks with no Node packages required by CI."""
import tempfile
import unittest
from pathlib import Path

import jest_shared as shared
import ledger


def registration():
    return [dict(spec=spec, line=line, parents=["component", "context"], title="same", mode="default")
            for spec, (lines, rows) in shared.TABLES.items() for line in lines for _ in rows]


class JestShared(unittest.TestCase):
    def test_equal_titles_keep_distinct_source_rows(self):
        report = shared.project(registration(), "all")
        self.assertEqual(len(report["examples"]), 29)
        self.assertEqual(len(set(x["id"] for x in report["examples"])), 29)
        self.assertEqual([x["row"] for x in report["examples"][:3]], [4, 9, 17])
        self.assertEqual(report["selected"], 29)
        self.assertEqual(report["behavioral_passes"], 0)
        self.assertEqual(report["attempted"], 0)
        self.assertEqual(report["blocked_legs"], list(ledger.LEGS))

    def test_filtered_and_zero_selection_retain_every_example(self):
        for selection, expected in (("group", 9), ("snippets", 20), ("none", 0)):
            report = shared.project(registration(), selection)
            self.assertEqual(report["selected"], expected)
            self.assertEqual(report["filtered"], 29-expected)
            self.assertEqual(len(report["examples"]), 29)
            self.assertEqual(report["blocked"], not expected)

    def test_missing_extra_or_reordered_table(self):
        rows = registration()
        for bad in (rows[1:], rows+[rows[-1]], rows[1:]+rows[:1], []):
            with self.assertRaises(ValueError):
                shared.project(bad, "all")

    def test_wrong_input_frame_or_runtime_metadata(self):
        for change in (dict(spec="outside.js"), dict(line=20), dict(line=True),
                       dict(title=""), dict(mode="skip"), dict(parents=[]), dict(passed=True)):
            rows = registration()
            rows[0].update(change)
            with self.assertRaises(ValueError):
                shared.project(rows, "all")

    def test_helper_bytes_are_pinned_before_import(self):
        with self.assertRaises(ValueError):
            shared.check_inputs({})
        with self.assertRaises(ValueError):
            shared.check_inputs(dict.fromkeys(shared.INPUTS, b"wrong"))

    def test_module_projection_rejects_missing_or_changed_dependency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/"source"
            root.mkdir()
            module = root/"index.js"
            module.write_bytes(b"fixture")
            expected = ledger.digest(ledger.encode({"index.js": ledger.digest(b"fixture")}))
            shared.stage_modules(root, Path(tmp)/"copy", expected)
            self.assertEqual((Path(tmp)/"copy"/"index.js").read_bytes(), b"fixture")
            with self.assertRaises(ValueError):
                shared.stage_modules(root/"absent", Path(tmp)/"other", expected)
            module.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                shared.stage_modules(root, Path(tmp)/"different", expected)

    def test_blocked_mode_rejects_credit_and_filters_on_replay(self):
        report = shared.project(registration(), "none")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"report.json"
            shared.jest_sources.persist("write", path, report)
            for changed in (dict(report, behavioral_passes=1), dict(report, blocked=False),
                            shared.project(registration(), "group")):
                path.write_bytes(ledger.encode(changed))
                with self.assertRaises(ValueError):
                    shared.jest_sources.persist("verify", path, report)

    def test_unexpected_dependency_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"linked").symlink_to(root/"absent")
            with self.assertRaises(ValueError):
                shared.stage_modules(root, root/"dest", ledger.digest(ledger.encode({})))
