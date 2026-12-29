"""Partial native QA discovery must partition IDs without inventing executed tests."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import ledger
import rspec
import rspec_catalog as catalog
import rspec_shared as shared
import test_rspec_shared as fixtures


class NativeSelection(TestCase):
    def setUp(self):
        self.rows = fixtures.declarations()
        self.plan = {r["id"]: dict(ce_blob="d" * 40, scenario_ids=[], required_legs=list(ledger.LEGS))
                     for r in self.rows}

    def baseline(self):
        return patch.object(catalog, "DECLARATIONS", ledger.digest(ledger.encode(self.rows)))

    def test_partial_report_cannot_drop_filtered_id(self):
        with self.baseline(), self.assertRaisesRegex(ValueError, "filter drift"):
            shared.reconcile(self.rows, self.rows[:1], self.plan, "smoke", extended=True)

    def test_pending_and_skipped_examples_remain_distinct(self):
        for state in ("pending", "skipped"):
            self.rows[1].update(tags=["smoke"], selection=state)
            with self.baseline():
                rows, counts = shared.reconcile(self.rows, self.rows, self.plan, "smoke", extended=True)
                self.assertEqual((counts["ready"], counts["filtered"]), (1, 0))
                self.assertEqual(rspec.totals(rows)["api"]["selection"], {"ready": 1, state: 1})
                with self.assertRaisesRegex(ValueError, "filter drift"):
                    shared.reconcile(self.rows, fixtures.selection(self.rows, "smoke"),
                                     self.plan, "smoke", extended=True)

    def test_unfiltered_does_not_use_a_tag_called_all(self):
        with self.baseline():
            rows, counts = shared.reconcile(self.rows, self.rows, self.plan, "all", extended=True)
            self.assertEqual((len(rows), counts["ready"]), (2, 2))
            with self.assertRaisesRegex(ValueError, "filter drift"):
                shared.reconcile(self.rows, fixtures.selection(self.rows, "all"), self.plan, "all", extended=True)

    def test_both_catalogs_have_distinct_pins(self):
        with self.baseline(), self.assertRaisesRegex(ValueError, "catalog drift"):
            shared.reconcile(self.rows, self.rows, self.plan, "all")

    def test_discovery_does_not_execute_runtime_skip(self):
        row = dict(id=catalog.METRICS, result="not_run", selection="ready")
        self.assertEqual(catalog.skip_site(row), "qa/qa/specs/features/api/8_monitor/metrics_spec.rb#L20")
        self.assertIsNone(catalog.skip_site(row | {"id": catalog.METRICS.replace("1:1:1:1", "1:1:2:1")}))
        self.assertEqual(row["result"], "not_run")


class SourcePartition(TestCase):
    def setUp(self):
        self.first, self.second = shared.FILES[:2]
        self.raw = {self.first: b"module QA\nend\n", self.second: b"  require 'parallel'\n"}
        self.keys = [self.first + "[1:1]", self.second + "[1:1]", self.second + "[1:2]"]
        self.plan = {key: dict(ce_blob="d" * 40, required_legs=list(ledger.LEGS)) for key in self.keys}
        self.blocked = {self.second: {"parallel": [1]}}

    def partition(self, raw):
        digest = ledger.digest(ledger.encode({key: ledger.digest(value) for key, value in self.raw.items()}))
        with (patch.object(catalog, "SOURCES", digest),
              patch.object(catalog, "BLOCKERS", ledger.digest(ledger.encode(self.blocked)))):
            return catalog.partition(raw, self.plan)

    def test_each_unloaded_id_keeps_family_and_dependency_site(self):
        selected, outside = self.partition(self.raw)
        self.assertEqual(list(selected), [self.keys[0]])
        self.assertEqual(set(outside), set(self.keys[1:]))
        self.assertEqual(outside[self.keys[2]]["family"], "browser_ui")
        self.assertEqual(outside[self.keys[1]]["lines"], {"parallel": [1]})
        self.assertEqual(outside[self.keys[1]]["required_legs"], list(ledger.LEGS))

    def test_omitted_or_changed_source_blocks_even_when_not_loaded(self):
        for raw in ({self.first: self.raw[self.first]}, self.raw | {self.second: b"# filtered\n"},
                    self.raw | {"./qa/helper.rb": b"unexpected"}):
            with self.assertRaisesRegex(ValueError, "source drift"):
                self.partition(raw)

    def test_changed_reviewed_boundary_fails_before_invoking_rspec(self):
        self.blocked[self.second]["parallel"] = [2]
        with self.assertRaisesRegex(ValueError, "dependency drift"):
            self.partition(self.raw)

    def test_independent_source_tree_vs_scoped_ids(self):
        tree = ("qa/" + self.first[2:] + "\nqa/" + self.second[2:] + "\n").encode()
        files = catalog.spec_files(tree + b"qa/features/shared_context.rb\n", self.keys)
        self.assertEqual(files, [self.first, self.second])
        for changed in (tree.splitlines()[0], tree + b"qa/qa/specs/features/api/new_spec.rb\n"):
            with self.assertRaisesRegex(ValueError, "spec file drift"):
                catalog.spec_files(changed, self.keys)

    def test_f01_validation_covers_the_entire_extended_plan(self):
        plan = {}
        blobs = {}
        for key in rspec.pinned():
            file = key.split("[")[0]
            blobs[file] = "d" * 40
            plan[key] = dict(id=key, ce_source="qa/" + file[2:] + "#L1", ce_blob=blobs[file], kind="qa",
                             suite="T01", required_legs=list(ledger.LEGS), disposition="required", exclusion=None)
        self.assertEqual((len(shared.subset(plan, blobs, extended=True)), len(blobs)), (368, 212))
        unloaded = next(k for k in plan if "distributed_reads_spec.rb[" in k)
        plan[unloaded]["ce_blob"] = "e" * 40
        with self.assertRaisesRegex(ValueError, "wrong T01"):
            shared.subset(plan, blobs, extended=True)

    def test_partial_catalog_rejects_lost_and_overlapping_dispositions(self):
        scope = {"gitcrab_sha": "a" * 40, "approved": False, "plan_sha256": "b" * 64}
        output = Path(self.enterContext(TemporaryDirectory())) / "example.json"
        args = SimpleNamespace(ce_source=Path("ce"), scope=Path("scope"), scope_receipt="c" * 64,
                               gem_cache=Path("cache"), out=output,
                               catalog="extended", tag="smoke", mode="verify")
        for missing in (self.keys, self.keys[1:2]):
            partial = dict(examples=[dict(id=self.keys[0])], unloaded=dict.fromkeys(missing))
            with (patch.object(shared.coverage_audit, "pinned", return_value=scope),
                  patch.object(rspec, "read_plan", return_value=(scope, self.plan)),
                  patch.object(shared, "collect", return_value=partial),
                  self.assertRaisesRegex(ValueError, "overlapping QA dispositions")):
                shared.run(args)

    def test_coexisting_dependencies_keep_their_own_sites(self):
        raw = b"  include Runtime::Fixtures\n  using RSpec::Parameterized::TableSyntax\n  with_them do\n"
        self.assertEqual(catalog.markers(raw), {"qa_extensions": [1], "rspec_parameterized": [2, 3]})
