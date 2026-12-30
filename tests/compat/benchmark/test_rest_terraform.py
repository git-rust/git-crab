"""Offline controls for Terraform module routing, identity, retrieval and replay."""

import base64
import io
import tarfile
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_tag_bindings as binding
import rest_terraform as feed

BASE = "http://127.0.0.1:21111"
IDS = dict(project=47, group=17)
ROOT = "/api/v4/packages/terraform/modules/v1/t02-terraform/quartz/local"
PROJECT = "/api/v4/projects/t02-terraform%2Fsample/packages/terraform/modules/quartz/local"
DATE = "Fri, 02 Jan 2026 03:04:05 GMT"


def select(name, step, role="reporter"):
    return next(r for r in feed.requests(False) if (r["name"], r["step"], r["role"]) == (name, step, role))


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
                                     True if req["name"] == "publish" else None,
                                     True if req["name"] in feed.METADATA and status == 200 else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, terraform_scope=True, **options)


def headers(body):
    return {"content-length": str(len(body)), "accept-ranges": "bytes", "last-modified": DATE,
            "content-type": "application/octet-stream"}


def locator(value):
    return {"x-terraform-get": ROOT + "/1.10.0/file?token=" + value + "&archive=tgz"}


def connection(status, fields, body):
    conn = Mock()
    response = conn.getresponse.return_value
    response.status, response.length = status, 0
    response.getheader.side_effect = fields.get
    response.read.return_value = body
    return conn


class Terraform(TestCase):
    def test_schedule_and_legs(self):
        plan, restart = list(feed.requests(False)), list(feed.requests(True))
        self.assertEqual((len(feed.ROUTES), len(plan), len(restart)), (9, 105, 95))
        self.assertEqual(set(feed.ROUTES), {r["id"] for r in plan if r["expected"] < 400})
        self.assertEqual(plan[-len(restart):], restart)
        for req in plan:
            method, path = feed.target(req, IDS)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
            self.assertNotIn("*", path)
            self.assertNotIn("token", path)
            self.assertEqual(method == "GET", req in restart)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (53, 200))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 200 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_required_route_roles(self):
        cases, _ = replay(capture())
        for route, slug in feed.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W08", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            selected = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            update = binding.bind(row, selected, route)
            roles = (*feed.MEMBERS, "anonymous") if slug == "terraform.file" else feed.ROLES
            self.assertEqual(update["roles"], sorted(roles))
            with self.assertRaises(ValueError):
                binding.bind(row, selected[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W09"), selected, route)
            with self.assertRaises(ValueError):
                binding.bind(row | update, selected, route)
        self.assertNotIn(feed.OPERATIONS["publish"] + "/authorize", feed.ROUTES)

    def test_targets(self):
        self.assertEqual(feed.target(select("exact", "discover"), IDS),
                         ("GET", PROJECT + "/1.10.0?terraform-get=1"))
        self.assertEqual(feed.target(select("project", "archive"), IDS), ("GET", PROJECT + "?archive=tgz"))
        self.assertEqual(feed.target(select("publish", "new", "owner"), IDS),
                         ("PUT", "/api/v4/projects/47/packages/terraform/modules/quartz/local/1.2.0/file"))
        self.assertEqual(feed.target(select("versions", "visible"), IDS), ("GET", ROOT + "/versions"))
        self.assertEqual(feed.target(select("detail", "provider"), IDS),
                         ("GET", ROOT.replace("local", "other") + "/1.10.0"))
        self.assertEqual(feed.target(select("download", "module"), IDS),
                         ("GET", ROOT.replace("quartz", "basalt") + "/1.10.0/download"))

    def test_synthetic_payloads_and_duplicate(self):
        writes = list(feed.writes())
        files = [feed.payload(w) for w in writes]
        self.assertEqual(len(set(files[:5])), 5)
        self.assertEqual(files[1], files[5])
        self.assertNotEqual(files[1], files[6])
        for req, body in zip(writes, files, strict=True):
            with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as package:
                self.assertEqual(package.getnames(), ["main.tf"])
                self.assertEqual(package.getmember("main.tf").mtime, 0)
                self.assertIn(f"{req['module']}/{req['system']}/{req['version']}".encode(),
                              package.extractfile("main.tf").read())

    def test_project_text_order_and_namespace_semver(self):
        self.assertEqual(max(feed.CREATED), "1.3.0")
        req = select("project", "direct")
        middle = feed.payload(select("exact", "middle"))
        high = feed.payload(select("exact", "direct"))
        self.assertEqual(feed.valid(req, headers(middle), middle, BASE, {}), (True, True, None))
        self.assertFalse(feed.valid(req, headers(high), high, BASE, {})[0])
        req = select("redirect", "latest")
        self.assertTrue(feed.protocol(req, IDS, BASE, {"location": ROOT + "/1.10.0/download"}))
        for location in (ROOT + "/1.3.0/download", ROOT + "/1.10.0/file", BASE + ROOT + "/1.10.0/download"):
            self.assertFalse(feed.protocol(req, IDS, BASE, {"location": location}))
        self.assertFalse(feed.protocol(req, IDS, BASE, {}))

    def test_ranges_and_file_identity(self):
        for endpoint in ("file", "exact"):
            req = select(endpoint, "range")
            data = feed.payload(req)
            body = data[-19:]
            fields = headers(body)
            fields["content-range"] = f"bytes {len(data)-19}-{len(data)-1}/{len(data)}"
            self.assertEqual(feed.valid(req, fields, body, BASE, {}), (True, None, None))
            self.assertFalse(feed.valid(req, fields, data[:19], BASE, {})[0])
            for key in ("last-modified", "content-length", "content-range", "accept-ranges", "x-checksum-sha256"):
                self.assertFalse(feed.valid(req, fields | {key: "wrong"}, body, BASE, {})[0])
            req = select(endpoint, "provider")
            self.assertFalse(feed.valid(req, headers(data), data, BASE, {})[0])
            self.assertFalse(feed.media_ok(req, {"content-type": "application/json"}))
            self.assertTrue(feed.media_ok(req, headers(data)))

    def test_versions_and_provider_membership(self):
        # A permissive shape isolates semantic comparisons from the schema checks.
        rule = dict(type="object", properties={}, required=[])
        schemas = {"versions": rule, "modules": {"type": "array", "items": rule}}
        req = select("versions", "visible")
        entries = [dict(version=v, submodules=[], root=dict(dependencies=[],
                        providers=[dict(name="local", version="")])) for v in ("1.2.0", "1.10.0", "1.3.0")]

        def compare(versions, *, source=BASE + "/t02-terraform/sample"):
            row = {"modules": [{"source": source, "versions": versions}]}
            return feed.valid(req, {}, ledger.encode(row), BASE, schemas)

        self.assertEqual(compare(entries), (True, True, True))
        for changed in (entries[::-1], entries[:2], entries + entries[:1], [entries[0]] * 3,
                        [dict(entries[0], root={"dependencies": [], "providers": []}), *entries[1:]]):
            self.assertEqual(compare(changed), (True, True, False))
        self.assertEqual(compare(entries, source=BASE + "/other"), (False, True, True))
        empty = select("versions", "empty")
        self.assertEqual(feed.valid(empty, {}, b'{"modules":[{"versions":[]}]}', BASE, schemas), (True, True, True))
        self.assertFalse(feed.valid(empty, {}, b'{"modules":[]}', BASE, schemas)[0])

    def test_detail_requires_exact_singleton(self):
        req = select("detail", "low")
        schemas = {"single_version": dict(type="object", properties={}, required=["versions"])}
        row = dict(name="quartz/local", provider="local", providers=["local"], root={"dependencies": []},
                   source=BASE + "/t02-terraform/sample", submodules=[], version="1.2.0", versions=["1.2.0"])

        def compare(value):
            return feed.valid(req, {}, ledger.encode(value), BASE, schemas)

        self.assertEqual(compare(row), (True, True, True))
        self.assertEqual(compare(dict(row, versions=list(feed.CREATED))), (True, True, False))
        for change in (dict(provider="other"), dict(version="1.10.0"), dict(providers=[]), dict(extra=1)):
            self.assertEqual(compare(row | change), (False, True, True))
        self.assertEqual(feed.valid(req, {}, b'{"version":"a","version":"b"}', BASE, schemas), (False, False, False))

    def test_schema_refs_required_arrays_and_empty_members(self):
        empty = {"type": "array", "maxItems": 0}
        version = dict(type="object", required=["submodules", "version"],
                       properties={"submodules": empty, "version": {"type": "string"}})
        schemas = dict(version=version, module=dict(type="object", required=["versions"],
                       properties={"versions": dict(minItems=0, items={"$ref": "./version.json"})}))
        rule = dict(items={"$ref": "./module.json"})
        value = dict(submodules=[], version="1.2.0")
        self.assertTrue(feed.conforms([dict(versions=[value])], rule, schemas))
        for versions in (None, {}, [dict(value, version=2)], [dict(value, submodules=[{}])], [{}]):
            self.assertFalse(feed.conforms([dict(versions=versions)], rule, schemas))
        with self.assertRaises(ValueError):
            feed.conforms({}, {"$ref": "../module.json"}, schemas)

    def test_challenge_and_structured_errors(self):
        fields = {"www-authenticate": 'Basic realm="GitLab Packages Registry"'}
        req = select("file", "missing-grant", "anonymous")
        self.assertTrue(feed.protocol(req, IDS, BASE, fields))
        self.assertFalse(feed.protocol(req, IDS, BASE, {}))
        self.assertFalse(feed.protocol(req, IDS, BASE, fields | locator("x" * 24)))
        self.assertTrue(feed.valid(req, {}, b'{"message":"401 Unauthorized"}', BASE, {})[0])
        self.assertFalse(feed.valid(req, {}, b'{"message":"401 Unauthorized","other":1}', BASE, {})[0])
        for req in (select("publish", "replace", "maintainer"), select("download", "absent"),
                    select("project", "invalid"), select("detail", "denied", "outsider")):
            self.assertTrue(feed.valid(req, {}, ledger.encode(req["error"]), BASE, {})[0])
            self.assertFalse(feed.valid(req, {}, b'{"message":"Not Found"}', BASE, {})[0])

    def test_project_absolute_discovery_replaces_the_query(self):
        req = select("exact", "discover")
        expected = BASE + PROJECT + "/1.10.0?archive=tgz"
        self.assertTrue(feed.protocol(req, IDS, BASE, {"x-terraform-get": expected}))
        for bad in (expected + "&terraform-get=1", expected.replace("1.10.0", "1.2.0"),
                    expected.replace(BASE, ""), expected + "#fragment"):
            self.assertFalse(feed.protocol(req, IDS, BASE, {"x-terraform-get": bad}))
        self.assertFalse(feed.valid(req, {}, b" ", BASE, {})[0])
        self.assertFalse(feed.media_ok(req, {"content-type": "application/json"}))

    def test_locator_scope_and_opaque_value(self):
        req = select("download", "locate")
        fields = locator("x" * 24)
        path = fields["x-terraform-get"]
        self.assertTrue(feed.protocol(req, IDS, BASE, fields))
        for bad in (BASE + path, "//other" + path, path.replace("quartz", "basalt"),
                    path.replace("1.10.0", "1.2.0"), path.replace("/local/", "/other/"),
                    path.replace("x" * 24, ""), path.replace("x" * 24, "x" * 2049), path + "#other",
                    path.replace("tgz", "zip"), path + "&token=other", path + ", " + path):
            self.assertFalse(feed.protocol(req, IDS, BASE, {"x-terraform-get": bad}))
        self.assertFalse(feed.protocol(req, IDS, BASE, fields | {"location": path}))
        self.assertFalse(feed.protocol(select("detail", "visible"), IDS, BASE, fields))

    def test_grant_scoped_to_one_verified_file_request(self):
        origin = Mock(base=BASE)
        query = "sample" * 6
        grant = connection(204, locator(query), b"")
        body = feed.payload(select("file", "archive"))
        archive = connection(200, headers(body), body)
        with patch.object(feed.client, "endpoint", return_value=21111) as endpoint, \
                patch.object(feed.http.client, "HTTPConnection", side_effect=[grant, archive]) as factory:
            result = feed.exchange(origin, "fixture", select("file", "archive"), IDS)
        self.assertEqual(result, (200, headers(body), body))
        self.assertEqual(endpoint.call_count, 2)
        self.assertEqual([call.args for call in factory.call_args_list], [("127.0.0.1", 21111)] * 2)
        grant.request.assert_called_once_with("GET", ROOT + "/1.10.0/download", None,
                                              {"Accept": "*/*", "Authorization": "Bearer fixture"})
        archive.request.assert_called_once_with("GET", locator(query)["x-terraform-get"], None, {"Accept": "*/*"})
        grant.close.assert_called_once()
        archive.close.assert_called_once()

    def test_no_file_request_on_wrong_locator_or_redirect(self):
        origin = Mock(base=BASE)
        good = locator("x" * 24)
        for code, fields, raw in ((302, good, b""), (204, {}, b""), (204, good, b"unexpected"),
                                  (204, {"x-terraform-get": BASE + good["x-terraform-get"]}, b"")):
            with patch.object(feed.client, "endpoint", return_value=21111), \
                    patch.object(feed.http.client, "HTTPConnection", return_value=connection(code, fields, raw)) as conn:
                with self.assertRaisesRegex(ValueError, "^missing private Terraform locator$"):
                    feed.exchange(origin, "fixture", select("file", "archive"), IDS)
                conn.assert_called_once()

    def test_reject_external_lease_before_connection(self):
        origin = Mock()
        origin.lease.base = "http://example.invalid:21111"
        with patch.object(feed.http.client, "HTTPConnection") as factory:
            with self.assertRaises(ValueError):
                feed.exchange(origin, "fixture", select("file", "archive"), IDS)
            factory.assert_not_called()

    def test_publication_and_project_auth(self):
        cases = [(select("publish", "new", "owner"), {"PRIVATE-TOKEN": "fixture",
                  "Content-Type": "application/octet-stream"}),
                 (select("exact", "direct"), {"Authorization": "Basic " + base64.b64encode(b"reporter:fixture").decode()}),
                 (select("versions", "visible"), {"Authorization": "Bearer fixture"}),
                 (select("file", "missing-grant", "anonymous"), {})]
        for req, auth in cases:
            conn = connection(req["expected"], {}, b"")
            with patch.object(feed.client, "endpoint", return_value=21111), \
                    patch.object(feed.http.client, "HTTPConnection", return_value=conn):
                feed.exchange(Mock(base=BASE), "" if req["role"] == "anonymous" else "fixture", req, IDS)
            method, path = feed.target(req, IDS)
            conn.request.assert_called_once_with(method, path, feed.payload(req) if method == "PUT" else None,
                                                 {"Accept": "*/*", **auth})

    def test_no_grant_in_replay_or_restart_snapshot(self):
        snapshots = []
        for value in ("x" * 24, "y" * 24):
            with patch.object(feed, "exchange", return_value=(204, locator(value), b"")):
                result = feed.observe(select("download", "locate"), Mock(base=BASE), {"reporter": "local"}, IDS, {})
            self.assertNotIn(value.encode(), ledger.encode(result))
            self.assertNotIn(b"token=", ledger.encode(result))
            snapshots.append(result)
        self.assertEqual(*snapshots)

    def test_rejected_overwrite_preserves_both_reader_views(self):
        req = select("publish", "replace", "maintainer")
        original = feed.payload(select("exact", "direct"))
        replacement = feed.payload(req)
        rejected = (403, {"content-type": "application/json"}, ledger.encode(req["error"]))
        credentials = {"maintainer": "writer", "reporter": "reader"}
        for first, second, allowed in ((original, original, True), (original, replacement, False),
                                       (replacement, original, False)):
            events = [rejected, (200, headers(first), first), (200, headers(second), second)]
            with patch.object(feed, "exchange", side_effect=events) as send:
                row, _ = feed.observe(req, Mock(base=BASE), credentials, IDS, {})
            self.assertEqual(row["alternate_ok"], allowed)
            self.assertEqual(row["differences"], [] if allowed else ["alternate"])
            self.assertEqual([(call.args[1], call.args[2]["name"]) for call in send.call_args_list],
                             [("writer", "publish"), ("reader", "exact"), ("reader", "file")])

    def test_denied_publish_requires_negative_reads(self):
        for role in ("anonymous", "outsider", "reporter"):
            req = select("publish", "denied", role)
            checks = feed.readbacks(req)
            self.assertEqual([c["name"] for c in checks], ["exact", "detail"])
            self.assertTrue(all(c["expected"] == 404 and c["version"] == feed.ABSENT and c["role"] == "reporter"
                                for c in checks))
            self.assertTrue(all(any(r["id"] == c["id"] and r["version"] == c["version"] and r["expected"] == 404
                                    for r in feed.requests(True)) for c in checks))
            uploaded = feed.payload(req)
            fields = {"content-type": "application/json"}
            if role == "anonymous":
                fields["www-authenticate"] = 'Basic realm="GitLab Packages Registry"'
            responses = [(req["expected"], fields, ledger.encode(req["error"])),
                         (200, headers(uploaded), uploaded),
                         (404, {"content-type": "application/json"}, b'{"message":"404 Not Found"}')]
            with patch.object(feed, "exchange", side_effect=responses) as send:
                row, _ = feed.observe(req, Mock(base=BASE), {role: "local", "reporter": "reader"}, IDS, {})
            self.assertEqual(send.call_count, 3)
            self.assertEqual(row["differences"], ["alternate"])

    def test_replay_retains_one_role_and_phase_difference(self):
        data = capture()
        req = select("versions", "visible")
        index = list(feed.requests(True)).index(req)
        data["reloaded"][index] = feed.project(req, 200, True, [], True, True, True, None, False)
        with self.assertRaises(ValueError):
            replay(data)
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {req["id"]: {
            "reloaded": {"t02.terraform.versions.reporter": ["reloaded.visible"]}}})
        self.assertEqual([r["differences"] for r in links if r["differences"]], [["versions"]])

    def test_reject_incomplete_or_inconsistent_projections(self):
        req = select("publish", "new", "developer")
        for schema, other in ((None, True), (True, None), (False, True)):
            with self.assertRaises(ValueError):
                feed.project(req, 201, True, [], True, schema, True, other, None)
        req = select("versions", "visible")
        for protocol, versions in ((None, True), (True, None), (True, 1)):
            with self.assertRaises(ValueError):
                feed.project(req, 200, True, [], True, True, protocol, None, versions)
        with self.assertRaises(ValueError):
            feed.project(select("redirect", "latest"), 302, True, ["location"], True, None, True, None, None)
        with self.assertRaises(ValueError):
            feed.project(select("download", "locate"), 204, True, [], True, None, True, True, None)

    def test_reject_unpinned_plan_and_mixed_capture(self):
        self.assertEqual(feed.digest(), binding.TERRAFORM)
        with patch.object(feed.rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                feed.check_ce(None)
        with self.assertRaises(ValueError):
            replay(capture(), nuget_scope=True)
        data = capture()
        with patch.object(feed, "payload", return_value=b"different"):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(dict(data, request_plan_sha256="0" * 64))
        data["initial"][0]["step"] = "missing"
        with self.assertRaises(ValueError):
            replay(data)
