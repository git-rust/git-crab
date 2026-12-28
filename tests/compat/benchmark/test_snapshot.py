"""Receipt and layer validation without any database or Git process."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import snapshot


class Validation(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(snapshot, "cluster", side_effect=AssertionError))
        self.item = self.create("reference")

    def create(self, side):
        item = snapshot.Checkpoint(self.home, side)
        item.archive.mkdir()
        for name in snapshot.LAYERS:
            layer = item.archive / name
            layer.write_bytes((name + side).encode())
            layer.chmod(0o400)
        record = dict(version=1, profile="synthetic-pg-bare-git", origin=side, marker=item.marker,
                      stores=dict(snapshot.STORES), layers={name: snapshot.layer(item.archive / name)
                                                            for name in snapshot.LAYERS})
        self.sign(item, record)
        return item

    @staticmethod
    def sign(item, record):
        # Simulate the receipt issuer producing a well-hashed but incompatible manifest.
        manifest = item.archive / "manifest.json"
        if manifest.exists():
            manifest.chmod(0o600)
        manifest.write_text(json.dumps(record))
        manifest.chmod(0o400)
        item.receipt = snapshot.layer(manifest)["sha256"]

    def reject(self, label):
        with self.assertRaisesRegex(snapshot.CheckpointError, label):
            self.item.restore(self.item.receipt)

    def test_receipt_is_bound_to_the_source(self):
        other = self.create("candidate")
        self.assertNotEqual(other.receipt, self.item.receipt)
        with self.assertRaisesRegex(snapshot.CheckpointError, "wrong"):
            self.item.restore(other.receipt)
        row = self.item.verify(self.item.receipt)
        self.sign(self.item, dict(row, origin="candidate"))
        self.reject("origin")

    def test_unknown_or_missing_stores(self):
        row = self.item.verify(self.item.receipt)
        for state in (None, "unknown", "captured"):
            with self.subTest(state=state):
                stores = dict(row["stores"])
                if state:
                    stores["gitaly"] = state
                else:
                    del stores["gitaly"]
                self.sign(self.item, dict(row, stores=stores))
                self.reject("store")

    def test_stale_manifest_digest(self):
        path = self.item.archive / "manifest.json"
        path.chmod(0o600)
        path.write_text("{}")
        path.chmod(0o400)
        self.reject("manifest changed")

    def test_missing_extra_or_corrupt_layer(self):
        path = self.item.archive / "database.dump"
        extra = self.item.archive / "extra"
        extra.touch()
        self.reject("storage")
        extra.unlink()
        path.unlink()
        self.reject("storage")
        path.write_bytes(b"altered")
        path.chmod(0o400)
        self.reject("layer changed")

    def test_foreign_aliases_and_writable_backups(self):
        path = self.item.archive / "repository.bundle"
        path.chmod(0o600)
        self.reject("unsafe")
        path.chmod(0o400)
        alias = self.home / "other"
        alias.hardlink_to(path)
        self.reject("unsafe")
        path.unlink()
        path.symlink_to(alias)
        self.reject("unsafe")

    def test_online_source_refused(self):
        self.item.source.mkdir()
        self.reject("storage")

    def test_refuse_existing_origin_or_path_input(self):
        with self.assertRaises(FileExistsError):
            snapshot.Checkpoint(self.home, "reference")
        with self.assertRaisesRegex(snapshot.CheckpointError, "origin"):
            snapshot.Checkpoint(self.home, "../other")


if __name__ == "__main__":
    unittest.main()
