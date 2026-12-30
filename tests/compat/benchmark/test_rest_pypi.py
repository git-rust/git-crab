"""Offline controls for PyPI multipart uploads, simple indexes and wheels."""

import base64
import hashlib
import io
import zipfile
from email import message_from_bytes
from email.parser import BytesParser
from email.policy import default
from html import escape
from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import rest
import rest_pypi as feed
import rest_pypi_groups as groups
import rest_tag_bindings as binding

BASE = "http://127.0.0.1:21111"
IDS = dict(project=47, group=17)
ROOT = BASE + "/api/v4/projects/47/packages/pypi"
GROUP = BASE + "/api/v4/groups/17/-/packages/pypi"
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
                                     True if req.get("conditional") else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, pypi_scope=True, **options)


def headers(data):
    return {"content-length": str(len(data)), "accept-ranges": "bytes", "last-modified": DATE,
            "content-type": "application/octet-stream"}


def page(title, links):
    body = f'<!DOCTYPE html><html><head><title>Links for {title}</title></head><body><h1>Links for {title}</h1>'
    for url, spec, label in links:
        body += f'<a href="{url}" data-requires-python="{escape(spec)}">{label}</a>'
    return (body + "</body></html>").encode()


class PyPI(TestCase):
    def test_schedule(self):
        plan, restart = list(feed.requests(False)), list(feed.requests(True))
        self.assertEqual((len(feed.ROUTES), len(plan), len(restart)), (4, 60, 49))
        self.assertEqual(set(feed.ROUTES), {r["id"] for r in plan if r["expected"] < 300})
        self.assertEqual(plan[-len(restart):], restart)
        for req in plan:
            method, path = feed.target(req, IDS)
            self.assertTrue(req["id"].startswith(method + " "))
            self.assertNotIn(":", path)
            self.assertNotIn("*", path)
            self.assertNotIn("#", path)
            self.assertEqual(method == "GET", req in restart)
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (24, 109))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 109 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_bind_six_roles_only_for_project(self):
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
        for route in groups.ROUTES:
            with self.assertRaises(ValueError):
                binding.bind({}, [], route)

    def test_targets_and_normalization(self):
        root = "/api/v4/projects/t02-pypi%2Fsample/packages/pypi"
        self.assertEqual(feed.normalize("Quartz._Tools"), "quartz-tools")
        self.assertEqual(feed.target(select("publish", "low", "owner"), IDS),
                         ("POST", "/api/v4/projects/47/packages/pypi"))
        self.assertEqual(feed.target(select("index", "mixed"), IDS), ("GET", root + "/simple/"))
        self.assertEqual(feed.target(select("versions", "case"), IDS), ("GET", root + "/simple/QUARTZ-TOOLS"))
        self.assertEqual(feed.target(select("versions", "other"), IDS), ("GET", root + "/simple/atlas-client"))
        self.assertEqual(feed.target(select("file", "build"), IDS), ("GET", root + "/files/"
                         + ledger.digest(feed.wheel("build")) + "/quartz_tools-1.10.0-1-py3-none-any.whl"))
        self.assertNotEqual(feed.target(select("file", "stable"), IDS), feed.target(select("file", "wrong-hash"), IDS))
        self.assertNotEqual(feed.target(select("file", "stable"), IDS), feed.target(select("file", "wrong-name"), IDS))

    def test_wheel_records(self):
        for key, (package, version, build, requires) in feed.FILES.items():
            data = feed.wheel(key)
            root = feed.normalize(package).replace("-", "_") + "-" + version + ".dist-info/"
            with zipfile.ZipFile(io.BytesIO(data)) as wheel:
                self.assertIsNone(wheel.testzip())
                fields = message_from_bytes(wheel.read(root + "METADATA"))
                self.assertEqual((fields["Name"], fields["Version"]), (package, version))
                self.assertEqual(fields.get("Requires-Python", ""), requires)
                tags = message_from_bytes(wheel.read(root + "WHEEL"))
                self.assertEqual(tags.get("Build", ""), build)
                self.assertEqual(tags["Tag"], "py3-none-any")
                records = wheel.read(root + "RECORD").decode().splitlines()
                self.assertEqual([line.split(",")[0] for line in records], wheel.namelist())
                self.assertEqual(records[-1], root + "RECORD,,")
                for record in records[:-1]:
                    name, checksum, size = record.split(",")
                    body = wheel.read(name)
                    self.assertEqual(len(body), int(size))
                    self.assertEqual(base64.urlsafe_b64decode(checksum.removeprefix("sha256=") + "="),
                                     hashlib.sha256(body).digest())

    def test_multipart_upload_matches_each_advertised_digest(self):
        prefix = f"Content-Type: multipart/form-data; boundary={feed.BOUNDARY}\r\n\r\n".encode()
        for req in feed.writes():
            message = BytesParser(policy=default).parsebytes(prefix + feed.multipart(req))
            parts = list(message.iter_parts())
            fields = {part.get_param("name", header="content-disposition"): part for part in parts}
            self.assertEqual(len(fields), len(parts))
            key = req["key"]
            name, version, _, requires = feed.FILES[key]
            self.assertEqual(fields["name"].get_content(), name)
            self.assertEqual(fields["version"].get_content(), version)
            self.assertEqual(fields["content"].get_filename(), feed.filename(key))
            self.assertEqual(fields["content"].get_content(), feed.wheel(key, req.get("variant", "")))
            digest = fields["sha256_digest"].get_content()
            self.assertEqual(digest == ledger.digest(fields["content"].get_content()), key != "invalid")
            if requires:
                self.assertEqual(fields["requires_python"].get_content(), requires)
            else:
                self.assertNotIn("requires_python", fields)
        self.assertNotEqual(feed.wheel("stable"), feed.wheel("stable", "replacement"))

    def test_distinct_normalized_json_index_and_html_per_release(self):
        req = select("index", "json")
        title, links, row = feed.advertised(req, BASE, IDS)
        self.assertEqual(title, "sample")
        self.assertEqual(row, {"meta": {"api-version": "1.0"},
                               "projects": [{"name": "atlas-client"}, {"name": "quartz-tools"}]})
        expected = [(ROOT + "/simple/quartz-tools", spec, "Quartz._Tools")
                    for spec in (">=3.9", ">=3.99", ">=3.11")]
        self.assertEqual(links, expected + [(ROOT + "/simple/atlas-client", "", "Atlas-Client")])
        self.assertEqual(feed.valid(req, {}, ledger.encode(row), BASE, IDS), (True, True))
        row["projects"].reverse()
        self.assertEqual(feed.valid(req, {}, ledger.encode(row), BASE, IDS), (False, True))
        row["projects"].append(dict(name=3))
        self.assertEqual(feed.valid(req, {}, ledger.encode(row), BASE, IDS), (False, False))

    def test_version_files_include_distinct_requirements_and_digests(self):
        req = select("versions", "json")
        _, links, row = feed.advertised(req, BASE, IDS)
        self.assertEqual(row["name"], "quartz-tools")
        self.assertEqual([f["requires-python"] for f in row["files"]], [">=3.9", ">=3.10,<4", ">=3.99", ">=3.11"])
        for key, entry, link in zip(feed.PUBLISHED[:4], row["files"], links, strict=True):
            sha = ledger.digest(feed.wheel(key))
            path = ROOT + "/files/" + sha + "/" + feed.filename(key) + "#sha256=" + sha
            self.assertEqual(entry["url"], path)
            self.assertEqual(entry["hashes"], {"sha256": sha})
            self.assertEqual(link, (path, entry["requires-python"], entry["filename"]))
        _, other, second = feed.advertised(select("versions", "another"), BASE, IDS)
        self.assertEqual(len(other), 1)
        self.assertNotIn("requires-python", second["files"][0])

    def test_json_rejects_swapped_wheels_and_fragment(self):
        req = select("versions", "mixed")
        _, _, row = feed.advertised(req, BASE, IDS)
        self.assertEqual(feed.valid(req, {}, ledger.encode(row), BASE, IDS), (True, True))
        for key, value in row["files"][0].items():
            _, _, changed = feed.advertised(req, BASE, IDS)
            changed["files"][1][key] = value
            self.assertFalse(feed.valid(req, {}, ledger.encode(changed), BASE, IDS)[0])
        for value in (row["files"][0]["url"].split("#")[0], row["files"][0]["url"].replace(ROOT, GROUP)):
            row["files"][0]["url"] = value
            self.assertEqual(feed.valid(req, {}, ledger.encode(row), BASE, IDS), (False, True))
        for raw in (b"{", b'{"files":[], "files":[]}', b'{"meta":{"api-version":1},"files":[]}'):
            self.assertEqual(feed.valid(req, {}, raw, BASE, IDS), (False, False))

    def test_html_structure_and_escaped_requirements(self):
        req = select("versions", "default")
        title, links, _ = feed.advertised(req, BASE, IDS)
        raw = page(title, links)
        self.assertIn(b"&gt;=3.10,&lt;4", raw)
        self.assertEqual(feed.valid(req, {}, raw, BASE, IDS), (True, True))
        for changed in (page(title, links[::-1]), page(title, links[1:]), raw.replace(b"1.10.0", b"1.9.9"),
                        raw.replace(b"&lt;4", b"&lt;3"), raw.replace(b"Quartz._Tools", b"Other"),
                        raw.replace(b"<a ", b'<a download="1" '), raw.replace(b"</body>", b"<p/></body>"),
                        raw.replace(b"</h1>", b"</h1>extra"), raw.replace(b"<!DOCTYPE html>", b""),
                        raw.replace(b"<body>", b"<body><!--comment-->"), raw[:-4]):
            self.assertFalse(feed.valid(req, {}, changed, BASE, IDS)[0])

    def test_protocol_accept_and_challenge(self):
        for step, media in (("mixed", feed.JSON), ("latest", feed.JSON), ("default", feed.HTML)):
            req = select("index", step)
            fields = {"content-type": media + "; charset=utf-8", "vary": "Accept-Encoding, Accept"}
            self.assertTrue(feed.media_ok(req, fields))
            self.assertTrue(feed.protocol(req, fields))
            self.assertFalse(feed.protocol(req, {"vary": "Accept-Encoding"}))
            for wrong in (media, "application/json", media + "; charset=us-ascii"):
                self.assertFalse(feed.media_ok(req, {"content-type": wrong}))
        req = select("index", "html", "anonymous")
        fields = {"www-authenticate": 'Basic realm="GitLab Packages Registry"'}
        self.assertTrue(feed.protocol(req, fields))
        self.assertFalse(feed.protocol(req, {}))
        self.assertFalse(feed.protocol(select("index", "html"), fields | {"vary": "Accept"}))

    def test_partial_download_and_length(self):
        req = select("file", "range")
        data = feed.wheel("stable")
        chunk = data[-23:]
        fields = headers(chunk)
        fields["content-range"] = f"bytes {len(data)-23}-{len(data)-1}/{len(data)}"
        self.assertEqual(feed.valid(req, fields, chunk, BASE, IDS), (True, None))
        self.assertFalse(feed.valid(req, fields, data[:23], BASE, IDS)[0])
        for key in ("last-modified", "accept-ranges", "content-length", "content-range", "x-checksum-sha256"):
            self.assertFalse(feed.valid(req, fields | {key: "invalid"}, chunk, BASE, IDS)[0])
        req = select("file", "stable")
        replacement = data[:-1] + bytes([data[-1] ^ 1])
        self.assertEqual(feed.valid(req, headers(replacement), replacement, BASE, IDS), (False, True))

    def test_conditional_request_on_full_wheel_only(self):
        req = select("file", "visible")
        response = Mock(status=304, length=0)
        response.read.return_value = b""
        response.getheader.side_effect = {"last-modified": DATE}.get
        with patch.object(feed.client, "endpoint", return_value=21111), patch.object(feed.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            self.assertTrue(feed.cached(req, None, "fixture", IDS, DATE))
            sent = conn.return_value.request.call_args.args
            self.assertEqual(sent[:2], feed.target(req, IDS))
            self.assertEqual(sent[3]["If-Modified-Since"], DATE)
            self.assertFalse(feed.cached(req, None, "", IDS, "invalid"))
            with self.assertRaises(ValueError):
                feed.exchange(None, "", select("file", "range"), IDS, modified=DATE)
            response.read.return_value = b"x"
            self.assertFalse(feed.cached(req, None, "fixture", IDS, DATE))
            self.assertEqual(conn.return_value.request.call_count, 2)

    def test_transport_private_or_anonymous_without_redirect(self):
        response = Mock(status=302, length=0)
        response.read.return_value = b""
        response.getheader.side_effect = {"location": "https://example.invalid/"}.get
        with patch.object(feed.client, "endpoint", return_value=21111), patch.object(feed.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            for role in ("reporter", "anonymous"):
                req = select("index", "json", role)
                row, _ = feed.observe(req, Mock(base=BASE), {"reporter": "local", "anonymous": ""}, IDS)
                self.assertIn("location", row["differences"])
                self.assertIn("status", row["differences"])
                sent = conn.return_value.request.call_args.args[3]
                self.assertEqual(sent["Accept"], feed.JSON)
                if role == "anonymous":
                    self.assertNotIn("Authorization", sent)
                else:
                    self.assertEqual(base64.b64decode(sent["Authorization"].removeprefix("Basic ")), b"reporter:local")
            conn.assert_called_with("127.0.0.1", 21111, timeout=12)
            self.assertEqual(conn.call_count, 2)
            self.assertEqual(conn.return_value.request.call_count, 2)
            self.assertEqual(conn.return_value.close.call_count, 2)
            response.length = 1
            with self.assertRaises(ValueError):
                feed.exchange(None, "", req, IDS)

    def test_loopback_only(self):
        origin = Mock()
        origin.lease.base = "https://example.invalid"
        with patch.object(feed.http.client, "HTTPConnection") as factory:
            with self.assertRaises(ValueError):
                feed.exchange(origin, "fixture", select("publish", "low", "owner"), IDS)
            factory.assert_not_called()

    def test_reporter_verifies_each_write(self):
        for req in feed.writes():
            checks = feed.readbacks(req)
            self.assertEqual([c["name"] for c in checks], ["versions", "file"])
            self.assertTrue(all(r["role"] == "reporter" and r["key"] == req["key"] for r in checks))
            self.assertEqual(checks[1]["expected"], 404 if req["key"] in ("invalid", "denied") else 200)
            _, _, row = feed.advertised(checks[0], BASE, IDS)
            files = [f["filename"] for f in row["files"]]
            self.assertEqual(files, [feed.filename(key) for key in feed.PUBLISHED[:req["count"]]
                                     if feed.FILES[key][0] == feed.FILES[req["key"]][0]])
            self.assertEqual(feed.filename(req["key"]) in files, checks[1]["expected"] == 200)

    def test_repeated_and_denied_writes_require_both_readbacks(self):
        listing = {"content-type": feed.JSON + "; charset=utf-8", "vary": "Accept"}
        media = {"content-type": "application/json"}
        for req in (select("publish", "replace", "maintainer"), select("publish", "denied")):
            rejected = (req["expected"], media, ledger.encode(req["error"]))
            read, fetch = feed.readbacks(req)
            _, _, row = feed.advertised(read, BASE, IDS)
            original = feed.wheel(req["key"])
            correct = ((200, headers(original), original) if fetch["expected"] == 200
                       else (404, media, ledger.encode(fetch["error"])))
            changed = feed.wheel(req["key"], "replacement")
            for data, archive, ok in ((row, correct, True), (dict(row, files=[]), correct, False),
                                      (row, (200, headers(changed), changed), False)):
                responses = [rejected, (200, listing, ledger.encode(data)), archive]
                with patch.object(feed, "exchange", side_effect=responses) as send:
                    result, _ = feed.observe(req, Mock(base=BASE), {"maintainer": "m", "reporter": "r"}, IDS)
                self.assertEqual(send.call_count, 3)
                self.assertEqual([c.args[1] for c in send.call_args_list[1:]], ["r", "r"])
                self.assertEqual(result["differences"], [] if ok else ["alternate"])

    def test_group_release_urls_and_diagnostics(self):
        reads = list(feed.reads(group=True))
        self.assertEqual((len(reads), len(groups.ROUTES)), (49, 3))
        self.assertFalse(feed.ROUTES.keys() & groups.ROUTES.keys())
        self.assertNotEqual(groups.digest(), feed.digest())
        for req in reads:
            method, path = feed.target(req, IDS)
            self.assertEqual(method, "GET")
            key = feed.GROUP if req["role"] == "reporter" else "17"
            self.assertTrue(path.startswith(f"/api/v4/groups/{key}/-/packages/pypi/"))
        for name in ("index", "versions"):
            req = next(r for r in reads if r["name"] == name and r["step"] == "json")
            _, links, row = feed.advertised(req, BASE, IDS)
            self.assertTrue(all(link[0].startswith(GROUP + "/") for link in links))
            self.assertTrue(feed.valid(req, {}, ledger.encode(row), BASE, IDS)[0])
            if name == "versions":
                self.assertFalse(feed.valid(req, {}, ledger.encode(row).replace(GROUP.encode(), ROOT.encode()), BASE, IDS)[0])

    def test_group_query_requires_population(self):
        handles = {}
        with patch.object(feed, "observe", return_value=({"differences": ["alternate"]}, [])), \
                patch.object(feed, "run") as run:
            with self.assertRaises(ValueError):
                groups.read(None, {}, None, None, ids=IDS, handles=handles)
            run.assert_not_called()
        with patch.object(feed, "observe", return_value=({"differences": []}, [])) as seed, \
                patch.object(feed, "run") as run:
            for _ in range(2):
                groups.read(None, {}, None, None, ids=IDS, handles=handles)
            self.assertEqual([call.args[0]["key"] for call in seed.call_args_list], list(feed.PUBLISHED))
            self.assertEqual(run.call_count, 2)

    def test_replay_exposes_changed_200_per_role(self):
        data = capture()
        req = select("file", "visible")
        index = list(feed.requests(True)).index(req)
        data["reloaded"][index] = feed.project(req, 200, True, [], False, True, True, None, False)
        with self.assertRaises(ValueError):
            replay(data)
        data.update(unchanged=False, outcome="difference")
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {req["id"]: {
            "reloaded": {"t02.pypi.file.reporter": ["reloaded.visible"]}}})
        self.assertEqual([r["differences"] for r in links if r["differences"]], [["body", "conditional"]])

    def test_replay_rejects_unpinned_or_incomplete_observations(self):
        self.assertEqual(feed.digest(), binding.PYPI)
        with patch.object(feed.rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                feed.check_ce(None)
        data = capture()
        with self.assertRaises(ValueError):
            replay(data, nuget_scope=True)
        with patch.object(feed, "wheel", return_value=b"different"):
            with self.assertRaises(ValueError):
                replay(data)
        with self.assertRaises(ValueError):
            replay(dict(data, request_plan_sha256=groups.digest()))
        req = select("publish", "low", "owner")
        for shape, other in ((None, True), (True, None), (False, True)):
            with self.assertRaises(ValueError):
                feed.project(req, 201, True, [], True, shape, True, other, None)
        for status, body, validator in ((200, False, True), (304, True, True), (200, True, None)):
            with self.assertRaises(ValueError):
                feed.project(select("file", "visible"), status, True, [], body, True if status == 200 else None,
                             True, None, validator)
