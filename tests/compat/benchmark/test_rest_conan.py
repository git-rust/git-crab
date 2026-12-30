"""Offline controls for private project Conan v1 and v2 revision checks."""

import base64
import io
import tarfile
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_conan as feed
import rest_tag_bindings as binding

IDS = dict(project=47, group=17)
BASE = "http://127.0.0.1:21111"
ROOT = "/api/v4/projects/47/packages/conan/"
DATE = "Fri, 02 Jan 2026 03:04:05 GMT"
FIRST = "2026-01-02T03:04:05.432Z"
LAST = "2026-01-02T03:04:05.439Z"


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
            write = req["id"].startswith(("PUT ", "DELETE "))
            ready = write and feed.readbacks(req)[-1]["step"] in ("ready", "rollback")
            rows.append(feed.project(req, status, True, [], True, True if status == 200 else None, True,
                                     True if write else None, True if write else None, True if ready else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, conan_scope=True, **options)


def receipt(req, uid=23, package=15):
    raw = feed.files(req["key"])[req["file"]]
    return dict(id=uid, project_id=47, package_id=package, file_name=req["file"], size=len(raw),
                file_md5=feed.md5(raw), file_sha1=feed.sha1(raw), file_sha256=None, status="default",
                created_at=FIRST, updated_at=LAST)


def revision(key, stamp=LAST):
    return dict(revision=feed.revision(key), time=stamp)


def headers(raw):
    return {"content-type": "application/octet-stream", "content-length": str(len(raw)),
            "last-modified": DATE, "x-checksum-sha256": ledger.digest(raw)}


class Conan(TestCase):
    def test_schedule(self):
        plan, restart = list(feed.requests(False)), list(feed.requests(True))
        self.assertEqual((len(feed.ROUTES), len(plan), len(restart)), (31, 263, 174))
        self.assertEqual(set(feed.ROUTES), {r["id"] for r in plan if r["expected"] == 200})
        self.assertEqual(plan[-len(restart):], restart)
        for req in plan:
            method, path = feed.target(req, IDS)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
            self.assertNotIn("*", path)
            self.assertNotIn("#", path)
            self.assertEqual(method == "GET", req in restart)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (186, 437))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 437 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})
        self.assertTrue(all(step["kind"] == "read" for case in cases if ".prepare." in case["case_id"]
                            for step in case["steps"]))

    def test_six_roles_per_project_route(self):
        cases, _ = replay(capture())
        for route, slug in feed.ROUTES.items():
            row = dict(id=route, kind="rest", domain="W08", suite="T02", route_catalog=rest.CAPTURE,
                       disposition="required", exclusion=None, required_legs=list(ledger.LEGS),
                       fixture=None, roles=[], data_states=[], scenario_ids=[], clients=[])
            self.assertIn("/projects/:id/packages/conan/", route)
            self.assertNotIn("/authorize", route)
            selected = [c for c in cases if c["case_id"].startswith(f"t02.{slug}.")]
            update = binding.bind(row, selected, route)
            self.assertEqual(update["roles"], sorted(feed.ROLES))
            with self.assertRaises(ValueError):
                binding.bind(row, selected[:-1], route)
            with self.assertRaises(ValueError):
                binding.bind(dict(row, domain="W05"), selected, route)
            with self.assertRaises(ValueError):
                binding.bind(row | update, selected, route)

    def test_revision_and_binary_isolation(self):
        self.assertEqual(feed.revision("classic"), "0")
        self.assertEqual(feed.revision("legacy"), "0")
        self.assertEqual(feed.binary_id("patch"), feed.binary_id("fresh-bin"))
        self.assertNotEqual(feed.revision("patch"), feed.revision("fresh-bin"))
        self.assertNotEqual(feed.revision("fresh"), feed.revision("base"))
        self.assertNotEqual(feed.binary_id("patch"), feed.binary_id("base-bin"))
        paths = set()
        for key in feed.PUBLISHED:
            for file in feed.files(key):
                path = feed.target(feed.download(key, file, "owner"), IDS)[1]
                self.assertIn(feed.revision(key), path)
                if key in feed.PARENTS:
                    self.assertIn(feed.binary_id(key), path)
                self.assertNotIn(path, paths)
                paths.add(path)
        self.assertEqual(len(paths), 21)
        self.assertIn(ROOT + "v1/files/quartz/1.2.0/fixture/stable/0/export/conanmanifest.txt", paths)
        self.assertTrue(feed.target(feed.download("patch", feed.MANIFEST), IDS)[1].startswith(
            "/api/v4/projects/t02-conan%2Fsample/packages/conan/v2/"))

    def test_archives_and_manifest_digests(self):
        for key in feed.PUBLISHED:
            files = feed.files(key)
            manifest = files[feed.MANIFEST].decode().splitlines()
            self.assertEqual(manifest[0], "1704067200")
            self.assertEqual(manifest[1:], [f"{file}: {feed.md5(files[file])}"
                                           for file in sorted(files) if file != feed.MANIFEST])
            name = "conan_package.tgz" if key in feed.PARENTS else "conan_sources.tgz"
            with tarfile.open(fileobj=io.BytesIO(files[name]), mode="r:gz") as tar:
                expected = "lib/quartz.bin" if key in feed.PARENTS else "src/quartz.txt"
                self.assertEqual(tar.getnames(), [expected])
                prefix = b"\0\xff" if key in feed.PARENTS else b"source "
                self.assertEqual(tar.extractfile(expected).read(), prefix + key.encode() + b"\n")

    def test_v1_upload_url_discovery_and_download_links(self):
        for key in ("classic", "legacy"):
            url = ROOT + "v1/files/quartz/1.2.0/fixture/stable/0/"
            tail = "package/" + feed.binary_id(key) + "/0/" if key == "legacy" else "export/"
            expected = {name: BASE + url + tail + name for name in feed.files(key)}
            for action in ("prepare", "digest", "urls"):
                req = feed.item(feed.route(key, action), key, "reporter", "select")
                self.assertEqual(feed.expected(req, IDS, BASE), expected)
                if action == "prepare":
                    self.assertEqual(ledger.decode(feed.payload(req)[1]), {k: len(v) for k, v in feed.files(key).items()})
                bad = expected | {feed.MANIFEST: "https://example.invalid/file"}
                self.assertFalse(feed.valid(req, {}, ledger.encode(bad), IDS, BASE, {})[0])

    def test_v1_checksum_probe_and_v2_distinct_content(self):
        for key in feed.FINAL:
            first = next(feed.publish(key))
            fields, raw = feed.payload(first)
            self.assertEqual(fields["X-Checksum-Sha1"], feed.sha1(raw))
            if key in ("classic", "legacy"):
                probe, data = feed.payload(dict(first, probe=True))
                self.assertEqual(data, b"")
                self.assertEqual(probe, fields | {"X-Checksum-Deploy": "true"})
            else:
                changed, data = feed.payload(dict(first, changed=True))
                self.assertNotEqual(fields["X-Checksum-Sha1"], changed["X-Checksum-Sha1"])
                self.assertEqual(changed["X-Checksum-Sha1"], feed.sha1(data))
                self.assertEqual(raw, feed.files(key)[first["file"]])

    def test_upload_deduplication_and_receipt_binding(self):
        handles = {}
        req = next(feed.publish("classic"))
        repeat = dict(req, step="repeat")
        row = receipt(req)
        self.assertFalse(feed.upload_body(repeat, row, IDS, handles)[0])
        self.assertTrue(feed.upload_body(req, row, IDS, handles)[0])
        self.assertTrue(feed.upload_body(repeat, row, IDS, handles)[0])
        for field, value in (("id", 24), ("id", True), ("project_id", 48), ("package_id", 20),
                             ("size", 4), ("file_md5", "0"*32), ("file_sha1", "0"*40), ("file_name", "other"),
                             ("created_at", LAST), ("updated_at", "tomorrow"), ("status", "processing")):
            self.assertFalse(feed.upload_body(repeat, row | {field: value}, IDS, handles)[0])
        binary = next(feed.publish("legacy"))
        self.assertFalse(feed.upload_body(binary, receipt(binary), IDS, handles)[0])
        self.assertFalse(feed.upload_body(binary, receipt(binary, 24, 16), IDS, handles)[0])
        self.assertTrue(feed.upload_body(binary, receipt(binary, 24), IDS, handles)[0])
        newer = next(feed.publish("fresh"))
        self.assertFalse(feed.upload_body(newer, receipt(newer, 25), IDS, handles)[0])

    def test_per_file_bytes_and_headers(self):
        for key in feed.PUBLISHED:
            for file, raw in feed.files(key).items():
                req, fields = feed.download(key, file), headers(raw)
                self.assertEqual(feed.file_body(req, fields, raw), (True, True))
                self.assertFalse(feed.file_body(req, fields, raw[:-1] + b"!")[0])
                for field, value in (("x-checksum-sha256", "0"*64), ("x-checksum-sha1", "0"*40),
                                     ("x-checksum-md5", "0"*32), ("last-modified", "today"),
                                     ("content-length", "0"), ("content-range", "bytes 2-4/5")):
                    self.assertFalse(feed.file_body(req, fields | {field: value}, raw)[0])

    def test_package_metadata_scope(self):
        req = feed.item("v2.info", "fresh", "reporter", "settings")
        all_refs = feed.expected(req, IDS, BASE)
        current = feed.expected(dict(req, name="v2.details"), IDS, BASE)
        self.assertEqual(set(all_refs), {feed.binary_id("patch"), feed.binary_id("base-bin")})
        self.assertEqual(set(current), {feed.binary_id("patch")})
        self.assertFalse(feed.valid(req, {}, ledger.encode(current), IDS, BASE, {})[0])
        for field in ("settings", "options", "requires", "recipe_hash"):
            bad = deepcopy(all_refs)
            bad[feed.binary_id("patch")].pop(field)
            self.assertFalse(feed.valid(req, {}, ledger.encode(bad), IDS, BASE, {})[0])

    def test_revision_history_and_time(self):
        handles = {}
        req = feed.item("v2.recipe.revisions", "fresh", "reporter", "history")
        row = dict(reference=feed.reference("fresh"), revisions=[revision("fresh"), revision("base", FIRST)])
        self.assertEqual(feed.history_body(req, row, handles), (True, True))
        for bad in (list(reversed(row["revisions"])), row["revisions"][:1], [revision("fresh")] * 2,
                    [revision("fresh", FIRST), revision("base")], [revision("fresh"), revision("base")],
                    [revision("fresh"), revision("base", "2026-12-32T01:02:03.040Z")]):
            self.assertFalse(feed.history_body(req, dict(row, revisions=bad), handles)[0])
        latest = dict(req, name="v2.recipe.latest")
        self.assertFalse(feed.history_body(latest, revision("base"), handles)[0])
        self.assertFalse(feed.history_body(latest, revision("fresh", FIRST), handles)[0])
        self.assertTrue(feed.history_body(latest, revision("fresh"), handles)[0])

    def test_package_revision_reference(self):
        req = feed.item("v2.binary.revisions", "patch", "owner", "history")
        value = feed.reference("patch") + "#" + feed.revision("fresh") + ":" + feed.binary_id("patch")
        row = dict(packageReference=value, revisions=[revision("patch"), revision("fresh-bin", FIRST)])
        self.assertEqual(feed.history_body(req, row, {}), (True, True))
        for wrong in (feed.reference("patch"), value[:-1], value.replace(feed.revision("fresh"), feed.revision("base"))):
            self.assertFalse(feed.history_body(req, dict(row, packageReference=wrong), {})[0])

    def test_manifest_promotes_latest_only_at_the_end(self):
        for key, old in (("base", None), ("fresh", "base"), ("patch", "fresh-bin"), ("drop-b", "patch")):
            rows = list(feed.publish(key))
            self.assertEqual(rows[-1]["file"], feed.MANIFEST)
            for req in rows:
                file, latest = feed.readbacks(req)
                self.assertEqual((file["file"], file["role"]), (req["file"], "reporter"))
                self.assertEqual(latest["step"], "ready")
                expected = key if req["file"] == feed.MANIFEST else old
                self.assertEqual(latest["expected"], 200 if expected else 404)
                if expected:
                    self.assertEqual(latest["key"], expected)

    def test_delete_confirmation_and_preserved_history(self):
        for req in feed.writes():
            if not req["name"].endswith(".delete"):
                continue
            checks = feed.readbacks(req)
            if req["expected"] == 200:
                self.assertEqual(checks[0]["key"], req["key"])
                self.assertEqual(checks[1]["key"], req["kept"])
                if req["name"] != "v1.delete":
                    self.assertEqual(checks[2]["key"], req["kept"])
                    self.assertEqual(checks[2]["step"], "rollback")
            else:
                self.assertEqual(checks, [feed.download(req["key"], feed.MANIFEST)])

    def test_cross_protocol_zero_revision(self):
        reads = [r for r in feed.reads() if r["step"] == "fallback"]
        self.assertEqual(len(reads), 10)
        handles = {}
        for req in reads:
            self.assertIn("/conan/v2/conans/quartz/1.2.0/fixture/stable", feed.target(req, IDS)[1])
            if req["name"].endswith(".latest"):
                self.assertTrue(feed.history_body(req, revision(req["key"]), handles)[0])
            if req["name"].endswith(".file"):
                self.assertIn("/revisions/0/files/", feed.target(req, IDS)[1])
        req = next(r for r in reads if r["name"] == "v2.binary.latest")
        self.assertFalse(feed.history_body(req, revision("legacy", FIRST), handles)[0])
        req = next(r for r in reads if r["name"] == "v2.recipe.revisions")
        self.assertTrue(feed.history_body(req, {"reference": feed.reference("classic"), "revisions": []}, {})[0])
        self.assertFalse(feed.history_body(req, {"reference": feed.reference("classic"),
                                                "revisions": [revision("classic")]}, {})[0])

    def test_observe_distinguishes_bytes_from_processing(self):
        req = next(feed.publish("fresh"))
        raw = feed.files("fresh")[req["file"]]
        fields = {"content-type": "application/json"}
        for data, current, expected in ((raw, "base", []), (raw, "fresh", ["alternate", "ready"]),
                                        (b"wrong", "base", ["alternate", "file"])):
            replies = [(200, fields, ledger.encode(receipt(req))), (200, headers(raw), data),
                       (200, fields, ledger.encode(revision(current)))]
            with patch.object(feed, "exchange", side_effect=replies) as transport:
                row, _ = feed.observe(req, Mock(base=BASE), {"developer": "", "reporter": ""}, IDS, {})
                self.assertEqual(row["differences"], expected)
                self.assertEqual(transport.call_count, 3)

    def test_delete_returns_the_right_package_or_no_body(self):
        req = feed.item("v1.delete", "scrap-a", "owner", "remove")
        handles = {"packages": {feed.reference("scrap-a"): 12}}
        row = dict(id=12, name="quartz", version="1.2.1", project_id=47)
        self.assertTrue(feed.valid(req, {}, ledger.encode(row), IDS, BASE, handles)[0])
        self.assertFalse(feed.valid(req, {}, ledger.encode(dict(row, id=15)), IDS, BASE, handles)[0])
        self.assertFalse(feed.valid(req, {}, b"", IDS, BASE, handles)[0])
        req = feed.item("v2.recipe.delete", "trial-a", "owner", "remove")
        self.assertEqual(feed.valid(req, {}, b"", IDS, BASE, {}), (True, True))
        self.assertEqual(feed.valid(req, {}, b"{}", IDS, BASE, {}), (False, False))

    def test_capabilities_and_error_contracts(self):
        ping = feed.item("v1.ping", "classic", "anonymous", "capabilities")
        for value in ("revisions", "", "other"):
            fields = {"x-conan-server-capabilities": value, "content-type": "application/json"}
            with patch.object(feed, "exchange", return_value=(200, fields, b'"revisions"')):
                row, _ = feed.observe(ping, Mock(base=BASE), {"anonymous": ""}, IDS, {})
                self.assertEqual(row["protocol_ok"], value == "revisions")
        for req in feed.requests(False):
            if "error" in req:
                self.assertTrue(feed.valid(req, {}, ledger.encode(req["error"]), IDS, BASE, {})[0])
                self.assertFalse(feed.valid(req, {}, b'{"message":"Wrong"}', IDS, BASE, {})[0])

    def test_duplicate_or_malformed_json(self):
        req = feed.item("v2.search", "fresh", "reporter", "select")
        for bad in (b'{"results":[],"results":[]}', b'{"results":[1]}', b"null", b"[]", b'{"results":NaN}'):
            self.assertEqual(feed.valid(req, {}, bad, IDS, BASE, {}), (False, False))

    def test_basic_or_anonymous_without_redirects(self):
        response = Mock(status=302, length=0)
        response.read.return_value = b""
        response.getheader.side_effect = {"location": "https://example.invalid/"}.get
        with patch.object(feed.client, "endpoint", return_value=21111), patch.object(feed.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            for role in ("developer", "anonymous"):
                req = feed.item("v1.ping", "classic", role, "capabilities")
                row, _ = feed.observe(req, Mock(base=BASE), {"developer": "local", "anonymous": ""}, IDS, {})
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
                feed.exchange(None, "", req, IDS)

    def test_loopback_only(self):
        origin = Mock()
        origin.lease.base = "https://example.invalid"
        with patch.object(feed.http.client, "HTTPConnection") as factory:
            with self.assertRaises(ValueError):
                feed.exchange(origin, "fixture", next(feed.publish("classic")), IDS)
            factory.assert_not_called()

    def test_replay_preserves_single_role_processing_failure(self):
        data = capture()
        req = next(feed.publish("base"))
        index = list(feed.requests(False)).index(req)
        data["initial"][index] = feed.project(req, 200, True, [], True, True, True, False, True, False)
        with self.assertRaises(ValueError):
            replay(data)
        data["outcome"] = "difference"
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {req["id"]: {
            "initial": {"t02.conan.v2.recipe.upload.developer": ["initial.base-conanfile"]}}})
        self.assertEqual([link["differences"] for link in links if link["differences"]], [["alternate", "ready"]])

    def test_replay_rejects_edited_or_incomplete_captures(self):
        self.assertEqual(feed.digest(), binding.CONAN)
        with patch.object(feed.rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                feed.check_ce(None)
        data = capture()
        with self.assertRaises(ValueError):
            replay(data, composer_scope=True)
        with patch.dict(feed.VERSIONS, classic="1.3.0"):
            with self.assertRaises(ValueError):
                replay(data)
        index = list(feed.requests(False)).index(next(feed.publish("base")))
        with self.assertRaises(ValueError):
            feed.project(next(feed.publish("base")), 200, True, [], True, True, True, False, True, True)
        for key, value in (("schema_ok", None), ("file_ok", False), ("alternate_ok", 1),
                           ("ready_ok", None), ("protocol_ok", False), ("body_ok", False)):
            changed = deepcopy(data)
            changed["initial"][index][key] = value
            with self.assertRaises(ValueError):
                replay(changed)
