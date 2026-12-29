"""T01 offline controls for the frontend source inventory. No Node or CE service required."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import jest_sources as src
import ledger

PATH = "spec/frontend/user_spec.js"
HELPER = "spec/frontend/setup.js"
BLOB = "1"*40
FILES = {PATH: BLOB, HELPER: "2"*40}


def anchor(path):
    return dict(kind="ce_jest", suite="T01", id=path, ce_source=path+"#L1", ce_blob=FILES[path])


def site(line=2, **updates):
    return dict(dict(at=[line, 1], kind="test", callee="it", parents=[], selection="default",
                     dynamic=False, shadow=False, table=None), **updates)


def projection(*sites):
    return src.reconcile(FILES, [dict(blob=BLOB, sites=list(sites))])


class JestSources(unittest.TestCase):
    def test_exact_f01_file_set(self):
        rows = [anchor(p) for p in FILES]
        src.match(rows, FILES)
        for changed in (rows[:1], rows+[rows[0]], [rows[1], rows[1]], rows+[dict(rows[0], id="more")]):
            with self.assertRaises(ValueError):
                src.match(changed, FILES)

    def test_anchor_is_not_just_a_filename(self):
        for field, value in (("ce_blob", "3"*40), ("ce_source", PATH+"#L2"), ("suite", "T03")):
            with self.assertRaises(ValueError):
                src.match([anchor(HELPER), anchor(PATH) | {field: value}], FILES)

    def test_match_both_extensions_and_keep_other_files(self):
        for suffix in ("x_spec.js", "x.spec.js", "nested/x_spec.js"):
            self.assertTrue(src.selected("spec/frontend/"+suffix))
        for name in ("spec/frontend/something.js", "spec/frontend/x_spec.jsx", "spec/frontend/x_spec.js.snap",
                     "ee/spec/frontend/x_spec.js", "spec/frontend/xspec.js"):
            self.assertFalse(src.selected(name))
        report = projection(site())
        self.assertEqual(len(report["files"]), 2)
        self.assertEqual(report["files"][HELPER]["status"], "outside_glob")
        self.assertEqual(report["counts"]["test_sites"], 1)
        self.assertEqual(report["product_attempts"], 0)
        self.assertEqual(report["behavioral_passes"], 0)

    def test_empty_and_indirect_modules_do_not_disappear(self):
        for items in ([], [site(shadow=True, dynamic=True)]):
            report = projection(*items)
            self.assertEqual(report["files"][PATH]["status"], "no_test_site")
            self.assertEqual(report["counts"]["test_sites"], 0)
            self.assertEqual(report["counts"]["shadowed"], len(items))

    def test_each_table_is_one_site_not_runtime_examples(self):
        report = projection(site(1, kind="suite", callee="describe.each", table=12),
                            site(parents=[[1, 1]], callee="it.each", table=3), site(3, selection="skip"))
        self.assertEqual(report["counts"]["test_sites"], 2)
        self.assertEqual(report["counts"]["suite_sites"], 1)
        self.assertEqual(report["counts"]["tables"], 2)
        self.assertEqual(report["selection"]["skip"], 1)

    def test_reject_partial_substituted_or_extra_parse(self):
        good = dict(blob=BLOB, sites=[site()])
        for rows in ([], [good, good], [dict(good, blob="2"*40)], [dict(good, votes=1)]):
            with self.assertRaises(ValueError):
                src.reconcile(FILES, rows)

    def test_invalid_parent_or_duplicate_site(self):
        for items in ([site(), site()], [site(), site(3, parents=[[2, 1]])],
                      [site(parents=[[1, 1]])], [site(2), site(1)]):
            with self.assertRaises(ValueError):
                projection(*items)

    def test_invalid_metadata_or_unexpected_output(self):
        for change in (dict(at=[True, 1]), dict(at=[0, 1]), dict(dynamic=0), dict(selection="passed"),
                       dict(table=True), dict(table="skip"), dict(title="not part of projection")):
            with self.assertRaises(ValueError):
                projection(site(**change))

    def test_detect_projection_drift_even_with_matching_source_counts(self):
        files = projection(site())["files"]
        expected = ledger.digest(ledger.encode(files))
        src.check_projection(files, expected)
        for changes in ([], [site(3)], [site(dynamic=True)], [site(callee="test")]):
            with self.assertRaises(ValueError):
                src.check_projection(projection(*changes)["files"], expected)

    def test_replay_recomputes_bytes_including_the_blocked_boundary(self):
        report = projection(site())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"report.json"
            src.persist("write", path, report)
            src.persist("verify", path, report)
            with self.assertRaises(FileExistsError):
                src.persist("write", path, report)
            for change in ("event", "helper", "credit"):
                altered = deepcopy(report)
                if change == "event":
                    altered["files"][PATH]["sites"][0]["at"][0] += 1
                elif change == "helper":
                    del altered["files"][HELPER]
                else:
                    altered["behavioral_passes"] = 1
                path.write_bytes(ledger.encode(altered))
                with self.assertRaises(ValueError):
                    src.persist("verify", path, report)
