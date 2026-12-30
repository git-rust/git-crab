"""Offline controls for the project Maven contract and read-only scope diagnostics."""

import base64
import io
import zipfile
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch
from xml.etree import ElementTree

import ledger
import rest
import rest_maven as feed
import rest_maven_scopes as outer
import rest_tag_bindings as binding

IDS = dict(project=47, group=17)
DATE = "Fri, 02 Jan 2026 03:04:05 GMT"
ROOT = "/api/v4/projects/47/packages/maven/t02-maven/sample/"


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
            rows.append(feed.project(req, status, True, [], True, True if status == 200 else None, True,
                                     True if req["id"] == feed.UPLOAD else None, True if feed.is_metadata(req) else None,
                                     True if req["step"] == "chunk-2" else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, maven_scope=True, **options)


def response(req):
    key, part = req["key"], req["part"]
    data = feed.content(key, part)
    name = feed.coordinates(key, part)[1]
    fields = {"content-type": feed.media(req), "last-modified": DATE, "accept-ranges": "bytes",
              "x-checksum-sha1": feed.checksum(data, "sha1").decode(),
              "x-checksum-md5": feed.checksum(data, "md5").decode(),
              "content-disposition": f'attachment; filename="{name}"'}
    if req["algorithm"]:
        data = feed.checksum(data, req["algorithm"])
        fields = {"content-type": "text/plain"}
    if "start" in req:
        start, end = req["start"], req["end"]
        fields["content-range"] = f"bytes {start}-{end}/{len(data)}"
        data = data[start:end + 1]
    fields["content-length"] = str(len(data))
    return req["expected"], fields, data


class Maven(TestCase):
    def test_project_schedule_and_restart(self):
        plan, after = list(feed.requests(False)), list(feed.requests(True))
        self.assertEqual((len(plan), len(after)), (122, 83))
        self.assertEqual(plan[-len(after):], after)
        self.assertEqual({r["id"] for r in plan if r["expected"] == 200}, set(feed.ROUTES))
        for req in plan:
            method, path = feed.target(req, IDS)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertEqual(method == "GET", req in after)
            self.assertNotIn(":", path)
            self.assertNotIn("*", path)
            self.assertNotIn("/authorize", path)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (12, 205))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 205 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_six_roles_per_project_route_only(self):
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
            for other in [*outer.ROUTES, feed.UPLOAD + "/authorize"]:
                with self.assertRaises(ValueError):
                    binding.bind(dict(row, id=other), selected, other)

    def test_scoped_coordinates_and_classifiers(self):
        req = feed.item("owner", "select", "two", "sources")
        tail = "2.0-SNAPSHOT/sample-2.0-20260406.130000-2-sources.jar"
        self.assertEqual(feed.target(req, IDS), ("GET", ROOT + tail))
        for scope, prefix in (("group", "/api/v4/groups/17/-"), ("instance", "/api/v4")):
            other = feed.item("owner", "select", "two", "sources", scope=scope)
            self.assertEqual(feed.target(other, IDS)[1], prefix + "/packages/maven/t02-maven/sample/" + tail)
        reporter = dict(req, role="reporter")
        self.assertIn("/projects/t02-maven%2Fsample/", feed.target(reporter, IDS)[1])
        for part, path in (("root", "maven-metadata.xml"), ("snapshot", "2.0-SNAPSHOT/maven-metadata.xml")):
            self.assertEqual(feed.target(dict(req, part=part), IDS)[1], ROOT + path)
        self.assertIn("20260405.123456-1", feed.target(dict(req, key="one"), IDS)[1])

    def test_binary_and_source_jar_members(self):
        digests = set()
        for key in feed.VERSIONS:
            for part in ("jar", "sources"):
                raw = feed.content(key, part)
                digests.add(ledger.digest(raw))
                with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                    self.assertIsNone(archive.testzip())
                    self.assertEqual(len(archive.namelist()), 4)
                    self.assertTrue(archive.read("META-INF/MANIFEST.MF").startswith(b"Manifest-Version: 1.0\r\n"))
                    self.assertEqual(archive.read("META-INF/maven/t02-maven/sample/pom.xml"), feed.pom(key))
                    if part == "sources":
                        self.assertEqual(archive.read("src/notes.txt"), ("Source fixture " + key + "\n").encode())
                    else:
                        self.assertEqual(archive.read("data/identity.bin"), b"\0\xff" + key.encode() + bytes(range(256)))
        self.assertEqual(len(digests), 10)

    def test_pom_and_root_metadata_select_latest_and_release_separately(self):
        for key, version in feed.VERSIONS.items():
            doc = ElementTree.fromstring(feed.pom(key))
            self.assertEqual(doc.findtext("m:version", namespaces={"m": feed.POM_NS}), version)
        raw = feed.metadata("two", "root")
        result = feed.resolution("two", "root", raw)
        self.assertEqual(result, [("release", part) for part in feed.PARTS] + [("two", "snapshot")])
        for wrong in (raw.replace(b"1.10.0", b"1.2.0"), raw.replace(b"sample", b"other"),
                      raw.replace(b"2.0-SNAPSHOT", b"1.10.0"), feed.metadata("release", "root"), raw[:-1]):
            self.assertIsNone(feed.resolution("two", "root", wrong))

    def test_timestamped_snapshot_resolution(self):
        raw = feed.metadata("two", "snapshot")
        self.assertEqual(feed.resolution("two", "snapshot", raw), [("two", part) for part in feed.PARTS])
        for wrong in (raw.replace(b"sources", b"javadoc"), raw.replace(b"130000-2", b"130000-1"),
                      raw.replace(b"20260406", b"20260405"), feed.metadata("one", "snapshot")):
            self.assertIsNone(feed.resolution("two", "snapshot", wrong))
        with patch.object(ElementTree, "fromstring") as parse:
            self.assertIsNone(feed.resolution("two", "snapshot", b"<metadata/>"))
            parse.assert_not_called()

    def test_all_resolved_files_required_in_same_scope(self):
        req = feed.item("reporter", "select", "two", "root", scope="group")
        for missing in (False, True):
            calls = []

            def exchange(origin, token, child, ids):
                calls.append((child["scope"], child["role"], child["key"], child["part"]))
                if missing and child["key"] == "two" and child["part"] == "sources":
                    return 404, {}, b""
                return response(child)

            with patch.object(feed, "exchange", new=exchange):
                row, _ = feed.observe(req, None, {"reporter": "local"}, IDS, [])
            self.assertEqual(row["differences"], ["resolution"] if missing else [])
            self.assertEqual(len(calls), 8)
            self.assertEqual({(scope, role) for scope, role, _, _ in calls}, {("group", "reporter")})
            self.assertIn(("group", "reporter", "release", "pom"), calls)
            self.assertIn(("group", "reporter", "two", "jar"), calls)

    def test_retry_and_denied_writes_see_the_published_bytes(self):
        writes = list(feed.writes())
        self.assertEqual(len(writes), 39)
        for req in writes:
            primary, sha1, md5 = feed.readbacks(req)
            self.assertEqual((primary["role"], sha1["role"], md5["role"]), ("reporter",) * 3)
            self.assertEqual((primary["algorithm"], sha1["algorithm"], md5["algorithm"]), (None, "sha1", "md5"))
            self.assertTrue(feed.valid(primary, feed.content(req["key"], req["part"])))
            if req["step"] == "replace":
                self.assertFalse(feed.valid(primary, feed.payload(req)))
        by_step = {r["step"]: r for r in writes}
        self.assertEqual(feed.payload(by_step["retry"]), feed.payload(by_step["release-jar"]))
        self.assertNotEqual(feed.payload(by_step["original"]), feed.payload(by_step["release-jar"]))
        self.assertEqual(feed.target(by_step["original"], IDS), feed.target(by_step["release-jar"], IDS))

    def test_checksum_upload_semantics(self):
        writes = {r["step"]: r for r in feed.writes()}
        self.assertEqual(feed.payload(writes["newline"]), feed.payload(writes["jar-sha1"]) + b"\n")
        for name, status in (("jar-sha1", 204), ("stale-sha1", 409), ("newline", 409),
                             ("jar-md5", 200), ("stale-md5", 200)):
            req = writes[name]
            self.assertEqual(req["expected"], status)
            self.assertTrue(feed.valid(req, ledger.encode(feed.error("409 Conflict")) if status == 409 else b""))
            self.assertFalse(feed.valid(req, b"null"))
        for alg in ("sha1", "md5"):
            self.assertNotEqual(feed.payload(writes["jar-" + alg]), feed.payload(writes["stale-" + alg]))

    def test_stored_and_virtual_checksums(self):
        for alg in ("sha256", "sha512"):
            part = "jar." + alg
            raw = feed.content("release", part)
            self.assertEqual(raw, feed.checksum(feed.content("release", "jar"), alg))
            req = feed.item("reporter", "digest", "release", part, algorithm="sha1")
            self.assertTrue(feed.valid(req, feed.checksum(raw, "sha1")))
            self.assertFalse(feed.valid(req, feed.checksum(feed.content("release", "jar"), "sha1")))
            self.assertFalse(feed.protocol(req, {"x-checksum-sha1": "0" * 40}))
            self.assertTrue(feed.target(req, IDS)[1].endswith("." + part + ".sha1"))

    def test_non_matching_contents_and_file_headers(self):
        for req in feed.reads():
            if req["expected"] != 200 or req["algorithm"]:
                continue
            _, fields, raw = response(req)
            self.assertTrue(feed.valid(req, raw))
            self.assertTrue(feed.shape(req, raw, True))
            self.assertTrue(feed.protocol(req, fields))
            self.assertFalse(feed.valid(req, raw[:-1]))
            self.assertFalse(feed.valid(req, raw[:-1] + bytes([raw[-1] ^ 1])))
            for field, value in (("content-length", "3"), ("x-checksum-sha1", "0" * 40), ("x-checksum-md5", "0" * 32),
                                 ("content-disposition", 'attachment; filename="other.jar"'), ("last-modified", "today"),
                                 ("accept-ranges", "none"), ("content-range", "bytes 1-2/10")):
                self.assertFalse(feed.protocol(req, fields | {field: value}))

    def test_reconstruct_non_overlapping_ranges(self):
        plan = [r for r in feed.reads() if "start" in r]
        replies = [response(r) for r in plan]
        self.assertEqual(b"".join(raw for code, fields, raw in replies), feed.content("release", "jar"))
        for mutation in ("none", "reordered", "span", "length", "short"):
            batch = list(replies)
            code, fields, raw = batch[0]
            if mutation == "reordered":
                batch[0], batch[1] = batch[1], batch[0]
            if mutation in ("span", "length"):
                name = "content-range" if mutation == "span" else "content-length"
                batch[0] = code, fields | {name: "1"}, raw
            if mutation == "short":
                batch[0] = code, fields, raw[:-1]
            with patch.object(feed, "exchange", side_effect=batch):
                rows, _ = feed.run(plan, None, {"reporter": ""}, IDS)
            self.assertEqual(rows[-1]["assembly_ok"], mutation == "none")
            feed.check_assembly(rows)
            if mutation != "none":
                rows[-1]["assembly_ok"] = True
                with self.assertRaises(ValueError):
                    feed.check_assembly(rows)

    def test_conditional_reads_and_absent_version(self):
        plan = list(feed.reads())
        statuses = {r["role"]: r["expected"] for r in plan if r.get("tag") == "*"}
        self.assertEqual(statuses, {**dict.fromkeys(feed.MEMBERS, 304), "outsider": 404, "anonymous": 401})
        req = next(r for r in plan if r["expected"] == 304)
        _, fields, raw = response(req)
        self.assertTrue(feed.valid(req, b""))
        self.assertTrue(feed.protocol(req, fields))
        self.assertFalse(feed.valid(req, raw))
        self.assertFalse(feed.protocol(req, fields | {"content-range": "bytes 0-2/4"}))
        miss = next(r for r in plan if r["step"] == "different-tag")
        self.assertTrue(feed.valid(miss, raw))
        self.assertFalse(feed.valid(miss, b""))
        missing = next(r for r in plan if r["step"] == "unknown-path")
        self.assertEqual(feed.target(missing, IDS)[1].split("/")[-2:], ["9.0.0", "sample-9.0.0.jar"])
        self.assertFalse(feed.valid(missing, ledger.encode(feed.error("404 Package Not Found"))))

    def test_error_details_and_challenge(self):
        for req in feed.requests(False):
            if "error" not in req:
                continue
            self.assertTrue(feed.valid(req, ledger.encode(req["error"])))
            for wrong in (b"null", b'{"error":"missing"}', b'{"message":"wrong","message":"duplicate"}',
                          ledger.encode(req["error"] | {"message": "wrong"})):
                self.assertFalse(feed.valid(req, wrong))
            fields = {"www-authenticate": 'Basic realm="GitLab Packages Registry"'}
            self.assertEqual(feed.protocol(req, fields), req["expected"] == 401)
            self.assertEqual(feed.protocol(req, {}), req["expected"] != 401)

    def test_post_write_detects_stale_readback(self):
        req = next(r for r in feed.writes() if r["step"] == "retry")
        for stale in (None, 0, 1, 2):
            reads = [response(dict(r, key="first") if i == stale else r)
                     for i, r in enumerate(feed.readbacks(req))]
            replies = [(200, {"content-type": "application/json"}, b"null"), *reads]
            with patch.object(feed, "exchange", side_effect=replies) as transport:
                row, _ = feed.observe(req, None, {"developer": "local", "reporter": "other"}, IDS, [])
                self.assertEqual(transport.call_count, 4)
            self.assertEqual(row["alternate_ok"], stale is None)
            self.assertEqual(row["differences"], [] if stale is None else ["alternate"])

    def test_group_and_instance_require_positive_project_controls(self):
        queries, controls = list(outer.queries()), list(outer.controls())
        self.assertEqual((len(outer.seed()), len(queries), len(controls)), (23, 133, 50))
        self.assertNotEqual(outer.digest(), feed.digest())
        for scope, total, positives in (("group", 70, 50), ("instance", 63, 45)):
            requests = [r for r in queries if r["scope"] == scope]
            self.assertEqual(len(requests), total)
            self.assertEqual(sum(r["expected"] == 200 for r in requests), positives)
            self.assertEqual({r["role"] for r in requests}, set(feed.ROLES))
            if scope == "instance":
                self.assertFalse(any(r["part"].startswith("root") for r in requests))
            for r in requests:
                if r["expected"] == 200:
                    project = feed.item(r["role"], "project", r["key"], r["part"], algorithm=r["algorithm"])
                    self.assertIn(project, controls)
                if r["role"] == "anonymous":
                    self.assertEqual(r["expected"], 401)
                if r["role"] == "outsider":
                    self.assertEqual(r["expected"], 403 if scope == "instance" else 404)

    def test_scope_seed_runs_once_and_blocks_incomplete_project(self):
        for restart in (False, True):
            size = 50 if restart else 73
            okay = [{"differences": []}] * size
            for bad in ([], okay[:-1], [*okay[:-1], {"differences": ["body"]}]):
                handles = dict(published=restart)
                with patch.object(feed, "run", return_value=(bad, [])) as transport:
                    with self.assertRaises(ValueError):
                        outer.read(None, {}, None, None, ids=IDS, handles=handles)
                    self.assertEqual(transport.call_count, 1)
                    self.assertEqual(handles["published"], restart)
            with patch.object(feed, "run", side_effect=[(okay, []), ([], [])]) as transport:
                handles = dict(published=restart)
                outer.read(None, {}, None, None, ids=IDS, handles=handles)
                controls, actual = transport.call_args_list
                self.assertEqual(len(controls.args[0]), size)
                self.assertEqual(list(actual.args[0]), list(outer.queries()))
                self.assertTrue(handles["published"])

    def test_not_found_is_a_difference_for_all_available_files(self):
        with patch.object(feed, "exchange", return_value=(404, {}, b"")):
            rows, _ = feed.run(outer.queries(), None, dict.fromkeys(feed.ROLES, ""), IDS)
        self.assertEqual(len(rows), 133)
        self.assertTrue(all(r["differences"] for r in rows))
        self.assertEqual(sum("status" in r["differences"] for r in rows), 123)

    def test_basic_anonymous_and_redirect(self):
        response = Mock(status=302, length=0)
        response.read.return_value = b""
        response.getheader.side_effect = {"location": "https://example.invalid/"}.get
        with patch.object(feed.client, "endpoint", return_value=21111), patch.object(feed.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            for role in ("developer", "anonymous"):
                req = feed.item(role, "chunk-0", "release", "jar", 206, start=0, end=72)
                row, _ = feed.observe(req, None, {"developer": "local", "anonymous": ""}, IDS, [])
                self.assertIn("status", row["differences"])
                self.assertIn("location", row["differences"])
                sent = conn.return_value.request.call_args.args[3]
                self.assertEqual(sent["Range"], "bytes=0-72")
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
                feed.exchange(origin, "fixture", next(feed.writes()), IDS)
            factory.assert_not_called()

    def test_replay_keeps_one_missing_snapshot_selection(self):
        data = capture()
        plan = list(feed.reads())
        req = next(r for r in plan if r["step"] == "root" and r["role"] == "reporter")
        data["reloaded"][plan.index(req)] = feed.project(req, 200, True, [], True, True, True, None, False, None)
        with self.assertRaises(ValueError):
            replay(data)
        data.update(outcome="difference", unchanged=False)
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {req["id"]: {
            "reloaded": {"t02.maven.download.reporter": ["reloaded.root"]}}})
        self.assertEqual([link["differences"] for link in links if link["differences"]], [["resolution"]])

    def test_replay_rejects_impossible_reconstruction(self):
        data = capture()
        plan = list(feed.reads())
        req = next(r for r in plan if r["step"] == "chunk-0")
        data["reloaded"][plan.index(req)] = feed.project(req, 206, True, [], False, None, True, None, None, None)
        data.update(outcome="difference", unchanged=False)
        with self.assertRaises(ValueError):
            replay(data)
        final = next(r for r in plan if r["step"] == "chunk-2")
        index = plan.index(final)
        data["reloaded"][index] = feed.project(final, 206, True, [], True, None, True, None, None, False)
        _, links = replay(data)
        self.assertEqual([link["differences"] for link in links if link["differences"]], [["body"], ["assembly"]])

    def test_pins_and_edited_captures(self):
        self.assertEqual(feed.digest(), binding.MAVEN)
        with patch.object(feed.rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                feed.check_ce(None)
        data = capture()
        with self.assertRaises(ValueError):
            replay(data, conan_scope=True)
        with self.assertRaises(ValueError):
            replay(dict(data, mode=outer.MODE, routes=list(outer.ROUTES), request_plan_sha256=outer.digest()))
        with patch.dict(feed.VERSIONS, release="1.11.0"):
            with self.assertRaises(ValueError):
                replay(data)
        for key, value in (("schema_ok", None), ("alternate_ok", 1), ("resolution_ok", True),
                           ("assembly_ok", False), ("protocol_ok", False), ("body_ok", False)):
            changed = deepcopy(data)
            changed["initial"][0][key] = value
            with self.assertRaises(ValueError):
                replay(changed)
        for phase in ("initial", "reloaded"):
            with self.assertRaises(ValueError):
                replay(data | {phase: data[phase][:-1]})
