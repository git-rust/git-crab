"""D05. Link both frozen LFS stores to native Git refs and SQL project identities."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import conversion_keys as keys
import conversion_lfs as lfs
import ledger
import test_conversion_copies as inputs


OID = inputs.OID
COMMIT = "1774eac35ebb1d3e0bf446404c900de7ebbec872"
UUID = "11111111-aaaa-bbbb-cccc-222222222222"
CE = "git-data/repositories/" + inputs.repository(7).decode().split()[1] + ".git/"
FORGE = f"repos/{UUID}.git/"
OWNER = "e8001122334455owner"
NAME = "e701234567-registry"


def database():
    return {
        "ce": dict(
            projects=dict(id=7, name=NAME, path=NAME, creator_id=1, namespace_id=22, visibility_level=0, lfs_enabled=r"\N"),
            namespaces=dict(id=22, owner_id=1, path=OWNER, lfs_enabled=r"\N"),
            project_repositories=dict(project_id=7, disk_path=inputs.repository(7).decode().split()[1], object_format=0),
            lfs_objects=dict(id=8, oid=OID, size=65536, file=OID[4:], file_store=1),
            lfs_objects_projects=dict(id=9, project_id=7, lfs_object_id=8, repository_type=0, oid=OID)),
        "forge": dict(
            projects=dict(id=UUID, api_id=6, name=NAME, owner=OWNER, ready="t", namespace_id=11,
                          visibility="private", lfs_enabled=r"\N"),
            namespaces=dict(id=11, personal_owner=OWNER, full_path=OWNER, lfs_enabled="t")),
    }


def sql(rows):
    return "".join(f"COPY public.{table} ({', '.join(row)}) FROM stdin;\n"
                   + "\t".join(map(str, row.values())) + "\n\\.\n" for table, row in rows.items()).encode()


def history(home, oid=OID):
    env = keys.lab.local.environment(home)
    for role in ("AUTHOR", "COMMITTER"):
        env["GIT_" + role + "_NAME"] = "Fixture Owner"
        env["GIT_" + role + "_EMAIL"] = "owner@example.invalid"
        env["GIT_" + role + "_DATE"] = "2026-01-01T00:00:00Z"

    def git(*args):
        # Snapshot loose objects before the explicit repack, without a concurrent maintenance writer.
        return keys.snapshot.invoke(env, "git", "-c", "maintenance.auto=false", *args)

    git("init", "--quiet", "--initial-branch=main", "--template=")
    (home/".gitattributes").write_bytes(b"*.bin filter=lfs diff=lfs merge=lfs -text\n")
    (home/"payload.bin").write_bytes(f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize 65536\n".encode())
    git("add", ".gitattributes", "payload.bin")
    git("commit", "-qm", "Add LFS payload")
    repo = home/".git"

    def read(prefix):
        return {prefix + str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob("*")
                if p.is_file() and (p.name in ("HEAD", "packed-refs", "main")
                                    or p.is_relative_to(repo/"objects")) and not p.name.endswith(".bitmap")}

    loose = read(CE)
    git("repack", "-ad")
    git("pack-refs", "--all")
    return {"ce": loose, "forge": read(FORGE)}


def checkpoint(root, archives, dumps):
    pins, raw = inputs.fixture(root)
    states = raw["rounds"]["A"]["state"]
    states["forge"]["projects"] = dict(git=10, ci=2, registry=6, ui=4)
    exchange = raw["exchange"]
    index = exchange["checkpoint"]["sha256"]
    direct = {}
    for side, direction in (("ce", "ce_to_forge"), ("forge", "forge_to_ce")):
        states[side]["namespace_ids"] = dict(owner=22 if side == "ce" else 11, pending_group=40)
        states[side]["supplemental"]["lfs_settings"] = dict(passed=True, statuses=[200], lfs_enabled=True)
        states[side]["supplemental"]["lfs"].update(commit=COMMIT, statuses=[200, 200])
        name = f"./{side}.tar"
        tar = inputs.storage_archive(name, (inputs.MEMBERS[name], inputs.PAYLOAD), *archives[side].items())
        (root/name).write_bytes(tar)
        index[name] = ledger.digest(tar)
        (root/"direct"/f"{side}.sql").write_bytes(dumps[side])
        direct[f"{side}.sql"] = exchange[direction]["direct"]["source_sha256"] = ledger.digest(dumps[side])
    (root/"SHA256SUMS").write_text(inputs.sums(index))
    (root/"direct/SHA256SUMS").write_text(inputs.sums(direct))
    return pins, raw


class Lfs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as temp:
            cls.archives = history(Path(temp))

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.home/"fixture"
        self.source.mkdir()
        self.pins, self.raw = checkpoint(self.source, self.archives, {k: sql(v) for k, v in database().items()})
        self.accounts = keys.expected(self.source/"ce", self.raw)

    def plan(self):
        return lfs.plan(self.home, self.source, self.raw, self.accounts)

    def repack(self, side, entries=None, member=None):
        name = f"./{side}.tar"
        data = inputs.storage_archive(name, (member or inputs.MEMBERS[name], inputs.PAYLOAD),
                                      *(entries or self.archives[side]).items())
        (self.source/name).write_bytes(data)
        index = self.raw["exchange"]["checkpoint"]["sha256"]
        index[name] = ledger.digest(data)
        (self.source/"SHA256SUMS").write_text(inputs.sums(index))

    def test_loose_and_packed_origins_same_commit(self):
        item = self.plan()
        self.assertEqual(item.project, [7, self.raw["run_id"], 7, OWNER, NAME])
        self.assertEqual(item.content, inputs.PAYLOAD)
        self.assertEqual(item.commit, COMMIT)
        self.assertEqual(item.oid, OID)

    def test_same_size_rehashed_different_uuid_passes_outer_checks_only(self):
        before = (self.source/"forge.tar").stat().st_size
        self.repack("forge", member=inputs.MEMBERS["./forge.tar"].replace("11111111", "22222222"))
        self.assertEqual((self.source/"forge.tar").stat().st_size, before)
        data = ledger.encode(self.raw)
        receipt = keys.copies.verify(self.source, (data, ledger.digest(data)), **self.pins)
        self.assertEqual(receipt["lfs_origins_verified"], 2)
        with self.assertRaises(ValueError):
            self.plan()

    def test_wrong_sql_relationship_rejected_before_running_candidate(self):
        sql_path = self.source/"direct/ce.sql"
        data = sql_path.read_bytes()
        changed = data.replace(b"9\t7\t8\t0", b"9\t5\t8\t0")
        self.assertNotEqual(data, changed)
        self.assertEqual(len(data), len(changed))
        sql_path.write_bytes(changed)
        hashes = {"ce.sql": ledger.digest(changed),
                  "forge.sql": ledger.digest((self.source/"direct/forge.sql").read_bytes())}
        self.raw["exchange"]["ce_to_forge"]["direct"]["source_sha256"] = hashes["ce.sql"]
        (self.source/"direct/SHA256SUMS").write_text(inputs.sums(hashes))
        e8 = ledger.encode(self.raw)
        path = self.home/"receipt"
        path.write_bytes(e8)
        with self.assertRaisesRegex(ValueError, "wrong CE LFS association"):
            self.plan()
        binary = self.home/"candidate"
        binary.write_bytes(b"fixture")
        out = io.StringIO()
        argv = ["--project-lfs", "--checkpoint", str(self.source), "--executable", str(binary),
                "--e8", str(path), ledger.digest(e8)]
        for name, value in self.pins.items():
            argv += ["--" + name, value]
        with (patch.object(keys.lab_driver, "sqlx_digest", return_value="1"*64),
              patch.object(keys.conversion, "verify_binary") as verify,
              patch.object(keys.lab, "cluster") as cluster, redirect_stdout(out)):
            self.assertEqual(keys.main(argv), 2)
        verify.assert_not_called()
        cluster.assert_not_called()
        self.assertEqual(ledger.decode(out.getvalue()), dict(invalid=True, behavioral_passes=0, release=False))

    def test_missing_or_changed_git_member_under_new_pin(self):
        for side, prefix in (("ce", CE), ("forge", FORGE)):
            files = self.archives[side]
            for name in files:
                if not name.startswith(prefix+"objects/") or name.endswith((".rev", "/info/packs")):
                    continue
                with self.subTest(member=name), tempfile.TemporaryDirectory() as tmp:
                    changed = dict(files)
                    changed[name] = files[name][:-1] + bytes([files[name][-1] ^ 1])
                    self.repack(side, changed)
                    with self.assertRaises((ValueError, keys.snapshot.CheckpointError)):
                        lfs.plan(Path(tmp), self.source, self.raw, self.accounts)
            self.repack(side)

    def test_valid_replacement_history_cannot_redirect_the_pointer(self):
        with tempfile.TemporaryDirectory() as tmp:
            different = history(Path(tmp), oid="a"*64)
        commit = different["ce"][CE+"refs/heads/main"].decode().strip()
        self.assertNotEqual(commit, COMMIT)
        for side in ("ce", "forge"):
            self.repack(side, different[side])
            self.raw["rounds"]["A"]["state"][side]["supplemental"]["lfs"]["commit"] = commit
        with self.assertRaisesRegex(ValueError, "wrong registry Git history"):
            self.plan()

    def test_namespace_and_registry_id_cannot_be_substituted(self):
        for state in self.raw["rounds"]["A"]["state"].values():
            for section, key, wrong in (("namespace_ids", "owner", 40), ("namespace_ids", "owner", True),
                                        ("projects", "registry", state["projects"]["ci"])):
                with (patch.dict(state[section], {key: wrong}), tempfile.TemporaryDirectory() as tmp,
                      self.assertRaises(ValueError)):
                    lfs.plan(Path(tmp), self.source, self.raw, self.accounts)

    def test_lfs_disabled_on_either_origin(self):
        for state in self.raw["rounds"]["A"]["state"].values():
            with (patch.dict(state["supplemental"]["lfs_settings"], lfs_enabled=False),
                  tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError)):
                lfs.plan(Path(tmp), self.source, self.raw, self.accounts)

    def test_ignore_unrelated_hooks_and_git_configuration(self):
        self.repack("ce", self.archives["ce"] | {CE+"hooks": "private", CE+"config": b"private"})
        item = self.plan()
        self.assertNotIn(item.repo/"hooks", list(item.repo.iterdir()))
        self.assertNotIn(b"private", (item.repo/"config").read_bytes())

    def test_native_refusal_must_bind_the_reason_and_object(self):
        reason = "missing LFS object "
        error = (reason + OID).encode()
        result = dict(returncode=1, stderr=error, stdout=b"")
        lfs.refusal(SimpleNamespace(**result), reason, OID)
        for wrong in (dict(returncode=2), dict(stdout=b"success"), dict(stderr=b"database unavailable"),
                      dict(stderr=(reason+"1"*64).encode()), dict(stderr=b"corruption "+OID.encode())):
            with self.assertRaises(ValueError):
                lfs.refusal(SimpleNamespace(**(result | wrong)), reason, OID)

    def test_generated_history_and_captured_registry_are_exclusive(self):
        with patch.object(keys.lab, "cluster") as cluster, self.assertRaisesRegex(ValueError, "registry"):
            keys.exercise(self.source, self.home/"absent", None, **self.pins, project_grants=True, project_lfs=True)
        cluster.assert_not_called()

    def test_receipt_must_be_the_actual_tip_on_each_side(self):
        for state in self.raw["rounds"]["A"]["state"].values():
            with patch.dict(state["supplemental"]["lfs"], commit="a"*40), self.assertRaises(ValueError):
                self.plan()

    def test_missing_reporter_read(self):
        self.raw["rounds"]["A"]["state"]["forge"]["supplemental"]["lfs"]["statuses"] = [200, 404]
        with self.assertRaises(ValueError):
            self.plan()

    def test_packed_ref_cannot_hide_a_shadow_main(self):
        self.repack("forge", self.archives["forge"] | {FORGE+"refs/heads/main": b"a"*40+b"\n"})
        with self.assertRaises(ValueError):
            self.plan()

    def test_reject_unsafe_object_sources(self):
        for path, content in (("objects/info/alternates", b"other"), ("objects", "other"),
                              ("refs/replace/" + COMMIT, b"0"*40+b"\n"), ("shallow", COMMIT.encode()),
                              ("info/grafts", COMMIT.encode())):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                self.repack("ce", self.archives["ce"] | {CE+path: content})
                with self.assertRaises(ValueError):
                    lfs.plan(Path(tmp), self.source, self.raw, self.accounts)

    def test_wrong_project_namespace_or_attachments(self):
        for side, table, column, value in (
            ("ce", "projects", "creator_id", 2), ("ce", "projects", "path", "other"),
            ("ce", "projects", "namespace_id", 23), ("ce", "namespaces", "owner_id", 2),
            ("ce", "project_repositories", "disk_path", "other"), ("ce", "project_repositories", "object_format", 1),
            ("ce", "lfs_objects", "size", 65535), ("ce", "lfs_objects", "file_store", 2),
            ("ce", "lfs_objects", "file", "other"), ("ce", "lfs_objects_projects", "lfs_object_id", 9),
            ("ce", "lfs_objects_projects", "repository_type", 1), ("ce", "lfs_objects_projects", "oid", "f"*64),
            ("forge", "projects", "ready", "f"), ("forge", "projects", "api_id", 2),
            ("forge", "projects", "visibility", "public"), ("forge", "namespaces", "lfs_enabled", "f"),
        ):
            rows = database()[side]
            rows[table][column] = value
            raw = sql(rows)
            with self.subTest(table=table, key=column), self.assertRaises(ValueError):
                lfs.repository(io.BytesIO(raw), ledger.digest(raw), side, 7 if side == "ce" else 6,
                               NAME, 1, OWNER, 22 if side == "ce" else 11, OID)

    def test_legacy_regular_project_link_and_unchanged_sql(self):
        rows = database()["ce"]
        rows["lfs_objects_projects"]["repository_type"] = r"\N"
        raw = sql(rows)
        self.assertEqual(lfs.repository(io.BytesIO(raw), ledger.digest(raw), "ce", 7, NAME, 1, OWNER, 22, OID), CE)
        with self.assertRaises(ValueError):
            lfs.repository(io.BytesIO(raw), "0"*64, "ce", 7, NAME, 1, OWNER, 22, OID)


if __name__ == "__main__":
    unittest.main()
