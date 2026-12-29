"""T02 error contracts for unsigned commits and lightweight tags."""
from copy import deepcopy
import unittest

import ledger
import rest
import rest_signatures as refs
import rest_tag_bindings as review
import test_rest_tag_bindings as tags


def response(name):
    return dict(status=404, headers={"content-type": "application/json; charset=utf-8"},
                body={"message": "404 " + name + " Not Found"})


def capture():
    data = tags.control()
    rows = [refs.inspect(response(req["expected"]), req) for req in refs.requests(1, data["commit"])]
    data.update(mode="single_engine_unsigned_refs", routes=list(refs.ROUTES), request_plan_sha256=refs.digest(),
                initial=rows, reloaded=deepcopy(rows))
    return data


def replay(data):
    return review.replay(data, "a"*40, "b"*64, "c"*40, unsigned=True)


class UnsignedRefs(unittest.TestCase):
    def test_exact_targets_and_denials(self):
        rows = list(refs.requests(73, "d"*40))
        self.assertEqual(len(rows), 30)
        self.assertEqual(len({(r["target"], r["role"]) for r in rows}), 30)
        self.assertEqual({r["expected"] for r in rows if r["role"] != "reporter"}, {"Project"})
        self.assertEqual({r["expected"] for r in rows if r["role"] == "reporter"}, {"Signature", "Commit", "Tag"})
        self.assertIn("/api/v4/projects/73/repository/commits/" + "d"*40 + "/signature",
                      [r["target"] for r in rows])
        self.assertIn("/api/v4/projects/swap-lab%2Fsample/repository/tags/rel-1/signature",
                      [r["target"] for r in rows])

    def test_same_status_wrong_envelope_is_a_difference(self):
        request = next(refs.requests(1, "d"*40))
        self.assertFalse(refs.inspect(response("Signature"), request)["differences"])
        self.assertEqual(refs.inspect(response("Project"), request)["differences"], ["envelope"])
        row = refs.inspect(dict(response("Signature"), status=302, headers={"location": "secret"},
                                body={"message": "404 Signature Not Found", "extra": "secret"}), request)
        self.assertEqual(row["differences"], ["status", "content-type", "location", "envelope"])
        self.assertNotIn(b"secret", ledger.encode(row))

    def test_two_routes_six_legs_two_sessions(self):
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (12, 60, 360))
        for route in refs.ROUTES:
            chosen = refs.cases_for(cases, route)
            self.assertEqual(len(chosen), 6)
            self.assertEqual({r["role"] for r in chosen}, set(review.ROLES))

    def test_one_wrong_reporter_body_survives_both_batches(self):
        data = capture()
        for phase in review.BATCHES:
            data[phase][0]["envelope"] = "Commit"
            data[phase][0]["differences"] = ["envelope"]
        with self.assertRaises(ValueError):
            replay(data)
        data["outcome"] = "difference"
        self.assertEqual(sum(bool(r["differences"]) for r in replay(data)[1]), 2)

    def test_reject_tampering_and_missing_reads(self):
        for item in (dict(envelope="Project"), dict(json_media=False), dict(status=True),
                     dict(extra_headers=["location"]), dict(extra_headers=["token"]), dict(body="secret"),
                     dict(id=refs.TAG), dict(differences=["status"]), dict(envelope="secret")):
            data = capture()
            for phase in review.BATCHES:
                data[phase][0].update(item)
            with self.subTest(item=item), self.assertRaises(ValueError):
                replay(data)
        data = capture()
        data["reloaded"].pop()
        with self.assertRaises(ValueError):
            replay(data)

    def test_group_must_belong_to_the_exact_route(self):
        cases, _ = replay(capture())
        row = dict(id=refs.TAG, kind="rest", domain="W03", suite="T02", route_catalog=rest.CAPTURE,
                   disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                   scenario_ids=[], clients=[], data_states=[], roles=[])
        selected = refs.cases_for(cases, refs.TAG)
        self.assertEqual(review.bind(row, selected, refs.TAG)["id"], refs.TAG)
        for wrong in (refs.cases_for(cases, refs.COMMIT), selected[:-1], selected[:1] * 6):
            with self.assertRaises(ValueError):
                review.bind(row, wrong, refs.TAG)

    def test_not_interchangeable_with_tag_pages(self):
        with self.assertRaises(ValueError):
            replay(tags.control())
        with self.assertRaises(ValueError):
            tags.replay(capture())
        for changes in (dict(routes=[refs.TAG]), dict(request_plan_sha256="0"*64), dict(paired=True),
                        dict(driver_dirty=True), dict(behavioral_passes=1)):
            with self.assertRaises(ValueError):
                replay(capture() | changes)


if __name__ == "__main__":
    unittest.main()
