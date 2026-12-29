"""Source-derived T02 status reads, exact row order and restart receipts."""
from copy import deepcopy
from urllib.parse import urlencode
import unittest
from unittest.mock import patch

import ledger
import rest_client
import rest_statuses as statuses
import rest_tag_bindings as review
import test_rest_tag_bindings as tags

BASE = "http://127.0.0.1:19800"
COMMIT = "d"*40
STAMP = "2025-08-11T12:30:45.001Z"


def objects():
    return [dict(id=i+21, pipeline_id=999, name=name, status=state, ref="main", sha=COMMIT,
                 allow_failure=False, description=None, coverage=None, target_url=None, created_at=STAMP,
                 started_at=None, finished_at=STAMP, author=dict(id=17, username="swap-lab"))
            for i, (name, state) in enumerate(statuses.SEED)]


def response(req):
    fields = {"content-type": "application/json", **req["headers"]}
    if "link" in fields:
        url = BASE + req["target"].split("?")[0]
        fields["link"] = ", ".join(f'<{url}?{urlencode(query)}>; rel="{rel}"'
                                   for rel, query in fields["link"].items())
    body = req["body"]
    if isinstance(body, list):
        body = [objects()[i] for i in body]
    return dict(status=req["expected"], headers=fields, body=body)


def inspect(req, raw):
    return statuses.inspect(raw, req, BASE, COMMIT, objects())


def control():
    data = tags.control()
    rows = [inspect(req, response(req)) for req in statuses.requests(31, COMMIT, 999)]
    data.update(mode=statuses.MODE, routes=[statuses.ROUTE], request_plan_sha256=statuses.digest(),
                initial=rows, reloaded=deepcopy(rows))
    return data


def replay(data):
    return review.replay(data, "a"*40, "b"*64, "c"*40, commit_statuses=True)


class CommitStatuses(unittest.TestCase):
    def setUp(self):
        self.plan = list(statuses.requests(31, COMMIT, 999))
        self.steps = {r["step"]: r for r in self.plan if r["route"] == "path"}

    def test_both_addresses_traverse_latest_and_all_once(self):
        self.assertEqual(len({(r["target"], r["role"]) for r in self.plan}), 34)
        for address in ("path", "id"):
            pages = {r["step"]: r["body"] for r in self.plan if r["route"] == address}
            self.assertEqual(pages["first"] + pages["last"], [1, 2, 3])
            self.assertEqual(pages["all-first"] + pages["all-last"], [3, 2, 1, 0])
            self.assertEqual(pages["name-first"] + pages["name-last"], [0, 3])
            self.assertEqual(pages["branch"], [])
        self.assertIn("swap-lab%2Fsample", self.steps["first"]["target"])
        self.assertIn("pipeline_id=999", self.steps["pipeline"]["target"])

    def test_fixture_uses_owner_and_pins_one_pipeline(self):
        with patch.object(rest_client, "exchange", side_effect=[dict(status=201, body=obj) for obj in objects()]) as call:
            result = statuses.seed(None, "owner", COMMIT, 31, 17)
        self.assertEqual(result, objects())
        self.assertEqual(len(call.call_args_list), 4)
        for i, invocation in enumerate(call.call_args_list):
            _, token, url, body = invocation.args
            self.assertEqual((token, url), ("owner", "/api/v4/projects/31/statuses/" + COMMIT))
            self.assertEqual(body.get("pipeline_id"), 999 if i else None)
            self.assertEqual((body["name"], body["state"]), statuses.SEED[i])

    def test_refuse_broken_fixture(self):
        for key, value in (("id", 21), ("pipeline_id", 1), ("name", "other"), ("sha", "e"*40),
                           ("author", {"id": True}), ("status", "running")):
            entries = objects()
            entries[-1][key] = value
            with self.subTest(key=key), patch.object(rest_client, "exchange",
                    side_effect=[dict(status=201, body=obj) for obj in entries]), self.assertRaises(ValueError):
                statuses.seed(None, "owner", COMMIT, 31, 17)

    def test_detect_wrong_attempt_order_pipeline_shape_and_actor(self):
        req = self.steps["all-first"]
        for key, value in (("id", 21), ("pipeline_id", 998), ("sha", "a"*40), ("status", "success"),
                           ("author", dict(id=1, username="swap-lab")), ("coverage", False), ("ref", "other"),
                           ("finished_at", None), ("created_at", STAMP[:-1]),
                           ("finished_at", "2025-08-11T13:30:45.001Z"), ("allow_failure", 0), ("extra", None)):
            raw = response(req)
            raw["body"][0][key] = value
            with self.subTest(key=key):
                self.assertIn("body", inspect(req, raw)["differences"])
        raw = response(req)
        raw["body"].reverse()
        self.assertIn("body", inspect(req, raw)["differences"])

    def test_pagination_and_redirect(self):
        req = self.steps["name-last"]
        raw = response(req)
        raw["headers"].update(link=raw["headers"]["link"].replace(BASE, "https://example.invalid"),
                              location="private-redirect")
        raw["headers"]["x-total"] = "4"
        row = inspect(req, raw)
        self.assertEqual(row["differences"], ["link", "location", "x-total"])
        self.assertNotIn(b"private-redirect", ledger.encode(row))

    def test_access_and_validation_are_not_interchangeable(self):
        for name in ("anonymous", "outsider", "missing", "bad-order", "bad-sort", "bad-pipeline", "bad-all"):
            req = self.steps[name]
            raw = response(req)
            raw.update(status=200, body={"message": "do-not-export"})
            row = inspect(req, raw)
            self.assertEqual(row["differences"], ["status", "body"])
            self.assertNotIn(b"do-not-export", ledger.encode(row))

    def test_exact_profile_and_selectors(self):
        cases, links = replay(control())
        self.assertEqual((len(cases), len(links)), (6, 68))
        self.assertEqual(len({(r["case_id"], r["step"]) for r in links}), 68)
        self.assertTrue(all(not r["differences"] for r in links))
        self.assertTrue(all(c["config"] == statuses.FIXTURE and c["data_state"] == statuses.STATE for c in cases))

    def test_refuse_drift_unknown_fields_and_unreported_failures(self):
        for patch_row in (dict(step="bogus"), dict(role="owner"), dict(body_ok=False), dict(status=True),
                          dict(unknown="data"), dict(header_diff=["private"]), dict(differences=["status"])):
            data = control()
            data["reloaded"][0].update(patch_row)
            data.update(unchanged=False, outcome="difference")
            with self.subTest(key=list(patch_row)), self.assertRaises(ValueError):
                replay(data)

    def test_replay_preserves_a_disagreement(self):
        data = control()
        for phase in ("initial", "reloaded"):
            data[phase][0].update(status=404, body_ok=False, differences=["status", "body"])
        data.update(outcome="difference")
        self.assertEqual([r["differences"] for r in replay(data)[1] if r["differences"]], [["status", "body"]]*2)

    def test_capture_must_match_full_pinned_plan(self):
        for reason in ("missing", "reordered", "pin"):
            data = control()
            if reason == "missing":
                data["initial"].pop()
            elif reason == "reordered":
                data["initial"].reverse()
            else:
                data["request_plan_sha256"] = "b"*64
            with self.assertRaises(ValueError):
                replay(data)
