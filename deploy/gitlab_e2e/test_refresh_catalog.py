"""Offline checks for metadata-only regeneration of the pinned QA declarations."""

from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import refresh_catalog as refresh
else:
    import refresh_catalog as refresh


class RefreshCatalog(unittest.TestCase):
    def test_exact_bytes_and_no_write_on_drift(self):
        expected = refresh.DECLARATIONS.read_bytes()
        rows = list(reversed(json.loads(expected)))
        metadata = {suite: json.dumps([dict(r, ignored=True) for r in rows if f"/{suite}/" in r["id"]]).encode()
                    for suite in ("api", "browser_ui")}
        hashes = {k: {"extended_metadata_sha256": sha256(v).hexdigest()} for k, v in metadata.items()}
        with tempfile.TemporaryDirectory() as work, patch.object(refresh, "collect", return_value=metadata):
            root = Path(work)
            output = root / "declarations.json"
            output.write_bytes(b"old")
            (root / "ce-qa-19.6.2.json").write_text(json.dumps({"declaration_sources": hashes}))
            ids = root / "ce-19.6.2-contract-ids.json"
            ids.write_bytes((refresh.FIXTURES / ids.name).read_bytes())
            with patch.object(refresh, "FIXTURES", root), patch.object(refresh, "DECLARATIONS", output):
                with self.assertRaisesRegex(ValueError, "stale"):
                    refresh.refresh(root, check=True)
                self.assertEqual(output.read_bytes(), b"old")
                refresh.refresh(root, check=False)
                self.assertEqual(output.read_bytes(), expected)
                refresh.refresh(root, check=True)
                output.write_bytes(b"old")
                metadata["browser_ui"] += b"\n"
                with self.assertRaisesRegex(ValueError, "browser_ui"):
                    refresh.refresh(root, check=False)
                metadata["browser_ui"] = metadata["browser_ui"][:-1]
                ids.write_text('{"qa":[]}')
                with self.assertRaisesRegex(ValueError, "IDs"):
                    refresh.refresh(root, check=False)
                self.assertEqual(output.read_bytes(), b"old")

    def test_only_dry_run_with_isolated_environment(self):
        with tempfile.TemporaryDirectory() as work, patch.object(refresh, "git") as git, \
                patch.object(refresh.subprocess, "run") as run:
            git.side_effect = ["tools", refresh.PIN, "", "tools", ""]
            root = Path(work)

            def metadata(command, *, env, cwd, **kwargs):
                self.assertEqual(cwd, root / "source/qa")
                self.assertIn("--test-metadata-only", command)
                self.assertIn("GitRustQAMetadata", command)
                self.assertEqual(env["QA_RSPEC_DRY_RUN"], "true")
                self.assertEqual(env["BUNDLE_FROZEN"], "true")
                self.assertEqual(env["BUNDLE_PATH"], str(root / "gems"))
                self.assertEqual(set(env), {"PATH", "HOME", "LANG", "GIT_TERMINAL_PROMPT", "QA_RSPEC_DRY_RUN",
                                            "QA_CREATE_UNIQUE_TEST_USERS", "QA_NO_ADMIN_ENV", "WEBDRIVER_HEADLESS",
                                            "BUNDLE_GEMFILE", "BUNDLE_PATH", "BUNDLE_FROZEN"})
                Path(command[-1]).write_bytes(b"[]")

            run.side_effect = metadata
            self.assertEqual(refresh.collect(root), {"api": b"[]", "browser_ui": b"[]"})
            self.assertEqual(run.call_count, 2)

    def test_reject_unpinned_or_dirty_sources_before_ruby(self):
        for state in (["tools", "wrong"], ["tools", refresh.PIN, "dirty"], ["tools", refresh.PIN, "", "wrong"]):
            with patch.object(refresh, "git", side_effect=state), patch.object(refresh.subprocess, "run") as run:
                with self.assertRaises(ValueError):
                    refresh.collect(Path("."))
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
