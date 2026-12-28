"""Integration with freshly initialized PostgreSQL and Git only."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import snapshot


@unittest.skipUnless(os.getenv("GITCRAB_SNAPSHOT_TEST") == "1", "opt in to disposable PostgreSQL and Git")
class Recovery(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="pg-")))

    def test_independent_restores_leave_pristine_checkpoint(self):
        item = snapshot.Checkpoint(self.home, "reference")
        receipt = item.freeze()
        original = item.verify(receipt)
        self.assertEqual(original["fence"]["sqlstate"], "25006")
        self.assertFalse(original["fence"]["writer_login"])
        self.assertEqual(original["fence"]["receive_pack"], "denied_hidden_ref")
        self.assertEqual(original["fence"]["other_connections"], 0)
        self.assertFalse((item.home / "parked/pg/postmaster.pid").exists())
        self.assertFalse(item.source.exists())
        targets = [item.restore(receipt) for _ in range(2)]
        self.assertEqual(len({target["receiver"] for target in targets} | {original["system"]}), 3)
        for target in targets:
            self.assertEqual(target["next_project"], 3)
            self.assertTrue(target["receiver_ref"])
        self.assertEqual(item.verify(receipt), original)
        self.assertFalse(list(item.home.glob("copy-*")))

    def test_interrupt_after_dump_leaves_no_receipt_or_server(self):
        item = snapshot.Checkpoint(self.home, "candidate")
        real = snapshot.git

        def interrupted(env, *args, **kwargs):
            if args[:2] == ("bundle", "create"):
                self.assertGreater((item.archive / "database.dump").stat().st_size, 0)
                raise KeyboardInterrupt
            return real(env, *args, **kwargs)

        with patch.object(snapshot, "git", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            item.freeze()
        self.assertIsNone(item.receipt)
        self.assertFalse((item.archive / "manifest.json").exists())
        self.assertFalse((item.source / "pg/postmaster.pid").exists())
        self.assertFalse((item.source / "s/.s.PGSQL.5432").exists())
        self.assertTrue((item.source / "repo.git/refs/heads/main").is_file())
        with self.assertRaisesRegex(snapshot.CheckpointError, "incomplete"):
            item.restore(None)

    def test_damaged_real_bundle_never_reaches_a_receiver(self):
        item = snapshot.Checkpoint(self.home, "reference")
        receipt = item.freeze()
        bundle = item.archive / "repository.bundle"
        bundle.chmod(0o600)
        with bundle.open("ab") as stream:
            stream.write(b"altered")
        bundle.chmod(0o400)
        with patch.object(snapshot, "cluster", side_effect=AssertionError), self.assertRaisesRegex(
                snapshot.CheckpointError, "layer changed"):
            item.restore(receipt)
        self.assertFalse(list(item.home.glob("copy-*")))


if __name__ == "__main__":
    unittest.main()
