"""The tag fixture retains role-specific failures without creating CE observations."""
from copy import deepcopy
import unittest

import ledger
import rest
import rest_tag_bindings as review
import rest_tags


def control():
    rows = []
    for spec in rest_tags.requests(7):
        fields = {key: spec[key] for key in ("step", "route", "role")}
        rows.append(dict(fields, id=rest_tags.ROUTE, status=200 if spec["role"] == "reporter" else 404,
                         differences=[]))
    return dict(mode="single_engine_tag_pages", format_version=1, stage="finished", outcome="local_match",
                routes=[rest_tags.ROUTE], request_plan_sha256=rest_tags.digest(), ce_sha=ledger.CE,
                paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS), source_sha_declared="a"*40,
                binary_sha256="b"*64, driver_sha="c"*40, driver_dirty=False, postgres="17.12", commit="d"*40,
                initial=rows, reloaded=deepcopy(rows), unchanged=True)


def replay(data):
    return review.replay(data, "a"*40, "b"*64, "c"*40)


class TagBindings(unittest.TestCase):
    def test_schedule_groups_both_addressing_modes_and_all_three_roles(self):
        cases, links = replay(control())
        self.assertEqual(len(cases), 6)
        self.assertEqual({r["case_id"] for r in cases},
                         {f"t02.tags.{route}.{role}" for route in ("id", "path") for role in review.ROLES})
        self.assertEqual(len(list(ledger.plan_steps(cases))), 288)
        self.assertEqual(len(links), 48)
        self.assertEqual({(r["case_id"], s["id"]) for r in cases for s in r["steps"]},
                         {(r["case_id"], r["step"]) for r in links})
        self.assertEqual({r["phase"] for r in links}, {"initial", "reloaded"})

    def test_exactly_one_bad_role_on_restart_is_retained(self):
        data = control()
        data.update(outcome="difference", unchanged=False)
        data["reloaded"][-1].update(status=200, differences=["status", "denied"])
        cases, links = replay(data)
        self.assertEqual([r for r in links if r["differences"]], [
            dict(case_id="t02.tags.path.anonymous", step="reloaded.path-anonymous",
                 phase="reloaded", index=23, status=200, differences=["status", "denied"])])
        self.assertEqual(len(cases), 6)
        data["outcome"] = "local_match"
        with self.assertRaises(ValueError):
            replay(data)

    def test_shared_difference_is_not_success(self):
        data = control()
        for phase in review.BATCHES:
            data[phase][1]["differences"] = ["link", "x-next-page", "names"]
        with self.assertRaises(ValueError):
            replay(data)
        data["outcome"] = "difference"
        self.assertEqual(sum("names" in link["differences"] for link in replay(data)[1]), 2)

    def test_changed_restart_does_not_require_a_visible_difference_in_the_projection(self):
        data = control()
        data["unchanged"] = False
        with self.assertRaises(ValueError):
            replay(data)
        data["outcome"] = "difference"
        self.assertEqual(len(replay(data)[1]), 48)
        data["unchanged"] = True
        data["initial"][0]["differences"] = ["link"]
        with self.assertRaises(ValueError):
            replay(data)

    def test_every_missing_or_reordered_call_is_rejected(self):
        for phase in review.BATCHES:
            for index in range(24):
                data = control()
                data["unchanged"] = False
                data["outcome"] = "difference"
                data[phase].pop(index)
                with self.assertRaises(ValueError):
                    replay(data)
                data[phase].insert(index, deepcopy(data[phase][(index+1) % 23]))
                with self.assertRaises(ValueError):
                    replay(data)

    def test_mismatched_pin_or_parity_claim(self):
        for key, value in (("request_plan_sha256", "b"*64), ("driver_sha", "1"*40), ("driver_dirty", True),
                           ("source_sha_declared", "3"*40), ("binary_sha256", "0"*64), ("ce_sha", "f"*40),
                           ("paired", True), ("behavioral_passes", 1), ("blocked_legs", []),
                           ("format_version", True), ("mode", "single_engine"), ("routes", [])):
            with self.subTest(key=key), self.assertRaises(ValueError):
                replay(dict(control(), **{key: value}))

    def test_invalid_differences_or_disclosure_in_projection(self):
        for changes in (dict(status=201), dict(status=True), dict(role="owner"),
                        dict(differences=["body", "names"]), dict(differences=["link", "link"]),
                        dict(differences=["denied"]), dict(differences=["status"]),
                        dict(differences=["private-value"]), dict(body="private-value")):
            data = dict(control(), unchanged=False, outcome="difference")
            data["initial"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replay(data)

    def test_exact_route_and_no_overwriting_prior_reviews(self):
        row = dict(id=rest_tags.ROUTE, kind="rest", domain="W03", suite="T02", route_catalog=rest.CAPTURE,
                   disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                   scenario_ids=[], clients=[], data_states=[], roles=[])
        cases, _ = replay(control())
        patch = review.bind(row.copy(), cases)
        self.assertEqual(patch["id"], rest_tags.ROUTE)
        self.assertEqual(len(patch["scenario_ids"]), 6)
        for overrides in (dict(id=rest_tags.ROUTE + "/:tag_name"), dict(fixture="other"),
                          dict(roles=["owner"]), dict(domain="W04"), dict(required_legs=["A"])):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                review.bind(dict(row, **overrides), cases)


if __name__ == "__main__":
    unittest.main()
