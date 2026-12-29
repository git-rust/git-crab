"""D05. Synthetic plain COPY rows, E7 payloads and substitutions after rehashing."""
import contextlib
import hashlib
import io
from pathlib import Path
import tempfile
import unittest

import conversion_packages as packages
import ledger
import test_conversion_copies as inputs


def bytea(value):
    return r"\\x" + value.encode().hex()


def records():
    tags = ["0.0.1", "0.0.2", *(f"1.0.{i}" for i in range(1, 101))]
    rows, files, storage = [], [], {}
    project = hashlib.sha256(b"7").hexdigest()
    prefix = f"gitlab-rails/shared/packages/{project[:2]}/{project[2:4]}/{project}/packages"
    for index, tag in enumerate(tags):
        package, file = 10 + 3*index, 20 + 4*index
        body = hashlib.shake_256(f"forge-e7-{tag}\n".encode()).digest(65536)
        rows.append(dict(id=package, project_id=7, name="demo", status=0, creator_id=2, package_type=7, version=tag))
        files.append(dict(project_id=7, id=file, package_id=package, file_store=1, file_name="payload.bin",
                          file="payload.bin", status=0, file_sha256=bytea(ledger.digest(body)), size=len(body),
                          file_sha1=r"\N", file_md5=r"\N"))
        storage[f"{prefix}/{package}/files/{file}/payload.bin"] = body
    return rows, files, storage


def section(name, rows):
    fields = ", ".join(rows[0])
    data = "".join("\t".join(map(str, row.values())) + "\n" for row in rows)
    return (f"COPY public.{name} ({fields}) FROM stdin;\n" + data + "\\.\n").encode()


def dump(rows, files):
    return section("packages_package_files", files[::-1]) + section("packages_packages", rows)


def receipt(latest):
    return dict(op="registry", tag="1.0.100", manifest="sha256:" + "a"*64, file="sha256:" + latest,
                first_release_verified=True, reporter_publish=dict(generic=403, oci=401),
                outsider_read=dict(generic=404, oci=401))


def fixture(root, sql, storage):
    pins, raw = inputs.fixture(root)
    for state in raw["rounds"]["A"]["state"].values():
        state.setdefault("registry", receipt(ledger.digest(list(storage.values())[-1])))
    archive = inputs.storage_archive("./ce.tar", (inputs.MEMBERS["./ce.tar"], inputs.PAYLOAD), *storage.items())
    (root / "ce.tar").write_bytes(archive)
    index = raw["exchange"]["checkpoint"]["sha256"]
    index["./ce.tar"] = ledger.digest(archive)
    (root / "SHA256SUMS").write_text(inputs.sums(index))
    (root / "direct/ce.sql").write_bytes(sql)
    raw["exchange"]["ce_to_forge"]["direct"]["source_sha256"] = ledger.digest(sql)
    checksums = {side + ".sql": ledger.digest((root / "direct" / (side + ".sql")).read_bytes())
                 for side in ("ce", "forge")}
    (root / "direct/SHA256SUMS").write_text(inputs.sums(checksums))
    return pins, raw


class Packages(unittest.TestCase):
    def setUp(self):
        self.rows, self.files, self.storage = records()

    def cli(self, expected):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pins, raw = fixture(root, dump(self.rows, self.files), self.storage)
            data = ledger.encode(raw)
            receipt = ledger.digest(data)
            (root / "round-A.json").write_bytes(data)
            args = ["--checkpoint", str(root), "--e8", str(root / "round-A.json"), receipt]
            for key, value in pins.items():
                args.extend(["--" + key, value])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(packages.main(args), expected)
            self.assertNotIn(str(root), out.getvalue())
            return ledger.decode(out.getvalue())

    def test_round_a_copy_and_sorted_forward_receipt(self):
        result = self.cli(0)
        expected = sorted(f"{r['version']}\t{ledger.digest(b)}\n" for r, b in zip(self.rows, self.storage.values()))
        self.assertEqual(result["forward_files_sha256"], ledger.digest("".join(expected).encode()))
        self.assertEqual(result["ce_generic_packages"], 102)
        self.assertEqual(result["ce_generic_bytes"], 102*65536)
        self.assertFalse(result["conversion_verified"])
        self.assertFalse(result["release"])
        self.assertEqual(result["behavioral_passes"], 0)

    def test_replaced_warmup_after_refreshing_file_dump_archive_and_e8_hashes(self):
        path = next(iter(self.storage))
        self.storage[path] = b"x"*65536
        self.files[0]["file_sha256"] = bytea(ledger.digest(self.storage[path]))
        self.assertEqual(self.cli(2), dict(invalid=True, release=False, behavioral_passes=0))

    def inventory(self, sql=None):
        data = dump(self.rows, self.files) if sql is None else sql
        return packages.inventory(io.BytesIO(data), ledger.digest(data), 7, 2)

    def test_ignores_unrelated_large_rows_and_uses_column_names(self):
        self.rows.reverse()
        self.rows.append(dict(self.rows[0], project_id=33, id=900))
        self.files.append(dict(self.files[0], project_id=33, id=910, package_id=900))
        self.files = [dict(reversed(item.items())) for item in self.files]
        other = section("other", [dict(body="y"*280000)])
        _, members, _ = self.inventory(other + dump(self.rows, self.files))
        self.assertEqual(sorted(members), sorted(self.storage))

    def test_invalid_or_incomplete_copy_never_satisfies_both_sections(self):
        data = dump(self.rows, self.files)
        duplicate = data.replace(b", version)", b", name)")
        for sql in (duplicate, data[:-3], data + data, section("packages_packages", self.rows),
                    data.replace(b"demo", b"v"*65536, 1), data.replace(b"\tdemo\t", b"\t", 1)):
            with self.assertRaises(ValueError):
                self.inventory(sql)

    def test_incomplete_or_extra_package_even_with_matching_file(self):
        self.rows.pop()
        self.files.pop()
        with self.assertRaises(ValueError):
            self.inventory()
        self.rows.extend(dict(self.rows[0], id=i, version=f"2.0.{i}") for i in (800, 801))
        self.files.extend(dict(self.files[0], id=i, package_id=i) for i in (800, 801))
        with self.assertRaises(ValueError):
            self.inventory()

    def test_developer_and_generic_project_required(self):
        for key, value in (("creator_id", 1), ("creator_id", r"\N"), ("project_id", 11), ("package_type", 1),
                           ("name", "other"), ("status", 1), ("id", 0), ("id", self.rows[1]["id"])):
            self.rows[0], original = dict(self.rows[0], **{key: value}), self.rows[0]
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.inventory()
            self.rows[0] = original

    def test_relabelled_load_or_warmup(self):
        self.rows[1]["version"], self.rows[8]["version"] = self.rows[8]["version"], self.rows[1]["version"]
        with self.assertRaises(ValueError):
            self.inventory()
        self.rows[1]["version"] = self.rows[8]["version"]
        with self.assertRaises(ValueError):
            self.inventory()

    def test_file_belongs_to_one_package_in_registry_project(self):
        for key, value in (("id", self.files[1]["id"]), ("project_id", 11), ("package_id", 13),
                           ("package_id", 999), ("status", 1), ("file_store", 2), ("file_name", "wrong"),
                           ("file", "wrong"), ("size", 0), ("file_md5", bytea("0"*32)),
                           ("file_sha256", r"\N"), ("file_sha256", self.files[1]["file_sha256"][1:])):
            self.files[0], original = dict(self.files[0], **{key: value}), self.files[0]
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.inventory()
            self.files[0] = original

    def test_optional_legacy_file_digest_matches_binary(self):
        body = next(iter(self.storage.values()))
        self.files[0]["file_sha1"] = bytea(hashlib.sha1(body, usedforsecurity=False).hexdigest())
        self.inventory()
        self.files[0]["file_sha1"] = bytea("a"*40)
        with self.assertRaises(ValueError):
            self.inventory()

    def test_each_client_receipt_binds_latest_and_denied_roles(self):
        latest = ledger.digest(list(self.storage.values())[-1])
        for side in ("ce", "forge"):
            for change in (dict(tag="1.0.1"), dict(file="sha256:" + "a"*64), dict(first_release_verified=1),
                           dict(reporter_publish={"generic": 201}), dict(outsider_read={"generic": 200})):
                states = {name: dict(registry=receipt(latest)) for name in ("ce", "forge")}
                states[side]["registry"].update(change)
                with self.assertRaises(ValueError):
                    packages.receipts(states, latest)

    def test_changed_dump_after_copy_check(self):
        data = dump(self.rows, self.files)
        with self.assertRaises(ValueError):
            packages.inventory(io.BytesIO(data + b"-- changed\n"), ledger.digest(data), 7, 2)

    def test_indirect_duplicate_and_unlisted_members(self):
        prefix, members, _ = self.inventory()
        first, second, *others = self.storage.items()
        path, body = first
        for entries in ([], [first, first], [(prefix, "link")], [(path, "link")], [(path, b"wrong")],
                        [(path, second[1])], [(path.replace("/10/files/", "/99/files/"), body)],
                        [(prefix + "/extra", b"extra"), first]):
            archive = inputs.archive(*entries, second, *others)
            with self.assertRaises(ValueError):
                packages.storage(io.BytesIO(archive), prefix, members)


if __name__ == "__main__":
    unittest.main()
