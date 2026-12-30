"""Verify the frozen E7 Distribution graph before D05 can publish its copy."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import conversion_copies as copies
import ledger
import test_conversion_copies as inputs


class RegistryCopies(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.home / "source"
        self.source.mkdir()
        self.pins, self.raw = inputs.fixture(self.source)
        self.files = inputs.registry_files()[0]

    def repin(self, name, data):
        (self.source / name).write_bytes(data)
        hashes = self.raw["exchange"]["checkpoint"]["sha256"]
        hashes["./" + name] = ledger.digest(data)
        (self.source / "SHA256SUMS").write_text(inputs.sums(hashes))

    def replace_forge(self, *entries):
        self.repin("forge.tar", inputs.archive((inputs.MEMBERS["./forge.tar"], inputs.PAYLOAD), *entries))

    def verify(self, files=None, *, clone=False):
        if files is not None:
            self.repin("ce-registry.tar", files if isinstance(files, bytes) else inputs.archive(*files.items()))
        raw = ledger.encode(self.raw)
        receipt = raw, ledger.digest(raw)
        if clone:
            return copies.clone(self.source, self.home / "clone", receipt, **self.pins)
        return copies.verify(self.source, receipt, **self.pins)

    def test_exact_inventory_in_arbitrary_archive_order(self):
        result = self.verify(dict(reversed(self.files.items())))
        self.assertEqual((result["ce_oci_tags"], result["ce_oci_blobs"], result["ce_oci_links"]), (102, 306, 510))
        self.assertFalse(result["conversion_verified"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertNotIn(b"owner", ledger.encode(result))

    def test_repinning_lfs_alone_cannot_publish_a_reverse_copy(self):
        self.replace_forge()
        with self.assertRaises(ValueError):
            self.verify(clone=True)
        self.assertFalse((self.home / "clone").exists())

    def test_reverse_store_ignores_archive_order_and_runtime_files(self):
        self.replace_forge(("registry/blobs/lock", b""), ("registry/issuer.key", b"unrelated"),
                           *reversed(self.files.items()))
        result = self.verify()
        self.assertEqual(result["oci_origins_verified"], 2)
        self.assertFalse(result["conversion_verified"])

    def test_repacked_warmup_with_matching_last_receipts_is_not_the_same_graph(self):
        old = inputs.registry_image("0.0.2")[0]
        changed = inputs.registry_image("0.0.2", mtime=1)[0]
        files = {k: v for k, v in self.files.items() if k not in old} | changed
        self.replace_forge(*files.items())
        with self.assertRaisesRegex(ValueError, "different Forge registry graph"):
            self.verify()
        self.assertEqual(self.verify(files)["oci_origins_verified"], 2)

    def test_reverse_store_rejects_replaced_links_blobs_and_repository(self):
        image = inputs.registry_image("0.0.1")[0]
        link = next(k for k in image if k.endswith("/current/link"))
        blob = next(k for k in image if k.endswith("/data"))
        for key, value in ((link, b"sha256:" + b"0"*64), (blob, b"changed"), (link, "outside")):
            self.replace_forge(*(self.files | {key: value}).items())
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.verify()
        self.replace_forge(*((k.replace("4455owner", "4455other"), v) for k, v in self.files.items()))
        with self.assertRaises(ValueError):
            self.verify()

    def test_reverse_store_rejects_a_duplicate_or_indirect_ancestor(self):
        key = next(iter(self.files))
        for entry in ((key, self.files[key]), ("registry", "elsewhere"), ("registry/blobs", "elsewhere")):
            self.replace_forge(entry, *self.files.items())
            with self.subTest(key=entry[0]), self.assertRaises(ValueError):
                self.verify()

    def test_plain_file_cannot_publish_a_clone_even_with_both_hashes_recomputed(self):
        with self.assertRaises(ValueError):
            self.verify(b"not a registry archive", clone=True)
        self.assertFalse((self.home / "clone").exists())

    def test_gaps_and_unrelated_versions(self):
        for tag in ("0.0.2", "1.0.1", "1.0.54", "1.0.100"):
            remove = inputs.registry_image(tag)[0]
            remaining = {k: v for k, v in self.files.items() if k not in remove}
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                self.verify(remaining | inputs.registry_image("3.0.1")[0])

    def test_registry_path_must_match_owner_and_project(self):
        for old, new in (("4455owner", "4455outsider"), ("e701234567-registry", "e701234567-git")):
            with self.subTest(new=new), self.assertRaises(ValueError):
                self.verify({k.replace(old, new): v for k, v in self.files.items()})

    def test_changed_links_and_blob_content(self):
        image = inputs.registry_image("1.0.54")[0]
        for key, value in image.items():
            with self.subTest(path=key), self.assertRaises(ValueError):
                self.verify(self.files | {key: value[:-1] + bytes([value[-1] ^ 1])})

    def test_complete_replacement_graph_must_still_match_the_fixture(self):
        remove = inputs.registry_image("1.0.100")[0]
        remaining = {k: v for k, v in self.files.items() if k not in remove}
        for change in (dict(payload=b"z"*65536), dict(size_delta=1), dict(diff="sha256:" + "0"*64)):
            image, receipt = inputs.registry_image("1.0.100", **change)
            for state in self.raw["rounds"]["A"]["state"].values():
                state["registry"] = receipt
            self.replace_forge(*(remaining | image).items())
            with self.subTest(change=list(change)), self.assertRaises(ValueError):
                self.verify(remaining | image)

    def test_indirect_and_duplicate_members(self):
        member = next(iter(self.files))
        with self.assertRaises(ValueError):
            self.verify(self.files | {member: "elsewhere"})
        with self.assertRaises(ValueError):
            self.verify(inputs.archive((member, self.files[member]), *self.files.items()))

    def test_both_clients_must_identify_the_last_measurement(self):
        for side in ("ce", "forge"):
            state = self.raw["rounds"]["A"]["state"][side]
            original = deepcopy(state["registry"])
            for key, value in (("tag", "1.0.99"), ("manifest", "sha256:" + "0"*64),
                               ("file", "sha256:" + "0"*64), ("first_release_verified", 1),
                               ("outsider_read", dict(oci=200, generic=404))):
                state["registry"] = original | {key: value}
                with self.subTest(side=side, key=key), self.assertRaises(ValueError):
                    self.verify()
            state["registry"] = original


if __name__ == "__main__":
    unittest.main()
