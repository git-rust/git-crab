"""Offline controls for F04 shard restore and isolation observations."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import fixtures
import fixtures_repeat as repeat
import fixtures_restore as restore
import snapshot


class Restore(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tree = self.root / "repos"
        self.tree.mkdir()
        (self.tree / "private.git").mkdir()
        (self.tree / "private.git/HEAD").write_bytes(b"ref: refs/heads/main\n")
        self.db = self.root / "source.dump"
        self.db.write_bytes(b"fake")
        self.db.chmod(0o400)

    def test_all_store_bytes_and_paths_are_bound(self):
        stamp = restore.layers(self.root)
        path = self.tree / "private.git/HEAD"
        path.write_bytes(b"ref: refs/heads/mainX")
        self.assertNotEqual(stamp, restore.layers(self.root))
        path.write_bytes(b"ref: refs/heads/main\n")
        self.assertEqual(stamp, restore.layers(self.root))
        (self.tree / "private.git").rename(self.tree / "other.git")
        self.assertNotEqual(stamp, restore.layers(self.root))

    def test_foreign_layers_rejected(self):
        (self.tree / "private.git/ref").symlink_to(self.db)
        with self.assertRaises(ValueError):
            restore.layers(self.root)

    def test_wrong_dump_or_mutable_dump(self):
        stamp = restore.layers(self.root)
        self.db.chmod(0o600)
        with self.assertRaises(snapshot.CheckpointError):
            restore.layers(self.root)
        self.db.write_bytes(b"swap")
        self.db.chmod(0o400)
        self.assertNotEqual(stamp, restore.layers(self.root))

    def samples(self):
        samples = {}
        for shard in (0, 1):
            graph = fixtures.plan(35, "small", shard)
            for side in fixtures.SIDES:
                key = str(shard)+"."+side
                samples[key] = dict(plan=fixtures.checksum(graph), side=side, shard=shard,
                                    aliases=fixtures.checksum([key]), roles=deepcopy(graph["roles"]),
                                    graph=repeat.expected(graph, [0]), system=fixtures.checksum(["pg", key]))
        return samples

    def test_one_fresh_target_and_three_unchanged_controls(self):
        before = self.samples()
        after = deepcopy(before)
        after["0.candidate"]["system"] = "e"*64
        self.assertEqual(restore.compare(before, after, 35, "small"), [])

    def test_unchanged_admin_gaps_are_not_passes(self):
        before = self.samples()
        before["0.candidate"]["roles"]["admin"]["personal"] = 404
        after = deepcopy(before)
        after["0.candidate"]["system"] = "e"*64
        gaps = restore.compare(before, after, 35, "small")
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["role"], "admin")

    def test_unchanged_database_or_reused_cluster(self):
        before = self.samples()
        for sample in before.values():
            after = deepcopy(before)
            after["0.candidate"]["system"] = sample["system"]
            with self.assertRaises(ValueError):
                restore.compare(before, after, 35, "small")

    def test_dependency_or_actor_drift(self):
        before = self.samples()
        for key in before:
            for field in ("plan", "graph", "aliases", "roles", "side"):
                after = deepcopy(before)
                after["0.candidate"]["system"] = "e"*64
                after[key][field] = "a"*64
                with self.subTest(key=key,field=field), self.assertRaises(ValueError):
                    restore.compare(before, after, 35, "small")

    def test_wrong_per_shard_data_on_both_origins(self):
        before = self.samples()
        for side in fixtures.SIDES:
            before["1."+side]["graph"] = before["0."+side]["graph"]
        after = deepcopy(before)
        after["0.candidate"]["system"] = "e"*64
        with self.assertRaises(ValueError):
            restore.compare(before, after, 35, "small")

    def test_swapped_user_or_another_administrator(self):
        tenant = Mock(origin=SimpleNamespace(lease=SimpleNamespace(admin_id=17), env={}),
                      graph=dict(users=dict(reporter="user")), ids=dict(users=dict(reporter=28)))
        admin = dict(username="operator", is_admin=True, id=17)
        with patch.object(restore.admin_local, "pg", return_value=b"17"):
            tenant.request.side_effect = [admin, dict(username="user", id=28)]
            restore.account_check(tenant)
            for actor in (dict(username="other", id=28), dict(username="user", id=27),
                          dict(username="user", id=28, is_admin=True)):
                tenant.request.side_effect = [admin, actor]
                with self.assertRaises(ValueError):
                    restore.account_check(tenant)
        with patch.object(restore.admin_local, "pg", return_value=b"17\n28"):
            tenant.request.side_effect = [admin]
            with self.assertRaises(ValueError):
                restore.account_check(tenant)

    def test_cross_shard_substitution_before_restore(self):
        samples = self.samples()
        original = samples["0.candidate"]
        stamp = dict(volume=dict(system=original["system"]), sample=fixtures.checksum(original),
                     layers=restore.layers(self.root))
        for other in ("0.reference", "1.candidate"):
            with (patch.object(restore.admin_local, "verify_database"),
                  patch.object(restore.snapshot, "invoke") as command, self.assertRaises(ValueError)):
                try:
                    restore.load(self.root, {}, self.root, stamp, samples[other], set())
                finally:
                    command.assert_not_called()

    def test_volume_or_live_client_refused(self):
        lease = SimpleNamespace(owner="one", database="db", repositories="repo")
        volume = dict(vars(lease), system="first")
        origin = SimpleNamespace(lease=lease)
        with (patch.object(restore.admin_local, "pg", return_value=b"0") as pg,
              patch.object(restore, "storage", return_value=volume) as storage):
            self.assertEqual(restore.check_origin(origin, self.root, {}, "first"), volume)
            pg.return_value = b"1"
            with self.assertRaisesRegex(ValueError, "serving"):
                restore.check_origin(origin, self.root, {}, "first")
            pg.return_value = b"0"
            for key in volume:
                storage.return_value = dict(volume, **{key: "switched"})
                with self.assertRaisesRegex(ValueError, "volume"):
                    restore.check_origin(origin, self.root, {}, "first")

    def test_replay_must_reconstruct_access_decisions(self):
        before = self.samples()
        before["1.reference"]["roles"]["admin"]["private"] = 404
        after = deepcopy(before)
        after["0.candidate"]["system"] = "e"*64
        result = restore.report(35, "small", "b"*64, "a"*64, before, after)
        self.assertEqual(result["outcome"], "difference")
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertFalse(result["paired"])
        self.assertEqual(restore.replay(result, 35, "small", "b"*64), result)
        for change in (dict(differences=[]), dict(outcome="local_match"), dict(behavioral_passes=1),
                       dict(paired=True), dict(seed=36), dict(profile="capacity"), dict(binary_sha256="c"*64)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                restore.replay(result | change, 35, "small", "b"*64)
