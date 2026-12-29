"""Offline release pin tests on an isolated local Git repository."""
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import lab_build as build
import lab_driver as driver
import ledger


class Release(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, env=self.env, timeout=10).decode().strip()

    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = home/"repo"
        self.root.mkdir()
        self.out = home/"candidate"
        self.env = dict(PATH=os.environ["PATH"], HOME=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
                        GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid")
        self.git("init", "--template=", "-q")
        (self.root/"Cargo.toml").write_text('name = "forge-server"')
        (self.root/"Cargo.lock").write_text("pinned")
        (self.root/".gitignore").write_text("untracked\n")
        (self.root/"untracked").write_text("must not be present")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.pin = self.git("rev-parse", "HEAD")
        self.enterContext(patch.object(build, "ROOT", self.root))
        self.enterContext(patch.object(build, "version", side_effect=lambda env, name: name + " 1.94.0 (local)"))
        self.compile = self.enterContext(patch.object(build, "compile_release", side_effect=self.compiler))

    def compiler(self, env, source, log, timeout):
        self.assertEqual((source/"Cargo.lock").read_text(), "pinned")
        self.assertFalse((source/"untracked").exists() or (source/".git").exists())
        self.assertFalse(set(env).intersection({"DATABASE_URL", "RUSTC_WRAPPER", "CARGO_TARGET_DIR", "RUSTFLAGS"}))
        self.assertEqual(build.COMMAND, ("cargo", "build", "--release", "--frozen", "--bin", "forge-server"))
        binary = source/"target/release/forge-server"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"fake output")
        binary.chmod(0o700)
        log.write_bytes(b"private cargo diagnostics")

    def make(self):
        return build.create(self.pin, self.out, 60)

    def test_fresh_export_excludes_ignored_inputs_and_ambient_settings(self):
        with patch.dict(os.environ, dict(DATABASE_URL="private endpoint", RUSTC_WRAPPER="wrong",
                                         CARGO_TARGET_DIR="/tmp/other", RUSTFLAGS="overrides")):
            receipt = self.make()
        self.assertEqual(build.verify(self.pin, self.out, receipt), ledger.digest(b"fake output"))
        self.assertEqual({p.name for p in self.out.iterdir()}, {"build.log", "receipt.json", "forge-server"})
        self.assertEqual(self.out.stat().st_mode & 0o077, 0)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_wrong_or_dirty_commit_blocks_before_cargo(self):
        for bad in (self.pin[:8], "a"*40):
            with self.assertRaises(ValueError):
                build.create(bad, self.out, 60)
        (self.root/"Cargo.lock").write_text("different")
        with self.assertRaises(ValueError):
            self.make()
        self.compile.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_bad_receipt_or_changed_build_inputs_never_verify(self):
        receipt = self.make()
        with self.assertRaises(ValueError):
            build.verify(self.pin, self.out, "a"*64)
        for name in ("forge-server", "build.log", "receipt.json"):
            file = self.out/name
            raw = file.read_bytes()
            file.write_bytes(raw + b"changed")
            with self.subTest(path=name), self.assertRaises(ValueError):
                build.verify(self.pin, self.out, receipt)
            file.write_bytes(raw)

    def test_rehashed_manifest_cannot_change_command_target_or_lock(self):
        self.make()
        path = self.out/"receipt.json"
        data = ledger.decode(path.read_bytes())
        for key, value in (("command", ["cargo", "check"]), ("lock_sha256", "1"*64), ("tree", "a"*40),
                           ("candidate", "b"*40), ("version", True), ("extra", "secret")):
            raw = ledger.encode(dict(data, **{key: value}))
            path.write_bytes(raw)
            with self.subTest(key=key), self.assertRaises(ValueError):
                build.verify(self.pin, self.out, ledger.digest(raw))

    def test_reject_reuse_indirection_and_checkout_output(self):
        with self.assertRaises(ValueError):
            build.create(self.pin, self.root/"output", 60)
        receipt = self.make()
        with self.assertRaises(ValueError):
            self.make()
        log = self.out/"build.log"
        saved = self.out.parent/"elsewhere"
        log.rename(saved)
        log.symlink_to(saved)
        with self.assertRaises(ValueError):
            build.verify(self.pin, self.out, receipt)

    def test_failed_build_keeps_private_log_only(self):
        def fail(env, source, log, timeout):
            log.write_bytes(b"private diagnostic")
            raise subprocess.CalledProcessError(1, ["cargo"])
        self.compile.side_effect = fail
        output = io.StringIO()
        with redirect_stderr(output), redirect_stdout(output):
            rc = build.main(["build", "--candidate", self.pin, "--out", str(self.out)])
        self.assertEqual(rc, 2)
        self.assertNotIn("private diagnostic", output.getvalue())
        self.assertEqual([p.name for p in self.out.iterdir()], ["build.log"])

    def test_drift_during_build_prevents_receipt(self):
        def change(*args):
            self.compiler(*args)
            (self.root/"Cargo.lock").write_text("changed")
        self.compile.side_effect = change
        with self.assertRaises(ValueError):
            self.make()
        self.assertFalse((self.out/"receipt.json").exists())

    def test_nonexecutable_output_cannot_be_used(self):
        receipt = self.make()
        (self.out/"forge-server").chmod(0o600)
        with self.assertRaises(ValueError):
            build.verify(self.pin, self.out, receipt)

    def test_preflight_binds_binary_and_receipt_together(self):
        args = SimpleNamespace(binary=self.out/"forge-server", candidate=self.pin,
                               binary_sha256=ledger.digest(b"fake output"), build_receipt=self.make())
        facts = {}
        self.assertIsNone(driver.check_build(args, facts))
        self.assertEqual(facts, dict(build_receipt=args.build_receipt))
        args.binary_sha256 = "a"*64
        self.assertEqual(driver.check_build(args, {}), "candidate_build")
        args.binary = self.out/"other"
        self.assertEqual(driver.check_build(args, {}), "candidate_build")

    def test_tracked_inputs_cannot_change_in_export(self):
        def drift(env, source, log, timeout):
            self.compiler(env, source, log, timeout)
            (source/"Cargo.toml").write_text("changed manifest")
        self.compile.side_effect = drift
        with self.assertRaises(subprocess.CalledProcessError):
            self.make()
        self.assertFalse((self.out/"receipt.json").exists())
