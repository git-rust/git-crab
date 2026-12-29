"""D05 copy publication and isolation controls."""
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import conversion_copies as copies
import ledger
import test_conversion_copies as inputs


class IndependentCopy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.output = self.root / "clone"
        self.pins, self.raw = inputs.fixture(self.source)

    def run_copy(self):
        raw = ledger.encode(self.raw)
        return copies.clone(self.source, self.output, (raw, ledger.digest(raw)), **self.pins)

    def test_only_verified_files_in_new_private_tree(self):
        for name in ("notes", "fence/log", "direct/private.log"):
            (self.source / name).write_bytes(b"ignored")
        result = self.run_copy()
        self.assertTrue(result["inputs_match"])
        self.assertFalse(result["conversion_verified"])
        self.assertFalse(result["release"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertNotIn(str(self.source), str(result))
        tree = self.output / "inputs"
        expected = {Path(key) for key in self.raw["exchange"]["checkpoint"]["sha256"]}
        expected.update(map(Path, ("direct/ce.sql", "direct/forge.sql", "direct/SHA256SUMS", "SHA256SUMS")))
        self.assertEqual({p.relative_to(tree) for p in tree.rglob("*") if p.is_file()}, expected)
        for path in [self.output, tree, *tree.rglob("*")]:
            if path.is_dir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
            else:
                original = self.source / path.relative_to(tree)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
                self.assertFalse(path.samefile(original))
                self.assertEqual(path.read_bytes(), original.read_bytes())
        before = (tree / "direct/ce.sql").read_bytes()
        (self.source / "direct/ce.sql").write_bytes(b"changed")
        self.assertEqual((tree / "direct/ce.sql").read_bytes(), before)

    def test_cannot_reuse_or_overlap(self):
        self.run_copy()
        with self.assertRaises((ValueError, OSError)):
            self.run_copy()
        for name in (self.source, self.source / "copy", self.root / "missing" / ".." / "copy"):
            self.output = name
            with self.assertRaises((ValueError, OSError)):
                self.run_copy()
        self.assertFalse((self.source / "copy").exists())

    def test_no_public_or_indirect_parent(self):
        for name in ("public", "alias"):
            parent = self.root / name
            if name == "alias":
                parent.symlink_to(self.root)
            else:
                parent.mkdir()
                parent.chmod(0o755)
            self.output = parent / "new"
            with self.assertRaises((ValueError, OSError)):
                self.run_copy()
            self.assertFalse(self.output.exists())

    def test_no_publication_on_corrupt_origin_or_wrong_driver(self):
        self.pins["driver"] = "d" * 40
        with self.assertRaises(ValueError):
            self.run_copy()
        self.pins["driver"] = self.raw["environment"]["driver_revision"]
        (self.source / "ce.tar").write_bytes(b"bad")
        with self.assertRaises(ValueError):
            self.run_copy()
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_copied_bytes_rechecked_before_publication(self):
        with patch.object(copies.shutil, "copyfileobj", side_effect=lambda _src, dst: dst.write(b"bad")):
            with self.assertRaises(ValueError):
                self.run_copy()
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_interrupted_write_leaves_no_partial_package(self):
        with patch.object(copies.shutil, "copyfileobj", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_copy()
        self.assertEqual(list(self.root.iterdir()), [self.source])


if __name__ == "__main__":
    unittest.main()
