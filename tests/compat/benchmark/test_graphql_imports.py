"""F01 source-only controls for the imported T03 server document review."""

from argparse import Namespace
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import graphql_imports as links
import inventory
import ledger

FILE = "app/assets/javascripts/cards/read.graphql"
FRAGMENT = "app/assets/javascripts/shared/item.graphql"
SHARED = "app/graphql/queries/common/description.graphql"
NAME = "readCard"
BLOB = "1" * 40


def source(path):
    shared = path.startswith("app/graphql/")
    return dict(kind="ce_graphql" if shared else "ce_frontend", suite="T03" if shared else "T04", id=path,
                domain="W03", ce_source=path + "#L1", ce_blob=BLOB, scenario_ids=[], disposition="needs_review",
                required_legs=[], exclusion=None, routing_hint="classified", implementation="needs_review")


class DocumentReview(unittest.TestCase):
    def setUp(self):
        self.sources = {p: source(p) for p in (FILE, FRAGMENT, SHARED)}
        self.targets = {NAME: dict(source(FILE), kind="graphql_operations", id=NAME, suite="T03",
                                   ce_source=FILE + "#L2", required_legs=list(ledger.LEGS), disposition="required",
                                   roles=[], clients=[], data_states=[], fixture=None, document_mentions_client=False)}
        self.entry = dict(source=FILE, line=2, blob=BLOB, document_mentions_client=False, domain="W03",
                          required_legs=list(ledger.LEGS), scenario_ids=[])
        self.entries = {NAME: self.entry}
        self.proof = dict(status="verified", source=FILE, name=NAME, line=2, kind="query", projected_sha256="b" * 64,
                          fragments=[dict(source=FRAGMENT, line=3, name="Card"),
                                     dict(source=SHARED, line=1, name="Description")])

    def queue(self, reviewed=()):
        return links.queue(self.sources, self.targets, self.entries, set(reviewed))

    def propose(self):
        selected, _ = self.queue()
        return links.propose(self.sources, selected, {NAME: self.proof})

    def test_only_the_declaring_file_is_linked_and_inventory_accepts_it(self):
        before = deepcopy(self.targets)
        self.sources[FRAGMENT]["domain"] = "W11"
        updates, proof = self.propose()
        self.assertEqual(updates, [dict(kind="ce_frontend", id=FILE, disposition="linked",
                                        target=["graphql_operations", NAME])])
        self.assertEqual(before, self.targets)
        self.assertEqual(proof[0]["fragments"][0]["ce_source"], FRAGMENT + "#L3")
        self.assertEqual(proof[0]["fragments"][1]["ce_blob"], BLOB)
        self.assertTrue(proof[0]["source_only"])
        revised = inventory.review(self.sources[FILE], dict(disposition="linked", target=updates[0]["target"]), {})
        with tempfile.TemporaryDirectory() as root:
            lock = inventory.freeze(Path(root)/"scope", [revised, self.targets[NAME]], "3"*40, {})
        self.assertNotIn("broken_link", lock["blockers"])
        self.assertEqual(lock["dispositions"], {"linked": 1, "required": 1})
        self.assertEqual(lock["behavioral_passes"], 0)
        self.assertFalse(lock["approved"])

    def test_cross_owner_or_already_reviewed_source_remains_unchanged(self):
        for updates in (dict(domain="W04"), dict(disposition="support"), dict(exclusion="private"),
                        dict(scenario_ids=["bound"]), dict(routing_hint="unclassified")):
            with self.subTest(change=updates), patch.dict(self.sources[FILE], updates):
                self.assertFalse(self.queue()[0])
        self.assertFalse(self.queue([("ce_frontend", FILE)])[0])

    def test_shared_source_or_multiple_operations_never_linked(self):
        self.entries["Other"] = dict(self.entry, line=7)
        self.targets["Other"] = dict(self.targets[NAME], id="Other", ce_source=FILE+"#L7")
        self.assertFalse(self.queue()[0])
        self.entries["Other"]["source"] = SHARED
        self.targets["Other"]["ce_source"] = SHARED+"#L7"
        self.assertEqual(list(self.queue()[0]), [NAME])

    def test_direct_local_source_is_excluded_before_graphql_validation(self):
        self.entry["document_mentions_client"] = True
        self.targets[NAME]["document_mentions_client"] = True
        self.assertFalse(self.queue()[0])

    def test_missing_operation_or_replaced_anchor_is_invalid(self):
        for updates in (dict(suite="T04"), dict(disposition="linked"), dict(exclusion="private"),
                        dict(required_legs=["A"]), dict(ce_blob="9"*40), dict(ce_source=FILE+"#L3"),
                        dict(domain="W11"), dict(document_mentions_client=True)):
            with self.subTest(change=updates), patch.dict(self.targets[NAME], updates), self.assertRaises(ValueError):
                self.queue()
        self.targets.clear()
        with self.assertRaises(ValueError):
            self.queue()

    def test_edited_or_unanchored_file_is_rejected(self):
        for updates in (dict(ce_source=FILE+"#L3"), dict(suite="T03"), dict(ce_blob="4"*40)):
            with self.subTest(change=updates), patch.dict(self.sources[FILE], updates), self.assertRaises(ValueError):
                self.queue()

    def test_unverified_document_cannot_create_a_link(self):
        for status in ("unsupported_directive", "invalid_document", "unresolved_import", "projection_changed",
                       "not_sole_operation", "not_fragment", "standalone"):
            self.proof = {"status": status}
            self.assertEqual(self.propose(), ([], []))

    def test_substituted_fragment_or_invented_projection_fails(self):
        for change in (dict(source=FILE), dict(source="unknown"), dict(line=True),
                       dict(line=0), dict(name="Description")):
            with self.subTest(change=change), patch.dict(self.proof["fragments"][0], change), self.assertRaises(ValueError):
                self.propose()
        for change in (dict(line=1), dict(name="other"), dict(source=FRAGMENT), dict(fragments=[]),
                       dict(projected_sha256="invalid"), dict(component_votes=1)):
            with self.subTest(change=change), patch.dict(self.proof, change), self.assertRaises(ValueError):
                self.propose()

    def test_replay_preserves_profile_and_prior_reviews_and_rechecks_receipts(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        args = Namespace(mode="write", out=root/"output", scope=root/"scope", profile=root/"profile",
                         reviews=root/"reviews", ce_source=root/"ce", graphql_module=root/"graphql")
        keys = ["card.read"]
        patch_fields = dict(scenario_ids=keys, fixture="cards", clients=["browser"], data_states=["private"],
                            roles=["owner"])
        self.targets[NAME].update(patch_fields)
        self.entry["scenario_ids"] = keys
        profile = [dict(case_id=keys[0], config="cards", client="browser", data_state="private", role="owner",
                        legs=list(ledger.LEGS), driver="browser", domain="W03", steps=[dict(id="read", kind="read")])]
        prior = ledger.encode(dict(kind="graphql_operations", id=NAME, **patch_fields))
        args.reviews.write_bytes(prior)
        args.profile.write_bytes(ledger.encode(profile))
        args.profile_receipt = ledger.digest(args.profile.read_bytes())
        inputs = {"reviews.jsonl": ledger.digest(prior)}
        for name in ("inventory.py", "ce_sources.py", "owners.py"):
            path = Path(inventory.__file__).with_name(name)
            inputs[path.relative_to(ledger.ROOT).as_posix()] = ledger.digest(path.read_bytes())
        lock = inventory.freeze(args.scope, [*self.sources.values(), self.targets[NAME]], "3"*40, inputs)
        args.scope_receipt = ledger.digest((args.scope/"scope.lock.json").read_bytes())
        payload = dict(files=dict.fromkeys(self.sources, "fixture"), operations=self.entries)
        self.enterContext(patch.object(links.graphql_inventory, "read_plan", return_value=(lock, {}, payload)))
        self.enterContext(patch.object(links.ce_sources, "tree", return_value=dict.fromkeys(self.sources, BLOB)))
        parser = self.enterContext(patch.object(links.subprocess, "run"))
        parser.return_value.stdout = ledger.encode({NAME: self.proof})
        result = links.run(args)
        self.assertEqual(result["new_links"], 1)
        self.assertEqual(result["cases"], 1)
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(result["component_votes"], 0)
        self.assertEqual(result["requests_executed"], 0)
        self.assertEqual((args.out/"profile.json").read_bytes(), args.profile.read_bytes())
        self.assertEqual((args.out/"reviews.jsonl").read_bytes(), prior + ledger.encode(self.propose()[0][0]))
        args.mode = "verify"
        self.assertEqual(links.run(args), result)
        (args.out/"source-links.jsonl").write_bytes(b"{}")
        with self.assertRaises(ValueError):
            links.run(args)
        parser.reset_mock()
        profile[0]["role"] = "guest"
        args.profile.write_bytes(ledger.encode(profile))
        with self.assertRaises(ValueError):
            links.run(args)
        args.profile_receipt = ledger.digest(args.profile.read_bytes())
        with self.assertRaises(ValueError):
            links.run(args)
        parser.assert_not_called()

    def test_parser_must_classify_every_candidate_exactly_once(self):
        for proofs in ({}, {"Other": self.proof}, {NAME: self.proof, "Other": self.proof},
                       {NAME: dict(status="assume_valid")}):
            with self.assertRaises(ValueError):
                links.propose(self.sources, self.entries, proofs)


if __name__ == "__main__":
    unittest.main()
