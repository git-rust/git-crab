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

    def result(self):
        before = self.samples()
        after = deepcopy(before)
        after[restore.TARGET]["system"] = "e"*64
        changes = restore.transitions(before[restore.TARGET]["system"], after[restore.TARGET]["system"])
        return restore.report(35, "small", "b"*64, "a"*64, before, after, changes)

    def test_direct_and_inherited_rights_are_removed_separately(self):
        rows = self.result()["transitions"]
        for name, (direct, inherited) in {
                "written": (20, 30), "direct_removed": (None, 30), "both_removed": (None, None),
                "restored": (20, 30), "restored_restart": (20, 30), "source_restart": (None, None)}.items():
            for role, level in (("reporter", direct), ("developer", inherited)):
                row = rows[name][role]
                self.assertEqual(row["grant"]["level"], level)
                self.assertEqual(row["grant"], row["effective"])
                self.assertEqual(row["branch"], 404 if level is None else 200)
                self.assertEqual(row["issue"], row["branch"])
                self.assertIs(row["can_push"], None if level is None else level == 30)

    def test_drift_at_any_phase_blocks_replay(self):
        expected = self.result()
        for phase in expected["transitions"]:
            for role in ("reporter", "developer", "maintainer"):
                for key, value in (("can_push", 0), ("issue", 403), ("branch", 200.0),
                                   ("grant", None),
                                   ("effective", {"status": 200, "level": 10 if role == "maintainer" else 40})):
                    current = deepcopy(expected)
                    current["transitions"][phase][role][key] = value
                    with self.subTest(phase=phase, role=role, key=key), self.assertRaises(ValueError):
                        restore.replay(current, 35, "small", "b"*64)

    def test_full_membership_matrix_tracks_each_revocation_and_restart(self):
        result = self.result()
        self.assertEqual(result["format_version"], 4)
        for phase, row in result["transitions"].items():
            direct = {"guest": 10, "maintainer": 40}
            if phase in ("written", "restored", "restored_restart"):
                direct["reporter"] = 20
            effective = direct | {"owner": 50}
            if phase not in ("both_removed", "source_restart"):
                effective["developer"] = 30
            self.assertEqual(row["memberships"], dict(direct=direct, effective=effective))
            self.assertEqual(row["maintainer"]["grant"], {"status": 200, "level": 40})
            self.assertIs(row["maintainer"]["can_push"], True)

    def test_a_consistent_downgrade_after_restore_still_blocks_replay(self):
        result = self.result()
        row = result["transitions"]["restored_restart"]
        for key in ("grant", "effective"):
            row["maintainer"][key]["level"] = 20
        row["maintainer"]["can_push"] = False
        for grants in row["memberships"].values():
            grants["maintainer"] = 20
        with self.assertRaises(ValueError):
            restore.replay(result, 35, "small", "b"*64)

    def test_missing_extra_or_retyped_grants_cannot_survive_rehashing(self):
        for view in ("direct", "effective"):
            for edit in ("missing", "extra", "type"):
                result = self.result()
                rows = result["transitions"]["source_restart"]["memberships"][view]
                if edit == "missing":
                    del rows["guest"]
                elif edit == "extra":
                    rows["outsider"] = 10
                else:
                    rows["guest"] = 10.0
                with self.subTest(view=view, edit=edit), self.assertRaises(ValueError):
                    restore.replay(result, 35, "small", "b"*64)

    def test_member_lists_bind_numeric_ids_to_usernames_and_keep_only_aliases(self):
        tenant = Mock(project="/projects/9", ids={"users": {"guest": 3, "maintainer": 4}},
                      graph={"users": {"guest": "visitor", "maintainer": "manager"}})
        guest = dict(id=3, username="visitor", access_level=10, expires_at=None)
        manager = dict(id=4, username="manager", access_level=40, expires_at=None)
        tenant.request.side_effect = [[guest], [manager, guest]]
        self.assertEqual(restore.memberships(tenant),
                         dict(direct={"guest": 10}, effective={"guest": 10, "maintainer": 40}))
        self.assertEqual([call.args for call in tenant.request.call_args_list], [
            ("owner", "GET", "/projects/9/members"), ("owner", "GET", "/projects/9/members/all")])
        for row in (guest, dict(manager, username="visitor"), dict(manager, id=6), dict(manager, id=True),
                    dict(manager, access_level=True), dict(manager, expires_at="2030-01-01")):
            tenant.request.side_effect = [[guest], [guest, row]]
            with self.subTest(row=row), self.assertRaises(ValueError):
                restore.memberships(tenant)

    def test_missing_grant_stops_the_first_marker_write(self):
        tenant = Mock()
        for marker in (restore.BRANCH, restore.RESTORED):
            stale = restore.expected_memberships(True, True)
            del stale["direct"]["guest"]
            with (patch.object(restore, "memberships", return_value=stale),
                  self.subTest(marker=marker), self.assertRaisesRegex(ValueError, "before marker write")):
                restore.change(tenant, marker)
        tenant.request.assert_not_called()

    def test_restored_restart_cannot_reuse_source_evidence(self):
        for field in ("system", "marker", "developer", "reporter"):
            raw = self.result()
            phases = raw["transitions"]
            phases["restored_restart"][field] = phases["source_restart"][field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                restore.replay(raw, 35, "small", "b"*64)

    def test_no_missing_phase_or_extra_identity_field(self):
        for operation in ("missing", "private", 1, 2):
            raw = self.result()
            if operation == "missing":
                del raw["transitions"]["source_restart"]
            elif operation == "private":
                raw["transitions"]["written"]["user_id"] = 45
            else:
                raw["format_version"] = operation
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                restore.replay(raw, 35, "small", "b"*64)

    def role(self):
        tenant = Mock(project="/projects/9", ids={"groups": {"team": 5}, "users": {"reporter": 4, "developer": 3}},
                      graph={"users": {"developer": "dev", "reporter": "read"}}, commits=["a"*40])
        grant = dict(id=3, username="dev", access_level=30)
        issue = dict(iid=1, title=restore.RESTORED)
        branch = dict(name=restore.RESTORED, commit=dict(id="a"*40), can_push=True)
        rows = [grant, deepcopy(grant), issue, branch]
        tenant._exchange.side_effect = [(200, row) for row in rows]
        return tenant, rows

    def test_inherited_grant_uses_team_and_effective_role_uses_project(self):
        tenant, _ = self.role()
        self.assertEqual(restore.grant_path(tenant, "reporter"), "/projects/9/members/4")
        result = restore.role_access(tenant, "developer", 1, restore.RESTORED)
        self.assertEqual(result, self.result()["transitions"]["restored"]["developer"])
        self.assertEqual([call.args for call in tenant._exchange.call_args_list], [
            ("owner", "GET", "/groups/5/members/3"), ("owner", "GET", "/projects/9/members/all/3"),
            ("developer", "GET", "/projects/9/issues/1"),
            ("developer", "GET", "/projects/9/repository/branches/"+restore.RESTORED)])

    def test_hidden_issue_and_branch_require_owner_and_both_member_reads(self):
        tenant = Mock(project="/projects/9")
        tenant._exchange.return_value = (404, {"message": "Not Found"})
        restore.missing(tenant, 1)
        self.assertEqual(tenant._exchange.call_count, 6)
        for role in ("owner", "reporter", "developer"):
            tenant._exchange.assert_any_call(role, "GET", "/projects/9/issues/1")
            tenant._exchange.assert_any_call(role, "GET", "/projects/9/repository/branches/"+restore.BRANCH)
        for index in range(6):
            rows = [(404, {"message": "Not Found"})]*6
            rows[index] = (200, {})
            tenant._exchange.side_effect = rows
            with self.subTest(index=index), self.assertRaises(ValueError):
                restore.missing(tenant, 1)

    def test_hidden_status_cannot_mask_returned_data(self):
        tenant = Mock()
        for payload in (None, {}, {"message": ""}, {"message": "Not Found", "id": 4},
                        {"access_level": 30}, {"title": restore.BRANCH}, {"commit": {"id": "a"*40}}):
            tenant._exchange.return_value = (404, payload)
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                restore.access_read(tenant, "developer", "/projects/9/issues/1")

    def test_success_response_for_the_wrong_actor_issue_or_tip_fails(self):
        for index, edits in ((0, dict(id=4)), (1, dict(username="read")), (1, dict(access_level=True)),
                             (2, dict(iid=True)), (2, dict(title=restore.BRANCH)), (3, dict(name=restore.BRANCH)),
                             (3, dict(commit={"id": "b"*40}))):
            tenant, rows = self.role()
            rows[index].update(edits)
            with self.subTest(index=index, edits=edits), self.assertRaises(ValueError):
                restore.role_access(tenant, "developer", 1, restore.RESTORED)

    def test_replay_must_reconstruct_access_decisions(self):
        before = self.samples()
        before["1.reference"]["roles"]["admin"]["private"] = 404
        after = deepcopy(before)
        after["0.candidate"]["system"] = "e"*64
        changes = restore.transitions(before[restore.TARGET]["system"], after[restore.TARGET]["system"])
        result = restore.report(35, "small", "b"*64, "a"*64, before, after, changes)
        self.assertEqual(result["outcome"], "difference")
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertFalse(result["paired"])
        self.assertEqual(restore.replay(result, 35, "small", "b"*64), result)
        for change in (dict(differences=[]), dict(outcome="local_match"), dict(behavioral_passes=1),
                       dict(paired=True), dict(seed=36), dict(profile="capacity"), dict(binary_sha256="c"*64)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                restore.replay(result | change, 35, "small", "b"*64)
