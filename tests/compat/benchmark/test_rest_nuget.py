"""Offline controls for NuGet feeds, publication, identity and replay."""

import base64
import io
import zipfile
from unittest import TestCase
from unittest.mock import Mock, patch
from xml.etree import ElementTree

import ledger
import rest
import rest_nuget as feed
import rest_nuget_groups as groups
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:21111"
IDS = dict(project=47, group=17)
ROOT = BASE + "/api/v4/projects/47/packages/nuget"
GROUP = BASE + "/api/v4/groups/17/-/packages/nuget"
STAMP = "2026-01-02T03:04:05Z"
DATE = "Fri, 02 Jan 2026 03:04:05 GMT"


def select(name, step, role="reporter"):
    return next(req for req in feed.requests(False)
                if (req["name"], req["role"], req["step"]) == (name, role, step))


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=feed.digest(),
                routes=list(feed.ROUTES), mode=feed.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in feed.requests(phase == "reloaded"):
            status = req["expected"]
            rows.append(feed.project(req, status, True, [], True, True if status in (200, 201) else None, True,
                                     None if req["id"].startswith("GET ") else True,
                                     True if req.get("conditional") else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, nuget_scope=True, **options)


def headers(data):
    return {"content-length": str(len(data)), "accept-ranges": "bytes", "last-modified": DATE,
            "content-type": "application/octet-stream"}


class Nuget(TestCase):
    def test_schedule(self):
        plan, restart = list(feed.requests(False)), list(feed.requests(True))
        self.assertEqual((len(feed.ROUTES), len(plan), len(restart)), (15, 128, 100))
        self.assertEqual(set(feed.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        for req in plan:
            method, path = feed.target(req, IDS)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
            self.assertNotIn("*", path)
            self.assertEqual(method == "GET", req in restart)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (90, 228))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 228 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_bind_each_role_and_only_project_routes(self):
        cases, _ = replay(capture())
        for route, slug in feed.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W08", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            selected = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            update = binding.bind(row, selected, route)
            self.assertEqual(update["roles"], sorted(feed.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row, selected[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W05"), selected, route)
            with self.assertRaises(ValueError):
                binding.bind(row | update, selected, route)
        for route in groups.ROUTES:
            with self.assertRaises(ValueError):
                binding.bind({}, [], route)

    def test_odata_and_download_targets(self):
        paths = {"entry": "Packages(Id='Atlas.Tools',Version='1.2')",
                 "find": "FindPackagesById()?id=%27Atlas.Tools%27",
                 "filter": "Packages()?%24filter=%28tolower%28Id%29+eq+%27atlas.tools%27%29"}
        for name, suffix in paths.items():
            self.assertEqual(feed.target(select(name, "discover"), IDS),
                             ("GET", "/api/v4/projects/47/packages/nuget/v2/" + suffix))
        self.assertEqual(feed.target(select("file", "modern"), IDS),
                         ("GET", "/api/v4/projects/47/packages/nuget/download/atlas.tools/1.2.0/atlas.tools.1.2.0.nupkg"))
        self.assertEqual(feed.target(select("file", "symbols.1.2"), IDS)[1].split("/")[-1], "atlas.tools.1.2.snupkg")
        self.assertEqual(feed.target(select("version", "visible"), IDS)[1],
                         "/api/v4/projects/47/packages/nuget/metadata/atlas.tools/1.2.json")

    def test_private_transport_and_public_discovery(self):
        response = Mock(status=302, length=0)
        response.getheader.side_effect = {"location": "/elsewhere"}.get
        response.read.return_value = b""
        with patch.object(feed.client, "endpoint", return_value=21111), patch.object(feed.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            for req in (select("push", "new", "owner"), select("push", "new", "developer"),
                        select("index", "discover", "anonymous")):
                token = "" if req["role"] == "anonymous" else "example"
                status, fields, _ = feed.exchange(None, token, req, IDS)
                self.assertEqual((status, feed.npm.unexpected(fields)), (302, ["location"]))
                method, path, data, sent = conn.return_value.request.call_args.args
                self.assertEqual((method, path), feed.target(req, IDS))
                self.assertEqual(data, feed.multipart(req) if method == "PUT" else None)
                self.assertEqual(sent.get("X-NuGet-ApiKey"), token if req["role"] == "owner" else None)
                if req["role"] == "developer":
                    self.assertEqual(base64.b64decode(sent["Authorization"].removeprefix("Basic ")),
                                     b"labdeveloper:example")
                else:
                    self.assertNotIn("Authorization", sent)
            self.assertEqual(conn.return_value.request.call_count, 3)
            self.assertEqual(conn.return_value.close.call_count, 3)
            response.length = 5
            with self.assertRaises(ValueError):
                feed.exchange(None, "", select("index", "discover", "anonymous"), IDS)

    def test_conditional_header_stays_on_its_planned_download(self):
        response = Mock(status=304, length=0)
        response.read.return_value = b""
        response.getheader.return_value = None
        with patch.object(feed.client, "endpoint", return_value=21111), patch.object(feed.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            req = select("file", "visible")
            self.assertTrue(feed.cached(req, None, "example", IDS, DATE))
            method, path, payload, fields = conn.return_value.request.call_args.args
            self.assertEqual((method, path), feed.target(req, IDS))
            self.assertIsNone(payload)
            self.assertEqual(fields["If-Modified-Since"], DATE)
            with self.assertRaises(ValueError):
                feed.exchange(None, "example", select("file", "range"), IDS, modified=DATE)
            self.assertEqual(conn.return_value.request.call_count, 1)

    def test_multipart_manifest_and_symbol_payloads(self):
        for req in feed.writes():
            if req["name"] not in feed.UPLOADS:
                continue
            header, payload = feed.multipart(req).split(b"\r\n\r\n", 1)
            symbol = req["name"] == "symbols"
            name, version = req["package"], req["version"]
            self.assertIn(f'name="package"; filename="{feed.filename(name, version, symbol)}"'.encode(), header)
            blob = feed.archive(name, version, symbol, req.get("variant", ""))
            self.assertEqual(payload, blob + b"\r\n--" + feed.BOUNDARY.encode() + b"--\r\n")
            with zipfile.ZipFile(io.BytesIO(blob)) as package:
                self.assertIsNone(package.testzip())
                meta = ElementTree.fromstring(package.read(name + ".nuspec")).find("{*}metadata")
                self.assertEqual(meta.findtext("{*}version"), version)
                self.assertEqual(meta.findtext("{*}id"), name)
                self.assertEqual(meta.findtext("{*}description"), feed.description(name, version))
                self.assertEqual(meta.find(".//{*}dependency").attrib, {"id": "Local.Lib", "version": "[2.0,3.0)"})
                self.assertEqual(any(p.endswith(".pdb") for p in package.namelist()), symbol)

    def test_group_discovery_and_project_metadata(self):
        group = list(feed.reads(group=True))
        self.assertEqual((len(group), len(groups.ROUTES)), (50, 6))
        self.assertFalse(feed.ROUTES.keys() & groups.ROUTES.keys())
        self.assertNotEqual(groups.digest(), feed.digest())
        self.assertEqual({r["id"] for r in group}, groups.ROUTES.keys())
        self.assertTrue(all(feed.target(req, IDS)[1].startswith("/api/v4/groups/17/-/packages/nuget/") for req in group))
        req = next(r for r in group if r["name"] == "index")
        data = feed.service(GROUP, True)
        self.assertEqual(len(data["resources"]), 6)
        self.assertTrue(feed.json_body(req, data, ROOT, GROUP, {}))
        self.assertFalse(feed.json_body(req, feed.service(ROOT, True), ROOT, GROUP, {}))
        self.assertFalse(feed.json_body(req, feed.service(GROUP, False), ROOT, GROUP, {}))
        version = next(r for r in group if r["name"] == "version")
        self.assertTrue(feed.json_body(version, feed.registration(ROOT, feed.NAME, feed.SHORT, STAMP), ROOT, GROUP, {}))
        self.assertFalse(feed.json_body(version, feed.registration(GROUP, feed.NAME, feed.SHORT, STAMP), ROOT, GROUP, {}))

    def test_group_reads_only_after_population(self):
        handles = {}
        args = (None, dict.fromkeys(feed.ROLES), None, None)
        with patch.object(feed, "observe", return_value=True), patch.object(feed, "alternate", return_value=False):
            with self.assertRaises(ValueError):
                groups.read(*args, handles={}, ids=IDS)
        with patch.object(feed, "observe", return_value=True) as verify, patch.object(feed, "alternate", return_value=True), \
                patch.object(feed, "run") as send:
            for _ in range(2):
                groups.read(*args, handles=handles, ids=IDS)
            self.assertEqual([call.args[0] for call in verify.call_args_list],
                             [w for w in feed.writes() if w["expected"] < 400])
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[0], list(feed.reads(group=True)))

    def test_prerelease_filter_before_pagination(self):
        pages = [select("query", f"page.{i}") for i in range(3)]
        names = []
        for req in pages:
            data = feed.query(req, ROOT)
            self.assertEqual(data["totalHits"], 2)
            names.extend(row["id"] for row in data["data"])
            self.assertFalse(feed.json_body(req, dict(data, totalHits=3), ROOT, GROUP, {}))
        self.assertEqual(names, ["Atlas.Tools", "Beacon.Dev"])
        atlas = feed.query(pages[0], ROOT)["data"][0]
        self.assertEqual(atlas["version"], "1.10.0")
        self.assertEqual([r["version"] for r in atlas["versions"]], ["1.10.0", "1.2"])
        full = feed.query(select("query", "visible"), ROOT)
        self.assertEqual(full["data"][0]["id"], feed.PREVIEW)
        mixed = select("query", "mixed")
        data = feed.query(mixed, ROOT)
        data["data"][0]["versions"].reverse()
        self.assertFalse(feed.json_body(mixed, data, ROOT, GROUP, {}))

    def test_schema_types_references_and_duplicate_keys(self):
        rule = dict(type="object", required=["items", "count"],
                    properties=dict(items={"type": "array", "items": {"$ref": "./dependency_group.json"}},
                                    count={"type": "integer"}))
        schemas = dict(dependency_group={"type": "object", "required": ["@type"],
                                         "properties": {"@type": {"const": "PackageDependencyGroup"}}})
        data = {"items": [{"@type": "PackageDependencyGroup"}], "count": 1}
        self.assertTrue(feed.conforms(data, rule, schemas))
        for row in (dict(data, items=None), dict(data, items=[{}]), dict(data, count=True), dict(data, count=1.0)):
            self.assertFalse(feed.conforms(row, rule, schemas))
        self.assertFalse(feed.conforms(1, {"const": True}, {}))
        with self.assertRaises(ValueError):
            feed.conforms({}, {"$ref": "other.json"}, schemas)
        req = select("query", "empty")
        schema = {"search": {"type": "object", "properties": {}}}
        self.assertEqual(feed.valid(req, {}, b'{"data":[],"totalHits":1,"totalHits":0}', IDS, BASE, schema, {}),
                         (False, False))

    def test_version_registration_identity_and_original_date(self):
        modern = select("version", "modern")
        data = feed.registration(ROOT, feed.NAME, feed.SHORT, STAMP)
        stamps = {}
        self.assertTrue(feed.json_body(modern, data, ROOT, GROUP, stamps))
        for stamp in ("2026-02-31T00:00:00Z", "2026-01-02T03:04:06Z", None):
            changed = feed.registration(ROOT, feed.NAME, feed.SHORT, stamp)
            self.assertFalse(feed.json_body(modern, changed, ROOT, GROUP, stamps))
        row = data["catalogEntry"]
        self.assertIn("/1.2/atlas.tools.1.2.nupkg", data["packageContent"])
        row["dependencyGroups"][0]["dependencies"][0]["range"] = "[1.0,2.0)"
        self.assertFalse(feed.json_body(modern, data, ROOT, GROUP, stamps))

    def test_lexical_download_list_and_semantic_registration_bounds(self):
        versions = select("versions", "visible")
        self.assertTrue(feed.json_body(versions, dict(versions=["1.10.0", "1.2", "2.0.0-beta.2"]), ROOT, GROUP, {}))
        items = [feed.registration(ROOT, feed.NAME, v, STAMP) for v in feed.ACTIVE]
        page = {"@id": items[0]["@id"], "lower": feed.SHORT, "upper": feed.BETA, "count": 3, "items": items}
        row = {"items": [page], "count": 1}
        req = select("registry", "visible")
        self.assertTrue(feed.json_body(req, row, ROOT, GROUP, {}))
        items.reverse()
        self.assertFalse(feed.json_body(req, row, ROOT, GROUP, {}))
        items.reverse()
        page["lower"] = feed.HIGH
        self.assertFalse(feed.json_body(req, row, ROOT, GROUP, {}))

    def test_odata_structure_and_exact_leaf_values(self):
        req = select("entry", "discover")
        expected = feed.document(req, ROOT)
        reformatted = expected.replace("xmlns:d=", "xmlns:x=").replace("d:Version", "x:Version")
        self.assertEqual(feed.xml_body(reformatted.encode(), expected), (True, True))
        self.assertEqual(feed.xml_body(expected.replace("1.2", "1.3").encode(), expected), (False, True))
        self.assertEqual(feed.xml_body(b"<a><b><c/></b></a>", "<a><b/><c/></a>"), (False, False))
        self.assertEqual(feed.xml_body(b"<a> value </a>", "<a>value</a>"), (False, True))
        self.assertEqual(feed.xml_body(b"<!DOCTYPE a><a/>", "<a/>"), (False, False))
        self.assertEqual(feed.xml_body(b"<a/>", "<a href='other'/>"), (False, False))

    def test_binary_ranges_symbol_and_replacement(self):
        req = select("file", "release." + feed.HIGH)
        old = feed.archive(feed.NAME, feed.HIGH)
        new = feed.archive(feed.NAME, feed.HIGH, variant="updated")
        self.assertEqual(feed.file_body(req, headers(new), new), (True, True))
        self.assertEqual(feed.file_body(req, headers(old), old), (False, False))
        self.assertEqual(feed.file_body(req, headers(new), new[::-1]), (False, True))
        req = select("file", "symbols.1.2")
        raw = feed.archive(feed.NAME, feed.SHORT)
        self.assertFalse(feed.file_body(req, headers(raw), raw)[0])
        req = select("file", "range")
        chunk = raw[-19:]
        fields = headers(chunk) | {"content-range": f"bytes {len(raw)-19}-{len(raw)-1}/{len(raw)}"}
        self.assertEqual(feed.file_body(req, fields, chunk), (True, None))
        self.assertFalse(feed.file_body(req, fields, chunk[::-1])[0])
        fields["content-range"] = "bytes 1-19/22"
        self.assertFalse(feed.file_body(req, fields, chunk)[0])

    def test_conditional_read_uses_only_verified_timestamp(self):
        req = select("file", "visible")
        with patch.object(feed, "exchange", return_value=(304, {}, b"")) as send:
            self.assertFalse(feed.cached(req, None, "", IDS, "invalid"))
            send.assert_not_called()
            self.assertTrue(feed.cached(req, None, "", IDS, DATE))
            self.assertEqual(send.call_args.kwargs["modified"], DATE)
            send.return_value = (304, {"last-modified": DATE.replace("2026", "2025")}, b"")
            self.assertFalse(feed.cached(req, None, "", IDS, DATE))
            send.return_value = (304, {}, b"bytes")
            self.assertFalse(feed.cached(req, None, "", IDS, DATE))
            send.return_value = (200, {}, b"")
            self.assertFalse(feed.cached(req, None, "", IDS, DATE))

    def test_error_envelopes_and_denial_challenge(self):
        anonymous = select("file", "hidden", "anonymous")
        fields = {"www-authenticate": 'Basic realm="GitLab Packages Registry"'}
        self.assertTrue(feed.protocol(anonymous, fields))
        self.assertFalse(feed.protocol(anonymous, {}))
        self.assertFalse(feed.protocol(select("file", "hidden", "outsider"), fields))
        self.assertEqual(feed.valid(anonymous, {}, b'{"message":"401 Unauthorized"}', IDS, BASE, {}, {}), (True, None))
        self.assertEqual(feed.valid(anonymous, {}, b'{"message":"403 Forbidden"}', IDS, BASE, {}, {}), (False, None))
        self.assertTrue(feed.media_ok(anonymous, {"content-type": "application/json; charset=utf-8"}))
        self.assertFalse(feed.media_ok(anonymous, {"content-type": "application/octet-stream"}))

    def test_v2_nonces_may_change_only_with_valid_policy(self):
        req = select("v2", "discover")
        raw = feed.document(req, ROOT).encode()

        def response(byte):
            return 200, {"content-type": "application/xml", "content-security-policy":
                         "nonce-" + base64.b64encode(byte * 16).decode()}, raw

        snapshots = []
        self.assertFalse(feed.protocol(req, {"content-security-policy": "nonce-" + ("B" * 22) + "=="}))
        with patch.object(feed, "exchange", side_effect=[response(b"a"), response(b"b"), response(b"")]):
            for _ in range(3):
                rows, state = feed.run([req], Mock(base=BASE), {"reporter": ""}, IDS, dict(schemas={}, stamps={}), 1)
                snapshots.append(state)
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertNotEqual(snapshots[0], snapshots[2])
        self.assertEqual(rows[0]["differences"], ["protocol"])

    def test_symbol_write_checks_real_package_and_symbols(self):
        req = select("symbols", "attach", "developer")
        with patch.object(feed, "observe", side_effect=[True, True, False, True, True, True]) as observe, \
                patch("time.sleep") as sleep:
            self.assertTrue(feed.alternate(req, None, "", IDS, {}))
            self.assertEqual([call.args[0]["name"] for call in observe.call_args_list],
                             ["version", "file", "file"] * 2)
            self.assertTrue(observe.call_args.args[0]["symbols"])
            self.assertEqual(sleep.call_count, 1)
        denied = select("symbols", "denied")
        with patch.object(feed, "observe", side_effect=[True, True, False]) as observe:
            self.assertFalse(feed.alternate(denied, None, "", IDS, {}))
            self.assertEqual(observe.call_count, 3)

    def test_readback_missing_after_deletion_and_retry(self):
        for step in ("delete", "retry"):
            req = select("remove", step, "maintainer")
            with patch.object(feed, "observe", side_effect=[True, False]) as check:
                self.assertFalse(feed.alternate(req, None, "", IDS, {}))
                self.assertEqual([call.args[0]["expected"] for call in check.call_args_list], [404, 404])
                self.assertTrue(all(call.args[0]["version"] == feed.SPARE for call in check.call_args_list))

    def test_changed_200_survives_replay_in_one_role_and_phase(self):
        row = capture()
        req = select("file", "visible")
        index = list(feed.requests(True)).index(req)
        row["reloaded"][index] = feed.project(req, 200, True, [], False, True, True, None, False)
        with self.assertRaises(ValueError):
            replay(row)
        row.update(unchanged=False, outcome="difference")
        _, links = replay(row)
        self.assertEqual(binding.route_gaps(links), {req["id"]: {
            "reloaded": {"t02.nuget.file.reporter": ["reloaded.visible"]}}})
        self.assertEqual([r["differences"] for r in links if r["differences"]], [["body", "conditional"]])

    def test_replay_rejects_mixed_unpinned_or_inconsistent_comparisons(self):
        self.assertEqual(feed.digest(), binding.NUGET)
        with patch.object(feed.rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                feed.check_ce(None)
        with self.assertRaises(ValueError):
            replay(capture(), npm_scope=True)
        with patch.object(feed, "multipart", return_value=b"different"):
            with self.assertRaises(ValueError):
                replay(capture())
        req = select("push", "new", "owner")
        for shape, other in ((None, True), (True, None), (False, True)):
            with self.assertRaises(ValueError):
                feed.project(req, 201, True, [], True, shape, True, other, None)
        with self.assertRaises(ValueError):
            feed.project(select("file", "visible"), 200, True, [], True, True, True, None, None)
