"""An F01 source file is nonvoting. Every QA example keeps its own required key."""
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import coverage_audit
import inventory
import publication
import qa_source_links as links
import scope_table
from test_qa_source_links import KEY, PATH, native, source, target


class QaFileGroups(unittest.TestCase):
    def setUp(self):
        self.keys = sorted([KEY, KEY.replace("1:1", "1:2"), KEY.replace("1:1", "1:10")])
        self.qa = {k: dict(target(), id=k, fixture=None, roles=[], clients=[], data_states=[]) for k in reversed(self.keys)}
        self.sites = {k: dict(native(), id=k, definition=PATH+"#L9") for k in self.keys}
        self.locations = links.native_locations(list(self.sites.values()), self.qa, {PATH: source()})
        self.targets = [["qa", k] for k in self.keys]
        self.file = dict(source(), domain="W01", disposition="linked", routing_hint="reviewed", targets=self.targets)

    def propose(self):
        return links.propose({PATH: source()}, self.qa, set(), {}, native=self.locations, multi=True)

    def freeze(self, rows):
        with tempfile.TemporaryDirectory() as tmp:
            return inventory.freeze(Path(tmp)/"scope", rows, "a"*40, {})

    def test_equal_definition_lines_keep_distinct_native_ids(self):
        before = deepcopy(self.qa)
        patches, sites, skipped = self.propose()
        self.assertFalse(skipped)
        self.assertEqual(self.qa, before)
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0]["targets"], self.targets)
        self.assertNotIn("target", patches[0])
        self.assertEqual([x["id"] for x in sites[0]["examples"]], self.keys)
        self.assertEqual([x["line"] for x in sites[0]["examples"]], [9]*3)

    def test_multi_requires_native_registration(self):
        with self.assertRaises(ValueError):
            links.propose({PATH: source()}, self.qa, set(), {}, multi=True)

    def test_partial_registration_is_not_a_shorter_list(self):
        del self.locations[KEY]
        with self.assertRaises(ValueError):
            self.propose()

    def test_no_automatic_domain_override(self):
        self.qa[KEY]["domain"] = "W03"
        patches, _, skipped = self.propose()
        self.assertFalse(patches)
        self.assertEqual(skipped["mixed_domain"], 1)

    def test_no_group_overrides_a_prior_review(self):
        patches, _, skipped = links.propose({PATH: source()}, self.qa, {("ce_qa_file", PATH)}, {},
                                             native=self.locations, multi=True)
        self.assertFalse(patches)
        self.assertEqual(skipped["reserved"], 1)

    def test_nonvoting_file_does_not_remove_any_required_examples(self):
        patches, _, _ = self.propose()
        patch = {k: v for k, v in patches[0].items() if k not in ("id", "kind")}
        reviewed = inventory.review(source(), patch, {})
        self.assertEqual(reviewed, self.file)
        lock = self.freeze([reviewed, *self.qa.values()])
        self.assertEqual(lock["dispositions"], {"linked": 1, "required": 3})
        self.assertEqual(lock["blockers"], {"missing_case": 3, "incomplete_fixture": 3})
        self.assertEqual(lock["behavioral_passes"], 0)

    def test_reject_ambiguous_shape_and_duplicates(self):
        for fields in ({"targets": self.targets, "target": self.targets[0]}, {"targets": self.targets[:1]},
                       {"targets": self.targets[::-1]}, {"targets": [self.targets[0]]*2},
                       {"targets": [["qa", KEY], ["rest", "x"]]}, {"targets": [[], []]},
                       {"targets": []}, {"targets": None}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                inventory.review(source(), dict(fields, disposition="linked"), {})

    def test_only_qa_file_links_may_have_multiple_targets(self):
        for row in (dict(source(), kind="ce_model"), dict(source(), suite="T03")):
            with self.assertRaises(ValueError):
                inventory.review(row, dict(disposition="linked", targets=self.targets), {})
        with self.assertRaises(ValueError):
            inventory.review(source(), dict(targets=self.targets), {})

    def test_wrong_known_ids_or_missing_sibling_block_the_link(self):
        for targets in (self.targets[:2], self.targets + [["qa", KEY.replace("1:1", "1:3")]]):
            lock = self.freeze([dict(self.file, targets=targets), *self.qa.values()])
            self.assertEqual(lock["blockers"]["broken_link"], 1)
        single = dict(self.file, target=self.targets[0])
        del single["targets"]
        self.assertEqual(self.freeze([single, *self.qa.values()])["blockers"]["broken_link"], 1)

    def test_cross_file_same_id_blob_domain_and_leg_drift(self):
        for change in (dict(ce_source="other#L1"), dict(ce_blob="b"*40), dict(domain="W02"), dict(suite="T02"),
                       dict(required_legs=["A"]), dict(disposition="needs_review")):
            rows = deepcopy(self.qa)
            rows[KEY].update(change)
            lock = self.freeze([*rows.values(), self.file])
            self.assertEqual(lock["blockers"]["broken_link"], 1)

    def test_scope_table_rechecks_all_qa_siblings(self):
        def render(root, links):
            rows = [dict(inventory.contract("qa", key, PATH+"#L1", "W01"), **value)
                    for key, value in self.qa.items()]
            rows.append(inventory.contract("ce_qa_file", PATH, PATH+"#L1", "W01", "T01") | self.file | links)
            frozen = inventory.freeze(root, rows, "a"*40, {"e8-plan.tsv": inventory.PLAN})
            return scope_table.collect(root/"inventory.jsonl", frozen, {}, None, None)

        with tempfile.TemporaryDirectory() as tmp, patch.object(inventory, "EXPECTED", {"qa": (3, 0, "T01")}):
            groups, _, _, metadata, _, _ = render(Path(tmp)/"all", {})
            self.assertEqual(groups["W01", "qa"]["required"], 3)
            self.assertEqual(len(metadata), 1)
            self.assertEqual(metadata[0][4].split(" "), list(map(publication.alias, self.targets)))
            with self.assertRaisesRegex(ValueError, "wrong QA group"):
                render(Path(tmp)/"short", {"targets": self.targets[:2]})

    def test_public_aliases_and_private_audit_retain_all_targets(self):
        aliases = scope_table.nonvoting(self.file)[1]
        self.assertEqual(aliases.split(" "), list(map(publication.alias, self.targets)))
        self.assertNotIn(PATH, aliases)
        index = {name: defaultdict(list) for name in ("live", "incomplete", "historical")}
        info = coverage_audit.assess(self.file, index, None)
        self.assertEqual(info["targets"], self.targets)
        self.assertIn("unverified_link", info["blockers"])


if __name__ == "__main__":
    unittest.main()
