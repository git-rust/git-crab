"""Private npm transport, archive, tag and replay controls."""

import base64
import io
import tarfile
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_npm as npm
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:21111"
STAMP = "Fri, 02 Jan 2026 03:04:05 GMT"
IDS = {"project": 47, "group": 17}


def select(name, step, role="owner", scope="project"):
    return next(req for req in npm.requests(False)
                if (req["name"], req["step"], req["role"], req["scope"]) == (name, step, role, scope))


def catalog(req):
    versions = {}
    for version in npm.VERSIONS[:req["count"]]:
        url = f"{BASE}/api/v4/projects/47/packages/npm/@t02-npm/tree/-/@t02-npm/tree-{version}.tgz"
        dist = dict(shasum=npm.checksums(version)["shasum"], tarball=url)
        versions[version] = dict(npm.manifest(version), dist=dist)
    return {"name": npm.NAME, "dist-tags": dict(req["tags"]), "versions": versions}


def valid(req, row):
    return npm.valid(req, {}, ledger.encode(row), IDS, BASE)


def headers(length):
    return {"last-modified": STAMP, "accept-ranges": "bytes", "content-length": str(length),
            "content-type": "application/octet-stream"}


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=npm.digest(),
                routes=list(npm.ROUTES), mode=npm.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in npm.requests(phase == "reloaded"):
            rows.append(npm.project(req, req["expected"], True, [], True, True if req["expected"] == 200 else None,
                                    True if req["expected"] == 200 and req["name"] == "metadata" else None,
                                    None if req["id"].startswith("GET ") else True))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, npm_scope=True, **options)


class NpmRegistries(TestCase):
    def test_schedule(self):
        plan = list(npm.requests(False))
        restart = list(npm.requests(True))
        self.assertEqual((len(npm.ROUTES), len(plan), len(restart)), (14, 108, 53))
        self.assertEqual(set(npm.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        self.assertEqual(len(plan), len({(r["id"], r["step"], r["role"]) for r in plan}))
        for req in plan:
            method, path, data = npm.target(req, IDS)
            self.assertNotIn(":", path)
            self.assertNotIn("*", path)
            if req in restart:
                self.assertEqual((method, data), ("GET", None))
            else:
                self.assertTrue(req["id"].startswith(method + " "))
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (84, 161))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 161 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_bind_only_complete_w08_groups(self):
        cases, _ = replay(capture())
        for route, slug in npm.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W08", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            group = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            patch_row = binding.bind(row, group, route)
            self.assertEqual(patch_row["roles"], sorted(npm.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row | patch_row, group, route)
            with self.assertRaises(ValueError):
                binding.bind(row, group[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W04"), group, route)

    def test_paths_and_scalar_version_body(self):
        publish = select("publish", "new", "developer")
        self.assertEqual(npm.target(publish, IDS)[1], "/api/v4/projects/47/packages/npm/@t02-npm%2Ftree")
        reporter = select("metadata", "resolved", "reporter")
        self.assertEqual(npm.target(reporter, IDS)[1], "/api/v4/projects/t02-npm%2Fsample/packages/npm/@t02-npm%2Ftree")
        create = select("set", "create", "developer", "group")
        self.assertEqual(npm.target(create, IDS), ("PUT", "/api/v4/groups/17/-/packages/npm/-/package/"
                                                  "@t02-npm%2Ftree/dist-tags/stage-group", "1.2.0"))
        download = select("tarball", "stable")
        self.assertEqual(npm.target(download, IDS)[1],
                         "/api/v4/projects/47/packages/npm/@t02-npm/tree/-/@t02-npm/tree-1.10.0.tgz")

    def test_publication_matches_archive(self):
        for req in npm.publications():
            data = npm.target(req, IDS)[2]
            version = req["version"]
            attachment = data["_attachments"][f"{npm.NAME}-{version}.tgz"]
            raw = base64.b64decode(attachment["data"], validate=True)
            self.assertEqual(len(raw), attachment["length"])
            self.assertEqual(raw, npm.archive(version))
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
                self.assertEqual(tar.getnames(), ["package/package.json", "package/sample.bin"])
                content = ledger.decode(tar.extractfile("package/package.json").read())
                self.assertEqual(content, npm.manifest(version))
                self.assertEqual(tar.extractfile("package/sample.bin").read(), b"\x00\xff" + version.encode())
            self.assertEqual(data["versions"][version], dict(content, dist=npm.checksums(version)))
            self.assertEqual(data["dist-tags"], {req["tag"]: version})

    def test_publish_acknowledgement_is_temporary(self):
        req = select("publish", "new")
        row = dict(id=21, name=npm.NAME, package_type="npm", status="processing",
                   version="0.0.0-12345678-9abc-4def-abcd-000000000000")
        self.assertEqual(valid(req, row), (True, True, None))
        self.assertEqual(valid(req, dict(row, version=npm.HIGH, status="default")), (False, True, None))
        self.assertEqual(valid(req, dict(row, id=True)), (False, False, None))

    def test_cross_version_or_cross_project_does_not_pass_schema_alone(self):
        req = select("metadata", "resolved", "reporter", "group")
        row = catalog(req)
        self.assertEqual(valid(req, row), (True, True, True))
        first = row["versions"][npm.HIGH]
        second = row["versions"][npm.LOW]
        for key in ("tarball", "shasum"):
            original = first["dist"][key]
            first["dist"][key] = second["dist"][key]
            self.assertEqual(valid(req, row), (False, True, True))
            first["dist"][key] = original
        first["dist"]["tarball"] = first["dist"]["tarball"].replace("projects/47", "projects/17")
        self.assertEqual(valid(req, row), (False, True, True))
        first["dist"]["tarball"] = None
        self.assertEqual(valid(req, row), (False, False, False))

    def test_extensions_stay_separate_from_wrong_mappings(self):
        req = select("metadata", "resolved")
        row = catalog(req)
        first = row["versions"][npm.HIGH]
        first["dist"].update(npm.checksums(npm.HIGH))
        self.assertEqual(valid(req, row), (True, True, False))
        first["dist"]["integrity"] = npm.checksums(npm.LOW)["integrity"]
        self.assertEqual(valid(req, row), (False, True, False))
        row = catalog(req)
        row["versions"][npm.LOW]["dependencies"] = npm.manifest(npm.HIGH)["dependencies"]
        self.assertEqual(valid(req, row), (False, True, True))
        self.assertFalse(npm.valid(req, {}, b'{"a":1,"a":2}', IDS, BASE)[0])

    def test_tag_changes_and_semantic_fallback(self):
        for scope in npm.SCOPES:
            req = select("set", "repeat", "developer", scope)
            tag = req["tag"]
            self.assertEqual(req["tags"][tag], npm.LOW)
            self.assertEqual(select("set", "move", "maintainer", scope)["tags"][tag], npm.MIDDLE)
            self.assertEqual(select("remove", "denied", "developer", scope)["tags"][tag], npm.MIDDLE)
            self.assertNotIn(tag, select("remove", "delete", "owner", scope)["tags"])
            self.assertEqual(select("remove", "fallback", "maintainer", scope)["tags"], npm.FINAL)
            tags = select("tags", "resolved", "reporter", scope)
            self.assertTrue(valid(tags, npm.FINAL)[0])
            self.assertFalse(valid(tags, dict(npm.FINAL, latest=npm.MIDDLE))[0])
            self.assertFalse(valid(tags, dict(npm.FINAL, extra=npm.HIGH))[0])

    def test_exact_errors_and_empty_success(self):
        missing = select("set", "absent")
        self.assertTrue(valid(missing, {"error": "Package not found", "message": "404 Package Not Found"})[0])
        self.assertFalse(valid(missing, {"message": "404 Package Not Found"})[0])
        self.assertFalse(valid(select("remove", "retry"), missing["error"])[0])
        denied = select("remove", "denied", "developer", "group")
        self.assertTrue(valid(denied, {"message": "403 Forbidden"})[0])
        self.assertFalse(valid(denied, {"message": "401 Unauthorized"})[0])
        blank = select("set", "blank")
        self.assertFalse(valid(blank, {"error": '"Version" not given'})[0])
        self.assertFalse(valid(select("remove", "delete"), {})[0])

    def test_partial_download_validates_range_checksum_and_exact_size(self):
        raw = npm.archive(npm.HIGH)
        full = select("tarball", "stable")
        self.assertTrue(npm.download(full, headers(len(raw)), raw, None))
        self.assertFalse(npm.download(full, headers(len(raw)), raw[:-1], None))
        wrong = npm.archive(npm.LOW)
        self.assertFalse(npm.download(full, headers(len(wrong)), wrong, None))
        for step, start, stop in (("prefix", 0, 32), ("suffix", len(raw)-23, len(raw))):
            req = select("tarball", step, "reporter")
            fields = headers(stop-start)
            fields["content-range"] = f"bytes {start}-{stop-1}/{len(raw)}"
            chunk = raw[start:stop]
            self.assertTrue(npm.download(req, fields, chunk, STAMP))
            self.assertFalse(npm.download(req, fields, chunk[::-1], STAMP))
            fields["content-range"] = f"bytes {start}-{stop}/{len(raw)}"
            self.assertFalse(npm.download(req, fields, chunk, STAMP))

    def test_cache_validation_must_use_previous_http_date(self):
        req = select("tarball", "cached", "reporter")
        self.assertTrue(npm.download(req, {}, b"", STAMP))
        self.assertFalse(npm.download(req, {}, b"changed", STAMP))
        self.assertFalse(npm.download(req, {}, b"", None))
        self.assertFalse(npm.download(req, {"last-modified": STAMP.replace("2026", "2024")}, b"", STAMP))
        with self.assertRaises(ValueError):
            npm.exchange(None, "", req, IDS, "not a date")

    def test_no_external_destination_and_conditional_header(self):
        req = select("tarball", "cached", "reporter")
        response = Mock(status=302, length=0)
        response.getheader.side_effect = {"location": "https://example.invalid/elsewhere"}.get
        response.read.return_value = b""
        with patch.object(npm.client, "endpoint", return_value=21111), patch.object(npm.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            status, fields, _ = npm.exchange(None, "", req, IDS, STAMP)
            conn.assert_called_once_with("127.0.0.1", 21111, timeout=12)
            conn.return_value.request.assert_called_once()
            args = conn.return_value.request.call_args.args
            self.assertEqual(args[3], {"Accept": "*/*", "If-Modified-Since": STAMP})
            self.assertEqual((status, npm.unexpected(fields)), (302, ["location"]))
            conn.return_value.close.assert_called_once()

    def test_alternate_state_uses_other_scope_and_waits_only_for_new_packages(self):
        req = select("publish", "new")
        blob = npm.archive(npm.HIGH)
        media = {"content-type": "application/json"}
        checks = [(200, media, ledger.encode(req["tags"])), (200, media, ledger.encode(catalog(req))),
                  (200, headers(len(blob)), blob)]
        changed = [(200, media, ledger.encode(dict(req["tags"], latest=npm.LOW))), *checks[1:]]
        with patch.object(npm, "exchange", side_effect=changed+checks) as send, patch("time.sleep") as sleep:
            self.assertTrue(npm.alternate(req, Mock(base=BASE), "", IDS, True))
            self.assertEqual(send.call_count, 6)
            sleep.assert_called_once()
            first = [call.args[2] for call in send.call_args_list[:3]]
            self.assertEqual([(r["scope"], r["name"]) for r in first],
                             [("group", "tags"), ("group", "metadata"), ("project", "tarball")])
            self.assertTrue(all(r["role"] == "reporter" for r in first))
        with patch.object(npm, "exchange", side_effect=changed):
            self.assertFalse(npm.alternate(req, Mock(base=BASE), "", IDS, False))

    def test_only_one_changed_200_survives_rollup(self):
        req = select("tags", "resolved", "reporter", "group")
        data = capture()
        i = list(npm.requests(True)).index(req)
        ok, shape, exact = valid(req, dict(npm.FINAL, latest=npm.MIDDLE))
        data["reloaded"][i] = npm.project(req, 200, True, [], ok, shape, exact, None)
        data["outcome"] = "difference"
        with self.assertRaises(ValueError):
            replay(data)
        data["unchanged"] = False
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {
            req["id"]: {"reloaded": {"t02.npm.group.tags.reporter": ["reloaded.resolved"]}}})
        data["reloaded"][i]["differences"] = []
        with self.assertRaises(ValueError):
            replay(data)

    def test_alternate_and_wire_fields_cannot_be_omitted(self):
        with self.assertRaises(ValueError):
            npm.project(select("metadata", "resolved"), 200, True, [], True, True, None, None)
        with self.assertRaises(ValueError):
            npm.project(select("publish", "new"), 200, True, [], True, True, None, None)
        row = npm.project(select("set", "move", "maintainer"), 204, True, [], True, None, None, False)
        self.assertEqual(row["differences"], ["alternate"])

    def test_reject_incomplete_or_unpinned_replays(self):
        self.assertEqual(npm.digest(), binding.NPM)
        with patch.object(rest, "git_blob", return_value=b"changed CE resource"):
            with self.assertRaises(ValueError):
                npm.check_ce(None)
        data = capture()
        with patch.object(npm, "payload", return_value={}):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(capture(), write_scope=True)
        for phase in ("initial", "reloaded"):
            data = capture()
            data[phase].pop()
            with self.assertRaises(ValueError):
                replay(data)
