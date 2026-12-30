"""Offline controls for the private CE file rehearsal. No lab, npm or live URLs."""
from base64 import b64encode
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha1, sha256, sha512
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import ce_package_import as files

BASE = "http://127.0.0.1:1234"
SCOPE = "/api/v4/projects/13"
PAYLOAD = b"private synthetic test bytes"
TIME = "2026-01-02T03:04:05Z"


def registry():
    versions = {}
    for version in files.TAGS.values():
        versions[version] = {
            "name": files.NAME, "version": version,
            "dist": {"tarball": f"{BASE}{SCOPE}/packages/npm/{files.NAME}/-/{files.NAME}-{version}.tgz",
                     "shasum": sha1(PAYLOAD).hexdigest(),
                     "integrity": "sha512-" + b64encode(sha512(PAYLOAD).digest()).decode()},
        }
    return {"name": files.NAME, "versions": versions, "dist-tags": dict(files.TAGS)}


def fixture():
    uploads = [{"id": number, "secret": str(number) * 32, "filename": "same.bin", "size": len(data),
                "created_at": TIME, "uploaded_by": {"id": 8}} for number, data in [(1, b"one"), (2, b"two")]]
    secure = {"id": 3, "name": "protected.bin", "owner_id": 8, "created_at": TIME,
              "checksum_algorithm": "sha256", "checksum": sha256(PAYLOAD).hexdigest()}
    packages = []
    objects = {"uploads": {1: b"one", 2: b"two"}, "secure_files": {3: PAYLOAD}, "packages": {}}
    for number, version in enumerate([*files.TAGS.values(), None], 4):
        npm = version is not None
        name = files.NAME if npm else "proof"
        filename = f"{name}-{version}.tgz" if npm else "proof.bin"
        row = {"id": number, "package_id": number + 10, "created_at": TIME, "size": len(PAYLOAD),
               "file_sha256": sha256(PAYLOAD).hexdigest(), "file_name": filename}
        objects["packages"][number] = PAYLOAD
        packages.append({"id": number + 10, "name": name, "version": version or "1.0.0", "creator_id": 8,
                         "package_type": "npm" if npm else "generic", "status": "default",
                         "created_at": TIME, "files": [row]})
    return {"project_id": 13, "source_instance": files.INSTANCE, "visibility": "private",
            "uploads": uploads, "secure_files": [secure], "packages": packages,
            "npm": {files.NAME: registry()}}, objects


class Controls(unittest.TestCase):
    def test_rejects_non_main_or_dirty_checkouts_before_the_lab(self):
        revision = "a" * 40
        valid = {"GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
                 "GITHUB_SHA": revision, "GITHUB_WORKSPACE": str(files.ROOT)}
        for change in ({"GITHUB_REF": "refs/heads/demo"}, {"GITHUB_EVENT_NAME": "push"}, {"GITHUB_SHA": "b" * 40},
                       {"GITHUB_WORKSPACE": "/tmp"}, {}):
            with patch.dict(files.os.environ, valid | change), patch.object(files.os, "chdir"), \
                    patch.object(files, "run", side_effect=[revision, "dirty checkout"]), \
                    patch.object(files, "baseline") as baseline, patch.object(files, "disposable") as lab:
                with self.assertRaises(ValueError):
                    files.exercise()
                lab.assert_not_called()
                baseline.assert_not_called()

    def test_missing_last_tarball_requires_a_specific_error_and_rollback(self):
        meta, _ = fixture()
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "npm-files").mkdir()
            path = folder / "npm-files/5.bin"
            path.write_bytes(PAYLOAD)

            def command(program, *args, **kwargs):
                self.assertFalse(path.exists())
                if program == files.BINARY:
                    return SimpleNamespace(returncode=1, stderr=error)
                self.assertEqual(program, "psql")
                return SimpleNamespace(stdout=rows)

            module = SimpleNamespace(smoke=SimpleNamespace(run=command))
            with patch.dict(files.sys.modules, {"run": module}), patch("builtins.print"):
                error, rows = b"open bytes for source package file 5", b"0"
                args = (["import-npm-packages"], meta["packages"][:2][::-1], folder, {"DATABASE_URL": "local"})
                files.missing_tarball(*args)
                self.assertEqual(path.read_bytes(), PAYLOAD)
                for error, rows in ((error, b"1"), (b"unrelated failure", b"0")):
                    with self.assertRaises(ValueError):
                        files.missing_tarball(*args)
                    self.assertEqual(path.read_bytes(), PAYLOAD)

    def test_require_complete_native_runs(self):
        summary = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 90 filtered out\n"
        with patch.object(files, "run", return_value=summary) as run, patch("builtins.print"):
            files.baseline()
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.args[:8], (
                "cargo", "test", "--offline", "--locked", "--package", "forge-server", "--test", "server"))
        for bad in ("", summary * 2, summary.replace("1 passed", "0 passed"), summary.replace("0 ignored", "1 ignored")):
            with patch.object(files, "run", return_value=bad), self.assertRaises(ValueError):
                files.baseline()

    def test_registry_rejects_misbound_versions_domains_tags_and_digests(self):
        tarballs = {version: PAYLOAD for version in files.TAGS.values()}
        data = registry()
        paths = files.package_paths(BASE, SCOPE, data, tarballs)
        self.assertEqual(len(set(paths.values())), 2)
        version = files.TAGS["latest"]
        for field in ("shasum", "integrity", "tarball"):
            bad = deepcopy(data)
            bad["versions"][version]["dist"][field] = "bad"
            with self.assertRaises(ValueError):
                files.package_paths(BASE, SCOPE, bad, tarballs)
        url = data["versions"][version]["dist"]["tarball"]
        for alternate in (url.replace(BASE, "https://example.invalid"), url.replace("13/", "14/"),
                          url + "?auth=private", url.replace("npm/", "npm/../"), url.replace("npm/", "npm/%2E%2E/")):
            bad = deepcopy(data)
            bad["versions"][version]["dist"]["tarball"] = alternate
            with self.assertRaises(ValueError):
                files.package_paths(BASE, SCOPE, bad, tarballs)
        for change in ({"dist-tags": {"latest": version}}, {"versions": {}}, {"name": "other"}):
            with self.assertRaises(ValueError):
                files.package_paths(BASE, SCOPE, data | change, tarballs)
        with self.assertRaises(ValueError):
            files.package_paths(BASE, SCOPE, data, tarballs | {version: b"tampered"})

    def test_denial_needs_a_client_error_and_no_private_body(self):
        files.denied(404, b"not found", [PAYLOAD])
        for status, body in [(200, b""), (302, b""), (500, b""), (404, b"leaked " + PAYLOAD),
                             (403, b64encode(PAYLOAD)), (403, sha256(PAYLOAD).hexdigest().encode())]:
            with self.assertRaises(ValueError):
                files.denied(status, body, [PAYLOAD])

    def test_upload_ids_recover_the_correct_shared_name_and_secret(self):
        meta, _ = fixture()
        posted = {row["id"]: "/uploads/" + row["secret"] + "/same.bin" for row in meta["uploads"]}
        rows = [{key: value for key, value in row.items() if key != "secret"} for row in meta["uploads"]]
        self.assertEqual(files.attachments(rows[::-1], posted, 8), meta["uploads"][::-1])
        for bad in ({}, {1: posted[1], 2: posted[1]}, posted | {1: "/uploads/../same.bin"},
                    posted | {2: posted[2] + "?query"}):
            with self.assertRaises(ValueError):
                files.attachments(rows, bad, 8)
        with self.assertRaises(ValueError):
            files.attachments(rows, posted, 9)

    def test_capture_does_not_follow_an_existing_metadata_root(self):
        meta, objects = fixture()
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            other = root / "other"
            other.mkdir()
            (root / "frozen").symlink_to(other, target_is_directory=True)
            with self.assertRaises(FileExistsError):
                files.prepare(root, meta, objects, TIME, TIME, 8)
            self.assertFalse(any(other.iterdir()))

    def test_real_preparation_binds_all_six_records_and_private_bytes(self):
        meta, objects = fixture()
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            folder = files.prepare(root, meta, objects, TIME, TIME, 8)
            inputs = files.upload_inputs(root, folder)
            frozen = inputs[inputs.index("--upload-metadata-root") + 1]
            self.assertEqual(frozen.resolve(strict=True), root / "frozen")
            self.assertEqual(frozen.stat().st_mode & 0o777, 0o700)
            source = frozen / "project-files/13/metadata.json"
            self.assertEqual(source.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(source.read_bytes()), meta)
            self.assertEqual(inputs[inputs.index("--metadata") + 1], folder / "uploads.ndjson")
            self.assertEqual(inputs[inputs.index("--source") + 1], folder / "uploads")
            index = json.loads((folder / "file-inventory.json").read_text())
            self.assertEqual(len(index["files"]), 6)
            self.assertTrue(all(row["owner"] == 8 and row["project_id"] == 13 for row in index["files"]))
            self.assertEqual((folder / "secure/3.bin").read_bytes(), PAYLOAD)
            self.assertEqual((folder / "secure/3.bin").stat().st_mode & 0o777, 0o600)
            self.assertNotIn(BASE, (folder / "npm.ndjson").read_text())
        for store, identity in (("secure_files", 3), ("packages", 4)):
            with tempfile.TemporaryDirectory() as work, self.assertRaises(ValueError):
                changed = deepcopy(objects)
                changed[store][identity] = b"x" * len(PAYLOAD)
                files.prepare(Path(work), meta, changed, TIME, TIME, 8)

    def test_revocation_reuses_every_link_and_proves_owner_and_token_still_work(self):
        meta, objects = fixture()
        registry_data = registry()
        routes = files.downloads(BASE, SCOPE, meta, objects, registry_data, renamed=True)
        self.assertEqual(len(routes), 14)
        old = "/root/original/uploads/" + "1" * 32 + "/same.bin"
        new = old.replace("original", "renamed")
        self.assertEqual(routes[old], routes[new])
        self.assertNotEqual(routes[old], routes[SCOPE + "/uploads/2"])

        def probe(failure=None, *, read_only=False):
            phase, hits = "outsider", set()

            def request(base, token, path, method="GET", data=None, media=None):
                nonlocal phase
                self.assertEqual(base, BASE)
                if path == files.USER:
                    reader = 12 if failure == "identity" and phase == "revoked" else 9
                    return 200, json.dumps({"id": 8 if token == "owner" else reader}).encode()
                if read_only:
                    self.assertEqual(method, "GET")
                if method == "POST":
                    self.assertEqual((token, path), ("owner", SCOPE + "/members"))
                    phase = "member"
                    return 201, b'{"id":9,"access_level":40}'
                if method == "DELETE":
                    self.assertEqual((token, path), ("owner", SCOPE + "/members/9"))
                    phase = "revoked"
                    return 204, b""
                hits.add((phase, token, path))
                if phase == "revoked" and path == old:
                    if token == "peer" and failure == "leak":
                        return 404, routes[old]
                    if token == "owner" and failure == "deleted":
                        return 404, b"missing"
                if token == "peer" and phase != "member":
                    return 404, b"missing"
                if path in routes:
                    if path == new and failure == "changed":
                        return 200, b"bad"
                    return 200, routes[path]
                listing = {files.METADATA: registry_data, files.DIST_TAGS: files.TAGS, "/uploads": meta["uploads"],
                           "/secure_files": meta["secure_files"]}
                return 200, json.dumps(listing[path[len(SCOPE):]]).encode()

            with patch.object(files, "request", side_effect=request), patch.object(files, "installs") as installs, \
                    patch("builtins.print"):
                files.check_access(None, "restored", BASE, "owner", "peer", meta, objects, read_only=read_only)
                if read_only:
                    installs.assert_called_once_with(None, BASE, SCOPE, "owner")
                    for actor in ("owner", "peer"):
                        self.assertTrue(all(("outsider", actor, path) in hits for path in routes))
                    return
                self.assertEqual(installs.call_count, 2)
                self.assertTrue(installs.call_args.kwargs["revoked"])
            for state, token in (("outsider", "peer"), ("member", "peer"), ("revoked", "peer"), ("revoked", "owner")):
                self.assertTrue(all((state, token, path) in hits for path in routes))

        probe()
        probe(read_only=True)
        with self.assertRaises(ValueError):
            probe("changed", read_only=True)
        for failure in ("identity", "leak", "deleted", "changed"):
            with self.assertRaises(ValueError):
                probe(failure)

    def test_restore_withholds_import_inputs_until_the_independent_read_finishes(self):
        meta, objects = fixture()
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            root = directory / "restored"
            originals = [directory / name for name in ("frozen", "prepared")]
            for index, path in enumerate(originals):
                path.mkdir()
                (path / "marker").write_text(str(index))

            def isolated():
                self.assertTrue(all(not path.exists() for path in originals))

            def restore(binary, command, *args, **kwargs):
                isolated()
                self.assertEqual((binary, command), (files.BINARY, "restore"))
                self.assertEqual(args, ("--source", directory / "backup", "--repos", root / "repos"))
                events.append("restore")

            @contextmanager
            def serve(*args, **kwargs):
                isolated()
                events.append("start")
                yield BASE

            def check(path, phase, base, owner, peer, metadata, data, *, read_only):
                isolated()
                self.assertTrue(read_only)
                self.assertEqual((path, phase, base), (directory, "restored-before-replay", BASE))
                events.append("read")
                if broken:
                    raise ValueError("damaged backup")

            module = SimpleNamespace(smoke=SimpleNamespace(run=restore, application=serve))
            project = {"path_with_namespace": "root/renamed", "visibility": "private"}
            with patch.dict(files.sys.modules, {"run": module}), patch.object(files, "api", return_value=project), \
                    patch.object(files, "check_access", side_effect=check):
                for broken in (False, True):
                    events = []
                    args = directory, root, {}, "owner", "peer", meta, objects
                    if broken:
                        with self.assertRaisesRegex(ValueError, "damaged backup"):
                            files.restore_and_verify(*args)
                    else:
                        files.restore_and_verify(*args)
                    self.assertEqual(events, ["restore", "start", "read"])
                    self.assertEqual([(path / "marker").read_text() for path in originals], ["0", "1"])

    def test_npm_isolates_credentials_and_cache_and_rejects_transport_failures(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "client"
            folder.mkdir()
            caches = set()

            def install(args, *, cwd, env, **kwargs):
                self.assertEqual(cwd, folder)
                self.assertEqual(env["QA_NPM_TOKEN"], "synthetic-token")
                self.assertNotIn("synthetic-token", str(args))
                self.assertNotIn("synthetic-token", Path(env["NPM_CONFIG_USERCONFIG"]).read_text())
                self.assertIn("--ignore-scripts", args)
                self.assertEqual(env["NO_PROXY"], "127.0.0.1")
                cache = Path(args[args.index("--cache") + 1])
                self.assertFalse(cache.exists())
                caches.add(cache)
                return files.subprocess.CompletedProcess(args, 1, b"", error)

            with patch.object(files.subprocess, "run", side_effect=install):
                error = b"npm error code E404"
                files.npm(BASE, SCOPE, "synthetic-token", "install", cwd=folder, denied_read=True)
                for error in (b"network disconnected", b"npm error code E401", b"npm error code E500"):
                    with self.assertRaises(ValueError):
                        files.npm(BASE, SCOPE, "synthetic-token", "install", cwd=folder, denied_read=True)
                self.assertEqual(len(caches), 4)
                self.assertTrue(all(not path.parent.exists() for path in caches))
                with self.assertRaises(ValueError):
                    files.npm("https://example.invalid", SCOPE, "synthetic-token", "install", cwd=folder)

    def test_package_replay_requires_identical_mappings_and_all_files(self):
        meta, _ = fixture()
        packages = meta["packages"][:2]
        result = {"packages": [{"action": "created", "source_package": n + 10, "package_id": n + 20,
                                "files": [{"source_file": n, "file_id": n + 30}]} for n in (4, 5)]}
        mappings = files.receipt(packages, result)
        for item in result["packages"]:
            item["action"] = "unchanged"
        self.assertEqual(files.receipt(packages, result, mappings), mappings)
        for change in ({"action": "created"}, {"files": []}, {"package_id": 99}, {"source_package": 15}):
            bad = deepcopy(result)
            bad["packages"][0].update(change)
            with self.assertRaises(ValueError):
                files.receipt(packages, bad, mappings)


if __name__ == "__main__":
    unittest.main()
