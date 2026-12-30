"""Offline checks for T02 inert job transitions, histories and projections."""

from copy import deepcopy
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

import ledger
import rest
import rest_attempt_fixture as fixture
import rest_job_transitions as actions
import rest_local as local
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:21674"
IDS = dict(owner=3, maintainer=4, developer=5, project=47)
HANDLES = dict(pipelines=dict(owner=101, maintainer=102, developer=103), jobs=dict(owner=57, maintainer=58, developer=59))
STAMP = "2026-04-01T10:00:00Z"
DONE = "2026-04-01T10:00:03Z"
MEDIA = {"content-type": "application/json"}


def history(states=actions.RETRIED, key="owner"):
    original = HANDLES["jobs"][key]
    number = HANDLES["pipelines"][key]
    parent = {"owner": "0"*40, "maintainer": fixture.SHAS["owner"], "developer": fixture.SHAS["maintainer"]}
    path = f"/{actions.PATH}/-/pipelines/{number}"
    basic = dict(id=number, iid=number-100, project_id=47, source="push", ref=fixture.BRANCH, sha=fixture.SHAS[key],
                 status="running" if len(states) == 3 else states[-1], created_at=STAMP, updated_at=STAMP,
                 web_url=BASE + path)
    pipeline = dict(basic, before_sha=parent[key], name=None, archived=False, coverage=None, tag=False,
                    committed_at=None, started_at=None, finished_at=DONE if states[-1] == "canceled" else None,
                    duration=None, queued_duration=None, yaml_errors=None, user=dict(id=3, username="swap-lab"),
                    detailed_status=dict(details_path=path))
    jobs = []
    for index, state in enumerate(states):
        actor = IDS["owner" if index == 0 or state == "manual" else key]
        jid = original + 10*index
        jobs.append(dict(id=jid, name="gate", status=state, ref=fixture.BRANCH, stage="test", tag_list=["inert"],
                         tag=False, started_at=None, created_at=STAMP, finished_at=DONE if state == "canceled" else None,
                         erased_at=None, duration=None, queued_duration=0.5 if state == "pending" else None,
                         runner=None, runner_manager=None, archived=False, allow_failure=False, artifacts=[],
                         artifacts_expire_at=None, coverage=None, user=dict(id=actor), pipeline=basic.copy(),
                         project=dict(ci_job_token_scope_enabled=False), web_url=f"{BASE}/{actions.PATH}/-/jobs/{jid}",
                         commit=dict(id=fixture.SHAS[key], title=key)))
    return dict(pipeline=pipeline, jobs=jobs)


def step(route, name, role="owner"):
    req, = (r for r in actions.requests(False) if (r["id"], r["step"], r["role"]) == (route, name, role))
    return req


def inspect(req, data, *, status=None, rows=None, valid=True):
    rows = history(req["states"], req["key"]) if rows is None else rows
    return actions.inspect(req, status or req["expected"], MEDIA, ledger.encode(data), rows, valid, IDS)


def valid(row, states=actions.RETRIED, key="owner"):
    return fixture.valid(row, key, IDS, HANDLES, BASE, states)


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2"*40,
                source_sha_declared="3"*40, binary_sha256="4"*64, postgres="17.12", commit="5"*40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=actions.digest(),
                routes=list(actions.ROUTES), mode=actions.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in actions.requests(phase == "reloaded"):
            matched = True if req["expected"] in (200, 201) else None
            rows.append(actions.project(req, req["expected"], True, [], True, matched, matched, True, True))
    return data


def replay(data, **options):
    return binding.replay(data, "3"*40, "4"*64, "2"*40, attempt_scope=True, **options)


class JobTransitions(TestCase):
    def test_source_and_plan_pins(self):
        self.assertEqual(actions.digest(), binding.ATTEMPTS)
        with patch.object(rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                actions.check_ce(None)
        data = capture()
        with patch.object(fixture, "BRANCH", "another"):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(data, queue_scope=True)

    def test_rebuild_push_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "attempts"
            git = local.git_ops
            actual = [fixture.commit(root, git, key) for key in fixture.SHAS]
            self.assertEqual(actual, list(fixture.SHAS.values()))
            self.assertEqual((root / ".gitlab-ci.yml").read_text(), fixture.CONFIG)
            main = git._local(root, git._environment(root), "rev-parse", "main").decode().strip()
            self.assertEqual(main, actual[0])

    def test_round_trip_all_attempt_states(self):
        for key in actions.WRITERS:
            before = history(actions.MANUAL, key)
            self.assertTrue(valid(before, actions.MANUAL, key))
            for change, states in (("cancel", actions.CANCELED), ("clone", actions.RESTORED),
                                   ("play", actions.PLAYED), ("cancel", actions.STOPPED), ("clone", actions.RETRIED)):
                current = history(states, key)
                self.assertTrue(valid(current, states, key))
                self.assertTrue(fixture.transition(before, current, change))
                self.assertFalse(fixture.transition(before, current, None))
                before = current

    def test_reject_reused_or_reordered_attempts(self):
        row = history()
        jobs = row["jobs"]
        for wrong in ([], jobs[::-1], jobs[1:], jobs*2, [*jobs[:-1], jobs[1]], [*jobs[:2], dict(jobs[2], id=True)]):
            self.assertFalse(valid(dict(row, jobs=wrong)))

    def test_hidden_changes_to_old_attempts(self):
        before = history(actions.STOPPED)
        current = history()
        for bad in (dict(id=11), dict(user=dict(id=55)), dict(queued_duration=1), dict(finished_at=STAMP),
                    dict(stage="other"), dict(commit=dict(id="0"*40))):
            wrong = deepcopy(current)
            wrong["jobs"][0].update(bad)
            self.assertFalse(fixture.transition(before, wrong, "clone"))

    def test_pipeline_identity_and_current_status(self):
        row = history()
        for bad in (dict(id=1), dict(iid=1.5), dict(project_id=6), dict(sha="1"*40), dict(ref="main"),
                    dict(before_sha="b"*40), dict(status="pending"), dict(started_at=STAMP),
                    dict(finished_at=DONE), dict(user=dict(id=4, username="other")), dict(detailed_status={})):
            self.assertFalse(valid(dict(row, pipeline=row["pipeline"] | bad)))

    def test_job_identity_and_inert_payload(self):
        for bad in (dict(name="other"), dict(status="success"), dict(user=dict(id=8)), dict(allow_failure=True),
                    dict(runner={}), dict(runner_manager={}), dict(artifacts=[{}]), dict(tag_list=[]), dict(web_url=BASE),
                    dict(queued_duration=True), dict(pipeline=dict(id=101)), dict(unknown=None)):
            wrong = history()
            wrong["jobs"][-1].update(bad)
            self.assertFalse(valid(wrong))

    def test_canceling_manual_job_returns_same_id(self):
        req = step(actions.CANCEL, "manual")
        job = history(actions.CANCELED)["jobs"][0]
        self.assertFalse(inspect(req, job)[0]["differences"])
        for wrong in (dict(job, id=90), history(actions.MANUAL)["jobs"][0], dict(job, finished_at=None)):
            self.assertFalse(inspect(req, wrong)[0]["selection_ok"])

    def test_pipeline_retry_and_direct_job_retry_are_distinct(self):
        req = step(actions.PIPELINE, "restore")
        row = history(actions.RESTORED)
        self.assertFalse(inspect(req, row["pipeline"])[0]["differences"])
        self.assertFalse(inspect(req, history(actions.PLAYED)["pipeline"])[0]["body_ok"])
        req = step(actions.RETRY, "clone")
        row = history()
        self.assertFalse(inspect(req, row["jobs"][-1])[0]["differences"])
        for other in [*row["jobs"][:-1], row["pipeline"]]:
            self.assertFalse(inspect(req, other)[0]["selection_ok"])

    def test_no_clock_regression_or_unbounded_post_response(self):
        row = history()
        job = row["jobs"][-1]
        req = step(actions.RETRY, "clone")
        self.assertFalse(inspect(req, dict(job, queued_duration=9))[0]["body_ok"])
        req = step(actions.RETRY, "stored.owner")
        first, digest = inspect(req, job, rows=row)
        second, repeat = inspect(req, dict(job, queued_duration=2), rows=row)
        self.assertTrue(first["body_ok"] and second["body_ok"])
        self.assertEqual(digest, repeat)
        for wrong in (1, False, "5", -3):
            self.assertFalse(inspect(req, dict(job, queued_duration=wrong), rows=row)[0]["body_ok"])

    def test_latest_view_must_exclude_retried_jobs(self):
        jobs = history()["jobs"]
        for latest in ([], [jobs[0]], jobs[::-1], [dict(jobs[-1], queued_duration=0.1)]):
            with patch.object(fixture, "get", side_effect=[jobs[::-1], latest, {}]):
                with self.assertRaises(ValueError):
                    fixture.history(None, None, 47, 101)

    def test_missing_permissions_and_wrong_side_effect(self):
        for role, expected in actions.DENIED.items():
            for route in actions.ROUTES:
                req = step(route, "denied", role)
                self.assertEqual(req["expected"], expected)
                body = {"message": actions.error(req)}
                self.assertFalse(inspect(req, body)[0]["differences"])
                self.assertEqual(inspect(req, body, valid=False)[0]["differences"], ["history"])
                self.assertIn("status", inspect(req, body, status=201)[0]["differences"])

    def test_case_binding_and_wrong_domains(self):
        data = capture()
        actions.require_attempts(data)
        cases, links = replay(data)
        self.assertEqual(len(cases), 28)
        self.assertEqual(len(list(ledger.plan_steps(cases))), len(links)*6)
        self.assertFalse(binding.route_gaps(links))
        for route, slug in actions.ROUTES.items():
            domain = "W07" if route == actions.PIPELINE else "W07R"
            selected = [c for c in cases if c["case_id"].startswith("t02." + slug + ".")]
            source = dict(id=route, kind="rest", domain=domain, suite="T02", route_catalog=rest.CAPTURE,
                          disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                          roles=[], data_states=[], scenario_ids=[], clients=[])
            patch = binding.bind(source, selected, route)
            self.assertEqual(patch["roles"], sorted(actions.ROLES))
            for wrong, batch in ((source | patch, selected), (source, cases), (source, selected[1:]),
                                 (dict(source, domain="W07R" if domain == "W07" else "W07"), selected)):
                with self.assertRaises(ValueError):
                    binding.bind(wrong, batch, route)

    def test_restart_only_repeats_selective_gets(self):
        before, after = list(actions.requests(False)), list(actions.requests(True))
        self.assertEqual((len(before), len(after)), (148, 84))
        self.assertEqual(before[-len(after):], after)
        self.assertFalse(any(r["read"] for r in before[:-len(after)]))
        self.assertTrue(all(r["read"] for r in after))
        cases, links = replay(capture())
        self.assertEqual(len(links), 232)
        for case in cases:
            kinds = [s["kind"] for s in case["steps"]]
            self.assertIn("write", kinds)
            self.assertEqual(kinds[-6:], ["read"]*3 + ["readback"]*3)

    def test_encoded_targets_distinguish_original_and_current_jobs(self):
        def path(route, name):
            return actions.target(step(route, name), 47, 101, [57, 67, 77])

        self.assertEqual(path(actions.CANCEL, "original"), "/api/v4/projects/t02-attempts%2Fsample/jobs/57/cancel")
        self.assertEqual(path(actions.CANCEL, "force"), "/api/v4/projects/47/jobs/77/cancel?force=true")
        self.assertEqual(path(actions.RETRY, "superseded"), "/api/v4/projects/47/jobs/67/retry")
        self.assertEqual(path(actions.RETRY, "pending"), "/api/v4/projects/47/jobs/77/retry")
        self.assertEqual(path(actions.PIPELINE, "again"), "/api/v4/projects/47/pipelines/101/retry")

    def test_post_write_reads_are_linked_to_the_correct_attempt(self):
        row = history()
        for route, index in ((actions.CANCEL, 0), (actions.PLAY, 1), (actions.RETRY, 2)):
            req = step(route, "stored.owner")
            for i, job in enumerate(row["jobs"]):
                result, _ = inspect(req, job)
                self.assertEqual(result["body_ok"], i == index)
        req = step(actions.CANCEL, "original")
        self.assertTrue(inspect(req, row["jobs"][0])[0]["body_ok"])
        self.assertFalse(inspect(req, row["jobs"][-1])[0]["body_ok"])

    def test_clone_actor_is_a_distinct_signal(self):
        req = step(actions.PIPELINE, "restore", "developer")
        row = history(actions.RESTORED, "developer")
        self.assertEqual(inspect(req, row["pipeline"], rows=row)[0]["differences"], ["actor"])
        row["jobs"][-1]["user"]["id"] = IDS["developer"]
        self.assertTrue(valid(row, actions.RESTORED, "developer"))
        self.assertFalse(inspect(req, row["pipeline"], rows=row)[0]["differences"])
        row["jobs"][-1]["user"]["id"] = IDS["maintainer"]
        self.assertFalse(valid(row, actions.RESTORED, "developer"))

    def test_no_duplicate_retry_or_timing_changes(self):
        before = history()
        later = deepcopy(before)
        later["jobs"][-1]["queued_duration"] += 1
        self.assertTrue(fixture.transition(before, later, None))
        self.assertFalse(fixture.transition(later, before, None))
        self.assertFalse(fixture.transition(before, later, "clone"))
        self.assertFalse(fixture.transition(before, dict(later, jobs=later["jobs"]*2), None))
        later["pipeline"]["updated_at"] = DONE
        self.assertFalse(fixture.transition(before, later, None))

    def test_failed_postconditions_and_all_denied_cannot_bind(self):
        for field in ("media_ok", "body_ok", "history_ok", "selection_ok", "schema_ok", "actor_ok"):
            data = capture()
            row = next(r for r in data["initial"] if r["status"] == 201)
            row[field] = False
            with self.assertRaises(ValueError):
                actions.require_attempts(data)
        data = capture()
        for row in data["initial"] + data["reloaded"]:
            row["status"] = 404
        with self.assertRaises(ValueError):
            actions.require_attempts(data)

    def test_changed_history_only_marks_its_write(self):
        data = capture()
        data["outcome"] = "difference"
        row = next(r for r in data["initial"] if r["step"] == "clone" and r["role"] == "developer")
        row.update(history_ok=False, differences=["history"])
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            actions.RETRY: {"initial": {"t02.job-retry.developer": ["initial.clone"]}}})
        with self.assertRaises(ValueError):
            actions.require_attempts(data)

    def test_reject_swapped_readback_or_unverified_projection(self):
        for field, value in (("history_ok", 1), ("actor_ok", None), ("role", "unknown"), ("step", "other"),
                             ("status", 201), ("selection_ok", False), ("schema_ok", [])):
            data = capture()
            data["initial"][0][field] = value
            with self.assertRaises(ValueError):
                replay(data)
        data = capture()
        data["reloaded"].reverse()
        with self.assertRaises(ValueError):
            replay(data)
