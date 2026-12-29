"""Reconcile local proposals and the T02 slice without losing a role or granting credit."""
from argparse import Namespace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import case_links
import inventory
import ledger
import rest
import rest_requests as plan
import rest_review as review


OTHER = "GET /projects/:id/repository/files/:file_path"


def local(name, role="reporter"):
    return dict(case_id=name, domain="W03", config="git-http-ssh", client="rest-v4",
                role=role, data_state="private-content", driver="git", legs=list(ledger.LEGS),
                steps=[dict(id="read", kind="read")])


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.locked = {route: inventory.contract("rest", route, "lib/api/api.rb#L4", "W03")
                       for route in [OTHER, *plan.ROUTES]}
        self.profile = [local("w03.file"), local("w03.branch")]
        self.drafts = [case_links.propose(self.locked[k], [(case, None)])[0]
                       for k, case in zip((OTHER, plan.BRANCH), self.profile, strict=True)]

    def combine(self, *replace):
        return review.combine(self.locked, self.drafts, self.profile, replace)

    def test_exact_replacement_preserves_other_fixtures_and_all_legs(self):
        rows, cases, displaced = self.combine("w03.branch")
        self.assertEqual(list(rows), sorted(self.locked))
        self.assertEqual(displaced, {plan.BRANCH: ["w03.branch"]})
        self.assertEqual(rows[OTHER], self.drafts[0])
        self.assertEqual(cases, [local("w03.file"), *plan.profile()])
        self.assertEqual(len(list(ledger.plan_steps(cases))), 53 * len(ledger.LEGS))
        for route in plan.ROUTES:
            self.assertTrue(rest.bound(self.locked[route] | rows[route]))
        self.assertEqual(self.profile[-1], local("w03.branch"))

    def test_disjoint_keys_need_no_replacement(self):
        self.profile.pop()
        self.drafts.pop()
        self.assertEqual(self.combine()[2], {})
        with self.assertRaisesRegex(ValueError, "replacement"):
            self.combine("w03.branch")

    def test_conflict_requires_every_displaced_case_exactly_once(self):
        self.profile.append(local("w03.other", "owner"))
        self.drafts[-1] = case_links.propose(self.locked[plan.BRANCH],
                                            [(c, None) for c in self.profile[1:]])[0]
        for names in [[], ["w03.branch"], ["w03.file", "w03.other"],
                      ["w03.branch", "w03.branch", "w03.other"]]:
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "replacement"):
                self.combine(*names)
        self.assertEqual(self.combine("w03.other", "w03.branch")[2],
                         {plan.BRANCH: ["w03.branch", "w03.other"]})

    def test_incomplete_or_different_role_matrix_is_rejected_even_for_replaced_cases(self):
        for update in (dict(legs=["A"]), dict(role="anonymous"), dict(config="other"),
                       dict(domain="W02"), dict(data_state="public")):
            before = self.profile[-1]
            self.profile[-1] = before | update
            with self.subTest(update=update), self.assertRaises(ValueError):
                self.combine("w03.branch")
            self.profile[-1] = before

    def test_unbound_or_duplicate_profile(self):
        for extra in [local("w03.file"), local("orphan")]:
            self.profile.append(extra)
            with self.assertRaises(ValueError):
                self.combine("w03.branch")
            self.profile.pop()
        self.drafts.append(self.drafts[0])
        with self.assertRaises(ValueError):
            self.combine("w03.branch")

    def test_does_not_replace_an_existing_locked_binding_or_change_owner(self):
        before = self.locked[plan.HEAD]
        for field in [dict(domain="W02"), dict(scenario_ids=["existing"]), dict(roles=["guest"]),
                      dict(fixture="selected"), dict(exclusion={"reason": "EE-only"})]:
            self.locked[plan.HEAD] = before | field
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.combine("w03.branch")

    def test_profile_collision_between_an_unrelated_route_and_t02(self):
        name = plan.profile()[0]["case_id"]
        self.profile[0]["case_id"] = name
        self.drafts[0]["scenario_ids"] = [name]
        with self.assertRaises(ValueError):
            self.combine("w03.branch")

    def fixture(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name)
        args = Namespace(mode="write", out=home / "draft", scope=home / "scope",
                         links=home / "links", selectors=home / "selectors", evidence=home / "reports",
                         ce_source=home / "foss", e8=home / "plan.tsv", reviews=home / "routing.jsonl",
                         replace_case=["w03.branch"])
        args.e8.write_bytes(b"fixture")
        args.links.mkdir()
        args.scope.mkdir()
        args.reviews.write_bytes(ledger.encode(dict(kind="ce_model", id="a.rb", domain="W03")))
        lock = dict(inputs={"reviews.jsonl": ledger.digest(args.reviews.read_bytes())},
                    plan_sha256="a"*64, gitcrab_sha="1"*40)
        (args.scope / "scope.lock.json").write_bytes(ledger.encode(lock))
        args.scope_receipt = ledger.digest(ledger.encode(lock))
        inputs = {"proposals.jsonl": b"".join(map(ledger.encode, self.drafts)),
                  "profile.json": ledger.encode(self.profile)}
        for name, body in inputs.items():
            (args.links / name).write_bytes(body)
        self.links = dict(outputs={k: ledger.digest(v) for k, v in inputs.items()},
                          plan_sha256=lock["plan_sha256"])
        checks = patch.object(case_links, "run", return_value=self.links)
        self.verified = checks.start()
        self.addCleanup(checks.stop)
        index = patch.object(rest, "index", return_value=(lock, self.locked, [], "c"*64))
        self.index = index.start()
        self.addCleanup(index.stop)
        return args

    def test_write_and_verify_preserve_routing_and_never_award_votes(self):
        args = self.fixture()
        summary = review.run(args)
        self.assertEqual(self.verified.call_args.args[0].mode, "verify")
        self.assertEqual(self.verified.call_args.args[0].out, args.links)
        self.index.assert_called_once_with(args.scope, args.ce_source, b"fixture")
        self.assertFalse(summary["approved"])
        self.assertFalse(summary["paired"])
        self.assertEqual(summary["behavioral_passes"], 0)
        self.assertEqual(summary["blocked_legs"], list(ledger.LEGS))
        self.assertEqual((summary["proposed_routes"], summary["cases"]), (11, 31))
        reviews = (args.out / "reviews.jsonl").read_bytes()
        self.assertTrue(reviews.startswith(args.reviews.read_bytes()))
        self.assertEqual(len(reviews.splitlines()), 12)
        self.assertEqual(summary["outputs"]["reviews.jsonl"], ledger.digest(reviews))
        with self.assertRaises((ValueError, FileExistsError)):
            review.run(args)
        args.mode = "verify"
        self.assertEqual(review.run(args), summary)
        (args.out / "profile.json").write_bytes(ledger.encode(self.profile))
        with self.assertRaises(ValueError):
            review.run(args)

    def test_mismatched_review_input_must_not_fall_back_to_no_routing(self):
        args = self.fixture()
        args.reviews.write_bytes(b"")
        with self.assertRaises(ValueError):
            review.run(args)
        args.reviews = None
        with self.assertRaises(ValueError):
            review.run(args)
        self.assertFalse(args.out.exists())

    def test_reject_changed_proposal_after_verification(self):
        args = self.fixture()
        (args.links / "profile.json").write_bytes(ledger.encode(self.profile[::-1]))
        with self.assertRaises(ValueError):
            review.run(args)
        self.assertFalse(args.out.exists())

    def test_changed_ce_scope_or_failed_queue_check_stops_writes(self):
        args = self.fixture()
        self.verified.side_effect = ValueError("unverified")
        with self.assertRaises(ValueError):
            review.run(args)
        self.verified.side_effect = None
        self.index.return_value = (dict(plan_sha256="f"*64), self.locked, [], "d"*64)
        with self.assertRaises(ValueError):
            review.run(args)
        self.assertFalse(args.out.exists())

    def test_reject_output_in_original_queue(self):
        args = self.fixture()
        args.out = args.links / "draft"
        with self.assertRaises(ValueError):
            review.run(args)
        self.assertFalse(args.out.exists())

    def test_t02_cannot_drop_a_role_or_a_transfer_leg(self):
        original = plan.profile()
        for cases in (original[:-1], [original[0] | {"legs": ["A"]}, *original[1:]],
                      [original[0] | {"role": "guest"}, *original[1:]]):
            with self.subTest(count=len(cases)), patch.object(plan, "profile", return_value=cases):
                with self.assertRaises(ValueError):
                    self.combine("w03.branch")

    def test_reject_duplicate_and_unplanned_routing_reviews(self):
        args = self.fixture()
        rows = self.combine("w03.branch")[0]
        prior = args.reviews.read_bytes()
        for data in [prior + prior, ledger.encode(self.drafts[0])]:
            args.reviews.write_bytes(data)
            lock = dict(inputs={"reviews.jsonl": ledger.digest(data)})
            with self.assertRaisesRegex(ValueError, "duplicate base review"):
                review.reviews(lock, args.reviews, rows)
        with self.assertRaises(ValueError):
            review.reviews(dict(inputs={}), args.reviews, rows)

    def test_optional_routing_and_missing_trailing_newline(self):
        args = self.fixture()
        rows = self.combine("w03.branch")[0]
        expected = b"".join(map(ledger.encode, rows.values()))
        self.assertEqual(review.reviews(dict(inputs={}), None, rows), expected)
        prior = args.reviews.read_bytes().strip()
        args.reviews.write_bytes(prior)
        lock = dict(inputs={"reviews.jsonl": ledger.digest(prior)})
        self.assertEqual(review.reviews(lock, args.reviews, rows), prior + b"\n" + expected)


if __name__ == "__main__":
    unittest.main()
