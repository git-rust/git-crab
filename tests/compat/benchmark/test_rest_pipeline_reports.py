"""Offline checks for T02 pipeline selection, JUnit reports and summary binding."""

from copy import deepcopy
from gzip import decompress
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch
from xml.etree import ElementTree

import ledger
import rest
import rest_artifact_fixture as coordinator
import rest_junit_fixture as fixture
import rest_local as local
import rest_pipeline_reports as feed
import rest_tag_bindings as binding

PIPELINES = {key: (number, sha) for number, (key, sha) in enumerate(fixture.SHAS.items(), 101)}
JOBS = {key: index for index, key in enumerate(fixture.XML, 201)}
HANDLES = dict(jobs=JOBS, pipelines=PIPELINES)
IDS = dict(owner=6, project=47)
BASE = "http://127.0.0.1:22131"
STAMP = "2025-01-01T00:00:00Z"


def latest(revision):
    ref, _, state = fixture.PUSHES[revision]
    pid, sha = PIPELINES[revision]
    path = "/" + feed.PATH + f"/-/pipelines/{pid}"
    return dict(id=pid, iid=pid-100, project_id=47, status=state, source="push", sha=sha, ref=ref, web_url=BASE+path,
                user=dict(id=6, username="swap-lab"), duration=2, queued_duration=None, name=None, coverage=None,
                tag=False, archived=False, yaml_errors=None, committed_at=None,
                before_sha=fixture.SHAS["baseline"] if revision == "mixed" else "0"*40,
                created_at=STAMP, updated_at=STAMP, finished_at=STAMP, started_at=STAMP,
                detailed_status=dict(icon="status_"+state, text=state, label=state, group=state, tooltip=state,
                                     has_details=False, details_path=path, favicon="icon"))


def inspect(req, row, *, details=None, status=200, extra=None):
    controls = {key: latest(key) for key in ("mixed", "topic", "broken")}
    return feed.inspect(req, status, {"content-type": "application/json", **(extra or {})},
                        ledger.encode(row), IDS, HANDLES, BASE, controls, {} if details is None else details)


def step(route, name="main", role="owner"):
    req, = [req for req in feed.requests(False) if (req["id"], req["step"], req["role"]) == (route, name, role)]
    return req


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=feed.digest(),
                routes=list(feed.ROUTES), mode=feed.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        details = {}
        for req in feed.requests(False):
            if req["role"] in feed.DENIED:
                body = {"message": "404 Project Not Found"}
            elif req["revision"] == "missing":
                body = {"message": "403 Forbidden" if req["id"] == feed.LATEST else "404 Not found"}
            elif req["id"] == feed.LATEST:
                body = latest(req["revision"])
            else:
                body = feed.report(req, JOBS)
            rows.append(inspect(req, body, status=req["expected"], details=details))
    return data


def replay(data, **options):
    return binding.replay(data, "3"*40, "4"*64, "2"*40, report_scope=True, **options)


class PipelineReports(TestCase):
    def test_inventory_and_roles(self):
        data = capture()
        cases, links = replay(data)
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (21, 190, 1140))
        self.assertEqual(binding.route_gaps(links), {})
        feed.require_reports(data)
        for route, slug in feed.ROUTES.items():
            group = [case for case in cases if case["case_id"].startswith("t02." + slug + ".")]
            row = dict(id=route, kind="rest", domain="W07", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       roles=[], data_states=[], scenario_ids=[], clients=[])
            update = binding.bind(row, group, route)
            self.assertEqual(update["roles"], sorted(feed.ROLES))
            for wrong, selected in ((row | update, group), (row, cases), (row, group[:-1]), (dict(row, domain="W07R"), group)):
                with self.assertRaises(ValueError):
                    binding.bind(wrong, selected, route)

    def test_pinned_sources_and_input(self):
        self.assertEqual(feed.digest(), binding.REPORTS)
        with patch.object(rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                feed.check_ce(None)
        data = capture()
        with patch.dict(fixture.XML, {("mixed", "unit"): (b"changed",)}):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(data, artifact_scope=True)

    def test_pinned_commit_topology(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"
            git = local.git_ops
            actual = {key: fixture.commit(root, git, key) for key in fixture.PUSHES}
            self.assertEqual(actual, fixture.SHAS)
            common = git._local(root, git._environment(root), "merge-base", "topic/broken", "topic/qa")
            self.assertEqual(common.decode().strip(), actual["mixed"])

    def test_junit_members(self):
        self.assertEqual(set(fixture.XML), set(feed.SUITES))
        self.assertEqual(len(fixture.XML["topic", "unit"]), 2)
        for key, members in fixture.XML.items():
            self.assertEqual(decompress(fixture.content(key)), b"".join(members))
            if key[0] == "broken":
                self.assertEqual(members, (b"",))
                continue
            cases = [case for member in members for case in ElementTree.fromstring(member).iter("testcase")]
            self.assertEqual(sorted(case.get("name") for case in cases), sorted(c["name"] for c in feed.SUITES[key][1]))

    def test_targets_include_global_pipeline_id_and_encoded_branch(self):
        self.assertEqual(feed.target(step(feed.LATEST, "default"), 47, PIPELINES), "/api/v4/projects/47/pipelines/latest")
        self.assertEqual(feed.target(step(feed.LATEST, "branch"), 47, PIPELINES),
                         "/api/v4/projects/t02-reports%2Fsample/pipelines/latest?ref=topic%2Fqa")
        self.assertEqual(feed.target(step(feed.SUMMARY), 47, PIPELINES), "/api/v4/projects/47/pipelines/102/test_report_summary")

    def test_default_follows_the_failed_main_tip(self):
        req = step(feed.LATEST, "default")
        current = latest("mixed")
        self.assertFalse(inspect(req, current)["differences"])
        for row in (latest("topic"), latest("baseline"), latest("broken"), dict(current, source="api"),
                    dict(current, id=current["iid"]), dict(current, project_id=48), dict(current, status="success")):
            result = inspect(req, row)
            self.assertFalse(result["selection_ok"])
            self.assertIn("body", result["differences"])

    def test_by_id_timing_and_identity_checks(self):
        req = step(feed.LATEST, "branch")
        row = latest("topic")
        for change in (dict(iid=10), dict(before_sha=fixture.SHAS["baseline"]), dict(user=dict(id=1, username="someone")),
                       dict(web_url=BASE), dict(finished_at="2024-12-31T00:00:00Z"), dict(name="other"),
                       dict(duration=True), dict(tag=True), dict(detailed_status=None), dict(queued_duration=-1)):
            self.assertFalse(inspect(req, row | change)["body_ok"])

    def test_artifact_visibility_by_role(self):
        expected = {
            "owner": ["audit", "lint", "unit"], "maintainer": ["audit", "lint", "unit"],
            "developer": ["audit", "unit"], "reporter": ["unit"], "guest": ["unit"],
        }
        for route in (feed.REPORT, feed.SUMMARY):
            owner = feed.report(step(route), JOBS)
            for role, names in expected.items():
                req = step(route, role=role)
                data = feed.report(req, JOBS)
                self.assertEqual([s["name"] for s in data["test_suites"]], names)
                if role in ("developer", "reporter", "guest"):
                    self.assertFalse(inspect(req, owner)["selection_ok"])

    def test_job_names_order_and_outputs(self):
        req = step(feed.REPORT)
        detail = feed.report(req, JOBS)
        detail["test_suites"].reverse()
        self.assertTrue(inspect(req, detail)["body_ok"])
        unit, lint, audit = detail["test_suites"]
        self.assertEqual(unit["total_time"], 7.5)
        self.assertEqual(lint["total_time"], 1.0)
        self.assertEqual(audit["total_time"], 5.25)
        self.assertEqual(detail["total_time"], 13.75)
        cases = unit["test_cases"]
        self.assertEqual([c["status"] for c in cases], ["error", "failed", "success", "skipped"])
        self.assertEqual(cases[1]["system_output"], "a & b\n\nSystem Out:\n\nout\n\nSystem Err:\n\nerr")
        for key, wrong in (("classname", "other"), ("status", "error"), ("system_output", "a & b"), ("name", "read")):
            altered = deepcopy(detail)
            altered["test_suites"][0]["test_cases"][1][key] = wrong
            self.assertFalse(inspect(req, altered)["body_ok"])
        cases.reverse()
        self.assertFalse(inspect(req, detail)["body_ok"])

    def test_multifile_duration_and_distinct_suites(self):
        req = step(feed.REPORT, "topic")
        detail = feed.report(req, JOBS)
        self.assertEqual(detail["total_time"], 3.0)
        cases = detail["test_suites"][0]["test_cases"]
        self.assertEqual([c["name"] for c in cases], ["ok", "ok"])
        self.assertEqual([c["execution_time"] for c in cases], [0.5, 0.25])
        cases.pop()
        self.assertFalse(inspect(req, detail)["schema_ok"])

    def test_summary_and_detail_need_independent_shapes(self):
        detail = feed.report(step(feed.REPORT), JOBS)
        summary = feed.report(step(feed.SUMMARY), JOBS)
        self.assertNotIn("test_cases", summary["test_suites"][0])
        self.assertNotIn("build_ids", detail["test_suites"][0])
        self.assertEqual(summary["total"], dict(count=7, time=13.75, error=1, failed=1, skipped=1,
                                                 success=4, suite_error=None))
        self.assertFalse(inspect(step(feed.REPORT), summary)["schema_ok"])
        self.assertFalse(inspect(step(feed.SUMMARY), detail)["schema_ok"])
        summary["test_suites"][1]["build_ids"] = [JOBS["mixed", "unit"]]
        self.assertFalse(inspect(step(feed.SUMMARY), summary)["selection_ok"])

    def test_aggregates_and_pagination(self):
        req = step(feed.REPORT)
        detail = feed.report(req, JOBS)
        self.assertEqual(inspect(req, detail, extra={"x-total": "1"})["differences"], ["x-total"])
        for field, value in (("success_count", True), ("failed_count", 1.0), ("total_time", -1.0)):
            self.assertFalse(inspect(req, detail | {field: value})["schema_ok"])
        changed = dict(detail, error_count=0, skipped_count=2)
        result = inspect(req, changed)
        self.assertTrue(result["schema_ok"])
        self.assertFalse(result["body_ok"])
        self.assertFalse(feed.crosscheck(changed, feed.report(step(feed.SUMMARY), JOBS)))

    def test_crosscheck_scoped_by_role_step_and_revision(self):
        req = step(feed.SUMMARY)
        summary = feed.report(req, JOBS)
        details = {}
        for name, role in (("main", "maintainer"), ("again", "owner"), ("topic", "owner")):
            other = step(feed.REPORT, name, role)
            inspect(other, feed.report(other, JOBS), details=details)
            self.assertFalse(inspect(req, summary, details=details)["consistency_ok"])
        other = step(feed.REPORT)
        inspect(other, feed.report(other, JOBS), details=details)
        self.assertTrue(inspect(req, summary, details=details)["consistency_ok"])
        summary["test_suites"][0]["total_time"] += 0.125
        self.assertFalse(inspect(req, summary, details=details)["consistency_ok"])

    def test_parser_failure_is_not_an_empty_report(self):
        req = step(feed.REPORT, "broken")
        data = feed.report(req, JOBS)
        data["test_suites"][0]["suite_error"] = "JUnit XML parsing failed: Invalid report XML"
        row = inspect(req, data)
        self.assertEqual(row["differences"], ["body"])
        self.assertTrue(row["selection_ok"])
        for wrong in ("", "JUnit XML parsing failed: ", "other"):
            data["test_suites"][0]["suite_error"] = wrong
            self.assertFalse(inspect(req, data)["selection_ok"])
        self.assertFalse(inspect(req, feed.report(step(feed.REPORT, "empty"), JOBS))["selection_ok"])

    def test_summary_cannot_relabel_a_broken_report(self):
        req = step(feed.SUMMARY, "broken")
        summary = feed.report(req, JOBS)
        detail = feed.report(step(feed.REPORT, "broken"), JOBS)
        self.assertTrue(feed.crosscheck(detail, summary))
        summary["total"]["suite_error"] = "different"
        self.assertFalse(feed.crosscheck(detail, summary))
        self.assertFalse(inspect(req, summary)["selection_ok"])

    def test_denied_reads_and_missing_resources(self):
        for role in ("outsider", "anonymous"):
            for route in feed.ROUTES:
                req = step(route, "default" if route == feed.LATEST else "main", role)
                self.assertTrue(inspect(req, {"message": "404 Project Not Found"}, status=404)["body_ok"])
                self.assertFalse(inspect(req, {}, status=404)["body_ok"])
                self.assertFalse(inspect(req, latest("mixed"))["body_ok"])
        self.assertEqual(step(feed.LATEST, "missing")["expected"], 403)
        self.assertEqual(step(feed.REPORT, "missing")["expected"], 404)

    def test_report_upload_requires_confirmation(self):
        key = "mixed", "unit"
        with patch.object(coordinator, "exchange", return_value=(400, {}, b"")) as wire:
            with self.assertRaises(ValueError):
                fixture.finish(None, key, 45, "local", "failed")
            wire.assert_called_once()
            path = wire.call_args.args[2]
            self.assertEqual(path, "/api/v4/jobs/45/artifacts?artifact_type=junit&artifact_format=gzip")
            self.assertIn(fixture.content(key), wire.call_args.args[4])
        with patch.object(coordinator, "exchange", return_value=(200, {}, b"")) as wire:
            fixture.finish(None, ("baseline", "plain"), 44, "local", "success")
            wire.assert_called_once()
            self.assertEqual(wire.call_args.args[1], "PUT")

    def test_nonlocal_and_redirect_controls(self):
        origin = Mock()
        origin.lease.base = "https://example.invalid"
        with patch("http.client.HTTPConnection") as conn:
            with self.assertRaises(ValueError):
                fixture.finish(origin, ("mixed", "audit"), 44, "local", "failed")
            conn.assert_not_called()
        with patch.object(coordinator, "exchange", return_value=(302, {"location": "/"}, b"")) as wire:
            with self.assertRaises(ValueError):
                fixture.verify(None, "local", 47, HANDLES)
            wire.assert_called_once()

    def test_ref_drift_and_wrong_pipeline(self):
        with patch.object(coordinator, "exchange") as wire:
            with self.assertRaises(ValueError):
                feed.read(None, {"owner": "local"}, None, None, ids=IDS,
                          handles={"refs": {"refs/heads/main": fixture.SHAS["mixed"]}},
                          read_refs=lambda timeout: fixture.SHAS["baseline"] + "\trefs/heads/main\n")
            wire.assert_not_called()
        with patch.object(coordinator, "exchange", return_value=(200, {}, ledger.encode(latest("topic")))):
            with self.assertRaises(ValueError):
                fixture.verify(None, "local", 47, HANDLES)

    def test_every_positive_role_and_phase_required(self):
        valid = capture()
        for route in feed.ROUTES:
            req = step(route, "branch" if route == feed.LATEST else "main", "developer")
            index = list(feed.requests(False)).index(req)
            for phase in ("initial", "reloaded"):
                data = deepcopy(valid)
                data[phase][index] = inspect(req, {}, status=404)
                data.update(unchanged=False, outcome="difference")
                _, links = replay(data)
                self.assertEqual(binding.route_gaps(links), {route: {phase: {
                    f"t02.{feed.ROUTES[route]}.developer": [phase + "." + req["step"]]}}})
                with self.assertRaises(ValueError):
                    feed.require_reports(data)

    def test_projection_and_incomplete_replay(self):
        data = capture()
        for key, wrong in (("consistency_ok", True), ("selection_ok", None), ("media_ok", 1), ("body_ok", False),
                           ("schema_ok", None), ("status", 404), ("step", "branch"), ("role", "reporter")):
            doc = deepcopy(data)
            doc["initial"][0][key] = wrong
            with self.assertRaises(ValueError):
                replay(doc)
        for phase in ("initial", "reloaded"):
            with self.assertRaises(ValueError):
                replay(data | {phase: data[phase][1:]})
