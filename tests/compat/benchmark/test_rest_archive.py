"""Offline controls for T02 archive selections and HTTP validators."""

import bz2
from copy import deepcopy
import gzip
import io
from pathlib import Path
import stat
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
import zipfile

import ledger
import rest
import rest_archive as feed
import rest_archive_git as git
import rest_local
import rest_tag_bindings as binding

TAG = '"' + 'a' * 32 + '"'
OTHER = '"' + 'b' * 32 + '"'


def capture():
    data = dict(format_version=1, ce_sha=ledger.CE, driver_dirty=False, driver_sha="2" * 40,
                source_sha_declared="3" * 40, binary_sha256="4" * 64, postgres="17.12", commit="5" * 40,
                stage="finished", outcome="local_match", paired=False, blocked_legs=list(ledger.LEGS),
                behavioral_passes=0, unchanged=True, request_plan_sha256=feed.digest(),
                routes=list(feed.ROUTES), mode=feed.MODE)
    for phase in ("initial", "reloaded"):
        rows = data[phase] = []
        for req in feed.requests(False):
            status = req["expected"]
            get = status == 200 and not req["head"]
            rows.append(feed.project(req, status, True, [], True, True if status == 200 else None,
                                     True if get else None, True, True, True, True if status < 400 else None,
                                     True if get else None, True if req["condition"] else None))
    return data


def replay(data, **options):
    return binding.replay(data, "3" * 40, "4" * 64, "2" * 40, archive_scope=True, **options)


def zipdata(entries, sha=feed.SHAS["tip"]):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as stream:
        stream.comment = sha.encode()
        for name, (kind, executable, raw) in entries.items():
            info = zipfile.ZipInfo(name + ("/" if kind == "dir" else ""), date_time=(2024, 1, 1, 0, 0, 0))
            info.create_system = 3
            mask = {"dir": stat.S_IFDIR, "link": stat.S_IFLNK, "file": stat.S_IFREG}[kind]
            info.external_attr = (mask | (0o755 if executable or kind == "dir" else 0o644)) << 16
            stream.writestr(info, raw)
    return data.getvalue()


def headers(req, tag=TAG):
    result = {"etag": tag, "cache-control": feed.policy(req)}
    if req["expected"] != 304:
        ext = (req["ext"] or "tar.gz") if req["head"] else feed.CODECS[req["ext"]]
        name = feed.prefix(req) + "." + ext
        result["content-type"] = feed.media(req)
        result["content-disposition"] = f'attachment; filename="{name}"'
        if req["head"]:
            result["content-disposition"] += "; filename*=UTF-8''" + name
        else:
            result["content-transfer-encoding"] = "binary"
    return result


class Archive(TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name) / "fixture"
        cls.shas = git.fixture(root, rest_local.git_ops)
        cls.trees = {}
        for req in feed.requests(False):
            spec = feed.selection(req)
            if req["expected"] == 200 and not req["head"] and spec not in cls.trees:
                key, prefix, path, excluded = spec
                cls.trees[spec] = git.reference(root, rest_local.git_ops, key, cls.shas[key], prefix, path, excluded)
        cls.tar = rest_local.git_ops._local(root, rest_local.git_ops._environment(root), "archive", "--format=tar",
                                           "--prefix=" + feed.prefix(feed.item("default")) + "/", cls.shas["tip"])

    def test_schedule_and_aliases(self):
        plan = list(feed.requests(False))
        self.assertEqual(plan, list(feed.requests(True)))
        self.assertEqual(len(plan), 100)
        self.assertEqual(len(feed.CODECS), 11)
        for method in ("HEAD", "GET"):
            self.assertEqual({req["ext"] for req in plan if feed.target(req, 47)[0] == method}, feed.CODECS.keys())
        cases, links = replay(capture())
        self.assertEqual((len(cases), len(links)), (7, 200))
        self.assertEqual(len(list(ledger.plan_steps(cases))), 200 * len(ledger.LEGS))
        self.assertEqual(binding.route_gaps(links), {})

    def test_roles_and_inventory_key(self):
        cases, _ = replay(capture())
        row = dict(id=feed.ROUTE, kind="rest", domain="W03", suite="T02", route_catalog=rest.CAPTURE,
                   disposition="required", exclusion=None, required_legs=list(ledger.LEGS), fixture=None,
                   roles=[], data_states=[], scenario_ids=[], clients=[])
        update = binding.bind(row, cases, feed.ROUTE)
        self.assertEqual(update["roles"], sorted(feed.ROLES))
        with self.assertRaises(ValueError):
            binding.bind(row, cases[:-1], feed.ROUTE)
        with self.assertRaises(ValueError):
            binding.bind(row | update, cases, feed.ROUTE)
        with self.assertRaises(ValueError):
            binding.bind(dict(row, domain="W08"), cases, feed.ROUTE)
        with self.assertRaises(ValueError):
            binding.bind(row, cases, feed.ROUTE.replace("GET ", "HEAD "))

    def test_targets_and_percent_encoding(self):
        steps = {r["step"]: r for r in feed.requests(False)}
        self.assertEqual(feed.target(steps["default"], 47), ("GET", "/api/v4/projects/47/repository/archive"))
        request = feed.target(steps["file"], 47)[1]
        self.assertIn("/projects/t02-archives%2Fsample/repository/archive.zip?", request)
        self.assertIn("docs%2Fchapter%2Fguide%20%2Bintro.txt", request)
        for step, key, values in (("comma", "exclude_paths", ["docs,README.md"]),
                                  ("array", "exclude_paths[]", ["docs", "README.md"]),
                                  ("mixed", "exclude_paths[]", ["docs,README.md"]),
                                  ("empty-path", "path", [""]), ("pointers", "include_lfs_blobs", ["false"])):
            url = feed.target(steps[step], 47)[1]
            self.assertEqual(parse_qs(urlsplit(url).query, keep_blank_values=True), {key: values})

    def test_different_branch_and_tag_with_identical_names(self):
        self.assertEqual(self.shas, feed.SHAS)
        steps = {r["step"]: r for r in feed.requests(False)}
        for key, step, namespace in (("base", "tag", "tags"), ("tip", "branch", "heads")):
            req = steps[step]
            self.assertEqual(req["ref"], "topic/shared")
            self.assertEqual(req["ref_type"], namespace)
            self.assertEqual(feed.REFS[f"refs/{namespace}/topic/shared"], feed.SHAS[key])
            self.assertEqual(feed.prefix(req), "sample-topic-shared-" + feed.SHAS[key])
            self.assertEqual(feed.prefix(req), feed.prefix(steps["qualified-" + step]))
            tree = self.trees[feed.selection(req)]
            self.assertIn(feed.prefix(req) + "/" + key + "-only.txt", tree)
            self.assertEqual(tree[feed.prefix(req) + "/" + git.STAMP][-1], f"Revision {feed.SHAS[key]}\n".encode())

    def test_export_attributes_and_modes(self):
        req = feed.item("all")
        tree = self.trees[feed.selection(req)]
        entries = {name.removeprefix(feed.prefix(req) + "/"): entry for name, entry in tree.items()}
        self.assertNotIn(git.IGNORED, entries)
        self.assertEqual(entries[git.PROGRAM][:2], ("file", True))
        self.assertEqual(entries[git.LINK], ("link", False, b"chapter/guide +intro.txt"))
        self.assertEqual(entries["docs/chapter/empty"], ("file", False, b""))
        self.assertEqual(entries[git.LFS][-1], git.POINTER)
        self.assertEqual(entries[git.STAMP][-1], f"Revision {feed.SHAS['tip']}\n".encode())

    def test_filters_and_exact_paths(self):
        steps = {r["step"]: r for r in feed.requests(False)}
        for step in ("comma", "array", "permutation", "duplicate", "spaces", "mixed"):
            req = steps[step]
            self.assertEqual(feed.selection(req), feed.selection(steps["comma"]))
            paths = {path.removeprefix(feed.prefix(req) + "/") for path in self.trees[feed.selection(req)]}
            self.assertIn("docs-other/index.txt", paths)
            self.assertNotIn("docs", paths)
            self.assertNotIn("README.md", paths)
            self.assertNotIn(git.GUIDE, paths)
        tree = self.trees[feed.selection(steps["file"])]
        self.assertEqual([k for k, value in tree.items() if value[0] == "file"],
                         [feed.prefix(steps["file"]) + "/" + git.GUIDE])

    def test_gzip_bzip_and_tar_framing(self):
        expected = feed.SHAS["tip"], self.trees[feed.selection(feed.item("default"))]
        for codec, data in (("tar", self.tar), ("tar.gz", gzip.compress(self.tar)), ("tar.bz2", bz2.compress(self.tar))):
            self.assertEqual(git.decode(data, codec), expected)
            for wrong in (b"", b"error", data[:-1], data + b"extra", data[1:]):
                self.assertIsNone(git.decode(wrong, codec))
        self.assertIsNone(git.decode(self.tar + self.tar, "tar"))
        self.assertIsNone(git.decode(gzip.compress(self.tar * 20), "tar.gz"))
        self.assertIsNone(git.decode(bz2.compress(self.tar * 20), "tar.bz2"))

    def test_zip_commit_and_payload_independently(self):
        req = feed.item("zip", "zip")
        key, prefix, path, excluded = feed.selection(req)
        entries = git.expected(key, self.shas[key], prefix, path, excluded, True)
        raw = zipdata(entries)
        self.assertEqual(feed.compare(req, raw, self.trees), (True, True, True))
        self.assertEqual(feed.compare(req, zipdata(entries, self.shas["base"]), self.trees), (True, True, False))
        for path, entry in ((git.PROGRAM, ("file", False, entries[prefix + "/" + git.PROGRAM][2])),
                            (git.LFS, ("file", False, git.POINTER)), (git.LINK, ("file", False, b"similar")),
                            (git.IGNORED, ("file", False, b"extra")), (git.GUIDE, ("file", False, b"stale"))):
            altered = zipdata(entries | {prefix + "/" + path: entry})
            self.assertEqual(feed.compare(req, altered, self.trees), (False, True, True))
        missing = entries.copy()
        del missing[prefix + "/docs/chapter/empty"]
        self.assertEqual(feed.compare(req, zipdata(missing), self.trees), (False, True, True))
        for bad in (raw[:-1], raw + b"extra", raw.replace(b"Executable", b"executable"), self.tar):
            self.assertEqual(feed.compare(req, bad, self.trees), (False, False, False))

    def test_lfs_marker_and_object_must_not_alias(self):
        req = feed.item("pointers", "tar", include_lfs=False)
        self.assertEqual(feed.compare(req, self.tar, self.trees), (True, True, True))
        self.assertEqual(feed.compare(dict(req, include_lfs=True), self.tar, self.trees), (False, True, True))
        self.assertEqual(ledger.digest(git.OBJECT), git.OID)
        self.assertIn(f"oid sha256:{git.OID}\nsize {len(git.OBJECT)}\n".encode(), git.POINTER)
        self.assertNotEqual(feed.variant(req), feed.variant(dict(req, include_lfs=True)))

    def test_duplicate_names_and_empty_tree(self):
        members = {}
        git.record(members, "sample/name", "file", False, b"")
        for name in ("sample/name", "sample//other", "sample/./other", "/sample", ""):
            with self.assertRaises(ValueError):
                git.record(members, name, "file", False, b"")
        with self.assertRaises(ValueError):
            git.expected("tip", self.shas["tip"], "project", "missing", (), False)

    def test_cache_policy_and_validators(self):
        base, snapshot = feed.item("default"), feed.item("new", ref=self.shas["tip"])
        self.assertTrue(feed.policy(base).startswith("max-age=60, private,"))
        self.assertTrue(feed.policy(snapshot).startswith("max-age=3600, private,"))
        self.assertEqual(feed.policy(feed.item("tag", ref="v1", key="base")), feed.policy(base))
        tags = {}
        self.assertEqual(feed.transport(base, headers(base), b"data", tags), (True,) * 5)
        for field, value, index in (("content-disposition", 'attachment; filename="wrong"', 0),
                                    ("x-commit-id", self.shas["base"], 0), ("cache-control", "public", 1),
                                    ("etag", "W/" + TAG, 2), ("etag", OTHER, 3),
                                    ("content-length", "2", 4), ("content-transfer-encoding", "base64", 4)):
            self.assertFalse(feed.transport(base, headers(base) | {field: value}, b"data", tags.copy())[index])
        for changed in (snapshot, feed.item("zip", "zip"), feed.item("filtered", excluded=("docs",)),
                        feed.item("path", path="docs"), feed.item("pointer", include_lfs=False)):
            self.assertFalse(feed.transport(changed, headers(changed), b"data", tags.copy())[3])
            self.assertTrue(feed.transport(changed, headers(changed, OTHER), b"data", tags.copy())[3])

    def test_head_and_get_distinct_content_dispositions_for_alias(self):
        req = feed.item("alias", "tgz")
        head = dict(req, head=True)
        self.assertTrue(headers(req)["content-disposition"].endswith('.tar.gz"'))
        self.assertTrue(headers(head)["content-disposition"].endswith(".tgz"))
        self.assertTrue(feed.transport(req, headers(req), b"data", {})[0])
        self.assertTrue(feed.transport(head, headers(head), b"", {})[0])
        self.assertFalse(feed.transport(head, headers(req), b"", {})[0])
        self.assertEqual(feed.compare(head, b"data", self.trees), (False, None, None))

    def test_missing_etag_cannot_fabricate_a_conditional_check(self):
        req = feed.item("revalidate", condition="same", status=304)
        fields = headers(req)
        with patch.object(feed, "exchange", return_value=(304, fields, b"")) as wire:
            row, _ = feed.observe(None, {"reporter": ""}, 47, req, self.trees, {})
            self.assertNotIn("If-None-Match", wire.call_args.args[3])
            self.assertIn("condition", row["differences"])
            for kind, value in (("wildcard", "*"), ("same", TAG), ("list", '"other", W/' + TAG)):
                tags = {feed.variant(req): TAG}
                row, _ = feed.observe(None, {"reporter": ""}, 47, dict(req, condition=kind), self.trees, tags)
                self.assertEqual(wire.call_args.args[3]["If-None-Match"], value)
                self.assertFalse(row["differences"])

    def test_missing_and_malformed_error_contracts(self):
        for req in feed.requests(False):
            if req["expected"] < 400 or req["head"]:
                continue
            raw = b"Not Found\n" if req.get("plain") else ledger.encode(req["error"])
            self.assertTrue(feed.compare(req, raw, self.trees)[0])
            for wrong in (b"{}", b"not found", b'{"message":"a","message":"b"}', b"null"):
                self.assertFalse(feed.compare(req, wrong, self.trees)[0])
            self.assertFalse(feed.transport(req, {"etag": TAG}, raw, {})[2])
            self.assertFalse(feed.transport(req, {"content-disposition": "attachment"}, raw, {})[0])

    def test_loopback_only_and_incomplete_response(self):
        origin = Mock()
        origin.lease.base = "https://example.invalid"
        with patch.object(feed.http.client, "HTTPConnection") as factory:
            with self.assertRaises(ValueError):
                feed.lfs(origin, "fixture", "GET")
            factory.assert_not_called()
            response = Mock(status=200, length=1)
            response.read.return_value = b"data"
            factory.return_value.getresponse.return_value = response
            with patch.object(feed.client, "endpoint", return_value=21111):
                with self.assertRaises(ValueError):
                    feed.exchange(None, "GET", "/api/v4/projects/47/repository/archive", {})
                factory.assert_called_once_with("127.0.0.1", 21111, timeout=15)
                factory.return_value.close.assert_called_once()

    def test_redirect_is_not_followed(self):
        response = Mock(status=302, length=0)
        response.read.return_value = b""
        response.getheader.side_effect = {"location": "https://example.invalid/"}.get
        with patch.object(feed.client, "endpoint", return_value=21111), patch.object(feed.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = response
            for role in ("anonymous", "reporter"):
                req = feed.item("default", role=role)
                row, _ = feed.observe(None, {"reporter": "local"}, 47, req, self.trees, {})
                self.assertIn("status", row["differences"])
                self.assertIn("location", row["differences"])
                self.assertEqual("PRIVATE-TOKEN" in conn.return_value.request.call_args.args[3], role == "reporter")
            self.assertEqual(conn.call_count, 2)
            self.assertEqual(conn.return_value.close.call_count, 2)

    def test_single_role_failure_survives_roll_up(self):
        data = capture()
        req = next(r for r in feed.requests(False) if r["role"] == "developer" and r["step"] == "zip")
        index = list(feed.requests(False)).index(req)
        data["reloaded"][index] = feed.project(req, 200, True, [], False, True, True, True, True, True, True, True, None)
        with self.assertRaises(ValueError):
            replay(data)
        data.update(outcome="difference", unchanged=False)
        _, links = replay(data)
        self.assertEqual(binding.route_gaps(links), {feed.ROUTE: {
            "reloaded": {"t02.archive.developer": ["reloaded.zip"]}}})
        self.assertEqual([r["differences"] for r in links if r["differences"]], [["body"]])

    def test_real_archive_required_per_format_and_role(self):
        valid = capture()
        feed.require_downloads(valid)
        for phase in ("initial", "reloaded"):
            for field, value in (("ext", "tbz"), ("key", "base"), ("role", "maintainer"), ("include_lfs", False)):
                data = deepcopy(valid)
                for req, row in zip(feed.requests(False), data[phase], strict=True):
                    if req.get(field) == value:
                        row["body_ok"] = False
                with self.assertRaises(ValueError):
                    feed.require_downloads(data)

    def test_changed_plans_and_edited_captures(self):
        self.assertEqual(feed.digest(), binding.ARCHIVE)
        with patch.object(feed.rest, "git_blob", return_value=b"changed"):
            with self.assertRaises(ValueError):
                feed.check_ce(None)
        data = capture()
        with self.assertRaises(ValueError):
            replay(data, maven_scope=True)
        with patch.dict(feed.CODECS, tgz="zip"):
            with self.assertRaises(ValueError):
                replay(data)
        for key, wrong in (("schema_ok", None), ("etag_ok", False), ("commit_ok", 1), ("condition_ok", True),
                           ("variant_ok", None), ("filename_ok", None), ("transfer_ok", False), ("body_ok", False)):
            changed = deepcopy(data)
            changed["initial"][0][key] = wrong
            with self.assertRaises(ValueError):
                replay(changed)
        for phase in ("initial", "reloaded"):
            with self.assertRaises(ValueError):
                replay(data | {phase: data[phase][:-1]})

    def test_shared_name_and_explicit_default_kind(self):
        steps = {r["step"]: r for r in feed.requests(False)}
        self.assertEqual(feed.selection(steps["shared"]), feed.selection(steps["tag"]))
        self.assertNotEqual(feed.selection(steps["shared"]), feed.selection(steps["branch"]))
        self.assertEqual(feed.target(steps["default-kind"], 47)[1].split("?")[1], "ref_type=heads")
        self.assertEqual(feed.selection(steps["default-kind"]), feed.selection(steps["default"]))
        self.assertEqual(feed.prefix(steps["empty-path"]), feed.prefix(steps["default"]) + "-")

    def test_weak_etag_visible_while_revalidation_still_works(self):
        req = feed.item("default")
        tags = {}
        result = feed.transport(req, headers(req, "W/" + TAG), b"data", tags)
        self.assertEqual(result, (True, True, False, True, True))
        self.assertEqual(feed.validator(dict(req, condition="strong"), tags), TAG)
        conditional = dict(req, expected=304, condition="list")
        self.assertEqual(feed.validator(conditional, tags), '"other", W/' + TAG)
        self.assertEqual(feed.transport(conditional, headers(conditional, "W/" + TAG), b"", tags),
                         (True, True, False, True, None))
        collision = feed.item("pointer", include_lfs=False)
        self.assertFalse(feed.transport(collision, headers(collision, "W/" + TAG), b"data", tags)[3])
        self.assertNotIn(feed.variant(collision), tags)
        self.assertTrue(feed.transport(req, headers(req, "W/" + TAG), b"data", tags)[3])

    def test_role_denials_must_precede_conditional_status(self):
        for role in ("guest", "outsider", "anonymous"):
            req = feed.item("wildcard", role=role, condition="wildcard", status=304)
            self.assertEqual(req["expected"], 403 if role == "guest" else 404)
            with patch.object(feed, "exchange", return_value=(304, {"etag": TAG}, b"")):
                row, _ = feed.observe(None, {role: "local"}, 47, req, self.trees, {})
            for field in ("status", "body", "condition", "etag"):
                self.assertIn(field, row["differences"])

    def test_lfs_upload_verify_and_recheck(self):
        with patch.object(feed, "exchange", side_effect=[(200, {}, b""), (200, {}, b"{}"), (200, {}, git.OBJECT)]) as wire:
            for method in ("PUT", "POST", "GET"):
                feed.lfs(None, "local", method)
            put, verify, get = wire.call_args_list
            self.assertEqual(put.args[-1], git.OBJECT)
            self.assertEqual(ledger.decode(verify.args[-1]), dict(oid=git.OID, size=len(git.OBJECT)))
            self.assertEqual(get.args[2], f"/{feed.PATH}.git/info/lfs/objects/{git.OID}")
            self.assertEqual(verify.args[2], get.args[2] + "/verify")
            self.assertEqual(put.args[2], get.args[2] + "/" + str(len(git.OBJECT)))
        for bad in ((200, {}, git.POINTER), (200, {}, git.OBJECT[:-1]), (404, {}, git.OBJECT)):
            with patch.object(feed, "exchange", return_value=bad):
                with self.assertRaises(ValueError):
                    feed.lfs(None, "local", "GET")

    def test_changed_remote_refs_block_archive_reads(self):
        with patch.object(feed, "exchange") as wire:
            with self.assertRaises(ValueError):
                feed.read(None, {"owner": "local"}, None, None, ids={"project": 47}, handles={},
                          read_refs=lambda timeout: self.shas["base"] + "\trefs/heads/main\n")
            wire.assert_not_called()

    def test_wrong_commit_does_not_supply_future_validator(self):
        req = feed.item("zip", "zip")
        key, prefix, path, excluded = feed.selection(req)
        entries = git.expected(key, self.shas[key], prefix, path, excluded, True)
        tags = {}
        raw = zipdata(entries, self.shas["base"])
        with patch.object(feed, "exchange", return_value=(200, headers(req), raw)):
            row, _ = feed.observe(None, {"reporter": "local"}, 47, req, self.trees, tags)
        self.assertEqual(row["differences"], ["commit"])
        self.assertFalse(tags)
        with patch.object(feed, "exchange", return_value=(200, headers(req), zipdata(entries))):
            row, _ = feed.observe(None, {"reporter": "local"}, 47, req, self.trees, tags)
        self.assertFalse(row["differences"])
        self.assertEqual(tags, {feed.variant(req): TAG})
