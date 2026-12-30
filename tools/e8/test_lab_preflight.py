"""Exercise the manifest-only isolation check without provisioning a lab."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

PAIRED = "tools/e8/paired.sh"
ROOT = Path(__file__).resolve().parents[2]
STORES = ("db", "git", "registry", "keys", "recipient")


class Isolation(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.assertFalse(self.home.is_relative_to(ROOT))
        self.bin = self.home / "bin"
        self.bin.mkdir()
        (self.bin / "python3").symlink_to(sys.executable)
        for tool in ("jq", "realpath", "stat", "dirname", "readlink", "id", "awk", "sort", "grep", "cut"):
            if path := shutil.which(tool):
                (self.bin / tool).symlink_to(path)
        # Only the initial Bash is real. Nested launches, including round A, must leave a trace.
        for tool in ("bash", "sh", "docker", "psql", "pg_ctl", "initdb", "curl", "ssh", "git",
                     "gitcrab", "forge-server", "create-project"):
            stub = self.bin / tool
            stub.write_text('#!/bin/sh\necho "${0##*/}" >> "$HOME/attempts"\nexit 97\n')
            stub.chmod(0o700)
        self.attempts = self.home / "attempts"
        self.attempts.touch()
        self.manifest = {"version": 1}
        for name, port in (("ce", 19001), ("forge", 19002)):
            directory = self.home / name
            directory.mkdir(mode=0o700)
            self.manifest[name] = {
                "uid": os.getuid(),
                "directory": str(directory),
                "recipient": f"http://127.0.0.1:{port}",
                "external_mail": False,
                "limits": {"cpu_max": 2, "memory_bytes": 8589934592},
                "storage": {kind: f"{name}-{kind}" for kind in STORES},
            }
        self.ce, self.forge = self.manifest["ce"], self.manifest["forge"]

    def check_cli(self, expected, *, normal_run=False, manifest_mode=0o600):
        path = self.home / "manifest.json"
        path.write_text(json.dumps(self.manifest))
        path.chmod(manifest_mode)
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        env = {"PATH": str(self.bin), "HOME": str(self.home), "TMPDIR": str(self.home),
               "PYTHONDONTWRITEBYTECODE": "1", "LC_ALL": "C"}
        command = ["bash", PAIRED]
        if normal_run:
            env["E8_ISOLATION_MANIFEST"] = str(path)
        else:
            command.extend(["--check-isolation", str(path)])
        result = subprocess.run(
            command, executable=bash, cwd=ROOT, env=env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(self.attempts.read_text().splitlines(), [])
        self.assertEqual(result.returncode, expected, result.stderr)
        if expected:
            self.assertIn("isolation", result.stderr.lower())

    def test_independent_origins(self):
        self.check_cli(0)

    def test_group_writable_manifest(self):
        self.check_cli(1, manifest_mode=0o664)

    def test_reused_storage(self):
        for kind in STORES:
            with self.subTest(kind=kind):
                self.forge["storage"][kind] = self.ce["storage"][kind]
                self.check_cli(1)
                self.forge["storage"][kind] = f"forge-{kind}"

    def test_public_recipient(self):
        self.forge["recipient"] = "http://203.0.113.1:19002"
        self.check_cli(1)

    def test_shared_recipient(self):
        self.forge["recipient"] = self.ce["recipient"]
        self.check_cli(1)

    def test_same_webhook_origin_requires_distinct_network_namespaces(self):
        self.ce["recipient"] = self.forge["recipient"] = "http://127.0.0.1:39623"
        self.ce["network_namespace"] = 4026532001
        self.forge["network_namespace"] = 4026532002
        self.check_cli(0)
        for invalid in (self.ce["network_namespace"], 0, -1, True, "4026532002", None):
            with self.subTest(network_namespace=invalid):
                self.forge["network_namespace"] = invalid
                self.check_cli(1)
        del self.forge["network_namespace"]
        self.check_cli(1)

    def test_normal_run_rejects_shared_storage_before_provisioning(self):
        self.forge["storage"]["git"] = self.ce["storage"]["git"]
        self.check_cli(1, normal_run=True)

    def test_external_mail(self):
        self.ce["external_mail"] = True
        self.check_cli(1)

    def test_same_directory(self):
        self.forge["directory"] = self.ce["directory"]
        self.check_cli(1)

    def test_nested_directory(self):
        child = Path(self.ce["directory"]) / "nested"
        child.mkdir(mode=0o700)
        self.forge["directory"] = str(child)
        self.check_cli(1)

    def test_missing_owner(self):
        del self.ce["uid"]
        self.check_cli(1)

    def test_missing_limits(self):
        del self.forge["limits"]
        self.check_cli(1)


if __name__ == "__main__":
    unittest.main()
