"""Independent pins for inputs consumed by an E8 conversion."""
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest

import conversion_copies as copies
import ledger
import test_conversion_stages


def sums(values):
    return "".join(f"{value}  {key}\n" for key, value in values.items())


def fixture(folder):
    pins, _, raw = test_conversion_stages.fixtures()
    raw["rounds"]["B"] = None
    exchange = raw["exchange"]
    del exchange["resume"]
    exchange["round_b"] = "blocked before writes"
    for name in ("ce", "direct", "fence"):
        (folder / name).mkdir()
    hashes = {}
    for name in ("./ce.tar", "./forge.tar", "./ce-registry.tar", "ce/traces.sha256", "ce/keys",
                 "ce/members", "ce/grants", "ce/accounts", "ce/repositories", "ce/lfs", "ce/issues",
                 "ce/pipelines", "ce/branches-11", "ce/branches-7", "ce/branches-12", "ce/branches-5",
                 "fence/queues", "fence/watermark"):
        content = b"" if name == "ce/grants" else ("private-" + name).encode()
        if name == "ce/repositories":
            content = b"11 @hashed/aa\n5 @hashed/bb\n7 @hashed/cc\n12 @hashed/dd\n"
        (folder / name).write_bytes(content)
        hashes[name] = ledger.digest(content)
    exchange["checkpoint"]["sha256"] = hashes
    (folder / "SHA256SUMS").write_text(sums(hashes))
    sql = {}
    for source, target in (("ce", "forge"), ("forge", "ce")):
        item = exchange[source + "_to_" + target]
        item["converted"] = dict(passed=False)
        del item["proof"]
        name = source + ".sql"
        content = ("private-" + name).encode()
        (folder / "direct" / name).write_bytes(content)
        sql[name] = item["direct"]["source_sha256"] = ledger.digest(content)
    (folder / "direct/SHA256SUMS").write_text(sums(sql))
    return dict(pins, driver=raw["environment"]["driver_revision"], attempt=exchange["checkpoint"]["attempt"]), raw


class CheckpointInputs(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.pins, self.raw = fixture(self.root)
        self.exchange = self.raw["exchange"]
        self.index = self.exchange["checkpoint"]["sha256"]

    def verify(self):
        data = ledger.encode(self.raw)
        return copies.verify(self.root, (data, ledger.digest(data)), **self.pins)

    def reject(self):
        with self.assertRaises((ValueError, OSError, KeyError)):
            self.verify()

    def test_complete_copy_including_empty_optional_grants(self):
        result = self.verify()
        self.assertEqual(result["storage_files"], 18)
        self.assertEqual(result["sql_files"], 2)
        self.assertTrue(result["inputs_match"])
        self.assertFalse(result["conversion_verified"])
        self.assertFalse(result["release"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertNotIn(b"private-", ledger.encode(result))

    def test_direct_migration_success_is_not_required_or_forbidden(self):
        direct = self.exchange["ce_to_forge"]["direct"]
        del direct["error"], direct["startup"]
        direct.update(passed=True, compatible=True)
        self.assertTrue(self.verify()["inputs_match"])

    def test_expiring_artifact_locks_are_pinned_when_present(self):
        path = self.root / "ce/artifact-locks.json"
        path.write_bytes(b"{}")
        self.reject()
        self.index["ce/artifact-locks.json"] = ledger.digest(path.read_bytes())
        (self.root / "SHA256SUMS").write_text(sums(self.index))
        self.assertEqual(self.verify()["storage_files"], 19)
        path.unlink()
        self.reject()

    def test_rewritten_archive_and_local_hash_do_not_override_capture(self):
        for name in ("./ce.tar", "./forge.tar", "./ce-registry.tar", "ce/keys", "fence/watermark"):
            with self.subTest(name=name):
                path = self.root / name
                before = path.read_bytes()
                path.write_bytes(b"changed")
                (self.root / "SHA256SUMS").write_text(sums({**self.index, name: ledger.digest(b"changed")}))
                self.reject()
                path.write_bytes(before)

    def test_manifest_alone_cannot_cover_a_changed_file(self):
        for name in (*self.index, "direct/ce.sql", "direct/forge.sql"):
            with self.subTest(name=name):
                path = self.root / name
                before = path.read_bytes()
                path.write_bytes(before + b"1")
                self.reject()
                path.write_bytes(before)

    def test_swapped_sql_with_recalculated_local_manifest(self):
        paths = [self.root / "direct" / name for name in ("ce.sql", "forge.sql")]
        left, right = [path.read_bytes() for path in paths]
        paths[0].write_bytes(right)
        paths[1].write_bytes(left)
        (self.root / "direct/SHA256SUMS").write_text(sums({p.name: ledger.digest(p.read_bytes()) for p in paths}))
        self.reject()

    def test_missing_input_even_when_capture_and_manifest_agree(self):
        del self.index["fence/queues"]
        (self.root / "fence/queues").unlink()
        (self.root / "SHA256SUMS").write_text(sums(self.index))
        self.reject()

    def test_branch_export_must_match_repository_set(self):
        self.index["ce/branches-9"] = self.index.pop("ce/branches-7")
        (self.root / "ce/branches-7").rename(self.root / "ce/branches-9")
        (self.root / "SHA256SUMS").write_text(sums(self.index))
        self.reject()

    def test_no_duplicate_project_id_or_repository(self):
        for last in (b"7 @hashed/dd", b"12 @hashed/cc"):
            with self.subTest(last=last):
                data = b"11 @hashed/aa\n5 @hashed/bb\n7 @hashed/cc\n" + last + b"\n"
                (self.root / "ce/repositories").write_bytes(data)
                self.index["ce/repositories"] = ledger.digest(data)
                (self.root / "SHA256SUMS").write_text(sums(self.index))
                self.reject()

    def test_reject_ambiguous_or_indirect_manifest(self):
        path = self.root / "SHA256SUMS"
        before = path.read_text()
        for bad in (before * 2, before.rstrip(), before.replace("./ce.tar", "../ce.tar"), "a" * 20000):
            path.write_text(bad)
            self.reject()
        path.rename(self.root / "original")
        (self.root / "original").write_text(before)
        path.symlink_to("original")
        self.reject()

    def test_unlisted_sql_or_archive_is_rejected(self):
        for name in ("direct/extra.sql", "patch.tar", "ce/branches-555"):
            path = self.root / name
            path.touch()
            self.reject()
            path.unlink()

    def test_linked_file_or_directory_is_not_an_independent_copy(self):
        path = self.root / "direct/forge.sql"
        original = self.root / "original"
        path.rename(original)
        path.symlink_to(original)
        self.reject()
        path.unlink()
        os.link(original, path)
        self.reject()
        original.unlink()
        self.assertTrue(self.verify()["inputs_match"])
        (self.root / "ce").rename(self.root / "elsewhere")
        (self.root / "ce").symlink_to("elsewhere")
        self.reject()

    def test_no_fifo_as_dump(self):
        path = self.root / "direct/ce.sql"
        path.unlink()
        os.mkfifo(path)
        self.reject()

    def test_reject_incomplete_or_resumed_capture(self):
        self.raw["error"] = "cleanup"
        self.reject()
        self.raw["error"] = ""
        self.exchange["resume"] = {}
        self.reject()
        del self.exchange["resume"]
        self.raw["rounds"]["B"] = {}
        self.reject()

    def test_each_external_pin_must_match(self):
        for name, value in self.pins.items():
            with self.subTest(name=name):
                self.pins[name] = "a" * len(value) if value[0] != "a" else "b" * len(value)
                self.reject()
                self.pins[name] = value

    def test_cli_never_discloses_input_or_path_on_wrong_receipt(self):
        path = self.root / "private-input"
        data = ledger.encode(self.raw)
        path.write_bytes(data)
        argv = ["--checkpoint", self.root.as_posix(), "--e8", str(path), ledger.digest(data)]
        for name, value in self.pins.items():
            argv.extend(["--" + name, value])
        for rc in (0, 2):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                self.assertEqual(copies.main(argv), rc)
            output = buffer.getvalue()
            self.assertNotIn("private-", output)
            self.assertNotIn("canary", output)
            self.assertNotIn(str(self.root), output)
            if rc:
                self.assertEqual(ledger.decode(output), dict(invalid=True, release=False))
            path.write_bytes(data + b" ")


if __name__ == "__main__":
    unittest.main()
