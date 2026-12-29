"""Offline controls for shared CE discovery and RSpec's empty-filter boundary."""

from pathlib import Path
import sys
import tempfile
from unittest import TestCase
from unittest.mock import patch

import ledger
import rspec
import rspec_shared as shared


def declarations():
    result = []
    for context in (1, 2):
        file = shared.FILES[0]
        result.append(dict(id=f"{file}[1:{context}:1]", title=f"shared example {context}",
                           line=8, file=file, included=[f"{file}:{10 + context}"],
                           selection="ready", category="pipeline_composition",
                           tags=["smoke"] if context == 1 else [], flags=None))
    return result


def selection(rows, tag):
    return [dict(row, selection="ready" if tag in row["tags"] else "filtered") for row in rows]


class Selection(TestCase):
    def setUp(self):
        self.rows = declarations()
        self.plan = {row["id"]: dict(ce_blob="a" * 40, scenario_ids=[], required_legs=list(ledger.LEGS))
                     for row in self.rows}
        self.pin = patch.object(shared, "DECLARATIONS", ledger.digest(ledger.encode(self.rows)))
        self.pin.start()
        self.addCleanup(self.pin.stop)

    def test_selected_and_filtered_share_definition(self):
        rows, counts = shared.reconcile(self.rows, selection(self.rows, "smoke"), self.plan, "smoke")
        self.assertEqual(counts, dict(collected=2, shared=2, ready=1, filtered=1))
        self.assertEqual(rows[0]["definition"], rows[1]["definition"])
        self.assertNotEqual(rows[0]["included"], rows[1]["included"])
        self.assertEqual([r["result"] for r in rows], ["not_run", "not_run"])
        self.assertEqual(rspec.totals(rows)["api"]["attempted"], 0)

    def test_zero_ready_retains_every_record_and_still_blocks(self):
        filtered = selection(self.rows, "no_match")
        rows, counts = shared.reconcile(self.rows, filtered, self.plan, "no_match")
        self.assertEqual(counts, dict(collected=2, shared=2, ready=0, filtered=2))
        with self.assertRaises(rspec.ZeroSelection) as caught:
            rspec.runnable(rows)
        self.assertEqual(caught.exception.examples, rows)
        self.assertEqual(rspec.totals(rows)["api"]["skipped"], 2)

    def test_zero_selected_is_not_zero_collected(self):
        for rows in ([], self.rows, selection(self.rows[:1], "no_match")):
            with self.assertRaisesRegex(ValueError, "filter drift"):
                shared.reconcile(self.rows, rows, self.plan, "no_match")
        with self.assertRaisesRegex(ValueError, "zero examples collected"):
            rspec.catalog([], set())

    def test_unfiltered_drift_even_when_filtered_out(self):
        for change in (dict(included=[]), dict(line=10), dict(title="changed"), dict(tags=["smoke"])):
            rows = [self.rows[0], self.rows[1] | change]
            with self.assertRaisesRegex(ValueError, "catalog drift"):
                shared.reconcile(rows, selection(rows, "smoke"), self.plan, "smoke")

    def test_silent_fallback_or_changed_inclusion_fails(self):
        filtered = selection(self.rows, "smoke")
        for changed in (self.rows, filtered[::-1], [filtered[0], dict(filtered[1], included=[])],
                        [filtered[0], dict(filtered[1], selection="skipped")]):
            with self.assertRaisesRegex(ValueError, "filter drift"):
                shared.reconcile(self.rows, changed, self.plan, "smoke")

    def test_declaration_must_belong_to_definition_or_inclusion(self):
        row = dict(self.rows[0], file=shared.FILES[1], included=[shared.FILES[2] + ":40"])
        with self.assertRaisesRegex(ValueError, "invalid RSpec metadata"):
            rspec.resolve([row], {row["id"]})


class Sources(TestCase):
    def test_qa_subset_matches_locked_families(self):
        blobs = {name: "a" * 40 for name in shared.FILES}
        plan = {}
        for key in rspec.pinned():
            file = key.split("[")[0]
            if file in blobs:
                plan[key] = dict(id=key, ce_source="qa/" + file[2:] + "#L1", ce_blob=blobs[file], kind="qa",
                                 suite="T01", required_legs=list(ledger.LEGS), disposition="required", exclusion=None)
        selected = shared.subset(plan, blobs)
        counts = rspec.reconcile(selected)
        self.assertEqual([counts[k]["collected"] for k in rspec.FAMILIES], [13, 34])
        key, row = next(iter(plan.items()))
        for change in (dict(ce_blob="b" * 40), dict(suite="T02"), dict(id=key + "1"),
                       dict(required_legs=["A"]), dict(disposition="excluded")):
            with self.assertRaisesRegex(ValueError, "wrong T01"):
                shared.subset({**plan, key: row | change}, blobs)
        del plan[key]
        with self.assertRaisesRegex(ValueError, "incomplete T01"):
            shared.subset(plan, blobs)

    def test_missing_and_modified_packages(self):
        payload = {name: name.encode() for name in shared.GEMS}
        lock = ("QA\nCHECKSUMS\n" + "\n".join(f"  {n} (3.13.0) sha256={ledger.digest(v)}"
                                                  for n, v in payload.items()) + "\nBUNDLED WITH\n").encode()
        with tempfile.TemporaryDirectory() as work, patch.object(rspec, "GEMS", ledger.digest(lock)):
            cache = Path(work)
            with self.assertRaisesRegex(ValueError, "missing or invalid offline package"):
                shared.packages(lock, cache)
            for name, raw in payload.items():
                (cache / f"{name}-3.13.0.gem").write_bytes(raw)
            self.assertEqual(shared.packages(lock, cache), payload)
            (cache / "rspec-core-3.13.0.gem").write_bytes(b"modified")
            with self.assertRaisesRegex(ValueError, "changed offline package"):
                shared.packages(lock, cache)
            with self.assertRaisesRegex(ValueError, "changed QA dependency lock"):
                shared.packages(lock + b"\n", cache)

    def test_complete_zero_ready_report_is_blocked_with_family_totals(self):
        scope = dict(gitcrab_sha="1" * 40, approved=False, plan_sha256="2" * 64,
                     counts=dict(qa=368, ce_spec=10, ce_jest=20, ce_qa_file=30))
        examples = [dict(id=key, family=rspec.source_family(key), selection="filtered",
                         result="not_run", translated_case=None) for key in rspec.pinned()]
        with tempfile.TemporaryDirectory() as work:
            output = Path(work) / "zero.json"
            args = ["rspec.py", "--scope", work, "--ce-source", work, "--out", str(output)]
            with (patch.object(sys, "argv", args), patch.object(rspec, "read_plan", return_value=(scope, {})),
                  patch.object(rspec, "discover", side_effect=rspec.ZeroSelection(examples)),
                  patch("builtins.print")):
                self.assertEqual(rspec.main(), 1)
            report = ledger.decode(output.read_bytes())
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["blocker"], "zero runnable examples selected")
        self.assertEqual(report["examples"], examples)
        self.assertEqual(report["families"]["api"]["skipped"], 93)
        self.assertEqual(report["families"]["browser_ui"]["skipped"], 275)
        self.assertEqual(report["sources"]["ce_qa_file"]["examples"]["attempted"], 0)

    def test_wrong_ruby_blocks_before_archive(self):
        def command(args, _cwd, _env, _stage):
            if "rev-parse" in args:
                return ledger.CE.encode()
            if "ls-tree" in args:
                return b""
            if args[0] == "ruby":
                return b"3.4.5"
            raise AssertionError("unexpected dependency or archive access")

        with patch.object(rspec, "command", command), self.assertRaisesRegex(ValueError, "Ruby drift"):
            rspec.discover(Path("."), {})
