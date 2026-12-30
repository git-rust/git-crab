"""Replay the MR push projections offline and check that missing observations stay visible."""
from copy import deepcopy
import unittest

import ledger
import qa_mr_bindings as bindings
import rspec_mr_events as events
import rspec_mr_pipelines as family


def inventory_rows():
    return {key: dict(kind="qa", id=key, suite="T01", domain="W07", ce_blob=family.BLOB,
                      ce_source="qa/" + family.SPEC[2:] + "#L1", disposition="required",
                      required_legs=list(ledger.LEGS), exclusion=None, fixture=None,
                      roles=[], clients=[], data_states=[], scenario_ids=[]) for key in events.CASES}


def fresh(profile="invalid", skip=False, rejection=True):
    key, = [k for k, vals in events.CASES.items() if vals[:2] == (profile, skip)]
    _, _, sources = events.CASES[key]
    row = dict(pid=1, iid=3, id=key, branch=("enabled-" if skip else "default-") + profile,
               profile=profile, skip=skip, expected=sources, base="a" * 40, sha="b" * 40,
               yaml_sha256=ledger.digest(family.config(profile).encode()))
    fails = profile == "invalid" and rejection
    decision = "invalid_yaml" if fails else ("created" if family.MR in sources else (
        "workflow" if profile == "branch" else "job_rules"))
    observed = [s for s in sources if s != family.MR or not fails]
    for stage in ("opening", "initial"):
        kinds = list(observed)
        if stage == "opening" and family.PUSH not in kinds and profile != "mr":
            kinds.append(family.PUSH)
        numbers = list(range(2 if stage == "opening" else 4, 0 if stage == "opening" else 2, -1))
        row[stage] = dict(sources=kinds, pipeline_ids=numbers[:len(kinds)], pipeline_iids=numbers[:len(kinds)],
                          decision=decision)
    return row


def complete():
    pins = dict(options=bindings.options({True: "write"}), behavioral_passes=0, paired=False)
    cases, commits = {}, {}
    for iid, key in enumerate(sorted(events.CASES, key=lambda k: events.CASES[k][1]), start=1):
        profile, skip, _ = events.CASES[key]
        row = fresh(profile, skip)
        row.update(iid=iid, base=f"{iid:040x}", sha=f"{iid + 100:040x}")
        commits[key] = row["branch"], row["base"], row["sha"]
        for stage in ("opening", "initial"):
            for field in ("pipeline_ids", "pipeline_iids"):
                row[stage][field] = [n + 4 * iid for n in row[stage][field]]
        cases[key] = row | bindings.reconstruct(row, set(), set())
    report = dict(deepcopy(pins), cases=cases)
    report["outcome"] = events.verdict(report)
    return report, pins, commits


class Bindings(unittest.TestCase):
    def test_replay_rejects_extra_credit_and_changed_options(self):
        original, pins, commits = complete()
        self.assertEqual(len(bindings.validate(original, pins, commits)), 2)
        for field, value in (("paired", True), ("behavioral_passes", 1), ("outcome", "local_match"),
                             ("options", {}), ("extra", True)):
            with self.assertRaises(ValueError):
                bindings.validate(original | {field: value}, pins, commits)
        original["options"]["enabled"]["rows"][1]["observed"] = False
        with self.assertRaises(ValueError):
            bindings.validate(original, pins, commits)

    def test_replay_checks_every_selector_and_after_restart(self):
        original, pins, commits = complete()
        for key in events.CASES:
            for field in ("sha", "base", "skip", "iid", "branch_control", "restart", "unchanged",
                          "outcome", "yaml_sha256"):
                report = deepcopy(original)
                report["cases"][key][field] = None
                with self.subTest(case=key, field=field), self.assertRaises(ValueError):
                    bindings.validate(report, pins, commits)
            for field in ("snapshot_sha256", "rest_sha256", "differences", "expected_decision"):
                report = deepcopy(original)
                report["cases"][key]["initial"][field] = "swapped"
                with self.subTest(case=key, field=field), self.assertRaises(ValueError):
                    bindings.validate(report, pins, commits)

    def test_omission_and_wrong_git_objects(self):
        original, pins, commits = complete()
        key, other = list(events.CASES)[:2]
        with self.assertRaises(ValueError):
            bindings.validate(original, pins, commits | {key: commits[other]})
        del original["cases"][key]
        with self.assertRaises(ValueError):
            bindings.validate(original, pins, commits)

    def test_exact_selector_and_no_gating_examples(self):
        patches, cases, proof = bindings.propose(inventory_rows())
        self.assertEqual(len(patches), 10)
        self.assertEqual({item["id"] for item in proof}, set(events.CASES))
        self.assertEqual(len(set(family.MAPPING) - {item["id"] for item in proof}), 3)
        self.assertEqual(len(list(ledger.plan_steps(cases))), 10 * 7 * 6)
        for patch, case, anchor in zip(patches, cases, proof, strict=True):
            self.assertEqual(patch["scenario_ids"], [case["case_id"]])
            self.assertEqual(case["legs"], list(ledger.LEGS))
            self.assertEqual(case["domain"], "W07")
            self.assertEqual(anchor["case_id"], case["case_id"])
            line, include, *_ = family.MAPPING[patch["id"]]
            self.assertTrue(anchor["source"].endswith("#L" + str(line)))
            self.assertEqual(anchor["inclusion"], include)

    def test_unavailable_or_reserved_qa_keys_block(self):
        rows = inventory_rows()
        key = next(iter(rows))
        for change in (dict(ce_blob="a" * 40), dict(scenario_ids=["claimed"]), dict(fixture="existing"),
                       dict(domain="W06"), dict(suite="T02"), dict(ce_source="wrong"), dict(id="next"),
                       dict(required_legs=["A"]), dict(exclusion="excluded")):
            with self.assertRaises(ValueError):
                bindings.propose(rows | {key: rows[key] | change})

    def test_mr_rejection_is_never_a_match(self):
        for skip in (False, True):
            row = fresh(skip=skip)
            result = bindings.reconstruct(row, set(), set())
            for stage in ("opening", "initial", "restart"):
                self.assertEqual(result[stage]["differences"], ["decision", "sources"])
            self.assertEqual(result["initial"]["sources"], [] if skip else ["push"])
            self.assertEqual(result["branch_control"]["count"], 1)
            self.assertEqual(result["initial"], result["restart"])

    def test_actual_failed_mr_can_match(self):
        for skip in (False, True):
            row = fresh(skip=skip, rejection=False)
            result = bindings.reconstruct(row, set(), set())
            self.assertEqual(result["initial"]["differences"], [])
            self.assertEqual(result["opening"]["differences"], [])

    def test_pipeline_identity_cannot_be_reused(self):
        row = fresh(rejection=False)
        for key in ("pipeline_ids", "pipeline_iids"):
            for value in ([2, 1], [4, 4], [4], [4, True], [4, 0], [4, -1]):
                changed = deepcopy(row)
                changed["initial"][key] = value
                with self.assertRaises(ValueError):
                    bindings.reconstruct(changed, set(), set())
        ids, iids = set(), set()
        bindings.reconstruct(row, ids, iids)
        with self.assertRaises(ValueError):
            bindings.reconstruct(row, ids, iids)

    def test_invalid_yaml_cannot_excuse_an_unrelated_missing_run(self):
        for change in (dict(decision="other"), dict(decision="workflow"), dict(decision="created"),
                       dict(sources=["merge_request_event"]), dict(sources=[], pipeline_ids=[], pipeline_iids=[])):
            row = fresh()
            row["initial"].update(change)
            with self.assertRaises(ValueError):
                bindings.reconstruct(row, set(), set())
        row = fresh("both", False, False)
        row["opening"]["decision"] = "invalid_yaml"
        with self.assertRaises(ValueError):
            bindings.reconstruct(row, set(), set())

    def test_exact_readback_even_for_zero_pipelines(self):
        row = fresh("branch", True, False)
        seen = bindings.reconstruct(row, set(), set())
        self.assertEqual(seen["initial"]["sources"], [])
        self.assertEqual(seen["initial"]["decision"], "workflow")
        self.assertNotEqual(seen["initial"]["snapshot_sha256"], seen["branch_control"]["snapshot_sha256"])
        self.assertEqual(seen["initial"]["rest_sha256"], events.list_digest([]))

    def test_sql_and_rest_projections_bind_distinct_fields(self):
        row = fresh()
        original = bindings.reconstruct(row, set(), set())
        for field in ("sha", "pid", "branch"):
            altered = bindings.reconstruct(row | {field: 31 if field == "pid" else "c" * 40}, set(), set())
            for name in ("snapshot_sha256", "rest_sha256"):
                self.assertNotEqual(original["initial"][name], altered["initial"][name])


if __name__ == "__main__":
    unittest.main()
