"""Offline checks for a draft T01 translation with both local outcomes."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import inventory
import ledger
import qa_review as review
import rest_requests as rest
import rspec
import rspec_inherited as api
import rspec_inherited_local as api_local
import rspec_push as git
import rspec_push_local as git_local
import scoring

SOURCE, BINARY = "a" * 40, "b" * 64
ROUTE = "GET /projects/:id"
READS = {label: dict(project_status=200, branch_status=200, public=True, main=True)
         for label in ("id", "path")}


def reports(lock, difference):
    shared = dict(stage="done", paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS),
                  source_sha=SOURCE, binary_sha256=BINARY, postgres="17.1", stable_refs=True,
                  ce_sha=ledger.CE, source_blob=api.BLOB, scope_gitcrab_sha=lock["gitcrab_sha"],
                  plan_sha256=lock["plan_sha256"], scope_approved=False,
                  outcome="difference" if difference else "local_match")
    fixture = ledger.digest(Path(api_local.__file__).read_bytes())
    inherited = dict(shared, mode="translated_api", main_unchanged=True, driver_sha256=fixture, cases={})
    push = dict(shared, mode="translated_cli_http", git="git version 2.45.0", fixture_sha256=fixture,
                driver_sha256=ledger.digest(Path(git_local.__file__).read_bytes()), cases={})
    for key, (line, actor, kind) in api.MAPPING.items():
        parent = actor == "parent"
        expected = 201 if parent else 403
        reason = "created" if parent else ("branch_denied" if kind == "commit" else "forbidden")
        missing = difference and not parent
        inherited["cases"][key] = dict(line=line, membership=actor, operation=kind, reads=deepcopy(READS),
                                        expected=expected, status=404 if missing else expected,
                                        reason="not_found" if missing else reason, expectation=not missing,
                                        initial=True, restart=True)
    for key, (line, actor) in git.MAPPING.items():
        row = push["cases"][key] = dict(line=line, membership=actor, operation="push", reads=deepcopy(READS))
        if actor == "parent":
            row["push"] = dict(exit=0, decision="accepted")
            facts = dict(git_content=True, api_content=True)
        else:
            row["push"] = dict(exit=128, decision="missing_repository" if difference else "denied")
            row["receive_get"] = {k: dict(status=404 if difference else 403, media="text/plain",
                                           body="not_found" if difference else "ce_exact")
                                  for k in ("before", "restart")}
            facts = dict(no_new_branch=True)
        for stage in ("initial", "restart"):
            row[stage] = dict(facts, owner_heads=True, actor_heads=True, reads=deepcopy(READS))
    return inherited, push


class QaReview(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.args = SimpleNamespace(mode="write", scope=root / "scope", ce_source=root / "ce",
                                    inherited=root / "api", push=root / "git", out=root / "out",
                                    source_sha=SOURCE, binary_sha256=BINARY, base_reviews=None,
                                    base_reviews_receipt=None, base_profile=None, base_profile_receipt=None)
        self.args.scope.mkdir()
        self.args.ce_source.mkdir()
        self.git = self.enterContext(patch.object(rspec, "command", side_effect=self.object_data))
        self.rows = [dict(inventory.contract("qa", key, "qa/" + key[2:].split("[")[0] + "#L1", "W01"),
                          ce_blob=api.BLOB, evidence="source") for key in sorted(rspec.pinned())]
        self.first = next(r for r in self.rows if r["id"] in api.MAPPING)
        self.rows.extend(inventory.contract("rest", route, "lib/api/api.rb#L4", "W03")
                         for route in [ROUTE, *rest.ROUTES])
        self.prefix = ledger.encode(dict(kind="ce_spec", id="spec/example.rb", domain="W03"))
        self.scope()
        self.pin()

    def object_data(self, command, cwd, env, stage):
        self.assertIn("--no-lazy-fetch", command)
        self.assertIn("--no-replace-objects", command)
        self.assertEqual(self.args.ce_source, cwd)
        if command[-1] == "HEAD":
            return ledger.CE.encode()
        if "rev-parse" in command:
            self.assertEqual(command[-1], ledger.CE + ":qa/" + api.SPEC[2:])
            return api.BLOB.encode()
        self.assertEqual(command[-1], api.BLOB)
        return b") do\n" * 123

    def scope(self):
        data = b"".join(map(ledger.encode, self.rows))
        (self.args.scope / "inventory.jsonl").write_bytes(data)
        lock = dict(format_version=1, approved=False, ce_sha=ledger.CE, ce_version="19.6.2",
                    gitcrab_sha="c" * 40, behavioral_passes=0, blockers=dict(missing_case=len(self.rows)),
                    counts=dict(qa=len(rspec.pinned()), rest=1 + len(rest.ROUTES)),
                    plan_sha256=ledger.digest(data), inputs={"reviews.jsonl": ledger.digest(self.prefix)})
        self.args.scope_receipt = self.save(self.args.scope / "scope.lock.json", ledger.encode(lock))
        self.api, self.push = reports(lock, True)
        return lock

    def save(self, path, data):
        path.write_bytes(data)
        return ledger.digest(data)

    def pin(self):
        for name, result in (("inherited", self.api), ("push", self.push)):
            setattr(self.args, name + "_receipt", self.save(getattr(self.args, name), ledger.encode(result)))

    def base(self, rows, cases):
        self.args.base_reviews = self.args.scope.parent / "reviews"
        self.args.base_profile = self.args.scope.parent / "profile"
        data = self.prefix + b"".join(map(ledger.encode, rows))
        self.args.base_reviews_receipt = self.save(self.args.base_reviews, data)
        self.args.base_profile_receipt = self.save(self.args.base_profile, ledger.encode(cases))

    def reject(self):
        with self.assertRaises(ValueError):
            review.run(self.args)
        self.assertFalse(self.args.out.exists())

    def test_six_proposals_remain_unpaired_and_reproducible(self):
        summary = review.run(self.args)
        self.assertIs(summary["approved"], False)
        self.assertIs(summary["paired"], False)
        self.assertEqual(summary["behavioral_passes"], 0)
        self.assertEqual(summary["blocked_legs"], list(ledger.LEGS))
        self.assertEqual(summary["outcomes"], {"inherited": "difference", "push": "difference"})
        self.assertEqual(summary["local_families"], {
            "api": dict(collected=93, attempted=6, translated=6, skipped=87, unassigned=87, not_run=0),
            "browser_ui": dict(collected=275, attempted=0, translated=0, skipped=275, unassigned=275, not_run=0),
        })
        bindings = [ledger.decode(x) for x in (self.args.out / "reviews.jsonl").read_bytes().splitlines()]
        self.assertEqual({row["id"] for row in bindings}, set(api.MAPPING) | set(git.MAPPING))
        profile = ledger.decode((self.args.out / "profile.json").read_bytes())
        by_id = {c["case_id"]: c for c in profile}
        self.assertEqual(len(by_id), 6)
        for row in bindings:
            self.assertEqual(set(row), {"kind", "id", "scenario_ids", "roles", "clients", "fixture", "data_states"})
            case = by_id.pop(row["scenario_ids"][0])
            self.assertEqual(case["legs"], list(ledger.LEGS))
            self.assertEqual(case["domain"], "W01")
            self.assertEqual(case["driver"], "qa")
            self.assertEqual(row["roles"], [case["role"]])
            self.assertEqual(row["clients"], [case["client"]])
            self.assertEqual(row["fixture"], case["config"])
            self.assertEqual(row["data_states"], [case["data_state"]])
            self.assertEqual(case["steps"][-1], dict(id="restart", kind="readback"))
        self.assertFalse(by_id)
        proof = [ledger.decode(x) for x in (self.args.out / "bindings.jsonl").read_bytes().splitlines()]
        self.assertEqual({x["local_observation"] for x in proof},
                         {"created", "not_found", "accepted", "missing_repository"})
        self.assertEqual(sum(r["status"] == 404 for r in proof), 3)
        for binding in proof:
            data = self.api if binding["qa_id"] in api.MAPPING else self.push
            self.assertEqual(binding["driver_sha256"], data["driver_sha256"])
            self.assertEqual(binding["report_sha256"], ledger.digest(ledger.encode(data)))
        self.args.mode = "verify"
        self.assertEqual(review.run(self.args), summary)
        (self.args.out / "bindings.jsonl").write_bytes(b"")
        with self.assertRaises(ValueError):
            review.run(self.args)

    def test_all_six_reviewed_keys_reconcile_without_promoting_implementation(self):
        review.run(self.args)
        rows = {r["id"]: r for r in self.rows}
        checked = []
        for line in (self.args.out / "reviews.jsonl").read_bytes().splitlines():
            patch = ledger.decode(line)
            self.assertEqual(patch.pop("kind"), "qa")
            row = inventory.review(rows[patch.pop("id")], patch, {})
            self.assertEqual(row["implementation"], "needs_review")
            self.assertFalse(inventory.blockers(row))
            checked.append(row)
        profile = ledger.decode((self.args.out / "profile.json").read_bytes())
        lock = dict(counts=dict(qa=6), plan_sha256=scoring.inventory_digest(checked))
        blockers = []
        stats = scoring.reconcile(checked, lock, {c["case_id"]: c for c in profile}, blockers)
        self.assertEqual(stats["qa"], dict(total=6, mapped=6, reviewed=0))
        self.assertEqual(blockers, [dict(reason="incomplete_reviewed", kind="qa", count=6)])

    def test_indirect_files_and_stale_inventory_cannot_be_used(self):
        alias = self.args.scope.parent / "alias"
        alias.symlink_to(self.args.push)
        with patch.object(self.args, "push", alias):
            self.reject()
        with (self.args.scope / "inventory.jsonl").open("ab") as stream:
            stream.write(ledger.encode(self.first))
        self.reject()

    def test_case_id_must_not_already_belong_to_another_key(self):
        self.rows[-1]["scenario_ids"] = ["qa.inherited.parent.push"]
        self.scope()
        self.pin()
        self.reject()

    def test_local_matches_still_have_no_credit(self):
        self.api, self.push = reports(self.scope(), False)
        self.pin()
        summary = review.run(self.args)
        self.assertEqual(set(summary["outcomes"].values()), {"local_match"})
        self.assertEqual(summary["behavioral_passes"], 0)
        self.assertFalse(summary["paired"])

    def test_external_pins_are_independent(self):
        for key in ("source_sha", "binary_sha256", "inherited_receipt", "push_receipt", "scope_receipt"):
            with self.subTest(key=key), patch.object(self.args, key, "e" * len(getattr(self.args, key))):
                self.reject()

    def test_recomputed_receipt_does_not_replace_provenance(self):
        for report in (self.api, self.push):
            for key, value in dict(ce_sha="a"*40, source_blob="a"*40, plan_sha256="b"*64,
                                   scope_gitcrab_sha=SOURCE, scope_approved=True, mode="other", source_sha="c"*40,
                                   driver_sha256="f"*64, binary_sha256="f"*64, stage="initial", paired=True,
                                   behavioral_passes=False, blocked_legs=["A"], outcome="local_match",
                                   postgres="16", extra=True, stable_refs=1).items():
                with self.subTest(key=key), patch.dict(report, {key: value}):
                    self.pin()
                    self.reject()
        self.push["fixture_sha256"] = "0"*64
        self.pin()
        self.reject()

    def test_missing_extra_or_shifted_ids(self):
        for report in (self.api, self.push):
            rows = report["cases"]
            key = next(iter(rows))
            for bad in (dict(rows, other=rows[key]), {k: r for k, r in rows.items() if k != key}):
                with patch.dict(report, cases=bad):
                    self.pin()
                    self.reject()

    def test_late_api_row_is_checked_after_an_earlier_difference(self):
        last = self.api["cases"][next(reversed(api.MAPPING))]
        for key, value in dict(line=123.0, operation="file", membership="parent", status=403, expected=404,
                               expectation=True, reason="created", restart=False, initial=1, reads={}).items():
            with self.subTest(key=key), patch.dict(last, {key: value}):
                self.pin()
                self.reject()

    def test_push_readbacks_and_both_discoveries_are_required(self):
        subgroup = self.push["cases"][next(reversed(git.MAPPING))]
        for row, update in ((subgroup["push"], dict(exit=1)), (subgroup["restart"], dict(no_new_branch=False)),
                            (subgroup["initial"]["reads"]["id"], dict(public=1)),
                            (subgroup["receive_get"]["before"], dict(body="ce_exact")),
                            (subgroup["receive_get"]["restart"], dict(status=403))):
            with patch.dict(row, **update):
                self.pin()
                self.reject()

    def test_ce_object_and_anchor_are_pinned(self):
        for index, value in enumerate((b"e"*40, b"e"*40, b"\n"*123)):
            replies = [ledger.CE.encode(), api.BLOB.encode(), b") do\n"*123]
            replies[index] = value
            self.git.side_effect = replies
            self.reject()

    def test_scope_must_still_require_the_unassigned_cases(self):
        for key, value in dict(domain="W02", suite="T03", disposition="linked", exclusion="ignored",
                               fixture="mine", scenario_ids=["taken"], required_legs=["A"], ce_blob="a"*40,
                               ce_source="wrong").items():
            with self.subTest(key=key), patch.dict(self.first, {key: value}):
                self.scope()
                self.pin()
                self.reject()

    def test_append_rest_and_t02_without_changing_originals(self):
        cases = rest.profile()
        self.base([rest.review(route) for route in rest.ROUTES], cases)
        original = self.args.base_reviews.read_bytes()
        summary = review.run(self.args)
        self.assertEqual(summary["cases"], len(cases) + 6)
        self.assertTrue((self.args.out / "reviews.jsonl").read_bytes().startswith(original))
        self.assertEqual(ledger.decode((self.args.out / "profile.json").read_bytes())[:-6], cases)
        self.assertEqual(self.args.base_reviews.read_bytes(), original)

    def test_draft_pins_or_arguments_cannot_be_omitted(self):
        self.base([rest.review(k) for k in rest.ROUTES], rest.profile())
        for key in ("base_profile", "base_reviews", "base_reviews_receipt", "base_profile_receipt"):
            with patch.object(self.args, key, None):
                self.reject()
        self.args.base_profile.write_bytes(self.args.base_profile.read_bytes() + b" ")
        self.reject()

    def test_no_demotion_reuse_or_conflicting_axes_in_rest_draft(self):
        row = dict(kind="rest", id=ROUTE, roles=["owner"], fixture="local", clients=["rest-v4"],
                   data_states=["private"], scenario_ids=["old"])
        case = dict(case_id="old", role="owner", config="local", domain="W03", client="rest-v4", driver="contract",
                    data_state="private", legs=list(ledger.LEGS), steps=[dict(id="read", kind="read")])
        for bad in (dict(roles=["guest"]), dict(behavioral_passes=1), dict(disposition="support"),
                    dict(kind="qa", id=self.first["id"]), dict(scenario_ids=["elsewhere"]), dict(domain="W01")):
            self.base([row | bad], [case])
            self.reject()
        for rows, cases in (([row, row], [case]), ([row], [case, case]), ([row], [dict(case, legs=["A"])]),
                            ([row], [case, dict(case, case_id="extra")])):
            self.base(rows, cases)
            self.reject()
        self.base([row], [case])
        self.assertEqual(review.run(self.args)["cases"], 7)


if __name__ == "__main__":
    unittest.main()
