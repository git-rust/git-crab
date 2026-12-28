"""Synthetic, fully local checks for the differential oracle."""
from copy import deepcopy
import json
import unittest

from oracle import binary, compare, compare_events


ORIGINS = {"reference": "http://127.0.0.1:8001", "candidate": "http://127.0.0.1:8002"}
POLICY = {
    "version": 1, "case_id": "issues.create.owner",
    "steps": [
        {"id": "create", "status": 201, "effects": 1, "fields": {
            "/body/id": {"op": "bind", "domain": "issues", "name": "issue"},
            "/body/author": {"op": "bind", "domain": "users", "name": "author"},
            "/body/created_at": {"op": "clock", "name": "created"},
            "/headers/location": {"op": "url", "path": "/issues/{issue}"},
            "/session": {"op": "bind", "domain": "sessions", "name": "writer"},
            "/effects/0/issue": {"op": "ref", "name": "issue"},
            "/body/draft": {"op": "expect", "value": False},
        }},
        {"id": "reload", "status": 200, "effects": 1, "poll": {"limit": 4, "timeout_ms": 100},
         "fields": {
            "/session": {"op": "bind", "domain": "sessions", "name": "reader"},
            "/body/id": {"op": "ref", "name": "issue"},
            "/body/author": {"op": "ref", "name": "author"},
            "/body/updated_at": {"op": "since", "anchor": "created", "slack_ms": 2},
            "/effects/0/issue": {"op": "ref", "name": "issue"},
            "/headers/x-next-page": {"op": "expect", "value": "2"},
            "/body/blob": {"op": "expect", "value": binary(b"abc")},
        }},
        {"id": "denied", "status": 403, "denial": True, "effects": 1, "fields": {
            "/body": {"op": "expect", "value": {"message": "403 Forbidden"}},
            "/effects/0/issue": {"op": "ref", "name": "issue"},
        }},
    ],
}


def observations(side):
    i, user, day = (1, 1, "01") if side == "reference" else (42, 5, "17")
    effect = [{"issue": i, "event": "created"}]

    def response(status, body, **other):
        return dict(transport=True, fixture_ok=True, status=status, body=body, effects=deepcopy(effect),
                    headers={"Content-Type": "application/json"}, **other)

    create = response(201, dict(id=i, author=user, created_at=f"2026-02-{day}T08:00:00.000Z",
                                draft=False, title="sample"), session="write-" + side)
    create["headers"]["location"] = ORIGINS[side] + f"/issues/{i}"
    reload = response(200, dict(id=i, author=user, updated_at=f"2026-02-{day}T08:00:01.000Z",
                                labels=["one", "two"], parent=None, blob=binary(b"abc")),
                      session="read-" + side, cookies=[{"secure": True, "path": "/"}],
                      poll={"elapsed_ms": [0, 20, 50], "done": True})
    reload["headers"]["X-Next-Page"] = "2"
    return dict(create=create, reload=reload, denied=response(403, {"message": "403 Forbidden"}))


class Oracle(unittest.TestCase):
    def setUp(self):
        self.ce = observations("reference")
        self.rust = observations("candidate")
        self.policy = deepcopy(POLICY)

    def verify(self, **kw):
        return compare(self.ce, self.rust, self.policy, origins=ORIGINS, **kw)

    def test_control_and_reversed_pair_preserve_inputs(self):
        self.rust["reload"]["poll"]["elapsed_ms"] = [5, 40]
        headers = self.rust["reload"]["headers"]
        headers["content-type"] = headers.pop("Content-Type")
        self.rust["reload"]["body"]["updated_at"] = "2026-02-17T08:00:01.002Z"
        before = deepcopy(self.rust)
        self.assertEqual(self.verify()["status"], "match")
        self.assertEqual(self.rust, before)
        reverse = dict(reference=ORIGINS["candidate"], candidate=ORIGINS["reference"])
        self.assertEqual(compare(self.rust, self.ce, self.policy, origins=reverse)["status"], "match")

    def test_wrong_results_are_differences(self):
        for step, section, key, value in (
            ("create", "body", "id", "42"), ("create", "body", "draft", "false"),
            ("create", "headers", "location", ORIGINS["reference"] + "/issues/42"),
            ("create", "headers", "location", ORIGINS["candidate"] + "/issues/12"),
            ("reload", "body", "labels", ["two", "one"]), ("reload", "body", "parent", False),
            ("reload", "body", "author", 123), ("reload", "body", "id", 777),
            ("reload", "body", "updated_at", "2026-02-17T08:00:01.003Z"),
            ("reload", "body", "updated_at", "2026-02-17T08:00:01Z"),
            ("reload", "body", "blob", binary(b"abd")), ("reload", "body", "blob", binary(b"abcd")),
            ("reload", "headers", "X-Next-Page", "3"), ("reload", "headers", "Content-Type", "text/plain"),
            ("reload", "cookies", 0, {"secure": False, "path": "/"}),
            ("denied", "body", "message", ["403 Forbidden"]),
        ):
            with self.subTest(step=step, section=section, key=key, value=value):
                self.rust = observations("candidate")
                self.rust[step][section][key] = value
                result = self.verify()
                self.assertEqual(result["status"], "difference")
                self.assertEqual(result["first_step"], step)

    def test_missing_null_type_and_redaction(self):
        del self.rust["reload"]["body"]["parent"]
        result = self.verify()
        self.assertEqual(result["status"], "difference")
        self.assertEqual(result["diff"][0]["reason"], "missing")
        for original, changed in ((False, 0), (1, 1.0), (None, "null")):
            self.ce["reload"]["body"]["parent"] = original
            self.rust["reload"]["body"]["parent"] = changed
            self.assertEqual(self.verify()["diff"][0]["reason"], "type")
        self.rust = observations("candidate")
        self.ce = observations("reference")
        self.rust["create"]["body"]["private-key"] = "private-value"
        result = self.verify()
        self.assertEqual(result["case_id"], POLICY["case_id"])
        self.assertEqual(result["first_step"], "create")
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("127.0.0.1", json.dumps(result))

    def test_denials_require_a_valid_reference(self):
        self.rust["create"]["status"] = 404
        self.assertEqual(self.verify()["status"], "difference")
        self.ce["create"]["status"] = 404
        self.assertEqual(self.verify()["status"], "invalid_oracle")
        self.ce = observations("reference")
        self.rust = observations("candidate")
        del self.policy["steps"][2]["denial"]
        self.assertEqual(self.verify()["status"], "invalid_oracle")
        self.policy = deepcopy(POLICY)
        for side in (self.ce, self.rust):
            side["denied"]["body"] = {"error": "unrelated"}
        self.assertEqual(self.verify()["status"], "invalid_oracle")

    def test_bad_control_or_transport_cannot_match(self):
        for side, field, value, status in (
            ("reference", "fixture_ok", False, "invalid_oracle"),
            ("candidate", "fixture_ok", False, "lab_error"),
            ("reference", "transport", None, "lab_error"),
            ("candidate", "transport", False, "lab_error"),
            ("reference", "status", True, "invalid_oracle"),
        ):
            with self.subTest(side=side, field=field):
                ref, candidate = deepcopy(self.ce), deepcopy(self.rust)
                (ref if side == "reference" else candidate)["create"][field] = value
                self.assertEqual(compare(ref, candidate, POLICY, origins=ORIGINS)["status"], status)
        del self.rust["reload"]
        self.assertEqual(self.verify()["status"], "lab_error")
        self.assertEqual(self.verify()["first_step"], "reload")

    def test_domain_bindings_are_one_to_one(self):
        fields = self.policy["steps"][0]["fields"]
        fields["/body/reviewer"] = {"op": "bind", "domain": "users", "name": "reviewer"}
        self.ce["create"]["body"]["reviewer"] = 2
        self.rust["create"]["body"]["reviewer"] = 6
        self.assertEqual(self.verify()["status"], "match")
        self.rust["create"]["body"]["reviewer"] = self.rust["create"]["body"]["author"]
        self.assertEqual(self.verify()["status"], "difference")

    def test_reject_ambiguous_headers_or_origins(self):
        self.ce["create"]["headers"]["content-type"] = "text/plain"
        self.assertEqual(self.verify()["status"], "invalid_oracle")
        self.ce = observations("reference")
        for origin in ("http://[", "http://localhost:90000", "http://localhost/api", None):
            origins = dict(ORIGINS, reference=origin)
            self.assertEqual(compare(self.ce, self.rust, POLICY, origins=origins)["status"], "lab_error")

    def test_repeated_headers_retain_order_and_original_urls(self):
        fields = self.policy["steps"][1]["fields"]
        fields["/headers/link/0"] = {"op": "url", "path": "/issues/{issue}?page=2"}
        for side, data in (("reference", self.ce), ("candidate", self.rust)):
            issue = data["create"]["body"]["id"]
            data["reload"]["headers"]["Link"] = [ORIGINS[side] + f"/issues/{issue}?page=2", "/last"]
        before = deepcopy(self.ce)
        self.assertEqual(self.verify()["status"], "match")
        self.assertEqual(self.ce, before)
        self.rust["reload"]["headers"]["Link"].reverse()
        self.assertEqual(self.verify()["status"], "difference")

    def test_effects_and_fresh_session(self):
        reload = self.rust["reload"]
        for events in ([], reload["effects"] * 2, [{"event": "changed", "issue": 42}]):
            reload["effects"] = events
            self.assertEqual(self.verify()["status"], "difference")
        self.rust = observations("candidate")
        self.rust["reload"]["session"] = self.rust["create"]["session"]
        self.assertEqual(self.verify()["status"], "difference")
        self.ce["reload"]["effects"] = []
        self.assertEqual(self.verify()["status"], "invalid_oracle")

    def test_polls_are_bounded(self):
        for times, done in (([], True), ([0, 1000], True), ([0, 5], False),
                            ([0, 10, 5], True), ([0, 1, 2, 3, 4], True)):
            self.rust["reload"]["poll"] = {"elapsed_ms": times, "done": done}
            self.assertEqual(self.verify()["status"], "difference")
        self.ce["reload"]["poll"]["done"] = False
        self.assertEqual(self.verify()["status"], "invalid_oracle")

    def test_bad_policy_is_never_a_match(self):
        for value in (True, 2, "1"):
            self.policy["version"] = value
            self.assertEqual(self.verify()["status"], "invalid_oracle")
        self.policy = deepcopy(POLICY)
        self.policy["steps"][0]["fields"]["/body/id"]["op"] = "ignore"
        self.assertEqual(self.verify()["status"], "invalid_oracle")
        self.policy = deepcopy(POLICY)
        self.policy["steps"][1]["fields"]["/body/id"]["name"] = "absent"
        self.assertEqual(self.verify()["status"], "invalid_oracle")
        self.policy["steps"] = []
        self.assertEqual(self.verify()["status"], "invalid_oracle")

    def test_phase_c_requires_both_probes(self):
        probes = {"read": ["transaction completed"], "write": ["transaction completed"]}
        self.assertEqual(self.verify(leg="C", probes=probes)["status"], "match")
        self.assertEqual(self.verify(leg="C")["status"], "lab_error")
        probes["write"] = ["failed"]
        self.assertEqual(self.verify(leg="C", probes=probes)["status"], "lab_error")

    def test_ledger_requires_every_observed_side_once(self):
        events = [(dict(side=side, step=step, attempt=1, case_id=POLICY["case_id"],
                        run_id="run1", state="observed", leg="A"), value)
                  for side, steps in (("reference", self.ce), ("candidate", self.rust))
                  for step, value in steps.items()]

        def verdict(rows):
            return compare_events(rows, POLICY, leg="A", attempt=1, origins=ORIGINS)["status"]

        self.assertEqual(verdict(events[::-1]), "match")
        for broken in ([], events[:-1], events + [events[0]]):
            self.assertEqual(verdict(broken), "lab_error")
        for state in ("blocked", "skipped", "missing", "invalid_oracle", "lab_error", "flaky"):
            rows = deepcopy(events)
            rows[0][0]["state"] = state
            self.assertEqual(verdict(rows), "invalid_oracle" if state == "invalid_oracle" else "lab_error")
        events[-1][0]["run_id"] = "other"
        self.assertEqual(verdict(events), "lab_error")
