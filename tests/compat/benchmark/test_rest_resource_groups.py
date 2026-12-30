"""Offline contracts for T02 resource group selection and mode persistence."""

from copy import deepcopy
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

import ledger
import rest
import rest_artifact_fixture as coordinator
import rest_local as local
import rest_queue_fixture as fixture
import rest_resource_groups as queue
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:23233"
IDS = dict(project=47, owner=5)
STAMP = "2025-01-01T00:00:00Z"
LATER = "2025-01-01T00:00:01Z"
MEDIA = {"content-type": "application/json"}


def controls(mode="unordered"):
    idle = dict(id=11, key=queue.IDLE, process_mode="unordered", created_at=STAMP, updated_at=STAMP)
    active = dict(idle, id=12, key=queue.KEY, process_mode=mode, updated_at=STAMP if mode == "unordered" else LATER)
    return {queue.IDLE: idle, queue.KEY: active}


def jobs(rotated=False):
    result = {}
    for index, (revision, sha) in enumerate(fixture.SHAS.items()):
        running = revision == ("newer" if rotated else "holder")
        status = "running" if running else "created" if revision == "future" else "pending"
        result[revision] = dict(id=index+1, name="deploy", stage="deploy", ref="main", tag=False, status=status,
                                user=dict(id=5, username="swap-lab"), project=dict(ci_job_token_scope_enabled=False),
                                commit=dict(id=sha), pipeline=dict(id=index+51, sha=sha, project_id=47, source="push"),
                                allow_failure=False, coverage=None, created_at=STAMP, started_at=LATER if running else None,
                                finished_at=None, erased_at=None, duration=None, queued_duration=None if status == "created" else 3,
                                web_url=f"{BASE}/{queue.PATH}/-/jobs/{index+1}")
    return result


def step(route, name="handoff", role="owner"):
    req, = (r for r in queue.requests(False) if (r["id"], r["step"], r["role"]) == (route, name, role))
    return req


def headers(req):
    params = dict(req["query"], id="47")
    fields = queue.pages.page_fields(req["page"], len(req["visible"]), per_page=req["per_page"], **params)
    path = BASE + queue.target(req, 47).split("?")[0]
    links = fields.pop("/headers/link")
    link = ", ".join(f'<{path}?{urlencode(query)}>; rel="{rel}"' for rel, query in links.items())
    return {**MEDIA, "link": link, **{key[9:]: value for key, value in fields.items() if key.startswith("/headers/")}}


def inspect(req, data, fields=None, jobs_by_key=None, *, status=200, effect=None):
    current = jobs(req["rotated"]) if jobs_by_key is None else jobs_by_key
    raw = data if isinstance(data, bytes) else ledger.encode(data)
    return queue.inspect(req, status, MEDIA if fields is None else fields, raw, IDS, BASE,
                         controls(req["mode"]), current, effect)


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2"*40,
                source_sha_declared="3"*40, binary_sha256="4"*64, postgres="17.12", commit="5"*40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=queue.digest(),
                routes=list(queue.ROUTES), mode=queue.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in queue.requests(phase == "reloaded"):
            positive = req["expected"] == 200
            rows.append(queue.project(req, req["expected"], True, [], True, True if positive else None,
                                      True if positive else None,
                                      True if positive and req["id"] in (queue.CURRENT, queue.UPCOMING) else None,
                                      True if req["id"] == queue.UPDATE else None,
                                      True if positive and "page" in req else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3"*40, "4"*64, "2"*40, queue_scope=True, **options)


class ResourceGroups(TestCase):
    def test_bind_each_role_in_its_domain(self):
        data = capture()
        queue.require_queues(data)
        cases, links = replay(data)
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (35, 208, 1248))
        for route, slug in queue.ROUTES.items():
            selected = [c for c in cases if c["case_id"].startswith("t02." + slug + ".")]
            domain = "W07R" if route in (queue.CURRENT, queue.UPCOMING) else "W07"
            row = dict(id=route, kind="rest", domain=domain, suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       roles=[], data_states=[], scenario_ids=[], clients=[])
            patch = binding.bind(row, selected, route)
            self.assertEqual(patch["roles"], sorted(queue.ROLES))
            for source, batch in ((row | patch, selected), (row, cases), (row, selected[1:]),
                                  (dict(row, domain="W07R" if domain == "W07" else "W07"), selected)):
                with self.assertRaises(ValueError):
                    binding.bind(source, batch, route)

    def test_pin_inputs_and_exclusive_plan(self):
        self.assertEqual(binding.QUEUES, queue.digest())
        with patch.object(rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                queue.check_ce(None)
        data = capture()
        with patch.dict(fixture.SHAS, older="5"*40):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(data, report_scope=True)

    def test_rebuild_the_five_pushes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "queues"
            revisions = [fixture.commit(root, local.git_ops, key) for key in fixture.SHAS]
            self.assertEqual(revisions, list(fixture.SHAS.values()))
            self.assertEqual(len(set(revisions)), 5)
            self.assertEqual(fixture.config("older"), fixture.config("newer"))
            self.assertIn("tags: [barrier]", fixture.config("future"))
            self.assertNotIn("prepare:", fixture.config("holder"))

    def test_one_handoff_and_no_writes_on_restart(self):
        before, after = list(queue.requests(False)), list(queue.requests(True))
        self.assertEqual((len(before), len(after)), (125, 83))
        self.assertEqual(before[-len(after):], after)
        self.assertTrue(all(r["rotated"] and r["id"].startswith("GET ") for r in after))
        self.assertFalse(any(r["rotated"] for r in before[:-len(after)]))
        self.assertEqual(sum(r["id"] == queue.UPDATE for r in before), 16)

    def test_encoded_project_and_key(self):
        self.assertEqual(queue.target(step(queue.CURRENT, "path"), 47),
                         "/api/v4/projects/t02-queues%2Fsample/resource_groups/deploy%2Feu.west/current_job")
        self.assertEqual(queue.target(step(queue.DETAIL, "idle"), 47), "/api/v4/projects/47/resource_groups/idle.v2.1")
        req = step(queue.UPCOMING, "newest_first-p2", "maintainer")
        self.assertEqual(queue.target(req, 47),
                         "/api/v4/projects/47/resource_groups/deploy%2Feu.west/upcoming_jobs?page=2&per_page=1")

    def test_oldest_and_newest_include_later_stage(self):
        for mode, role, order in (("oldest_first", "developer", ["older", "newer", "future"]),
                                  ("newest_first", "maintainer", ["future", "newer", "older"]),
                                  ("unordered", "owner", ["older", "newer"]),
                                  (queue.LAST, "developer", ["newer", "older"])):
            req = step(queue.UPCOMING, mode, role)
            data = [jobs()[revision] for revision in order]
            row, _ = inspect(req, data, headers(req))
            self.assertEqual(row["differences"], ["state"])
            for wrong in (data[::-1], data[:-1], data + [data[-1]], [], [jobs()["holder"]], data[0]):
                self.assertFalse(inspect(req, wrong, headers(req))[0]["selection_ok"])

    def test_read_one_job_per_page(self):
        for page, revision in enumerate(("future", "newer", "older", None), 1):
            req = step(queue.UPCOMING, f"newest_first-p{page}", "maintainer")
            data = [jobs()[revision]] if revision else []
            row, _ = inspect(req, data, headers(req))
            self.assertTrue(row["body_ok"] and row["navigation_ok"])
            self.assertEqual(row["state_ok"], revision in (None, "future"))
            self.assertFalse(inspect(req, [jobs()["holder"]], headers(req))[0]["body_ok"])

    def test_group_controls_and_order(self):
        req = step(queue.LIST)
        groups = list(controls(queue.LAST).values())
        self.assertFalse(inspect(req, groups, headers(req))[0]["differences"])
        for bad in ([], groups[::-1], groups[1:], groups*2, [groups[0], groups[0]], None):
            self.assertFalse(inspect(req, bad, headers(req))[0]["body_ok"])
        detail = step(queue.DETAIL)
        for patch in (dict(id=True), dict(process_mode=[]), dict(key="another"), dict(created_at="later"),
                      dict(updated_at="2024-01-01T00:00:00Z"), dict(unexpected=None)):
            self.assertFalse(inspect(detail, groups[-1] | patch)[0]["body_ok"])

    def test_bad_navigation_cannot_supply_a_page(self):
        req = step(queue.LIST, "p1")
        h = headers(req)
        data = [controls()[queue.IDLE]]
        for invalid in ({"link": h["link"].replace(BASE, "https://example.invalid")},
                        {"link": h["link"] + ", " + h["link"]}, {"link": h["link"].replace("id=47", "id=55")},
                        {"x-total": "1"}, {"x-next-page": "3"}, {"location": "/redirect"}):
            row, _ = inspect(req, data, h | invalid)
            self.assertTrue(row["selection_ok"])
            self.assertIn("navigation", row["differences"])

    def test_no_hidden_job_fields_or_substituted_pipeline(self):
        req = step(queue.CURRENT)
        job = jobs(True)["newer"]
        self.assertFalse(inspect(req, job)[0]["differences"])
        for bad in (dict(runner={}), dict(artifacts=[]), dict(failure_reason=None), dict(user={"id": 8}),
                    dict(id=True), dict(commit={"id": fixture.SHAS["older"]}), dict(pipeline=jobs()["older"]["pipeline"]),
                    dict(queued_duration=False), dict(started_at=None), dict(stage="test"), dict(status="success")):
            self.assertFalse(inspect(req, job | bad)[0]["body_ok"])
        self.assertFalse(inspect(req, jobs()["holder"])[0]["body_ok"])

    def test_null_current_and_empty_queue_are_distinct(self):
        req = step(queue.CURRENT, "idle")
        self.assertTrue(inspect(req, None)[0]["body_ok"])
        for invalid in (b"", b"not json", b"false", {}, [], jobs()["holder"]):
            self.assertFalse(inspect(req, invalid)[0]["body_ok"])
        req = step(queue.UPCOMING, "idle")
        self.assertTrue(inspect(req, [], headers(req))[0]["body_ok"])
        self.assertFalse(inspect(req, None, headers(req))[0]["body_ok"])

    def test_bound_and_normalize_only_advancing_wait_time(self):
        req = step(queue.UPCOMING)
        observations = jobs(True)
        job = observations["older"].copy()
        a, first = inspect(req, [job], headers(req), observations)
        b, second = inspect(req, [dict(job, queued_duration=5)], headers(req), observations)
        self.assertTrue(a["body_ok"] and b["body_ok"])
        self.assertEqual(first, second)
        for wrong in (4, False, None, -1, "10"):
            self.assertFalse(inspect(req, [dict(job, queued_duration=wrong)], headers(req), observations)[0]["body_ok"])
        final = jobs(True)
        with patch.object(fixture, "verify", return_value=final):
            with self.assertRaises(ValueError):
                fixture.audit_jobs(None, None, IDS, {}, observations)

    def test_post_write_preserves_identity_and_other_keys(self):
        req = step(queue.UPDATE, "oldest_first", "developer")
        before, after = controls(), controls("oldest_first")
        self.assertTrue(queue.persisted(req, before, after))
        self.assertFalse(queue.persisted(req, before, before))
        for key, patch in ((queue.KEY, dict(id=15)), (queue.IDLE, dict(process_mode="newest_first")),
                           (queue.KEY, dict(created_at=LATER)), (queue.KEY, dict(updated_at=STAMP))):
            wrong = deepcopy(after)
            wrong[key].update(patch)
            self.assertFalse(queue.persisted(req, before, wrong))

    def test_denials_invalid_and_retries_do_not_touch_either_key(self):
        for req in queue.requests(False):
            if req["id"] != queue.UPDATE or req["step"] in queue.ORDER:
                continue
            before = controls(req["mode"])
            self.assertTrue(queue.persisted(req, before, before))
            self.assertFalse(queue.persisted(req, before, controls("oldest_first")))

    def test_roles_and_error_projection(self):
        for role, code in (("reporter", 403), ("guest", 403), ("outsider", 404), ("anonymous", 401)):
            self.assertEqual({r["expected"] for r in queue.requests(False) if r["role"] == role}, {code})
        req = step(queue.UPDATE, "invalid")
        error = {"message": "process_mode does not have a valid value"}
        self.assertFalse(inspect(req, error, status=400, effect=True)[0]["differences"])
        self.assertEqual(inspect(req, error, status=400, effect=False)[0]["differences"], ["persisted"])
        self.assertIn("body", inspect(req, dict(error, details=[]), status=400, effect=True)[0]["differences"])

    def test_runner_exclusion_and_wrong_handoff(self):
        handles = dict(active=("holder", 0, "fixture"), pid=47, ids={"newer": (31, 51)},
                       registrations=[dict(token="first"), dict(token="second")])
        with patch.object(coordinator, "exchange", return_value=(204, {}, b"")) as send:
            fixture.exclusive(None, handles)
            self.assertEqual(ledger.decode(send.call_args.args[4])["token"], "second")
            for wrong in ((201, {}, b"{}"), (204, {}, b"unexpected"), (403, {}, b"")):
                send.return_value = wrong
                with self.assertRaises(ValueError):
                    fixture.exclusive(None, handles)
        for jid, pipeline in ((31, 50), (30, 51)):
            with patch.object(coordinator, "claim", return_value=(jid, "deploy", pipeline, "fixture")):
                with self.assertRaises(ValueError):
                    fixture.claim(None, handles, "newer", 1)

    def test_binding_rejects_missing_readback_and_an_all_denied_trace(self):
        for field in ("persisted_ok", "selection_ok", "media_ok", "navigation_ok", "body_ok", "schema_ok"):
            data = capture()
            row = next(row for row in data["initial"] if row["status"] == 200 and row[field] is True)
            row[field] = False
            with self.assertRaises(ValueError):
                queue.require_queues(data)
        data = capture()
        for row in data["initial"] + data["reloaded"]:
            row["status"] = 404
        with self.assertRaises(ValueError):
            queue.require_queues(data)

    def test_replay_rejects_unbound_evidence(self):
        for key, value in (("step", "unplanned"), ("role", "other"), ("schema_ok", 0), ("selection_ok", True),
                           ("persisted_ok", 1), ("state_ok", False), ("navigation_ok", False), ("status", 200)):
            data = capture()
            data["initial"][0][key] = value
            with self.assertRaises(ValueError):
                replay(data)
        data = capture()
        data["reloaded"].pop()
        with self.assertRaises(ValueError):
            replay(data)
