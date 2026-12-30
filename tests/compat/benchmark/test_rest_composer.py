"""Offline controls for Composer publication, digest selection and replay."""

import base64
import io
import zipfile
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_composer as feed
import rest_tag_bindings as binding

IDS = dict(project=47, group=17)
BASE = "http://127.0.0.1:21111"
ROOT = "/api/v4/group/17/-/packages/composer"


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
            name, status = req["name"], req["expected"]
            post = True if name == "publish" else None
            rows.append(feed.project(req, status, True, [], True, True if status in (200, 201) else None, True,
                                     post, post,
                                     True if name in ("provider", "legacy", "archive") and status == 200 else None,
                                     True if name in ("metadata", "legacy") and status == 200 else None,
                                     True if name == "archive" and status == 200 else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, composer_scope=True, **options)


def versions(keys=("low", "high", "current"), source=feed.SSH):
    entries = {feed.VERSIONS[key]: feed.version(key, i, BASE, IDS, source) for i, key in enumerate(keys, 1)}
    return {"packages": {feed.package(keys[0]): entries}}


def archive(key, *, name=None, sha=None, changed=None, link=False):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as zipped:
        zipped.comment = (sha or feed.SHAS[key]).encode()
        for path, content in {"": b"", "src/": b"", **(changed or feed.files(key))}.items():
            member = zipfile.ZipInfo((name or feed.prefix(key)) + "/" + path)
            if link and path == "composer.json":
                member.external_attr = 0o120777 << 16
            zipped.writestr(member, content)
    return data.getvalue()


class Composer(TestCase):
    def test_schedule(self):
        plan, restart = list(feed.requests(False)), list(feed.requests(True))
        self.assertEqual((len(feed.ROUTES), len(plan), len(restart)), (6, 57, 46))
        self.assertEqual(set(feed.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        for req in plan:
            method, path, _ = feed.target(req, IDS, {})
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
            self.assertNotIn("*", path)
            self.assertNotIn("#", path)
            self.assertEqual(method == "GET", req in restart)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (36, 103))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 103 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_bind_six_roles_for_each_route(self):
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
        self.assertNotIn(feed.OPERATIONS["publish"] + "/authorize", feed.ROUTES)

    def test_publish_and_recheck_every_write(self):
        payloads = []
        for req in feed.writes():
            method, path, data = feed.target(req, IDS, {})
            self.assertEqual(method, "POST")
            self.assertIn(path, ("/api/v4/projects/47/packages/composer",
                                 "/api/v4/projects/t02-composer%2Fsample/packages/composer"))
            payloads.append(data)
            checks = feed.readbacks(req)
            self.assertEqual([r["name"] for r in checks],
                             ["metadata"] * (2 if req["count"] >= 3 else 1) + ["archive"])
            self.assertTrue(all(r["role"] == "reporter" for r in checks))
            self.assertEqual(checks[0]["count"], req["count"])
            self.assertEqual(checks[-1]["key"], req["key"])
            self.assertEqual(checks[-1]["expected"], 404 if req["key"] in ("denied", "invalid") else 200)
        self.assertEqual(payloads, ["tag=v1.2.0", "tag=1.10.0", "tag=v2.0.0", "branch=main", "branch=main",
                                    "tag=v9.9.9", "tag=v9.9.9", "tag=v9.9.9", "tag=v3.0.0",
                                    "branch=missing", "tag=missing"])
        self.assertEqual(len(set(feed.commit_refs().values())), 6)

    def test_v1_digest_chain_uses_raw_bytes_and_exact_role(self):
        hashes = {}
        rules = {name: {"type": "object"} for name in ("index", "provider", "package")}
        handles = {"schemas": rules}
        data = ledger.encode(versions())
        sha = ledger.digest(data)
        provider = ledger.encode({"providers": {feed.NAME: {"sha256": sha}, feed.OTHER: {"sha256": "1" * 64}}})
        digest = ledger.digest(provider)
        index = {"packages": [], "metadata-url": ROOT + "/p2/%package%.json",
                 "providers-url": ROOT + "/%package%$%hash%.json",
                 "provider-includes": {"p/%hash%.json": {"sha256": digest}}}
        self.assertTrue(feed.index_body(select("index", "v1", "owner"), index, IDS, hashes))
        for name, raw, path in (("provider", provider, ROOT + "/p/" + digest + ".json"),
                                ("legacy", data, ROOT + "/fixture/quartz%24" + sha + ".json")):
            req = select(name, "published", "owner")
            self.assertEqual(feed.target(req, IDS, hashes), ("GET", path, None))
            self.assertEqual(feed.valid(req, {}, raw, IDS, BASE, handles, hashes)[:3], (True, True, True))
            self.assertEqual(feed.valid(req, {}, raw + b" ", IDS, BASE, handles, hashes)[:3], (True, True, False))
            other = select(name, "published")
            self.assertFalse(feed.valid(other, {}, raw, IDS, BASE, handles, {})[2])

    def test_v1_follows_no_foreign_template_or_opaque_digest(self):
        req = select("index", "v1")
        for template, value in (("https://example.invalid/p/%hash%.json", "a" * 64),
                                ("p/%hash%.json", "A" * 64), ("p/%hash%.json", "a" * 63),
                                ("p/%hash%.json", ["a"]), ("p/%hash%.json", "../index")):
            hashes = {}
            row = {"provider-includes": {template: {"sha256": value}}}
            self.assertFalse(feed.index_body(req, row, IDS, hashes))
            self.assertEqual(hashes, {})
        with self.assertRaises(ValueError):
            feed.target(select("provider", "published"), IDS, {("reporter", "provider"): "../index"})
        self.assertFalse(feed.provider_body(req, {"providers": {feed.NAME: {"sha256": "1" * 64}}}, {}))

    def test_v2_has_no_provider_hints(self):
        req = select("index", "v2")
        row = {"packages": [], "metadata-url": ROOT + "/p2/%package%.json"}
        self.assertTrue(feed.index_body(req, row, IDS, {}))
        self.assertFalse(feed.index_body(req, row | {"provider-includes": {}}, IDS, {}))
        self.assertFalse(feed.index_body(req, row | {"metadata-url": ROOT}, IDS, {}))
        self.assertEqual(feed.target(select("metadata", "other"), IDS, {})[1],
                         "/api/v4/group/t02-composer/-/packages/composer/p2/fixture/ember.json")
        self.assertEqual(feed.target(select("legacy", "missing-digest", "developer"), IDS, {})[1],
                         ROOT + "/fixture/quartz.json")

    def test_metadata_requires_dist_commit_canonical_location_and_private_source(self):
        req, doc = select("metadata", "published"), versions()
        self.assertEqual(feed.versions_body(req, doc, BASE, IDS, {}), (True, True))
        local = versions(source=BASE + "/t02-composer/sample.git")
        self.assertEqual(feed.versions_body(req, local, BASE, IDS, {}), (True, False))
        for field, key, value in (("dist", "reference", feed.SHAS["low"]), ("source", "url", "git://example.invalid"),
                                  ("dist", "shasum", "1"), ("dist", "url", BASE + "/projects/47/sample.zip"),
                                  ("source", "type", "svn"), ("source", "reference", feed.SHAS["denied"])):
            bad = deepcopy(doc)
            bad["packages"][feed.NAME]["1.10.0"][field][key] = value
            self.assertFalse(feed.versions_body(req, bad, BASE, IDS, {})[0])

    def test_metadata_uid_binding_and_exact_version_set(self):
        req, doc, uids = select("legacy", "published"), versions(), {}
        self.assertEqual(feed.versions_body(req, doc, BASE, IDS, uids), (True, True))
        self.assertEqual(uids, {"low": 1, "high": 2, "current": 3})
        self.assertFalse(feed.versions_body(req, versions(("low", "current")), BASE, IDS, uids)[0])
        self.assertFalse(feed.versions_body(req, versions(("other",)), BASE, IDS, uids)[0])
        for field, value in (("uid", True), ("uid", 0), ("uid", 1), ("uid", 4), ("require", {}),
                             ("version", "main"), ("name", feed.OTHER), ("description", "")):
            bad = deepcopy(doc)
            bad["packages"][feed.NAME]["dev-main"][field] = value
            self.assertFalse(feed.versions_body(req, bad, BASE, IDS, uids)[0])
        self.assertTrue(feed.versions_body(req, doc, BASE, IDS, uids)[0])

    def test_schema_vocab_and_duplicate_keys(self):
        rule = {"type": "object", "required": ["x"], "additionalProperties": False,
                "propertyNames": {"pattern": "^x$"},
                "patternProperties": {"^x": {"type": "array", "items": {"type": "integer"}}}}
        self.assertTrue(feed.conforms({"x": [1, 2]}, rule))
        for bad in ({"x": [True]}, {"x": "x"}, {}, {"x": [], "xy": [1]}, {"xy": []}):
            self.assertFalse(feed.conforms(bad, rule))
        req = select("index", "v2")
        self.assertEqual(feed.valid(req, {}, b'{"packages":[],"packages":[]}', IDS, BASE,
                                    {"schemas": {"index_v2": rule}}, {})[:2], (False, False))

    def test_zip_tree_and_commit(self):
        for key in feed.PUBLISHED:
            self.assertEqual(feed.zip_body(key, archive(key)), (True, True))
            alternate = archive(key, name="package-" + feed.SHAS[key])
            self.assertEqual(feed.zip_body(key, alternate), (True, False))
            self.assertEqual(feed.zip_body(key, archive(key, sha=feed.SHAS["invalid"])), (False, False))
            for malformed in (archive(key)[:-1], archive(key) + b"x", b"x" + archive(key)):
                self.assertEqual(feed.zip_body(key, malformed), (False, False))

    def test_zip_rejects_path_drift_wrong_bytes_and_nonfiles(self):
        data = feed.files("high")
        bad_path = dict(data)
        bad_path["../identity.txt"] = bad_path.pop("src/identity.txt")
        for raw in (b"not a zip", archive("high", name="other"), archive("high", link=True),
                    archive("high", changed=bad_path), archive("high", changed=data | {"other": b"oops"}),
                    archive("high", changed=data | {"resource.bin": b"\0\xffHIGH"})):
            self.assertEqual(feed.zip_body("high", raw), (False, False))

    def test_zip_digest_and_headers(self):
        req, raw = select("archive", "published"), archive("high")
        fields = {"content-disposition": f'attachment; filename="{feed.prefix("high")}.zip"',
                  "content-type": "application/zip", "x-checksum-sha256": ledger.digest(raw),
                  "content-length": str(len(raw))}
        with patch.object(feed, "exchange", return_value=(200, fields, raw)):
            row, _ = feed.observe(req, Mock(base=BASE), {"reporter": ""}, IDS, {}, {})
            self.assertEqual(row["differences"], [])
            fields["content-disposition"] = "attachment"
            fields["x-checksum-sha256"] = "1" * 64
            row, _ = feed.observe(req, Mock(base=BASE), {"reporter": ""}, IDS, {}, {})
            self.assertEqual(row["differences"], ["protocol", "integrity"])

    def test_write_cannot_hide_stale_metadata_or_an_archive_failure(self):
        req = select("publish", "low", "owner")
        handles = {"schemas": {"package": {"type": "object"}}}
        fields = {"content-type": "application/json"}
        raw = archive("low")
        headers = {"content-type": "application/zip",
                   "content-disposition": f'attachment; filename="{feed.prefix("low")}.zip"'}
        for doc, data, match in ((versions(("low",)), raw, True), (versions(), raw, False),
                                 (versions(("low",)), archive("high"), False)):
            replies = [(201, fields, b'{"message":"201 Created"}'), (200, fields, ledger.encode(doc)),
                       (200, headers, data)]
            with patch.object(feed, "exchange", side_effect=replies) as transport:
                row, _ = feed.observe(req, Mock(base=BASE), {"owner": "", "reporter": ""}, IDS, handles, {})
                self.assertEqual(row["alternate_ok"], match)
                self.assertEqual(row["state_ok"], match)
                self.assertEqual(transport.call_count, 3)

    def test_error_bodies_match_the_status_specific_contract(self):
        for req in feed.requests(False):
            if "error" in req:
                self.assertTrue(feed.valid(req, {}, ledger.encode(req["error"]), IDS, BASE, {}, {})[0])
                self.assertFalse(feed.valid(req, {}, b'{"message":"Not found"}', IDS, BASE, {}, {})[0])

    def test_transport_basic_anonymous_and_redirect(self):
        response = Mock(status=302, length=0)
        response.read.return_value = b""
        response.getheader.side_effect = {"location": "https://example.invalid/"}.get
        with patch.object(feed.client, "endpoint", return_value=21111), patch.object(feed.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            for role in ("developer", "anonymous"):
                req = select("archive", "published", role)
                row, _ = feed.observe(req, Mock(base=BASE), {"developer": "local", "anonymous": ""}, IDS, {}, {})
                self.assertIn("status", row["differences"])
                self.assertIn("location", row["differences"])
                sent = conn.return_value.request.call_args.args[3]
                if role == "anonymous":
                    self.assertNotIn("Authorization", sent)
                else:
                    self.assertEqual(base64.b64decode(sent["Authorization"].removeprefix("Basic ")), b"labdeveloper:local")
            self.assertEqual(conn.call_count, 2)
            conn.assert_called_with("127.0.0.1", 21111, timeout=12)
            self.assertEqual(conn.return_value.close.call_count, 2)
            response.length = 4
            with self.assertRaises(ValueError):
                feed.exchange(None, "", req, IDS, {})

    def test_loopback_only(self):
        origin = Mock()
        origin.lease.base = "https://example.invalid"
        with patch.object(feed.http.client, "HTTPConnection") as factory:
            with self.assertRaises(ValueError):
                feed.exchange(origin, "fixture", select("publish", "low", "owner"), IDS, {})
            factory.assert_not_called()

    def test_replay_exposes_a_single_reloaded_digest_difference(self):
        data = capture()
        req = select("legacy", "other")
        index = list(feed.requests(True)).index(req)
        data["reloaded"][index] = feed.project(req, 200, True, [], True, True, True, None, None, False, True, None)
        with self.assertRaises(ValueError):
            replay(data)
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {req["id"]: {
            "reloaded": {"t02.composer.legacy.reporter": ["reloaded.other"]}}})
        self.assertEqual([r["differences"] for r in links if r["differences"]], [["integrity"]])

    def test_replay_rejects_unpinned_or_incomplete_observations(self):
        self.assertEqual(feed.digest(), binding.COMPOSER)
        with patch.object(feed.rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                feed.check_ce(None)
        data = capture()
        with self.assertRaises(ValueError):
            replay(data, helm_scope=True)
        with patch.dict(feed.SHAS, high=feed.SHAS["low"]):
            with self.assertRaises(ValueError):
                replay(data)
        for key, value in (("schema_ok", None), ("state_ok", False), ("alternate_ok", 1),
                           ("integrity_ok", True), ("layout_ok", False), ("source_ok", True)):
            changed = deepcopy(data)
            changed["initial"][0][key] = value
            with self.assertRaises(ValueError):
                replay(changed)
