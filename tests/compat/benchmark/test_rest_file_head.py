"""File HEAD projections, privacy and selector replay on the private T02 fixture."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import ledger
import rest
import rest_client as client
import rest_file_head as heads
import rest_tag_bindings as review
import test_rest_client as transport
import test_rest_tag_bindings as tags


def response(req):
    return dict(status=req["expected"], headers={"content-type": "application/json", **req["metadata"]}, body=None)


def control():
    data = tags.control()
    rows = [heads.inspect(response(req), req) for req in heads.requests(1, data["commit"])]
    data.update(mode=heads.MODE, routes=list(heads.ROUTES), request_plan_sha256=heads.digest(),
                initial=rows, reloaded=deepcopy(rows))
    return data


def replay(data):
    return review.replay(data, "a"*40, "b"*64, "c"*40, file_head=True)


class FileMetadata(unittest.TestCase):
    def test_exact_targets_and_roles(self):
        commit = "d"*40
        rows = list(heads.requests(73, commit))
        self.assertEqual(len({(r["target"], r["role"]) for r in rows}), 28)
        self.assertEqual({r["expected"] for r in rows if r["role"] != "reporter"}, {404})
        self.assertEqual({r["expected"] for r in rows if r["role"] == "reporter"}, {200, 400, 404})
        self.assertIn("/api/v4/projects/73/repository/files/docs%2FT02%20guide.txt?ref=" + commit,
                      [r["target"] for r in rows])
        self.assertIn("/api/v4/projects/swap-lab%2Fsample/repository/files/docs%2FT02%20guide.txt/blame",
                      [r["target"] for r in rows])

    def test_transport_collects_metadata_only_for_opted_in_head(self):
        origins, _ = transport.leases()
        origin = next(iter(origins.values()))
        target = next(heads.requests(1, "d"*40))["target"]
        with patch.object(client.http.client, "HTTPConnection") as connect:
            raw = transport.mock_response(200, b"")
            raw.headers.add_header("X-Gitlab-Size", "20")
            raw.headers.add_header("X-Gitlab-Size", "21")
            connect.return_value.getresponse.return_value = raw
            seen = client.exchange(origin, "", target, head=True, file_metadata=True)
            self.assertEqual(connect.return_value.request.call_args.args[:2], ("HEAD", target))
            self.assertEqual(seen["headers"]["x-gitlab-size"], ["20", "21"])
            self.assertNotIn("x-gitlab-size", client.exchange(origin, "", target, head=True)["headers"])
            with self.assertRaises(ValueError):
                client.exchange(origin, "", target, file_metadata=True)

    def test_exact_metadata_rejects_missing_changed_and_duplicate_fields(self):
        req = next(heads.requests(1, "d"*40))
        self.assertEqual(len(req["metadata"]), 10)
        for name, value in req["metadata"].items():
            for changed in (None, "sensitive", [value, value]):
                raw = response(req)
                if changed is None:
                    del raw["headers"][name]
                else:
                    raw["headers"][name] = changed
                row = heads.inspect(raw, req)
                self.assertEqual(row["differences"], [name])
                self.assertNotIn(b"sensitive", ledger.encode(row))

    def test_denial_with_metadata_or_redirect_is_visible(self):
        req = next(r for r in heads.requests(1, "d"*40) if r["role"] == "outsider")
        raw = response(req)
        raw["headers"].update({"x-gitlab-ref": "sensitive", "location": "sensitive"})
        row = heads.inspect(raw, req)
        self.assertEqual(row["differences"], ["location", "x-gitlab-ref"])
        self.assertNotIn(b"sensitive", ledger.encode(row))

    def test_errors_do_not_mask_status_media_or_payload(self):
        req = next(r for r in heads.requests(1, "d"*40) if r["step"] == "no_ref")
        raw = dict(response(req), status=200, headers={"content-type": "text/html"}, body="sensitive")
        row = heads.inspect(raw, req)
        self.assertEqual(row["differences"], ["status", "content-type", "body"])
        self.assertNotIn(b"sensitive", ledger.encode(row))

    def test_exact_batch_counts_and_leg_coverage(self):
        cases, links = replay(control())
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (12, 56, 336))
        for route in heads.ROUTES:
            self.assertEqual(sum(r["route"] == route for r in links), 28)
        self.assertTrue(all(c["config"] == heads.FIXTURE and c["data_state"] == heads.STATE for c in cases))

    def test_differences_survive_replay(self):
        data = control()
        for phase in review.BATCHES:
            data[phase][0]["metadata"]["x-gitlab-blob-id"] = "absent"
            data[phase][0]["differences"] = ["x-gitlab-blob-id"]
        with self.assertRaises(ValueError):
            replay(data)
        data["outcome"] = "difference"
        self.assertEqual(sum(bool(r["differences"]) for r in replay(data)[1]), 2)

    def test_projection_or_request_tampering_blocks(self):
        for update in (dict(role="owner"), dict(route="slug"), dict(id=heads.FILE + "/blame"),
                       dict(status=201), dict(empty=False), dict(metadata={}), dict(differences=["status"])):
            data = control()
            data["initial"][0].update(update)
            with self.subTest(change=update), self.assertRaises(ValueError):
                replay(data)

    def test_reject_wrong_fixture_pins_or_missing_reads(self):
        data = control()
        data["reloaded"].pop()
        for row in (data, tags.control(), dict(control(), driver_dirty=True),
                    dict(control(), request_plan_sha256="d"*64), dict(control(), routes=[heads.FILE])):
            with self.assertRaises(ValueError):
                replay(row)

    def test_binding_is_exactly_one_route(self):
        cases, _ = replay(control())
        row = dict(id=heads.FILE, kind="rest", domain="W03", suite="T02", route_catalog=rest.CAPTURE,
                   disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                   scenario_ids=[], clients=[], data_states=[], roles=[])
        chosen = [c for c in cases if c["case_id"].startswith("t02.metadata.file.")]
        self.assertEqual(review.bind(row, chosen, heads.FILE)["fixture"], heads.FIXTURE)
        for wrong in (cases, chosen[:-1], chosen[:1] * 6, [dict(c, config=review.FIXTURE) for c in chosen]):
            with self.assertRaises(ValueError):
                review.bind(row, wrong, heads.FILE)


if __name__ == "__main__":
    unittest.main()
