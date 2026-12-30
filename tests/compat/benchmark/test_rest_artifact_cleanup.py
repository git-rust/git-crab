"""Offline contracts for T02 project expiry, retention and erase readbacks."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

import ledger
import rest
import rest_artifact_cleanup as cleanup
import rest_cleanup_fixture as fixture
import rest_local as local
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:23233"
NOW = datetime(2025, 1, 1, tzinfo=timezone.utc)
LATER = NOW + timedelta(seconds=10)
DAY = NOW + timedelta(days=1)
MEDIA = {"content-type": "application/json"}
IDS = dict(project=47, owner=6)
JOBS = {k: i for i, k in enumerate(fixture.KEYS, 201)}
PIPES = {revision: (i, sha) for i, (revision, sha) in enumerate(fixture.source.SHAS.items(), 81)}
HANDLES = dict(jobs=JOBS, pipelines=PIPES, runner=85, begin=NOW, end=LATER)


def job(key):
    revision, name = key
    ref, _, state = fixture.source.PUSHES[revision]
    pipeline, sha = PIPES[revision]
    row = dict(id=JOBS[key], status=state, name=name, ref=ref, tag=False, stage="test",
               erased_at=None, created_at=NOW.isoformat(), started_at=NOW.isoformat(), finished_at=LATER.isoformat(),
               web_url=f"{BASE}/{fixture.PATH}/-/jobs/{JOBS[key]}", tag_list=["receipt"], coverage=None,
               allow_failure=False, runner=dict(id=85), runner_manager={}, user=dict(id=6, username="swap-lab"),
               duration=10, queued_duration=0, archived=False, commit=dict(id=sha), project={},
               pipeline=dict(id=pipeline, sha=sha, ref=ref, status=state, source="push", project_id=47),
               artifacts_expire_at=DAY.isoformat(), **fixture.inventory(key))
    if state == "failed":
        row["failure_reason"] = "script_failure"
    return row


def records():
    return {key: job(key) for key in fixture.KEYS}


def step(route, name, role="owner"):
    req, = (r for r in cleanup.requests(False) if (r["id"], r["step"], r["role"]) == (route, name, role))
    return req


def inspect(req, code, data, fields=MEDIA, record=None, persisted=True):
    raw = data if isinstance(data, bytes) else ledger.encode(data)
    return cleanup.inspect(req, code, fields, raw, record or job(req["key"]), persisted)


def remove(row):
    row.pop("artifacts_file")
    row["artifacts"] = row["artifacts"][1:]


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2"*40,
                source_sha_declared="3"*40, binary_sha256="4"*64, postgres="17.12", commit="5"*40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=cleanup.digest(),
                routes=list(cleanup.ROUTES), mode=cleanup.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in cleanup.requests(phase == "reloaded"):
            checked = True if req["expected"] in (200, 201) else None
            rows.append(cleanup.project(req, req["expected"], True, [], True, checked, checked, True, True))
    return data


def replay(data, **options):
    return binding.replay(data, "3"*40, "4"*64, "2"*40, cleanup_scope=True, **options)


class Cleanup(TestCase):
    def test_fixture_builds_four_pushes_six_archives_and_distinct_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "history"
            commits = [fixture.source.commit(root, local.git_ops, key) for key in PIPES]
            self.assertEqual(commits, list(fixture.source.SHAS.values()))
        archives = {fixture.source.archive(key) for key in fixture.KEYS}
        self.assertEqual(len(archives), 6)
        self.assertEqual(len({len(raw) for raw in archives}), 1)
        self.assertEqual(len({fixture.trace(key) for key in fixture.KEYS}), 6)

    def test_initial_job_identity_and_exact_expiry_window(self):
        for key, row in records().items():
            self.assertTrue(fixture.fresh(row, key, IDS, HANDLES, BASE))
            for change in (dict(id=True), dict(user=dict(id=8)), dict(commit=dict(id="f"*40)),
                           dict(artifacts_expire_at=None), dict(artifacts_expire_at=(DAY+timedelta(minutes=1)).isoformat()),
                           dict(runner=dict(id=9)), dict(artifacts=[]), dict(extra=False)):
                self.assertFalse(fixture.fresh(dict(row, **change), key, IDS, HANDLES, BASE))

    def test_keep_only_clears_the_target_expiry(self):
        before, after = records(), records()
        after[fixture.TOPIC]["artifacts_expire_at"] = None
        self.assertTrue(fixture.transition(before, after, "keep", fixture.TOPIC, NOW, LATER))
        self.assertTrue(fixture.transition(after, after, None, fixture.TOPIC, NOW, LATER))
        self.assertFalse(fixture.transition(before, before, "keep", fixture.TOPIC, NOW, LATER))
        self.assertFalse(fixture.transition(before, after, "keep", fixture.LATEST, NOW, LATER))
        after[fixture.OLD]["artifacts_expire_at"] = None
        self.assertFalse(fixture.transition(before, after, "keep", fixture.TOPIC, NOW, LATER))

    def test_bulk_releases_old_success_only_and_keeps_traces(self):
        before = records()
        before[fixture.OLD]["artifacts_expire_at"] = None
        after = deepcopy(before)
        remove(after[fixture.OLD])
        self.assertFalse(fixture.transition(before, after, "bulk", fixture.OLD, NOW, LATER))
        remove(after[fixture.RETIRED])
        self.assertTrue(fixture.transition(before, after, "bulk", fixture.OLD, NOW, LATER))
        for key in (fixture.LATEST, fixture.SIDECAR, fixture.TOPIC, fixture.FAILED):
            wrong = deepcopy(after)
            remove(wrong[key])
            self.assertFalse(fixture.transition(before, wrong, "bulk", fixture.OLD, NOW, LATER))
        after[fixture.OLD]["artifacts"] = []
        self.assertFalse(fixture.transition(before, after, "bulk", fixture.OLD, NOW, LATER))

    @patch.object(fixture, "get", return_value=(404, ledger.encode({"message": "Not found"})))
    def test_collect_requires_loss_of_access_then_physical_removal(self, get):
        initial = records()
        with patch.object(fixture, "jobs", return_value=initial):
            with self.assertRaises(ValueError):
                fixture.collect(None, None, 47, HANDLES)
        transient, final = deepcopy(initial), deepcopy(initial)
        for key in (fixture.OLD, fixture.RETIRED):
            transient[key].pop("artifacts_file")
            remove(final[key])
        with patch.object(fixture, "jobs", side_effect=[transient, final]), patch.object(fixture.time, "sleep"):
            self.assertEqual(fixture.collect(None, None, 47, HANDLES), final)
        with patch.object(fixture, "jobs", return_value=transient), patch.object(fixture.time, "monotonic", side_effect=[1, 47]):
            with self.assertRaises(ValueError):
                fixture.collect(None, None, 47, HANDLES)

        get.return_value = 200, fixture.source.files(fixture.OLD)[fixture.source.MEMBER]
        with patch.object(fixture, "jobs", return_value=final):
            with self.assertRaises(ValueError):
                fixture.collect(None, None, 47, HANDLES)

    def test_deletion_keeps_the_log_and_rejects_wrong_metadata(self):
        before, after = records(), records()
        key = fixture.SIDECAR
        remove(after[key])
        self.assertTrue(fixture.transition(before, after, "remove", key, NOW, LATER))
        for change in (dict(artifacts=[]), dict(erased_at=NOW.isoformat()), dict(artifacts_expire_at=None),
                       dict(status="failed"), dict(job=True)):
            wrong = deepcopy(after)
            wrong[key].update(change)
            self.assertFalse(fixture.transition(before, wrong, "remove", key, NOW, LATER))

    def test_erasure_removes_trace_and_sets_fresh_timestamp(self):
        before, after = records(), records()
        key = fixture.FAILED
        remove(after[key])
        after[key].update(erased_at=LATER.isoformat(), artifacts_expire_at=None, artifacts=[])
        self.assertTrue(fixture.transition(before, after, "erase", key, NOW, LATER))
        for change in (dict(artifacts=before[key]["artifacts"][1:]), dict(erased_at=None),
                       dict(erased_at=DAY.isoformat()), dict(artifacts_expire_at=DAY.isoformat())):
            wrong = deepcopy(after)
            wrong[key].update(change)
            self.assertFalse(fixture.transition(before, wrong, "erase", key, NOW, LATER))
        before, logged = records(), records()
        remove(logged[key])
        self.assertTrue(fixture.transition(logged, after, "erase", key, NOW, LATER))

    def test_denials_and_retries_must_preserve_every_row(self):
        before, after = records(), records()
        self.assertTrue(fixture.transition(before, after, None, fixture.OLD, NOW, LATER))
        after[fixture.SIDECAR]["id"] += 1
        self.assertFalse(fixture.transition(before, after, None, fixture.OLD, NOW, LATER))
        self.assertFalse(fixture.transition(before, {}, None, fixture.OLD, NOW, LATER))

    def test_completed_actions_require_the_previous_resource(self):
        for effect in ("keep", "bulk", "erase", "remove", "unknown"):
            rows = records()
            remove(rows[fixture.OLD])
            rows[fixture.OLD]["artifacts"] = []
            self.assertFalse(fixture.transition(rows, rows, effect, fixture.OLD, NOW, LATER))

    def test_rejects_swapped_equal_size_archives_and_changed_traces(self):
        key, other = fixture.OLD, fixture.FAILED
        data = [(200, ledger.encode(job(key))), (200, fixture.trace(key)), (200, fixture.source.archive(key)),
                (200, fixture.source.files(key)[fixture.source.MEMBER])]
        with patch.object(fixture, "get", side_effect=data):
            fixture.verify(None, None, 47, records(), (key,))
        for index, bad in enumerate((ledger.encode(job(other)), fixture.trace(other), fixture.source.archive(other),
                                     fixture.source.files(other)[fixture.source.MEMBER])):
            calls = list(data)
            calls[index] = 200, bad
            with patch.object(fixture, "get", side_effect=calls):
                with self.assertRaises(ValueError):
                    fixture.verify(None, None, 47, records(), (key,))

    def test_removed_archive_must_also_lose_member_access(self):
        key = fixture.OLD
        rows = records()
        remove(rows[key])
        missing = 404, ledger.encode(dict(message="Not found"))
        data = [(200, ledger.encode(rows[key])), (200, fixture.trace(key)), missing, missing]
        with patch.object(fixture, "get", side_effect=data):
            fixture.verify(None, None, 47, rows, (key,))
        for index, wrong in ((1, (200, b"")), (2, (200, b"")), (3, (403, b"")), (3, (404, b'{"job":8}'))):
            calls = list(data)
            calls[index] = wrong
            with patch.object(fixture, "get", side_effect=calls):
                with self.assertRaises(ValueError):
                    fixture.verify(None, None, 47, rows, (key,))

    def test_archive_retention_and_log_erasure_require_real_entities(self):
        req = step(cleanup.KEEP, "topic")
        row = dict(job(req["key"]), artifacts_expire_at=None)
        self.assertFalse(inspect(req, 200, row, record=row)["differences"])
        for change in (dict(id=False), dict(artifacts_expire_at=DAY.isoformat()), dict(artifacts=[]),
                       dict(commit={"id": "0"*40}), dict(unexpected=True)):
            self.assertFalse(inspect(req, 200, dict(row, **change), record=row)["selection_ok"])
        erased = step(cleanup.ERASE, "archive")
        self.assertIn("status", inspect(erased, 200, row)["differences"])
        self.assertFalse(inspect(erased, 201, b"{}")["schema_ok"])
        self.assertFalse(inspect(erased, 201, b'{"id":1,"id":2}')["envelope_ok"])

    def test_project_accepted_response_is_not_conflated_with_empty_204(self):
        bulk = step(cleanup.BULK, "repeat")
        self.assertFalse(inspect(bulk, 202, {"message": "202 Accepted"})["differences"])
        blank = inspect(bulk, 202, b"", {})
        self.assertTrue(blank["envelope_ok"])
        self.assertEqual(blank["differences"], ["content-type", "body"])
        self.assertFalse(inspect(bulk, 202, {"message": "202 Accepted", "job": 1})["envelope_ok"])
        single = step(cleanup.REMOVE, "repeat")
        self.assertFalse(inspect(single, 204, b"", {})["differences"])
        self.assertFalse(inspect(single, 204, b"{}", {})["envelope_ok"])
        self.assertFalse(inspect(single, 204, b"", {"location": "/external"})["envelope_ok"])

    def test_denials_cannot_hide_job_contents_or_mutations(self):
        req = step(cleanup.ERASE, "denied", "reporter")
        result = inspect(req, 403, {"message": "403 Forbidden"}, persisted=False)
        self.assertEqual(result["differences"], ["persisted"])
        for data in (dict(message="403 Forbidden", job=201), {}, {"message": "unexpected content"}):
            self.assertFalse(inspect(req, 403, data)["envelope_ok"])
        guest = step(cleanup.ERASE, "denied", "guest")
        self.assertIn("status", inspect(guest, 404, {"message": "Not found"})["differences"])

    def test_paths_and_readback_schedule(self):
        first, second = list(cleanup.requests(False)), list(cleanup.requests(True))
        self.assertEqual((len(first), len(second)), (79, 42))
        self.assertEqual(first[-len(second):], second)
        self.assertTrue(all(r["read"] for r in second))
        self.assertEqual({r["key"] for r in second}, set(fixture.KEYS))
        self.assertEqual(cleanup.target(step(cleanup.BULK, "release", "maintainer"), 47, JOBS),
                         "/api/v4/projects/t02-cleanup%2Fsample/artifacts")
        self.assertEqual(cleanup.target(step(cleanup.ERASE, "archive"), 47, JOBS),
                         "/api/v4/projects/47/jobs/206/erase")
        self.assertEqual(cleanup.target(step(cleanup.REMOVE, "stored.latest", "reporter"), 47, JOBS),
                         "/api/v4/projects/t02-cleanup%2Fsample/jobs/204")

    def test_case_and_role_bindings(self):
        data = capture()
        cleanup.require_cleanup(data)
        cases, links = replay(data)
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (28, 121, 726))
        for route, slug in cleanup.ROUTES.items():
            selected = [r for r in cases if r["case_id"].startswith(f"t02.{slug}.")]
            row = dict(id=route, kind="rest", domain="W07R", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       roles=[], data_states=[], scenario_ids=[], clients=[])
            patch = binding.bind(row, selected, route)
            self.assertEqual(patch["roles"], sorted(cleanup.ROLES))
            for source, group in ((row | patch, selected), (row, selected[1:]), (row, cases), (dict(row, domain="W07"), selected)):
                with self.assertRaises(ValueError):
                    binding.bind(source, group, route)

    def test_pins_and_exclusive_mode(self):
        self.assertEqual(binding.CLEANUP, cleanup.digest())
        with patch.object(rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                cleanup.check_ce(None)
        data = capture()
        with patch.object(fixture, "EXPIRY", "&expire_in=2%20days"):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(data, attempt_scope=True)

    def test_mandatory_observations_and_readbacks(self):
        for key in ("persisted_ok", "envelope_ok", "media_ok", "selection_ok", "schema_ok", "body_ok"):
            data = capture()
            row = next(r for r in data["reloaded"] if r["status"] == 200)
            row[key] = False
            with self.assertRaises(ValueError):
                cleanup.require_cleanup(data)
        for route in cleanup.ROUTES:
            data = capture()
            row = next(r for r in data["initial"] if r["id"] == route and r["status"] < 300)
            row["status"] = 404
            with self.assertRaises(ValueError):
                cleanup.require_cleanup(data)
        with self.assertRaises(ValueError):
            cleanup.require_cleanup(dict(capture(), unchanged=False))

    def test_replay_rejects_unbound_changes(self):
        for key, value in (("role", "guest"), ("step", "other"), ("persisted_ok", 1), ("selection_ok", False),
                           ("envelope_ok", False), ("body_ok", False), ("status", 404)):
            data = capture()
            data["initial"][0][key] = value
            with self.assertRaises(ValueError):
                replay(data)
        data = capture()
        data["reloaded"].pop()
        with self.assertRaises(ValueError):
            replay(data)
