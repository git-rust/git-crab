"""Reconcile pinned RSpec identities with independent source-table witnesses."""
import unittest

import ledger
import rspec_parameters as parameters

PATH = "qa/qa/specs/features/browser_ui/5_package/project_spec.rb"
FILE = "./" + PATH[3:]
BLOB = "a" * 40


def examples():
    for index, name in enumerate(("owner", "developer"), 1):
        key = FILE + f"[1:1:{index}:1]"
        dataset = dict(syntax="hash", where=5, with_them=10, row=5 + index, name=name,
                       values={"role": {"symbol": name}})
        source = dict(line=12, title="reads one project", scoped_id=f"1:1:{index}:1", dataset=dataset)
        plan = dict(id=key, ce_blob=BLOB, ce_source=PATH + "#L1", suite="T01", disposition="required",
                    required_legs=list(ledger.LEGS), exclusion=None)
        discovered = dict(id=key, definition_blob=BLOB, declaration_blob=BLOB, definition=PATH + "#L12",
                          expectation=f"project {name} reads one project", included=[], selection="ready",
                          family="browser_ui", result="not_run", category="project", tags=[], flags=None)
        yield key, source, plan, discovered


class Tables(unittest.TestCase):
    def setUp(self):
        self.rows = list(examples())
        self.keys = [row[0] for row in self.rows]
        self.parsed = {PATH: [row[1] for row in self.rows]}
        self.plan = {row[0]: row[2] for row in self.rows}
        self.discovered = [row[3] for row in self.rows]

    def match(self, native=True):
        return parameters.reconcile(self.parsed, {PATH: BLOB}, self.plan, self.discovered if native else None)

    def test_source_rows_do_not_claim_native_results(self):
        rows = self.match(False)
        self.assertEqual(list(rows), self.keys)
        self.assertIsNone(rows[self.keys[0]]["native"])
        self.assertEqual(rows[self.keys[0]]["result"], "not_run")
        self.assertEqual(rows[self.keys[1]]["dataset"]["values"]["role"], {"symbol": "developer"})

    def test_filter_does_not_remove_cases(self):
        for state in ("filtered", "skipped", "pending"):
            self.discovered[1]["selection"] = state
            self.assertEqual(self.match()[self.keys[1]]["native"]["selection"], state)

    def test_same_title_other_context_is_independent(self):
        self.parsed[PATH][1]["dataset"] = None
        self.discovered[1]["expectation"] = "ordinary context reads one project"
        self.assertIsNone(self.match()[self.keys[1]]["dataset"])

    def test_reject_swapped_cases_with_same_line_and_count(self):
        first, second = self.discovered
        first["expectation"], second["expectation"] = second["expectation"], first["expectation"]
        with self.assertRaises(ValueError):
            self.match()

    def test_reject_changed_definition_and_native_attempt(self):
        for change in (dict(definition_blob="b" * 40), dict(declaration_blob="b" * 40),
                       dict(definition=PATH + "#L13"), dict(included=[PATH + "#L7"]),
                       dict(expectation="project owner reads another project"),
                       dict(result="passed"), dict(selection="unknown")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.discovered[0] = self.rows[0][3] | change
                self.match()

    def test_missing_and_duplicate_discovery(self):
        self.discovered.pop()
        with self.assertRaises(ValueError):
            self.match()
        self.discovered.append(self.discovered[0])
        with self.assertRaises(ValueError):
            self.match()

    def test_wrong_qa_blob_or_suite(self):
        for change in (dict(ce_blob="b" * 40), dict(suite="T02"), dict(required_legs=[])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.plan[self.keys[0]] = self.rows[0][2] | change
                self.match(False)

    def test_missing_and_repeated_source_ids(self):
        self.parsed[PATH].pop()
        with self.assertRaises(ValueError):
            self.match(False)
        self.parsed[PATH].append(self.parsed[PATH][0])
        with self.assertRaises(ValueError):
            self.match(False)

    def test_nonliteral_or_duplicate_row_names_block(self):
        for name in ("", "owner", None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.parsed[PATH][1]["dataset"]["name"] = name
                self.match(False)


if __name__ == "__main__":
    unittest.main()
