"""Independent pins for inputs consumed by an E8 conversion."""
import contextlib
import hashlib
import io
import os
from pathlib import Path
import tarfile
import tempfile
import unittest

import conversion_copies as copies
import ledger
import test_conversion_stages


PAYLOAD = hashlib.shake_256(b"e701234567-lfs\n").digest(65536)
OID = hashlib.sha256(PAYLOAD).hexdigest()
MEMBERS = {
    "./ce.tar": f"gitlab-rails/shared/lfs-objects/{OID[:2]}/{OID[2:4]}/{OID[4:]}",
    "./forge.tar": f"repos/11111111-aaaa-bbbb-cccc-222222222222.git/forge-lfs/{OID[:2]}/{OID[2:]}",
}


def archive(*entries):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as out:
        for path, data in entries:
            info = tarfile.TarInfo(path)
            if isinstance(data, str):
                info.type = tarfile.SYMTYPE
                info.linkname = data
                out.addfile(info)
            else:
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def sums(values):
    return "".join(f"{value}  {key}\n" for key, value in values.items())


def fixture(folder):
    pins, _, raw = test_conversion_stages.fixtures()
    raw["rounds"]["B"] = None
    for state in raw["rounds"]["A"]["state"].values():
        state["supplemental"] = dict(lfs=dict(passed=True, content_sha256=OID, commit="a"*40))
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
        if name in MEMBERS:
            content = archive((MEMBERS[name], PAYLOAD))
        if name == "ce/lfs":
            content = f"{OID}\t65536\n".encode()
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

    def repin(self, name, data):
        (self.root / name).write_bytes(data)
        self.index[name] = ledger.digest(data)
        (self.root / "SHA256SUMS").write_text(sums(self.index))

    def test_lfs_both_origins_without_payload_or_object_names_in_report(self):
        result = self.verify()
        self.assertEqual((result["lfs_origins_verified"], result["lfs_bytes_per_origin"]), (2, 65536))
        self.assertNotIn(OID, str(result))
        for name in MEMBERS.values():
            self.assertNotIn(name, str(result))

    def test_rehashed_wrong_bytes_and_wrong_size_stay_blocked(self):
        for name, member in MEMBERS.items():
            for changed in (PAYLOAD[:-1], b"!"*65536):
                self.repin(name, archive((member, changed)))
                self.reject()
            self.repin(name, archive((member, PAYLOAD)))
            self.verify()

    def test_rehashed_wrong_layout_and_indirect_members(self):
        for name, member in MEMBERS.items():
            parent = member.rsplit("/", 1)[0]
            for entries in ([(member + ".other", PAYLOAD)], [(member, "private")],
                            [(parent, "other"), (member, PAYLOAD)], [(member, PAYLOAD)] * 2,
                            [("other", PAYLOAD)], [("../" + member, PAYLOAD)]):
                self.repin(name, archive(*entries))
                self.reject()
            self.repin(name, archive((member, PAYLOAD)))

    def test_truncated_or_concatenated_tar(self):
        name = "./ce.tar"
        data = archive((MEMBERS[name], PAYLOAD))
        for bad in (data[:495], data[:65536], data.rstrip(b"\0"), data + data, data + b"hidden"):
            self.repin(name, bad)
            self.reject()

    def test_alias_in_other_project_does_not_prove_single_object(self):
        name = "./forge.tar"
        path = MEMBERS[name]
        self.repin(name, archive((path, PAYLOAD), (path.replace("11111111", "22222222", 1), PAYLOAD)))
        self.reject()

    def test_sql_export_must_name_only_the_expected_object(self):
        data = (self.root / "ce/lfs").read_bytes()
        for changed in (b"", data * 2, data.replace(b"65536", b"65535"), data.replace(OID.encode(), b"0"*64)):
            self.repin("ce/lfs", changed)
            self.reject()

    def test_source_lfs_must_be_bound_to_both_clients_and_round_a(self):
        for state in self.raw["rounds"]["A"]["state"].values():
            item = state["supplemental"]["lfs"]
            for change in (dict(passed=1), dict(commit="bad"), dict(content_sha256="0"*64)):
                state["supplemental"]["lfs"] = item | change
                self.reject()
            state["supplemental"]["lfs"] = item
        for state in self.raw["rounds"]["A"]["state"].values():
            state["supplemental"]["lfs"]["content_sha256"] = "0"*64
        self.reject()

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
