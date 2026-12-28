"""No local binding may create a vote or invent an unobserved matrix cell."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import case_links as links
import ledger

ROUTE = "GET /projects/:id"
SOURCE, BINARY = "a"*40, "b"*64


def case(name="read", role="reporter", state="private"):
    return dict(case_id=name, domain="W03", client="rest-v4", role=role, data_state=state,
                config="project", driver="git", legs=list(ledger.LEGS),
                steps=[dict(id="before", kind="read"), dict(id="after", kind="readback")])


def calls():
    return [(n, dict(selector="read", step=step, id=ROUTE, state="called", current=True,
                     name="content.json")) for n, step in enumerate(("before", "after"), 1)]


def contract():
    return dict(kind="rest", id=ROUTE, domain="W03", fixture=None, roles=[], data_states=[],
                clients=[], scenario_ids=[], disposition="required", ce_source="lib/api/projects.rb#L1")


class BindingTests(unittest.TestCase):
    def test_exact_step_lines(self):
        self.assertEqual(list(links.complete([case()], reversed(calls()))), [(ROUTE, case(), [1, 2])])

    def test_partial_or_stale_never_becomes_a_proposal(self):
        for change in (dict(state="skipped"), dict(current=False), dict(state="blocked")):
            rows = calls()
            rows[-1][1].update(change)
            self.assertEqual(list(links.complete([case()], rows)), [])

    def test_missing_duplicate_or_substituted_steps(self):
        changed = calls()
        changed[-1][1]["step"] = "elsewhere"
        for rows in (calls()[:1], calls() + calls()[:1], changed):
            with self.assertRaises(ValueError):
                list(links.complete([case()], rows))

    def test_multiple_endpoints_cannot_share_a_single_case(self):
        rows = calls()
        rows[-1][1]["id"] = "POST /projects"
        with self.assertRaises(ValueError):
            list(links.complete([case()], rows))

    def test_reject_shortened_legs(self):
        spec = case()
        spec["legs"].pop()
        with self.assertRaises(ValueError):
            list(links.complete([spec], calls()))

    def test_preserve_manual_decisions(self):
        row = dict(contract(), clients=["reviewed"])
        self.assertEqual(links.propose(row, [(case(), {})]), (None, "already_reviewed"))
        self.assertEqual(links.propose(dict(contract(), domain="W02"), [(case(), {})]),
                         (None, "owner_review"))

    def test_role_matrix_cannot_cross_absent_state(self):
        pairs = [(case(), {}), (case("private-write", "owner", "new"), {})]
        self.assertEqual(links.propose(contract(), pairs), (None, "missing_combination"))
        pairs += [(case("private-owner", "owner"), {}), (case("read-new", "reporter", "new"), {})]
        draft, reason = links.propose(contract(), pairs)
        self.assertIsNone(reason)
        self.assertEqual(draft["roles"], ["owner", "reporter"])
        self.assertNotIn("implementation", draft)
        self.assertNotIn("disposition", draft)

    def test_multiple_fixture_types_need_review(self):
        pair = [(case(), {}), (dict(case("other"), config="public"), {})]
        self.assertEqual(links.propose(contract(), pair), (None, "multiple_fixtures"))

    def test_run_metadata_must_match(self):
        summary = dict(current_source_sha=SOURCE, current_binary_sha256=BINARY)
        for args in (("4"*40, BINARY), (SOURCE, "4"*64)):
            with self.assertRaises(ValueError):
                links.collect(summary, b"", Path("."), *args)

    def test_render_preserves_source_and_withholds_credit(self):
        row = contract()
        args = SimpleNamespace(scope=None, scope_receipt="1"*64, source_sha=SOURCE,
                               binary_sha256=BINARY, selector_receipt="2"*64)
        lock = dict(counts=dict(rest=1), plan_sha256="3"*64)
        with patch.object(links.inventory, "previous", return_value=[row]):
            files = links.render(args, lock, {ROUTE: [(case(), {"lines": [1, 2]})]}, {("rest", ROUTE)})
            for group in ({}, {"unregistered": [(case(), {})]}):
                with self.assertRaises(ValueError):
                    links.render(args, lock, group, {("rest", ROUTE)})
        self.assertEqual(row, contract())
        self.assertEqual(ledger.decode(files["sources.jsonl"])["source"], row["ce_source"])
        summary = ledger.decode(files["summary.json"])
        self.assertEqual(summary["behavioral_passes"], 0)
        self.assertIs(summary["approved"], False)
        self.assertEqual(summary["blocked_legs"], list(ledger.LEGS))

    def test_duplicate_case_in_another_report_is_rejected(self):
        item = dict(module="content", name="content.json", current=True, source_sha_declared=SOURCE,
                    binary_sha256=BINARY, driver_sha=SOURCE, sha256="d"*64)
        report = dict(current_source_sha=SOURCE, current_binary_sha256=BINARY, reports=[item, item])
        raw = b"".join(ledger.encode(r) for _, r in calls())
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / item["name"]).write_bytes(ledger.encode({"profile": [case()]}))
            with self.assertRaisesRegex(ValueError, "more than one"):
                links.collect(report, raw, Path(tmp), SOURCE, BINARY)


if __name__ == "__main__":
    unittest.main()
