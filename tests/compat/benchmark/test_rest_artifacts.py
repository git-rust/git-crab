"""Offline checks for the private project artifact selectors and their replay."""

from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

import ledger
import rest
import rest_artifacts as feed
import rest_artifact_fixture as fixture
import rest_local as local
import rest_tag_bindings as binding


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=feed.digest(),
                routes=list(feed.ROUTES), mode=feed.MODE)
    for phase in ("initial", "reloaded"):
        data[phase] = [feed.project(req, req["expected"], True, [], True,
                                    True if req["expected"] == 200 else None, True, True, True)
                       for req in feed.requests(False)]
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, artifact_scope=True, **options)


def step(route, name, role="reporter"):
    req, = [req for req in feed.requests(False) if (req["id"], req["step"], req["role"]) == (route, name, role)]
    return req


def headers(req):
    values = {"etag": feed.etag(req["key"], req["path"])}
    if req["expected"] == 200:
        values["content-type"] = "application/octet-stream"
        if req["id"] == feed.DOWNLOAD:
            values["content-transfer-encoding"] = "binary"
            values["content-disposition"] = """attachment; filename="artifacts.zip"; filename*=UTF-8''artifacts.zip"""
        else:
            values["content-disposition"] = 'attachment; filename="' + req["path"].rsplit("/", 1)[-1] + '"'
    return values


class JobArtifacts(TestCase):
    def test_roles_and_schedule(self):
        data = capture()
        cases, links = replay(data)
        self.assertEqual((len(cases), len(links), len(list(ledger.plan_steps(cases)))), (14, 176, 1056))
        self.assertEqual(binding.route_gaps(links), {})
        feed.require_downloads(data)
        for route, slug in feed.ROUTES.items():
            group = [case for case in cases if case["case_id"].startswith("t02." + slug + ".")]
            row = dict(id=route, kind="rest", domain="W07R", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                       roles=[], data_states=[], scenario_ids=[], clients=[])
            update = binding.bind(row, group, route)
            self.assertEqual(update["roles"], sorted(feed.ROLES))
            for wrong, selected in ((row | update, group), (row, cases), (row, group[:-1]), (dict(row, domain="W07"), group)):
                with self.assertRaises(ValueError):
                    binding.bind(wrong, selected, route)

    def test_pinned_sources_and_inputs(self):
        self.assertEqual(feed.digest(), binding.ARTIFACTS)
        with patch.object(rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                feed.check_ce(None)
        data = capture()
        with patch.dict(fixture.SHAS, latest=fixture.SHAS["failed"]):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(data, archive_scope=True)
        with self.assertRaises(ValueError):
            replay(dict(data, request_plan_sha256="f" * 64))

    def test_fixture_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            actual = {key: fixture.commit(root, local.git_ops, key) for key in fixture.PUSHES}
            self.assertEqual(actual, fixture.SHAS)
            git = local.git_ops
            common = git._local(root, git._environment(root), "merge-base", "main", fixture.FEATURE)
            self.assertEqual(common.decode().strip(), actual["latest"])

    def test_encoded_paths_and_parameters(self):
        self.assertEqual(feed.target(step(feed.DOWNLOAD, "main"), 47),
                         "/api/v4/projects/47/jobs/artifacts/main/download?job=producer")
        self.assertEqual(feed.target(step(feed.RAW, "feature"), 47),
                         "/api/v4/projects/t02-job-artifacts%2Fsample/jobs/artifacts/topic%2Fqa/raw/assembled.bin?job=producer")
        self.assertIn("/raw/build/a%20%2B%20b/assembled.bin?", feed.target(step(feed.RAW, "nested"), 47))
        for route in feed.ROUTES:
            self.assertNotIn("?", feed.target(step(route, "no-job"), 47))
            self.assertTrue(feed.target(step(route, "retired"), 47).endswith("?job=retired&search_recent_successful_pipelines=true"))
            self.assertTrue(feed.target(step(route, "no-fallback"), 47).endswith("?job=retired"))

    def test_distinct_equal_length_payloads(self):
        keys = [(revision, name) for revision, (_, names, _) in fixture.PUSHES.items() for name in names]
        archives = [fixture.archive(key) for key in keys]
        self.assertEqual(len(set(archives)), 6)
        self.assertEqual(len(set(map(len, archives))), 1)
        self.assertEqual(len({data for key in keys for data in fixture.files(key).values() if data}), 12)
        for key, raw in zip(keys, archives, strict=True):
            self.assertTrue(fixture.layout(raw, key))
            self.assertIn(raw, fixture.multipart(key))

    def test_newer_failure_other_branch_and_same_pipeline_cannot_substitute(self):
        for route in feed.ROUTES:
            req = step(route, "main")
            for key in (("old", "producer"), ("topic", "producer"), ("failed", "producer"), ("latest", "sidecar")):
                raw = fixture.archive(key) if route == feed.DOWNLOAD else fixture.files(key)[fixture.MEMBER]
                row = feed.inspect(req, 200, headers(req), raw)
                self.assertIn("body", row["differences"])
                self.assertEqual(row["schema_ok"], route == feed.RAW)

    def test_zip_body_and_framing(self):
        req = step(feed.DOWNLOAD, "main")
        raw = fixture.archive(feed.DEFAULT)
        self.assertFalse(feed.inspect(req, 200, headers(req), raw)["differences"])
        payload = fixture.files(feed.DEFAULT)[fixture.MEMBER]
        swapped = raw.replace(payload, payload[::-1])
        for invalid in (raw[:-1], raw + b"x", b"X" * len(raw), swapped):
            self.assertEqual(feed.inspect(req, 200, headers(req), invalid)["differences"], ["body", "schema"])
        with BytesIO() as buf:
            with ZipFile(buf, "w") as z:
                for name, data in fixture.files(feed.DEFAULT).items():
                    z.writestr(ZipInfo(name.replace("build/", "BUILD/")), data)
            self.assertFalse(fixture.layout(buf.getvalue(), feed.DEFAULT))

    def test_archive_etag_and_entry_etag(self):
        digest = sha256(fixture.archive(feed.DEFAULT)).hexdigest()
        self.assertEqual(feed.supplied(step(feed.DOWNLOAD, "cached")), '"' + digest + '"')
        tag = sha256((digest + ":" + fixture.NESTED).encode()).hexdigest()
        self.assertEqual(feed.supplied(step(feed.RAW, "nested-cached")), '"' + tag + '"')
        self.assertNotEqual(feed.supplied(step(feed.RAW, "wrong-path-tag")), '"' + tag + '"')
        for route in feed.ROUTES:
            req = step(route, "cached")
            self.assertNotEqual(feed.supplied(req), feed.supplied(step(route, "stale")))
            self.assertEqual(feed.inspect(req, 304, headers(req), b"")["differences"], [])
            self.assertEqual(feed.inspect(req, 304, {}, b"stale")["differences"], ["body", "etag"])

    def test_empty_file_and_wrong_nested_file(self):
        empty = step(feed.RAW, "empty")
        self.assertFalse(feed.inspect(empty, 200, headers(empty), b"")["differences"])
        req = step(feed.RAW, "nested")
        self.assertEqual(feed.inspect(req, 200, headers(req), b"")["differences"], ["body", "schema"])
        raw = fixture.files(feed.DEFAULT)[fixture.MEMBER]
        self.assertEqual(feed.inspect(req, 200, headers(req), raw)["differences"], ["body"])

    def test_transport_differences_survive_matching_zip(self):
        req = step(feed.DOWNLOAD, "main")
        fields = headers(req) | {"content-type": "application/zip", "content-disposition": 'attachment; filename="artifacts.zip"',
                                 "content-length": "1", "etag": '"different"'}
        row = feed.inspect(req, 200, fields, fixture.archive(feed.DEFAULT))
        self.assertTrue(row["body_ok"] and row["schema_ok"])
        self.assertEqual(row["differences"], ["content-type", "etag", "filename", "transfer"])

    def test_job_and_missing_entry_errors_are_different(self):
        req = step(feed.RAW, "missing-entry")
        self.assertFalse(feed.inspect(req, 404, {"content-type": "text/plain"}, b"404 page not found\n")["differences"])
        for route in feed.ROUTES:
            missing = step(route, "missing-job")
            self.assertTrue(feed.compare(missing, b'{"message":"404 Not found"}'))
            self.assertFalse(feed.compare(missing, b"404 page not found\n"))
            self.assertFalse(feed.compare(missing, b'{"message":"404 Job Not Found"}'))
            self.assertTrue(feed.compare(step(route, "no-recent"), b'{"message":"404 Job Not Found"}'))

    def test_access_checked_before_conditional_response(self):
        for route in feed.ROUTES:
            for role, status in (("guest", 403), ("outsider", 404), ("anonymous", 404)):
                req = step(route, "cached", role)
                self.assertEqual(req["expected"], status)
                self.assertIn("status", feed.inspect(req, 304, headers(req), b"")["differences"])
                self.assertFalse(feed.compare(req, fixture.archive(feed.DEFAULT)))

    def test_assignment_bound_to_expected_project_and_job(self):
        row = dict(id=4, token="local", git_info=dict(sha=fixture.SHAS["topic"], ref=fixture.FEATURE),
                   job_info=dict(project_id=47, pipeline_id=7, name="producer"))
        with patch.object(fixture, "exchange", side_effect=[(204, {}, b""), (201, {}, ledger.encode(row))]), \
             patch.object(fixture.time, "sleep"):
            result = fixture.claim(None, "local", 47, fixture.SHAS["topic"], fixture.FEATURE, {"producer"})
            self.assertEqual(result[:3], (4, "producer", 7))
        with patch.object(fixture, "exchange", return_value=(201, {}, ledger.encode(row))):
            for pid, sha, ref, name in ((42, "topic", fixture.FEATURE, "producer"), (47, "old", fixture.FEATURE, "producer"),
                                        (47, "topic", "main", "producer"), (47, "topic", fixture.FEATURE, "other")):
                with self.assertRaises(ValueError):
                    fixture.claim(None, "local", pid, fixture.SHAS[sha], ref, {name})

    def test_poll_only_retries_empty_queue(self):
        for response, count in (((204, {}, b""), 21), ((204, {}, b"x"), 1), ((401, {}, b""), 1)):
            with patch.object(fixture, "exchange", return_value=response) as wire, patch.object(fixture.time, "sleep"):
                with self.assertRaises(ValueError):
                    fixture.claim(None, "local", 47, fixture.SHAS["old"], "main", {"producer"})
                self.assertEqual(wire.call_count, count)

    def test_failed_upload_cannot_finish_a_job(self):
        with patch.object(fixture, "exchange", return_value=(400, {}, b"")) as wire:
            with self.assertRaises(ValueError):
                fixture.finish(None, feed.DEFAULT, 4, "local", "success")
            wire.assert_called_once()
            self.assertEqual(wire.call_args.args[1:3], ("POST", "/api/v4/jobs/4/artifacts?artifact_type=archive&artifact_format=zip"))

    def test_redirect_and_nonlocal_endpoint_blocked(self):
        origin = Mock()
        origin.lease.base = "https://example.invalid"
        with patch("http.client.HTTPConnection") as conn:
            with self.assertRaises(ValueError):
                fixture.claim(origin, "local", 47, fixture.SHAS["old"], "main", {"producer"})
            conn.assert_not_called()
        with patch.object(fixture, "exchange", return_value=(302, {"location": "/"}, b"")) as wire:
            with self.assertRaises(ValueError):
                fixture.verify(None, "local", 47, {"pipelines": {"old": (1, fixture.SHAS["old"])}})
            wire.assert_called_once()

    def test_ref_drift_blocks_observations(self):
        with patch.object(fixture, "exchange") as wire:
            with self.assertRaises(ValueError):
                feed.read(None, {"owner": "local"}, None, None, ids={"project": 47},
                          handles={"refs": {"refs/heads/main": fixture.SHAS["failed"]}},
                          read_refs=lambda timeout: fixture.SHAS["old"] + "\trefs/heads/main\n")
            wire.assert_not_called()

    def test_exact_bytes_required_for_every_selection(self):
        for route in feed.ROUTES:
            for phase in ("initial", "reloaded"):
                data = capture()
                req = step(route, "retired")
                index = list(feed.requests(False)).index(req)
                data[phase][index] = feed.inspect(req, 404, {}, b"")
                data.update(unchanged=False, outcome="difference")
                _, links = replay(data)
                self.assertEqual(binding.route_gaps(links), {route: {phase: {
                    f"t02.{feed.ROUTES[route]}.reporter": [phase + ".retired"]}}})
                with self.assertRaises(ValueError):
                    feed.require_downloads(data)

    def test_edited_verdict_and_incomplete_replay(self):
        data = capture()
        for key, wrong in (("etag_ok", False), ("filename_ok", None), ("transfer_ok", 1), ("body_ok", False),
                           ("schema_ok", None), ("status", 404), ("step", "again"), ("role", "reporter")):
            doc = deepcopy(data)
            doc["initial"][0][key] = wrong
            with self.assertRaises(ValueError):
                replay(doc)
        for phase in ("initial", "reloaded"):
            with self.assertRaises(ValueError):
                replay(data | {phase: data[phase][1:]})

    def test_direct_reads_validate_pipeline_and_content_independently(self):
        handles = dict(pipelines={"old": (1, fixture.SHAS["old"])}, jobs={("old", "producer"): 2}, runner=3)
        pipeline = dict(id=1, project_id=47, sha=fixture.SHAS["old"], ref="main", source="push", status="success")
        key = "old", "producer"
        archive = fixture.archive(key)
        job = dict(id=2, name="producer", status="success", ref="main", runner={"id": 3},
                   pipeline={"id": 1, "sha": fixture.SHAS["old"]},
                   artifacts_file={"filename": "artifacts.zip", "size": len(archive)})
        controls = [ledger.encode(pipeline), ledger.encode([job, {}]), archive, fixture.files(key)[fixture.MEMBER]]
        for index, replacement in enumerate([ledger.encode(dict(pipeline, status="failed")),
                                             ledger.encode([dict(job, runner={"id": 4}), {}]),
                                             fixture.archive(feed.DEFAULT), fixture.files(feed.DEFAULT)[fixture.MEMBER]]):
            damaged = controls.copy()
            damaged[index] = replacement
            with patch.object(fixture, "exchange", side_effect=[(200, {}, value) for value in damaged]) as wire:
                with self.assertRaises(ValueError):
                    fixture.verify(None, "local", 47, handles)
                self.assertEqual(wire.call_count, index+1)

    def test_content_gate_is_independent_of_http_differences(self):
        data = capture()
        for phase in ("initial", "reloaded"):
            req = step(feed.DOWNLOAD, "main", "owner")
            data[phase][0] = feed.inspect(req, 200, {"etag": feed.etag(feed.DEFAULT, None)}, fixture.archive(feed.DEFAULT))
        data.update(outcome="difference")
        _, links = replay(data)
        self.assertEqual(len([row for row in links if row["differences"]]), 2)
        feed.require_downloads(data)
        for change in (dict(etag_ok=False), dict(headers=["location"]), dict(status=304)):
            updated = deepcopy(data)
            updated["reloaded"][0].update(change)
            with self.assertRaises(ValueError):
                feed.require_downloads(updated)
