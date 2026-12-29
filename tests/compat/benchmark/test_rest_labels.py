"""T02. Resolve labels by scope and identity through writes, filters and restart."""
from copy import deepcopy
import unittest
from urllib.parse import urlencode

import ledger
import rest_labels as labels
import rest_tag_bindings as review

IDS = {"project": 31, "group": 27}
HANDLES = {k: i for i, k in enumerate(labels.FINAL, 1)}


def request(kind, action, step, role="owner"):
    row, = (r for r in labels.requests(False) if (r["kind"], r["action"], r["step"], r["role"])
            == (kind, action, step, role))
    return row


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2"*40,
                source_sha_declared="3"*40, binary_sha256="4"*64, postgres="17.12", commit="5"*40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=labels.digest(),
                routes=list(labels.ROUTES), mode=labels.MODE)
    for phase in ("initial", "reloaded"):
        data[phase] = [labels.project(req, req["expected"], True, [], True)
                       for req in labels.requests(phase == "reloaded")]
    return data


def replay(data):
    return review.replay(data, "3"*40, "4"*64, "2"*40, label_scope=True)


class Labels(unittest.TestCase):
    def test_registration_leaves_previously_bound_project_creation_alone(self):
        cases, links = replay(capture())
        self.assertEqual(len(labels.ROUTES), 19)
        self.assertNotIn("POST /projects/:id/labels", labels.ROUTES)
        self.assertEqual(len(cases), 56)
        self.assertEqual(len(links), 168)
        self.assertEqual(sum(link["phase"] == "reloaded" for link in links), 56)
        self.assertEqual({link["route"] for link in links}, labels.ROUTES.keys())
        self.assertEqual({case["role"] for case in cases}, {"owner", "guest", "reporter", "outsider", "anonymous"})
        list(ledger.plan_steps(cases))

    def test_encoded_scope_name_and_numeric_subscription(self):
        show = request("project", "show", "by-name", "reporter")
        self.assertEqual(labels.target(show, IDS, HANDLES),
                         ("GET", "/api/v4/projects/t02-labels%2Fsample/labels/Blue%20%2B%20team"))
        sub = request("group", "subscribe", "apply", "reporter")
        self.assertEqual(labels.target(sub, IDS, HANDLES),
                         ("POST", f"/api/v4/groups/27/labels/{HANDLES['group']}/subscribe"))

    def test_legacy_requests_are_separate_from_name_routes(self):
        for kind in labels.KINDS:
            delete = request(kind, "delete", "remove")
            remove = request(kind, "remove", "remove")
            base = f"/api/v4/{kind}s/{IDS[kind]}/labels"
            self.assertEqual(labels.target(delete, IDS, HANDLES), ("DELETE", base))
            self.assertEqual(delete["payload"], {"name": "Legacy "+kind})
            self.assertEqual(labels.target(remove, IDS, HANDLES), ("DELETE", base+"/"+str(HANDLES[kind+"-drop"])))
        promote = request("project", "legacy", "apply")
        self.assertEqual(labels.target(promote, IDS, HANDLES), ("PUT", "/api/v4/projects/31/labels/promote"))
        self.assertEqual(promote["payload"], {"name": "Delta shared"})

    def test_promoted_label_requires_a_new_group_identity(self):
        req = request("project", "promote", "apply")
        body = labels.entity(req, "promoted", HANDLES)
        self.assertTrue(labels.valid(req, ledger.encode(body), HANDLES))
        self.assertNotIn("priority", body)
        for value in (HANDLES["move"], True, HANDLES["project"]):
            self.assertFalse(labels.valid(req, ledger.encode(dict(body, id=value)), HANDLES))
        reused = dict(HANDLES, promoted=HANDLES["move"])
        self.assertFalse(labels.valid(req, ledger.encode(dict(body, id=reused["move"])), reused))

    def test_missing_promotion_leaves_observable_read_failures(self):
        handles = dict(HANDLES)
        del handles["promoted"]
        for req in (request("project", "promote", "apply"), request("group", "show", "promoted", "reporter"),
                    request("project", "list", "filtered1")):
            self.assertFalse(labels.valid(req, b'{"message":"missing"}', handles))

    def test_no_duplicate_or_malformed_label_binding(self):
        handles = dict(HANDLES)
        for number in (False, 1.0, -1, 0, handles["project"]):
            with self.subTest(number=number), self.assertRaises(ValueError):
                labels.remember(ledger.encode(dict(id=number)), handles, "extra")
        with self.assertRaises(ValueError):
            labels.remember(ledger.encode(dict(id=900)), handles, "project")
        self.assertEqual(handles, HANDLES)

    def test_inherited_body_and_counts_match_exact_types(self):
        req = request("project", "list", "page-1", "reporter")
        row = labels.entity(req, "group", HANDLES)
        self.assertFalse(row["is_project_label"])
        self.assertTrue(row["subscribed"])
        self.assertIsNone(row["priority"])
        self.assertEqual(row["open_issues_count"], 0)
        self.assertTrue(labels.valid(req, ledger.encode([row]), HANDLES))
        for edits in (dict(subscribed=1), dict(is_project_label=True), dict(priority=0), dict(open_issues_count=False),
                      dict(description_html=""), dict(archived=0), dict(id=HANDLES["project"]), dict(unexpected=1)):
            self.assertFalse(labels.valid(req, ledger.encode([row | edits]), HANDLES))

    def test_subscription_is_per_actor_and_retries_have_no_body(self):
        for kind in labels.KINDS:
            for action in ("subscribe", "unsubscribe"):
                req = request(kind, action, "apply", "reporter")
                row = labels.entity(req, kind, HANDLES)
                self.assertIs(row["subscribed"], action == "subscribe")
                self.assertFalse(labels.valid(req, ledger.encode(dict(row, subscribed=action != "subscribe")), HANDLES))
                retry = request(kind, action, "repeat", "reporter")
                self.assertEqual(retry["expected"], 304)
                self.assertTrue(labels.valid(retry, b"", HANDLES))
                self.assertFalse(labels.valid(retry, b"null", HANDLES))
            owner = request(kind, "show", "unsubscribed")
            self.assertFalse(labels.entity(owner, kind, HANDLES)["subscribed"])

    def test_filter_precedes_pagination_and_retains_order(self):
        for kind in labels.KINDS:
            for index, ref in enumerate(("promoted", "promoted-old"), 1):
                req = request(kind, "list", "filtered"+str(index))
                self.assertEqual(req["query"], {"search": "SHARED"})
                row = labels.entity(req, ref, HANDLES)
                self.assertTrue(labels.valid(req, ledger.encode([row]), HANDLES))
                self.assertFalse(labels.valid(req, ledger.encode([row, row]), HANDLES))
            for step in ("empty1", "filtered3"):
                req = request(kind, "list", step)
                self.assertTrue(labels.valid(req, b"[]", HANDLES))
                self.assertFalse(labels.valid(req, b"null", HANDLES))

    def test_link_reconstruction_includes_every_filter_and_scope(self):
        req = request("project", "list", "filtered1")
        base, path = "http://127.0.0.1:14444", "/api/v4/projects/31/labels"
        expected = labels.pages.page_fields(1, 2, id="31", search="SHARED")
        headers = {k.removeprefix("/headers/"): v for k, v in expected.items() if k.startswith("/headers/")}
        headers["link"] = ", ".join(f'<{base}{path}?{urlencode(v)}>; rel="{rel}"' for rel, v in headers["link"].items())
        self.assertEqual(labels.pagination(req, headers, base, path, IDS), [])
        for wrong in ("id=32", "id=31&id=31", "other=31"):
            changed = dict(headers, link=headers["link"].replace("id=31", wrong))
            self.assertEqual(labels.pagination(req, changed, base, path, IDS), ["link"])

    def test_error_envelopes_keep_expected_keys(self):
        req = request("group", "create", "no-color")
        self.assertTrue(labels.valid(req, b'{"error":"color is missing"}', HANDLES))
        for value in (b'{"message":"color is missing"}', b'{"error":"name missing"}', b'{}', b'broken'):
            self.assertFalse(labels.valid(req, value, HANDLES))
        guest = request("project", "edit", "forbidden", "guest")
        self.assertEqual(guest["expected"], 403)
        self.assertFalse(labels.valid(guest, b'{"message":"Forbidden","id":1}', HANDLES))

    def test_review_keeps_a_single_status_mismatch(self):
        raw = capture()
        raw["outcome"] = "difference"
        row = next(r for r in raw["initial"] if r["role"] == "guest")
        row.update(status=404, differences=["status"])
        _, links = replay(raw)
        self.assertEqual([(r["status"], r["expected"]) for r in links if r["differences"]], [(404, 403)])
        raw["outcome"] = "local_match"
        with self.assertRaises(ValueError):
            replay(raw)

    def test_replay_rejects_substitution_or_private_data(self):
        for edit in (dict(headers=["authorization"]), dict(body_ok=1), dict(raw="private"),
                     dict(step="stale"), dict(role="outsider"), dict(differences=["body"])):
            raw = capture()
            raw["initial"][0].update(edit)
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                replay(raw)
        for edit in (dict(reloaded=[]), dict(request_plan_sha256=review.BADGES), dict(unchanged=1)):
            with self.assertRaises(ValueError):
                replay(capture() | edit)

    def test_every_role_is_bound_once_to_the_registered_route(self):
        cases, _ = replay(capture())
        for route, slug in labels.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W04", suite="T02", route_catalog=review.rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       scenario_ids=[], clients=[], data_states=[], roles=[])
            group = [case for case in cases if case["case_id"].startswith("t02."+slug+".")]
            patch = review.bind(deepcopy(row), group, route)
            self.assertEqual(patch["roles"], sorted(c["role"] for c in group))
            for wrong in (group[1:], group+group[:1], [dict(c, config="other") for c in group]):
                with self.assertRaises(ValueError):
                    review.bind(deepcopy(row), wrong, route)
            with self.assertRaises(ValueError):
                review.bind(dict(row, scenario_ids=["previous"]), group, route)
