"""Exercise release gates with in-memory registries and disposable packages."""

import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
import archive
import github_release
import registry
import release

SHA = "a" * 40
VERSION = archive.version()
CONFIGS = {arch: f"sha256:{i:064x}" for i, arch in enumerate(archive.ARCHES, 1)}


class GuardTests(unittest.TestCase):
    def test_require_exact_successful_main_push(self):
        run = dict(
            branch="main",
            event="push",
            head_branch="main",
            head_sha=SHA,
            conclusion="success",
            id=1,
        )
        release.check_quality(run, SHA)
        for key, value in (
            ("conclusion", "failure"),
            ("event", "pull_request"),
            ("head_sha", "b" * 40),
            ("head_branch", "other"),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                release.check_quality(dict(run, **{key: value}), SHA)

    def test_foreign_tag_and_wrong_version(self):
        release.check_tag(None, SHA)
        release.check_tag({"type": "commit", "sha": SHA}, SHA)
        with self.assertRaises(ValueError):
            release.check_tag({"type": "commit", "sha": "b" * 40}, SHA)
        with self.assertRaises(ValueError):
            release.check_inputs(SHA, SHA, "999.0.0")

    def test_ce_notices_and_inventory(self):
        import zipfile

        with zipfile.ZipFile(archive.ROOT / "web/ce.zip") as package:
            files = {
                name: package.read(name)
                for name in package.namelist()
                if name.startswith(("licenses/", "provenance/"))
            }
        archive.check_ce(files.__getitem__)
        for name in (
            "licenses/GITLAB-FOSS-LICENSE.txt",
            "licenses/OMNIBUS-LICENSE.txt",
            "provenance/package.json",
            "provenance/yarn.lock",
        ):
            with self.subTest(name=name):
                original = files.pop(name)
                with self.assertRaises(KeyError):
                    archive.check_ce(files.__getitem__)
                files[name] = b"!" + original[1:]
                with self.assertRaisesRegex(ValueError, "CE file mismatch"):
                    archive.check_ce(files.__getitem__)
                files[name] = original

    def test_invalid_archive(self):
        root = f"gitcrab-v{VERSION}-linux-amd64"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "archive.tar.gz"
            with self.assertRaises(FileNotFoundError):
                archive.validate(path, VERSION, "amd64", SHA)
            for name in (
                "/absolute",
                f"{root}/../escape",
                f"{root}/bin/alias",
                f"{root}/bin/forge-server",
            ):
                with self.subTest(name=name), tarfile.open(path, "w:gz") as tar:
                    item = tarfile.TarInfo(name)
                    if "bin/" in name:
                        item.type, item.linkname = tarfile.SYMTYPE, "../outside"
                    tar.addfile(item)
                with self.assertRaisesRegex(ValueError, "Unsafe"):
                    archive.validate(path, VERSION, "amd64", SHA)

    def test_missing_license_and_wrong_arch(self):
        root = f"gitcrab-v{VERSION}-linux-amd64"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "archive.tar.gz"
            with tarfile.open(path, "w:gz") as tar:
                for name, data in [
                    ("bin/gitcrab", b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00"),
                    ("README.md", b"test"),
                ]:
                    item = tarfile.TarInfo(f"{root}/{name}")
                    item.size, item.mode = len(data), 0o755
                    tar.addfile(item, io.BytesIO(data))
                item = tarfile.TarInfo(f"{root}/bin/forge-server")
                item.type, item.linkname = tarfile.SYMTYPE, "gitcrab"
                tar.addfile(item)
            with self.assertRaisesRegex(KeyError, "LICENSE"):
                archive.validate(path, VERSION, "amd64", SHA)
            with self.assertRaisesRegex(ValueError, "Unsafe path"):
                archive.validate(path, VERSION, "arm64", SHA)


class DraftTests(unittest.TestCase):
    def test_only_confirmed_publication_emits_attempt(self):
        tag = f"v{VERSION}"
        draft = dict(
            id=42,
            tag_name=tag,
            prerelease=True,
            draft=True,
            body="notes",
            name=f"GitCrab {tag}",
            html_url="https://example.invalid/release",
            assets=[],
        )
        published = dict(draft, draft=False)
        responses = {
            f"git/matching-refs/tags/{tag}": [{"ref": f"refs/tags/{tag}"}],
            f"git/ref/tags/{tag}": {"object": {"type": "commit", "sha": SHA}},
            "releases/42": draft,
        }
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                "os.environ", GITHUB_OUTPUT=f"{tmp}/output", GITHUB_RUN_ATTEMPT="3"
            ),
            patch.object(github_release, "existing", return_value=draft) as existing,
            patch.object(github_release, "api", side_effect=responses.__getitem__),
            patch.object(github_release, "gate"),
            patch.object(github_release, "gh") as writes,
        ):
            output = Path(tmp) / "output"
            output.write_text("other=value\n")
            writes.side_effect = [
                subprocess.CalledProcessError(1, "gh"),
                json.dumps(draft),
                json.dumps(published),
            ]
            with self.assertRaises(subprocess.CalledProcessError):
                github_release.finish(tag, SHA, "notes", {})
            with self.assertRaisesRegex(ValueError, "Expected published prerelease"):
                github_release.finish(tag, SHA, "notes", {})
            self.assertEqual(output.read_text(), "other=value\n")

            github_release.finish(tag, SHA, "notes", {})
            self.assertEqual(output.read_text(), "other=value\npublished_attempt=3\n")
            existing.return_value = published
            with patch.dict("os.environ", GITHUB_RUN_ATTEMPT="4"):
                github_release.finish(tag, SHA, "notes", {})
            self.assertEqual(output.read_text(), "other=value\npublished_attempt=3\n")

    def test_completed_release_retry_is_read_only(self):
        tag = f"v{VERSION}"
        state = dict(
            tag_name=tag,
            prerelease=True,
            draft=False,
            body="notes",
            name=f"GitCrab {tag}",
            html_url="https://example.invalid/release",
        )
        with (
            patch.object(github_release, "existing", return_value=state),
            patch.object(
                github_release,
                "api",
                return_value={"object": {"type": "commit", "sha": SHA}},
            ),
            patch.object(github_release, "gh") as writes,
            patch.object(github_release, "check_assets", return_value={}) as compare,
        ):
            github_release.finish(tag, SHA, "notes", {})
            compare.assert_called_once()
            compare.return_value = {"missing": Path("missing")}
            with self.assertRaises(ValueError):
                github_release.finish(tag, SHA, "notes", {})
            with self.assertRaises(ValueError):
                github_release.finish(tag, SHA, "foreign run", {})
            writes.assert_not_called()

    def test_non_axum_notice_is_required(self):
        files = {"first/LICENSE": b"l", "second/NOTICE": b"n"}
        checks = "".join(f"{registry.digest(v)[7:]}  {k}\n" for k, v in files.items())
        files.update({"crates.txt": b"first\nsecond\n", "SHA256SUMS": checks.encode()})
        archive.check_rust(files.__getitem__)
        del files["second/NOTICE"]
        with self.assertRaises(KeyError):
            archive.check_rust(files.__getitem__)

    def test_partial_draft_and_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "asset"
            file.write_bytes(b"expected")
            files = {file.name: file}
            draft = {"assets": []}
            self.assertEqual(github_release.check_assets(draft, files), files)
            draft["assets"].append({"name": "asset", "state": "uploaded", "id": 42})
            for data in (b"expected", b"conflict", b"short", b"expected extra"):
                with (
                    self.subTest(data=data),
                    patch(
                        "github_release.subprocess.run",
                        side_effect=lambda *args, stdout, **kwargs: stdout.write(data),
                    ),
                ):
                    if data == b"expected":
                        self.assertEqual(github_release.check_assets(draft, files), {})
                    else:
                        with self.assertRaises(ValueError):
                            github_release.check_assets(draft, files)
            draft["assets"][0]["name"] = "foreign"
            with self.assertRaises(ValueError):
                github_release.check_assets(draft, files)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.data = {}
        self.repo = "example.invalid/project"
        self.sha_tag = f"{self.repo}:sha-{SHA}"
        self.tag = f"{self.repo}:v{VERSION}"

    def child(self, arch, digest=None):
        config = digest or CONFIGS[arch]
        manifest = {"config": {"digest": config}}
        entry = (registry.digest(json.dumps(manifest).encode()), manifest)
        self.data[f"{self.sha_tag}-{arch}"] = entry
        self.data[f"{self.repo}@{entry[0]}"] = entry

    def index(self, tag, refs):
        if len(refs) == 1:
            self.data[tag] = self.data[refs[0]]
            return
        manifest = {
            "manifests": [
                {
                    "platform": {"os": "linux", "architecture": arch},
                    "digest": ref.split("@")[1],
                }
                for arch, ref in zip(CONFIGS, refs, strict=True)
            ]
        }
        key = registry.digest(json.dumps(manifest).encode())
        self.data[tag] = self.data[f"{self.repo}@{key}"] = (key, manifest)

    def promote(self):
        with (
            patch.object(registry, "inspect", side_effect=self.data.get),
            patch.object(
                registry,
                "push",
                side_effect=lambda tag, arch, config: self.child(arch, config),
            ) as push,
            patch.object(registry, "create", side_effect=self.index) as create,
        ):
            info = registry.promote(self.repo, SHA, VERSION, CONFIGS)
            self.assertEqual(info, registry.verify(self.repo, SHA, VERSION, CONFIGS))
            return push.call_count, create.call_count

    def test_partial_retry_and_idempotence(self):
        self.child("amd64")
        self.assertEqual(self.promote(), (1, 2))
        self.assertEqual(self.promote(), (0, 0))

    def test_missing_platform_and_conflicting_tag(self):
        self.promote()
        self.data[self.tag][1]["manifests"].pop()
        with self.assertRaises(ValueError):
            self.promote()
        self.data[self.tag] = (CONFIGS["amd64"], {"manifests": []})
        with self.assertRaises(ValueError):
            self.promote()

    def test_digest_mismatch_and_unavailable_registry(self):
        self.child("amd64", CONFIGS["arm64"])
        with self.assertRaises(ValueError):
            self.promote()
        with (
            patch.object(registry, "inspect", side_effect=PermissionError("403")),
            patch.object(registry, "push") as push,
            self.assertRaises(PermissionError),
        ):
            registry.promote(self.repo, SHA, VERSION, CONFIGS)
        push.assert_not_called()


if __name__ == "__main__":
    unittest.main()
