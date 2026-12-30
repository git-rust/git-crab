"""Offline regressions for T02 trigger graph identity, filters and restart replay."""

from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

import ledger
import rest
import rest_local as local
import rest_tag_bindings as binding
import rest_trigger_fixture as fixture
import rest_trigger_jobs as triggers

BASE = "http://127.0.0.1:23233"
STAMP = "2025-01-01T00:00:00Z"
LATER = "2025-01-01T00:00:01Z"
MEDIA = {"content-type": "application/json"}
KEYS = ("one", "one.alpha", "two", "two.alpha", "two.beta")


def pipeline(key):
    number = KEYS.index(key) + 101
    return dict(id=number, iid=number - 100, project_id=47, sha=fixture.SHAS[key.partition(".")[0]],
                ref="main", status="manual", source="parent_pipeline" if "." in key else "push",
                created_at=STAMP, updated_at=LATER, web_url=f"{BASE}/{fixture.PATH}/-/pipelines/{number}")


def job(key, name, number):
    node = pipeline(key)
    manual = name not in ("alpha", "beta")
    row = dict(id=number, name=name, status="manual" if manual else "success", ref="main", tag=False,
               stage="test", allow_failure=name == "unplayed", coverage=None, erased_at=None,
               created_at=STAMP, started_at=None if manual else LATER, finished_at=None if manual else LATER,
               duration=None if manual else 0, queued_duration=None if manual else 1,
               user=dict(id=5, username="swap-lab"), commit=dict(id=node["sha"]), pipeline=node,
               project=dict(ci_job_token_scope_enabled=False), web_url=f"{BASE}/{fixture.PATH}/-/jobs/{number}")
    if name in fixture.NAMES.get(key, ()):
        return dict(row, downstream_pipeline=None if manual else pipeline(key + "." + name))
    return dict(row, runner=None)


def aliases():
    return {"one": {"alpha": job("one", "alpha", 12)},
            "two": {name: job("two", name, 18-i) for i, name in enumerate(("unplayed", "beta", "alpha"))}}


def controls():
    rows = {"/projects/47": dict(id=47, path_with_namespace=fixture.PATH, namespace=dict(id=30),
                                default_branch="main", public_jobs=False, builds_access_level="enabled",
                                visibility="private")}
    path = "/projects/47/pipelines"
    rows[path] = [pipeline("two"), pipeline("one")]
    rows[path + "?source=parent_pipeline"] = [pipeline(key) for key in KEYS if "." in key]
    for n, key in enumerate(KEYS):
        full = path + "/" + str(pipeline(key)["id"])
        rows[full] = pipeline(key)
        name = "verify_" + key.split(".")[1] if "." in key else "regular"
        rows[full + "/jobs"] = [job(key, name, n + 61)]
        if "." not in key:
            rows[full + "/bridges"] = list(aliases()[key].values())
    rows["/groups/30/members/all"] = [dict(id=5, access_level=50), dict(id=6, access_level=30), dict(id=7, access_level=10)]
    return rows


def graph(rows, sha=fixture.SHAS["two"]):
    def api(origin, role, path):
        if path == "/user":
            return dict(username=fixture.USERS[role], id=6 if role == "developer" else 7)
        return rows[path]

    handles = dict(project=47, group=30, levels={5: 50, 6: 30, 7: 10},
                   actors=dict(owner=5, developer=6, guest=7), parents=dict(one=101, two=103))
    return fixture.graph(api, SimpleNamespace(base=BASE), {k: k for k in triggers.ROLES}, dict(owner=5),
                         handles, lambda timeout: f"{sha}\trefs/heads/main\n")


def step(name="current", role="owner"):
    req, = (r for r in triggers.requests(False) if (r["step"], r["role"]) == (name, role))
    return req


def headers(req, *, ce=True):
    fields = triggers.pages.page_fields(req["page"], len(req["visible"]), per_page=req["size"])
    path = BASE + triggers.target(req, 47, {key: pipeline(key) for key in KEYS}).partition("?")[0]
    params = [("id", fixture.PATH if req["path"] else "47"), ("pipeline_id", str(pipeline(req["root"])["id"]))] if ce else []
    params.extend(triggers.filters(req, ce=ce))
    links = fields.pop("/headers/link")
    link = ", ".join(f'<{path}?{urlencode([*query.items(), *params])}>; rel="{rel}"' for rel, query in links.items())
    return {**MEDIA, "link": link, **{key[9:]: value for key, value in fields.items() if key.startswith("/headers/")}}


def inspect(req, data, fields=None, status=200, expected=None):
    raw = data if isinstance(data, bytes) else ledger.encode(data)
    return triggers.inspect(req, status, fields if fields is not None else headers(req), raw,
                            BASE, 47, {key: pipeline(key) for key in KEYS}, expected or aliases())


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2"*40,
                source_sha_declared="3"*40, binary_sha256="4"*64, postgres="17.12", commit="5"*40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=triggers.digest(),
                routes=list(triggers.ROUTES), mode=triggers.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in triggers.requests(phase == "reloaded"):
            checked = True if req["expected"] == 200 else None
            rows.append(triggers.project(req, req["expected"], True, [], True, checked, checked,
                                         checked, checked, None if checked else True))
    return data


def replay(data, **options):
    return binding.replay(data, "3"*40, "4"*64, "2"*40, trigger_scope=True, **options)


class TriggerJobs(TestCase):
    def test_rebuild_both_revisions_without_external_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "parents"
            commits = [fixture.commit(root, local.git_ops, key) for key in ("one", "two")]
            self.assertEqual(commits, list(fixture.SHAS.values()))
            self.assertEqual(set(fixture.config("two")), {".gitlab-ci.yml", "alpha.yml", "beta.yml"})
            self.assertIn("verify_beta:", (root / "beta.yml").read_text())

    def test_graph_is_independent_of_trigger_listing(self):
        nodes, edges, ordinary = graph(controls())
        self.assertEqual(nodes, {k: pipeline(k) for k in KEYS})
        self.assertEqual(edges, aliases())
        self.assertEqual(ordinary["two.beta"]["name"], "verify_beta")
        with self.assertRaises(ValueError):
            graph(controls(), fixture.SHAS["one"])

    def test_no_crossed_children_reused_ids_or_executing_jobs(self):
        root = "/projects/47/pipelines/"
        for key, change in (
                ("103/bridges", dict(downstream_pipeline=pipeline("two.alpha"))),
                ("104/jobs", dict(name="verify_beta")), ("104/jobs", dict(id=12)),
                ("105/jobs", dict(runner={"id": 1})), ("103/jobs", dict(status="running")),
                ("102/jobs", dict(user={"id": 9})), ("102/jobs", dict(commit={"id": fixture.SHAS["two"]}))):
            rows = controls()
            rows[root + key][0].update(change)
            with self.assertRaises(ValueError):
                graph(rows)
        rows = controls()
        rows[root + "103/bridges"][1]["downstream_pipeline"] = pipeline("two.alpha")
        with self.assertRaises(ValueError):
            graph(rows)

    def test_wrong_project_status_visibility_or_access_blocks_control(self):
        for key, value in (("project_id", 48), ("status", "success"), ("source", "push"), ("iid", True)):
            rows = controls()
            rows["/projects/47/pipelines/105"][key] = value
            with self.assertRaises(ValueError):
                graph(rows)
        rows = controls()
        rows["/projects/47"]["public_jobs"] = True
        with self.assertRaises(ValueError):
            graph(rows)
        rows = controls()
        rows["/groups/30/members/all"][1]["access_level"] = 40
        with self.assertRaises(ValueError):
            graph(rows)

    def test_regular_builds_and_other_parent_do_not_match(self):
        rows = list(aliases()["two"].values())
        self.assertFalse(inspect(step(), rows)["differences"])
        for data in ([], rows[::-1], [rows[0]] * 3, [*rows[:2], aliases()["one"]["alpha"]],
                     [job("two", "regular", 5), *rows[1:]], None, b'{"id":1,"id":2}'):
            self.assertFalse(inspect(step(), data)["selection_ok"])
        self.assertFalse(inspect(step("previous"), [rows[-1]])["selection_ok"])
        self.assertFalse(inspect(step("child"), [rows[-1]])["selection_ok"])

    def test_child_fields_and_job_status_are_bound_to_their_own_edge(self):
        row = aliases()["two"]["beta"]
        req = step("p2")
        self.assertFalse(inspect(req, [row])["differences"])
        for key, value in (("id", True), ("iid", 100), ("project_id", 48), ("sha", "0"*40), ("ref", "other"),
                           ("created_at", LATER), ("source", "api"), ("web_url", "/elsewhere"), ("status", "created")):
            wrong = deepcopy(row)
            wrong["downstream_pipeline"][key] = value
            self.assertFalse(inspect(req, [wrong])["selection_ok"])
        for change in (dict(status="manual"), dict(pipeline=pipeline("one")), dict(downstream_pipeline=None),
                       dict(duration=True), dict(user=dict(id=1)), dict(id=18)):
            self.assertFalse(inspect(req, [dict(row, **change)])["selection_ok"])

    def test_known_extension_fields_are_visible_and_unknown_fields_fail(self):
        expected = aliases()
        row = expected["two"]["beta"]
        row.update(triggers.EXTENSIONS)
        result = inspect(step("p2"), [row], expected=expected)
        self.assertTrue(result["schema_ok"] and result["selection_ok"])
        self.assertEqual(result["differences"], ["body", "fields"])
        for change in (dict(runner={"id": 1}), dict(artifacts=[{}]), dict(archived=0), dict(extra=False)):
            self.assertFalse(inspect(step("p2"), [dict(row, **change)])["schema_ok"])

    def test_scalar_array_and_empty_pages(self):
        group = aliases()["two"]
        for name, selected in (("success1", ["beta"]), ("success2", ["alpha"]), ("manual", ["unplayed"]),
                               ("partial", ["beta", "alpha"]), ("mixed", ["unplayed", "beta", "alpha"]),
                               ("empty", []), ("child", []), ("p4", [])):
            req = step(name)
            data = [group[k] for k in selected]
            self.assertFalse(inspect(req, data)["differences"])
            self.assertFalse(inspect(req, data + [group["alpha"]])["selection_ok"])

    def test_project_path_pipeline_id_and_query(self):
        nodes = {key: pipeline(key) for key in KEYS}
        self.assertEqual(triggers.target(step("previous"), 47, nodes),
                         "/api/v4/projects/t02-triggers%2Fsample/pipelines/101/trigger_jobs?page=1&per_page=20")
        self.assertEqual(triggers.target(step("mixed"), 47, nodes), "/api/v4/projects/47/pipelines/103/"
                         "trigger_jobs?page=1&per_page=20&scope%5B%5D=manual&scope%5B%5D=success")
        self.assertIn("/pipelines/105/", triggers.target(step("child"), 47, nodes))

    def test_links_keep_repeated_scopes_and_reject_extra_arguments(self):
        req = step("mixed")
        data = list(aliases()["two"].values())
        fields = headers(req, ce=False)
        self.assertEqual(inspect(req, data, fields)["differences"], ["link"])
        self.assertTrue(inspect(req, data, fields)["navigation_ok"])
        link = fields["link"]
        for text in (link.replace(BASE, BASE+"0"), link.replace("103/", "101/"), link.replace("page=1", "page=2"),
                     link.replace("&scope%5B%5D=success", ""), link.replace("manual", "success"),
                     link.replace("manual", "manual&page=1"), link + "," + link, None):
            self.assertFalse(inspect(req, data, dict(fields, link=text))["navigation_ok"])
        self.assertFalse(inspect(req, data, fields | {"x-total": "2"})["navigation_ok"])

    def test_denials_have_no_attachments(self):
        for role, code in (("guest", 403), ("outsider", 404), ("anonymous", 404)):
            req = step(role=role)
            self.assertEqual(req["expected"], code)
            self.assertTrue(inspect(req, {"message": "Not found"}, MEDIA, 404)["error_ok"])
            changed = inspect(req, {"message": "Not found", "job": 1}, MEDIA, 404)
            self.assertIn("error", changed["differences"])
            self.assertFalse(inspect(req, [], MEDIA, 200)["error_ok"])
        self.assertFalse(inspect(step("unknown"), {"error": "scope does not have a valid value"}, MEDIA, 400)["differences"])

    def test_case_and_role_bindings(self):
        data = capture()
        triggers.require_jobs(data)
        cases, links = replay(data)
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (7, 154, 924))
        row = dict(id=triggers.ROUTE, kind="rest", domain="W07R", suite="T02", route_catalog=rest.CAPTURE,
                   disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                   roles=[], data_states=[], scenario_ids=[], clients=[])
        update = binding.bind(row, cases, triggers.ROUTE)
        self.assertEqual(update["roles"], sorted(triggers.ROLES))
        for source, selected in ((row | update, cases), (row, cases[1:]), (dict(row, domain="W07"), cases)):
            with self.assertRaises(ValueError):
                binding.bind(source, selected, triggers.ROUTE)

    def test_plan_and_source_pins(self):
        self.assertEqual(binding.TRIGGERS, triggers.digest())
        with patch.object(rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                triggers.check_ce(None)
        data = capture()
        with patch.dict(fixture.SHAS, two="5"*40):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(data, report_scope=True)

    def test_missing_positive_or_changed_error_is_not_bindable(self):
        for key in ("media_ok", "schema_ok", "selection_ok", "navigation_ok", "fields_ok", "body_ok", "error_ok"):
            data = capture()
            row = next(r for r in data["reloaded"] if r[key] is True)
            row[key] = False
            with self.assertRaises(ValueError):
                triggers.require_jobs(data)
        data = capture()
        for row in data["initial"] + data["reloaded"]:
            row["status"] = 404
        with self.assertRaises(ValueError):
            triggers.require_jobs(data)
        with self.assertRaises(ValueError):
            triggers.require_jobs(dict(capture(), unchanged=False))

    def test_replay_rejects_changed_actors_and_malformed_verdicts(self):
        for key, value in (("role", "guest"), ("step", "previous"), ("error_ok", True), ("selection_ok", 1),
                           ("navigation_ok", False), ("body_ok", False), ("fields_ok", 1), ("status", 404)):
            data = capture()
            data["initial"][0][key] = value
            with self.assertRaises(ValueError):
                replay(data)
        data = capture()
        data["reloaded"].pop()
        with self.assertRaises(ValueError):
            replay(data)
