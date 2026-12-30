"""Offline controls for F04 shard restore and isolation observations."""
from copy import copy, deepcopy
from datetime import datetime, timezone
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

    def test_equal_bytes_in_a_shared_git_object_cannot_replay_a_receipt(self):
        blob = self.tree / "private.git/objects/10/abc"
        blob.parent.mkdir(parents=True)
        blob.write_bytes(b"fixture")
        original = restore.layers(self.root)
        with tempfile.TemporaryDirectory(dir=self.root.parent) as tmp:
            (Path(tmp)/"source-object").hardlink_to(blob)
            with self.assertRaisesRegex(ValueError, "shared file"):
                restore.layers(self.root)
        self.assertEqual(restore.layers(self.root), original)

    def test_external_object_lookup_is_rejected_before_dump(self):
        info = self.tree / "private.git/objects/info"
        info.mkdir(parents=True)
        for path in (info/"alternates", info/"http-alternates", self.tree/"private.git/commondir"):
            path.write_text("/outside-source\n")
            with (self.subTest(path=path.name), tempfile.TemporaryDirectory() as dest,
                  patch.object(restore, "check_origin"), patch.object(restore.snapshot, "invoke") as dump):
                with self.assertRaisesRegex(ValueError, "Git"):
                    restore.save(self.root, {}, Path(dest), None, dict(system="private"))
                dump.assert_not_called()
            path.unlink()

    def test_extra_archive_layers_and_nonempty_capture_destination_are_refused(self):
        (self.root/"stale").write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "layers"):
            restore.layers(self.root)
        with patch.object(restore.snapshot, "invoke") as dump, self.assertRaisesRegex(ValueError, "fresh"):
            restore.save(self.root, {}, self.root, None, {})
        dump.assert_not_called()
        self.assertEqual(self.db.read_bytes(), b"fake")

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

    def test_operator_requires_a_distinct_positive_integer_identity(self):
        tenant = Mock(origin=SimpleNamespace(lease=SimpleNamespace(admin_id=1), env={}),
                      graph=dict(users=dict(reporter="user")))
        for uid, reporter in ((True, 28), (1.0, 28), (1, 1)):
            tenant.ids = dict(users=dict(reporter=reporter))
            tenant.request.side_effect = [dict(username="operator", is_admin=True, id=uid),
                                          dict(username="user", id=reporter)]
            with (self.subTest(uid=uid, reporter=reporter), patch.object(restore.admin_local, "pg", return_value=b"1"),
                  self.assertRaisesRegex(ValueError, "swapped operator")):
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

    def offline(self):
        volume = dict(system=restore.ledger.digest(b"cluster"), repositories=restore.local.identity(self.tree))
        self.enterContext(patch.object(restore, "storage", return_value=volume))
        pg = self.enterContext(patch.object(restore.admin_local, "pg"))
        pg.side_effect = [b"t|0", b"", b"cluster", b"f|0", b"cluster", b"f|0", b""]
        rejected = SimpleNamespace(returncode=2, stderr=b'database "postgres" is not currently accepting connections')
        invoke = self.enterContext(patch.object(restore.snapshot, "invoke", return_value=rejected))
        return restore.offline_source(self.root, dict(PGDATABASE="postgres"), volume), pg, invoke

    def test_source_is_parked_until_the_restarted_copy_stops(self):
        barrier, pg, probe = self.offline()
        with barrier as proof:
            self.assertFalse(self.tree.exists())
            self.assertEqual(set(proof), {"before_restore"})
        self.assertEqual(proof["before_restore"], proof["after_restart"])
        self.assertTrue(self.tree.is_dir())
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(pg.call_args.args[1], "ALTER DATABASE postgres ALLOW_CONNECTIONS true")

    def test_interrupted_receiver_reopens_only_the_original(self):
        barrier, pg, _ = self.offline()
        identity = restore.local.identity(self.tree)
        receiver = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt), barrier as proof:
            receiver(proof)
        receiver.assert_called_once_with(proof)
        self.assertEqual(set(proof), {"before_restore"})
        self.assertEqual(restore.local.identity(self.tree), identity)
        self.assertEqual(pg.call_args.args[1], "ALTER DATABASE postgres ALLOW_CONNECTIONS true")

    def test_live_connection_or_non_specific_psql_failure_blocks_the_receiver(self):
        for count, denial in ((b"f|1", b""), (b"f|0", b"server unavailable")):
            barrier, pg, probe = self.offline()
            pg.side_effect = [b"t|0", b"", b"cluster", count, b""]
            probe.return_value.stderr = denial
            with self.subTest(count=count), self.assertRaises(ValueError), barrier:
                self.fail("receiver started")
            self.assertTrue(self.tree.is_dir())
            self.assertEqual(pg.call_args.args[1], "ALTER DATABASE postgres ALLOW_CONNECTIONS true")

    def test_source_path_reuse_cannot_overwrite_another_directory(self):
        barrier, pg, _ = self.offline()
        with self.assertRaisesRegex(ValueError, "cannot reopen"), barrier:
            self.tree.mkdir()
            (self.tree/"other").write_bytes(b"separate")
        self.assertEqual((self.tree/"other").read_bytes(), b"separate")
        self.assertTrue((self.root/"parked-repos/private.git/HEAD").exists())
        self.assertEqual(pg.call_args.args[1], "ALTER DATABASE postgres ALLOW_CONNECTIONS true")

    @staticmethod
    def isolated(before):
        return {phase: dict(system=before[restore.TARGET]["system"], clients=0, login="denied", repositories="parked")
                for phase in ("before_restore", "after_restart")}

    def result(self):
        before = self.samples()
        after = deepcopy(before)
        after[restore.TARGET]["system"] = "e"*64
        changes = restore.transitions(before[restore.TARGET]["system"], after[restore.TARGET]["system"])
        return restore.report(35, "small", "b"*64, "a"*64, before, after, changes, isolation=self.isolated(before))

    def test_older_reports_and_rehashed_source_availability_cannot_prove_isolation(self):
        result = self.result()
        for version in (2, 3, 4, 5):
            with self.assertRaisesRegex(restore.HistoricalReport, "collect a new report"):
                restore.replay(result | dict(format_version=version), 35, "small", "b"*64)
        for phase in result["source_isolation"]:
            for key, value in (("clients", False), ("clients", 1), ("login", "unknown"),
                               ("repositories", "available"), ("system", result["after"][restore.TARGET]["system"])):
                altered = deepcopy(result)
                altered["source_isolation"][phase][key] = value
                with self.subTest(phase=phase, key=key), self.assertRaisesRegex(ValueError, "isolation"):
                    restore.replay(altered, 35, "small", "b"*64)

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
        self.assertEqual(result["format_version"], 6)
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
        self.assertEqual(restore.member_lists(tenant, tenant.project),
                         dict(direct={"guest": 10}, effective={"guest": 10, "maintainer": 40}))
        self.assertEqual([call.args for call in tenant.request.call_args_list], [
            ("owner", "GET", "/projects/9/members"), ("owner", "GET", "/projects/9/members/all")])
        for row in (guest, dict(manager, username="visitor"), dict(manager, id=6), dict(manager, id=True),
                    dict(manager, access_level=True), dict(manager, expires_at="2030-01-01")):
            tenant.request.side_effect = [[guest], [guest, row]]
            with self.subTest(row=row), self.assertRaises(ValueError):
                restore.member_lists(tenant, tenant.project)

    def seeded(self, profile="small"):
        graph = fixtures.plan(35, profile)
        clock = datetime(2025, 1, 1, tzinfo=timezone.utc)
        lease = fixtures.Lease("source", 1, "owner", "db", "repos")
        tenant = fixtures.Tenant(fixtures.Origin(lease, lambda: lease, "admin"), "candidate", graph,
                                 fixtures.ProvisionWindow(lambda: clock))
        tenant.ids["users"] = {role: i for i, role in enumerate(fixtures.USERS, 9)}
        tenant.ids["projects"] = dict(private=10, company=11, open=12, personal=13)
        tenant.ids["groups"] = dict(root=21, empty=22, division=23, team=24)
        tenant.ids["namespaces"] = dict(owner=31)
        root = graph["groups"]["root"]["path"]
        tenant.paths.update(root=root, empty=root+"/empty", division=root+"/division", team=root+"/division/team")
        for alias, project in graph["projects"].items():
            tenant.paths[alias] = tenant.paths[project["namespace"]] + "/" + alias
        tenant.tokens["owner"] = "owner"
        tenant.commits = [f"{i+1:040x}" for i in range(len(graph["git"]["titles"]))]
        rows = [dict(id=i+101, iid=i+1, title=title, project_id=10, state="opened", author=dict(id=9),
                     created_at=clock.isoformat(), updated_at=clock.isoformat())
                for i, title in enumerate(graph["issues"])]
        with patch.object(fixtures.client, "request", side_effect=[(201, {}, row) for row in rows]):
            tenant.issues()
        tenant.window = None
        return tenant, rows

    def inventory(self, tenant):
        paths, owner = tenant.paths, tenant.paths["owner"]
        user = dict(id=31, name=owner, path=owner, full_path=owner, kind="user", parent_id=None)
        groups = {}
        for alias, ident, parent in (("root", 21, None), ("empty", 22, 21), ("division", 23, 21), ("team", 24, 23)):
            leaf = paths[alias].split("/")[-1]
            groups[alias] = dict(id=ident, name=leaf, path=leaf, full_path=paths[alias], parent_id=parent,
                                 kind="group", visibility="public" if parent is None else "private")
        projects = [
            dict(id=ident, name=name, path=name, path_with_namespace=paths[name], visibility=level, namespace=namespace)
            for ident, name, level, namespace in ((10, "private", "private", groups["team"]),
                                                  (11, "company", "internal", groups["root"]),
                                                  (12, "open", "public", groups["root"]),
                                                  (13, "personal", "private", user))]
        replies = {"/groups?per_page=100": deepcopy(list(reversed(groups.values()))),
                   "/projects?per_page=100": deepcopy(projects[::-1]),
                   "/projects/10/forks?per_page=100": [deepcopy(projects[-1])],
                   "/namespaces/"+owner: user}
        for kind, rows in (("groups", groups.values()), ("projects", projects)):
            for row in rows:
                replies[f"/{kind}/{row['id']}"] = deepcopy(row)
        replies["/projects/13"].update(import_status="finished", forked_from_project=deepcopy(projects[0]))
        for alias, ident in tenant.ids["projects"].items():
            path = f"/projects/{ident}"
            if alias != "private":
                replies[path+"/issues?scope=all&state=all&per_page=1"] = []
            empty = alias in ("company", "open")
            replies[path].update(empty_repo=empty, default_branch="main")
            replies[path+"/repository/tags?per_page=100"] = []
            heads = {}
            if not empty:
                heads = {name: tenant.commits[index] for name, index in tenant.graph["git"]["tips"].items()}
            marker = tenant.graph["issues"][-1]
            if alias == "private" and marker in (restore.BRANCH, restore.RESTORED):
                heads[marker] = tenant.commits[-1]
            replies[path+"/repository/branches?per_page=100"] = [
                dict(name=name, default=name == "main", commit=dict(id=tip)) for name, tip in reversed(heads.items())]
        return replies

    def check_inventory(self, replies):
        tenant, _ = self.seeded()
        with patch.object(tenant, "request", side_effect=lambda role, method, path, **kw: replies[path]) as read:
            restore.topology(tenant)
        self.assertEqual({call.args for call in read.call_args_list}, {("owner", "GET", path) for path in replies})

    def grants(self, tenant, reporter=True, developer=True):
        owner = {"owner": 50}
        team = dict(owner, developer=30) if developer else owner
        direct = {"guest": 10, "maintainer": 40}
        if reporter:
            direct["reporter"] = 20
        scopes = {"/groups/21": (owner, owner), "/groups/22": (owner, owner), "/groups/23": (owner, owner),
                  "/groups/24": (team, team), "/projects/10": (direct, direct | team), "/projects/11": ({}, owner),
                  "/projects/12": ({}, owner), "/projects/13": (owner, owner)}
        replies = {}
        for scope, lists in scopes.items():
            for path, grants in zip(("/members", "/members/all"), lists, strict=True):
                replies[scope + path] = [dict(id=tenant.ids["users"][role], username=tenant.graph["users"][role],
                                              access_level=level, expires_at=None) for role, level in grants.items()]
        return replies

    def test_all_groups_and_projects_keep_their_direct_and_effective_grants(self):
        tenant, _ = self.seeded()
        for reporter, developer in ((True, True), (False, True), (False, False)):
            replies = self.grants(tenant, reporter, developer)
            with patch.object(tenant, "request", side_effect=lambda role, method, path, **kw: replies[path]) as read:
                self.assertEqual(restore.memberships(tenant), restore.expected_memberships(reporter, developer))
            self.assertCountEqual([call.args for call in read.call_args_list],
                                  [("owner", "GET", path) for path in replies])

    def test_sibling_sample_rejects_additional_grants_even_when_project_reads_still_succeed(self):
        tenant, _ = self.seeded()
        outsider = dict(id=tenant.ids["users"]["outsider"], username=tenant.graph["users"]["outsider"],
                        access_level=30, expires_at=None)
        for scope in ("/projects/11", "/projects/12", "/groups/22"):
            replies = self.inventory(tenant) | self.grants(tenant)
            for suffix in ("/members", "/members/all"):
                replies[scope + suffix].append(outsider)
            with (self.subTest(scope=scope), patch.object(restore, "account_check"),
                  patch.object(restore.repeat, "database", return_value="c"*64),
                  patch.object(tenant, "readback", return_value=dict(issue_order=[0], git={})),
                  patch.object(tenant, "project_access", return_value=tenant.graph["roles"]),
                  patch.object(tenant, "request", side_effect=lambda role, method, path, **kw: replies[path]),
                  self.assertRaisesRegex(ValueError, "checkpoint grants")):
                restore.sample(tenant)

    def test_inventory_binds_personal_namespace_independently_of_the_user_id(self):
        tenant, _ = self.seeded()
        self.check_inventory(self.inventory(tenant))
        for field, value in (("id", 9), ("kind", "group"), ("full_path", "other"), ("parent_id", 21)):
            replies = self.inventory(tenant)
            replies["/namespaces/"+tenant.paths["owner"]][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.check_inventory(replies)

    def test_sample_rejects_a_foreign_root_even_when_both_routes_and_ids_agree(self):
        for seed, shard in ((36, 0), (35, 1)):
            tenant, _ = self.seeded()
            replies = self.inventory(tenant)
            other = fixtures.plan(seed, "small", shard)["groups"]["root"]["path"]
            for row in (replies["/groups/21"], replies["/groups?per_page=100"][-1]):
                row.update(name=other, path=other, full_path=other)
            with (self.subTest(seed=seed, shard=shard), patch.object(restore, "account_check"),
                  patch.object(tenant, "request", side_effect=lambda role, method, path, **kw: replies[path]),
                  patch.object(tenant, "readback") as readback, self.assertRaisesRegex(ValueError, "checkpoint group")):
                restore.sample(tenant)
            readback.assert_not_called()

    def test_inventory_rejects_duplicate_missing_extra_and_mislabelled_rows(self):
        tenant, _ = self.seeded()
        for endpoint in ("/groups?per_page=100", "/projects?per_page=100"):
            for op in ("duplicate", "missing", "extra", "renamed", "retyped"):
                replies = self.inventory(tenant)
                rows = replies[endpoint]
                if op == "duplicate":
                    rows[0] = rows[1]
                elif op == "missing":
                    rows.pop()
                elif op == "extra":
                    rows.append(dict(rows[-1], id=555))
                elif op == "renamed":
                    rows[-1]["name"] = "other"
                else:
                    rows[0]["id"] = float(rows[0]["id"])
                with self.subTest(endpoint=endpoint, op=op), self.assertRaises(ValueError):
                    self.check_inventory(replies)

    def test_inventory_rejects_changed_namespace_edges_with_unchanged_full_paths(self):
        tenant, _ = self.seeded()
        for path, updates in (("/groups/24", dict(parent_id=22)), ("/groups/24", dict(parent_id=23.0)),
                              ("/groups/23", dict(name="other")), ("/projects/11", dict(path="different")),
                              ("/projects/10", dict(visibility="internal"))):
            replies = self.inventory(tenant)
            replies[path].update(updates)
            with self.subTest(path=path, changes=updates), self.assertRaises(ValueError):
                self.check_inventory(replies)
        for changes in (dict(id=22), dict(kind="user"), dict(path="other"), dict(parent_id=21)):
            replies = self.inventory(tenant)
            replies["/projects/10"]["namespace"].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.check_inventory(replies)

    def test_inventory_requires_exact_fork_in_both_directions(self):
        tenant, _ = self.seeded()
        forks = "/projects/10/forks?per_page=100"
        for op in ("other", "pending", "detached", "extra", "reverse", "cycle"):
            replies = self.inventory(tenant)
            fork = replies["/projects/13"]
            if op == "other":
                fork["forked_from_project"]["id"] = 12
            elif op == "pending":
                fork["import_status"] = "started"
            elif op == "detached":
                del fork["forked_from_project"]
            elif op == "extra":
                replies[forks] *= 2
            elif op == "reverse":
                replies[forks][0]["id"] = 10
            else:
                replies["/projects/10"]["forked_from_project"] = fork
            with self.subTest(op=op), self.assertRaises(ValueError):
                self.check_inventory(replies)

    def test_project_summary_must_keep_default_branch_and_empty_state(self):
        tenant, _ = self.seeded()
        for ident in tenant.ids["projects"].values():
            path = f"/projects/{ident}"
            empty = ident in (11, 12)
            for patch_row in (dict(default_branch="point-000"), dict(empty_repo=not empty), dict(empty_repo=int(empty))):
                replies = self.inventory(tenant)
                replies[path].update(patch_row)
                with self.subTest(path=path, patch=patch_row), self.assertRaisesRegex(ValueError, "repository state"):
                    self.check_inventory(replies)

    def test_unplanned_issues_in_public_internal_or_fork_projects_block_sampling(self):
        tenant, rows = self.seeded()
        for ident in (11, 12, 13):
            for state in ("opened", "closed"):
                replies = self.inventory(tenant) | self.grants(tenant)
                replies[f"/projects/{ident}/issues?scope=all&state=all&per_page=1"] = [
                    dict(rows[0], id=201, project_id=ident, state=state)]
                with (self.subTest(project=ident, state=state), patch.object(restore, "account_check"),
                      patch.object(tenant, "request", side_effect=lambda role, method, path, **kw: replies[path]),
                      patch.object(tenant, "readback", return_value=dict(issue_order=[0], git={})) as read,
                      patch.object(tenant, "project_access", return_value=tenant.graph["roles"]),
                      patch.object(restore.repeat, "database", return_value="c"*64),
                      self.assertRaisesRegex(ValueError, "unexpected checkpoint issue")):
                    restore.sample(tenant)
                read.assert_not_called()

    def test_unscheduled_heads_on_empty_sibling_projects_block_sampling(self):
        tenant, _ = self.seeded()
        for ident in (11, 12):
            replies = self.inventory(tenant) | self.grants(tenant)
            replies[f"/projects/{ident}/repository/branches?per_page=100"].append(
                dict(name="main", default=True, commit=dict(id=tenant.commits[-1])))
            with (self.subTest(project=ident), patch.object(restore, "account_check"),
                  patch.object(tenant, "request", side_effect=lambda role, method, path, **kw: replies[path]),
                  patch.object(tenant, "readback") as read, self.assertRaisesRegex(ValueError, "checkpoint branches")):
                restore.sample(tenant)
            read.assert_not_called()

    def test_reject_duplicated_missing_or_retargeted_seed_heads_and_wrong_default_flags(self):
        tenant, _ = self.seeded()
        for ident in (10, 13):
            for op in ("missing", "duplicate", "extra", "retarget", "retyped", "default", "name"):
                replies = self.inventory(tenant)
                heads = replies[f"/projects/{ident}/repository/branches?per_page=100"]
                if op == "missing":
                    heads.pop()
                elif op == "duplicate":
                    heads[1] = heads[0]
                elif op == "extra":
                    heads.append(dict(heads[0], name=fixtures.RETIRED))
                elif op == "retarget":
                    heads[0]["commit"] = heads[1]["commit"]
                elif op == "retyped":
                    heads[0]["default"] = 1
                elif op == "default":
                    heads[1]["default"] = True
                else:
                    heads[0]["name"] = "other"
                with self.subTest(project=ident, op=op), self.assertRaisesRegex(ValueError, "checkpoint branches"):
                    self.check_inventory(replies)

    def write(self, original, rows, name, **edits):
        tenant = copy(original)
        now = datetime(2025, 1, 2, tzinfo=timezone.utc)
        marker = dict(rows[-1], id=223, iid=123, title=name, created_at=now.isoformat(), updated_at=now.isoformat())
        marker.update(edits)
        with (patch.object(restore, "datetime") as clock,
              patch.object(restore, "memberships", return_value=restore.expected_memberships(True, True)),
              patch.object(fixtures.client, "request", side_effect=[(201, {}, marker), (201, {}, {})]) as request):
            clock.now.return_value = now
            iid = restore.change(tenant, name)
            self.assertEqual(iid, marker["iid"])
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args_list[0].args[2:], ("POST", tenant.project+"/issues", dict(title=name)))
        self.assertIsNone(tenant.window)
        return tenant, [marker, *reversed(rows)]

    def project_views(self, tenant, roles):
        replies = self.inventory(tenant)
        views = {}
        for role in ("admin", "outsider"):
            for alias, ident in tenant.ids["projects"].items():
                status = roles[role][alias]
                numeric = f"/projects/{ident}"
                encoded = "/projects/"+tenant.paths[alias].replace("/", "%2F")
                row = replies[numeric] if status == 200 else dict(message="404 Project Not Found")
                views[role, numeric] = views[role, encoded] = (status, row)
        return views

    def test_sample_cross_checks_paths_and_preserves_every_admin_difference(self):
        tenant, _ = self.seeded()
        roles = deepcopy(tenant.graph["roles"])
        roles["admin"].update(private=404, personal=404)
        views = self.project_views(tenant, roles)
        replies = self.inventory(tenant) | self.grants(tenant)
        with (patch.object(restore, "account_check"), patch.object(restore.repeat, "database", return_value="b"*64),
              patch.object(tenant, "request", side_effect=lambda role, method, path, **kw: replies[path]),
              patch.object(tenant, "readback", return_value=dict(issue_order=[0], git={})),
              patch.object(tenant, "project_access", return_value=deepcopy(roles)),
              patch.object(tenant, "_exchange", side_effect=lambda role, method, path: views[role, path]) as read):
            self.assertEqual(restore.sample(tenant)["roles"], roles)
            self.assertCountEqual([c.args for c in read.call_args_list],
                                  [(role, "GET", path) for role, path in views if "%2F" in path])
            views["admin", "/projects/"+tenant.paths["private"].replace("/", "%2F")] = (200, replies["/projects/10"])
            with self.assertRaisesRegex(restore.ProjectViewMismatch, "admin private status changed by path"):
                restore.sample(tenant)

    def test_role_views_reject_retyped_or_misbound_rows_and_malformed_denials(self):
        tenant, _ = self.seeded()
        roles = tenant.graph["roles"]
        views = self.project_views(tenant, roles)
        project = views["admin", "/projects/10"][1]
        with patch.object(tenant, "_exchange", side_effect=lambda role, method, path: views[role, path]):
            for row in (None, dict(project, id=10.0), dict(project, path_with_namespace=tenant.paths["personal"]),
                        dict(project, visibility="internal")):
                views["admin", "/projects/10"] = (200, row)
                with self.subTest(row=row), self.assertRaisesRegex(restore.ProjectViewMismatch, "wrong project by id"):
                    restore.check_project_views(tenant, roles, recheck_ids=True)
            views["admin", "/projects/10"] = (200, project)
            views["outsider", "/projects/13"] = (404, project)
            with self.assertRaisesRegex(ValueError, "hidden resource"):
                restore.check_project_views(tenant, roles, recheck_ids=True)

    def observe_restart(self, tenant, rows, *, detail=None, inventory=None, grants=None, history=None, drift=None):
        lease = fixtures.Lease("restarted", 1, "owner", "db", "repos")
        tenant.origin = fixtures.Origin(lease, lambda: lease, "admin")
        tenant.tokens["outsider"] = "outsider"
        baseline = tenant.graph["roles"]
        views = self.project_views(tenant, baseline)
        if drift:
            views.update(drift)
        marker = rows[0]
        replies = self.inventory(tenant) if inventory is None else inventory
        active = marker["title"] == restore.RESTORED
        replies = replies | (self.grants(tenant, active, active) if grants is None else grants)

        def respond(origin, token, method, path, body):
            if token in ("admin", "outsider"):
                self.assertEqual((origin, method), ("restarted", "GET"))
                status, project = views[token, path]
                return status, {}, project
            self.assertEqual((origin, token, method), ("restarted", "owner", "GET"))
            if path in replies:
                return 200, {}, replies[path]
            if "/issues?" in path:
                start = (int(path.split("=")[-1])-1)*fixtures.PAGE
                return 200, {}, rows[start:start+fixtures.PAGE]
            if "/issues/" in path:
                iid = int(path.split("/")[-1])
                if detail and detail["iid"] == iid:
                    return 200, {}, detail
                return 200, {}, next(row for row in rows if row["iid"] == iid)
            if path.endswith("/branches/"+marker["title"]):
                return 200, {}, dict(name=marker["title"], commit=dict(id=tenant.commits[-1]))
            return 404, {}, dict(message="not found")

        with (patch.object(restore, "account_check"), patch.object(restore.repeat, "database"),
              patch.object(restore, "role_access"),
              patch.object(fixtures.client, "request", side_effect=respond) as request):
            restore.observe(tenant, marker["iid"], marker["title"], baseline_roles=baseline, history=history)
            self.assertCountEqual([(call.args[1], call.args[3]) for call in request.call_args_list
                                   if call.args[1] != "owner"], views)
            return [call.args[3] for call in request.call_args_list]

    def test_restarts_block_transient_admin_and_outsider_changes_on_either_route(self):
        original, rows = self.seeded()
        for name in (restore.BRANCH, restore.RESTORED):
            tenant, issues = self.write(original, rows, name)
            for role, alias in (("admin", "private"), ("outsider", "personal")):
                ident = tenant.ids["projects"][alias]
                project = self.inventory(tenant)[f"/projects/{ident}"]
                drift = (404, dict(message="hidden")) if role == "admin" else (200, project)
                for key in (str(ident), tenant.paths[alias].replace("/", "%2F")):
                    with (self.subTest(name=name, role=role, key=key),
                          self.assertRaisesRegex(restore.ProjectViewMismatch, f"{role} {alias} status changed")):
                        self.observe_restart(tenant, issues, drift={(role, "/projects/"+key): drift})

    def test_restored_and_source_markers_keep_independent_issue_pages_on_restart(self):
        original, rows = self.seeded("populated")
        before = deepcopy((original.graph, original.ids, original.issue_records))
        source = self.write(original, rows, restore.BRANCH)
        restored = self.write(original, rows, restore.RESTORED)
        for tenant, issues in (restored, source):
            paths = self.observe_restart(tenant, issues)
            for path in self.inventory(tenant):
                self.assertIn(path, paths)
            self.assertIn(tenant.project+"/issues?per_page=20&page=3", paths)
            for row in issues:
                self.assertIn(tenant.project+"/issues/"+str(row["iid"]), paths)
        self.assertEqual(before, (original.graph, original.ids, original.issue_records))

    def test_source_and_restored_restarts_reject_marker_copies_in_other_projects(self):
        original, rows = self.seeded()
        for name in (restore.BRANCH, restore.RESTORED):
            tenant, issues = self.write(original, rows, name)
            for ident in (11, 12, 13):
                replies = self.inventory(tenant)
                replies[f"/projects/{ident}/issues?scope=all&state=all&per_page=1"] = [
                    dict(issues[0], id=224, project_id=ident)]
                with (self.subTest(name=name, project=ident),
                      self.assertRaisesRegex(ValueError, "unexpected checkpoint issue")):
                    self.observe_restart(tenant, issues, inventory=replies)

    def test_restarts_reject_a_retargeted_fork_even_with_unchanged_issues(self):
        original, rows = self.seeded()
        for name in (restore.BRANCH, restore.RESTORED):
            tenant, issues = self.write(original, rows, name)
            replies = self.inventory(tenant)
            replies["/projects/13"]["forked_from_project"]["id"] = 12
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "fork parent"):
                self.observe_restart(tenant, issues, inventory=replies)

    def test_tag_in_any_repository_blocks_restart_even_with_unchanged_heads(self):
        original, rows = self.seeded()
        for name in (restore.BRANCH, restore.RESTORED):
            tenant, issues = self.write(original, rows, name)
            for ident in tenant.ids["projects"].values():
                replies = self.inventory(tenant)
                replies[f"/projects/{ident}/repository/tags?per_page=100"].append(dict(name="unexpected"))
                with self.subTest(marker=name, project=ident), self.assertRaisesRegex(ValueError, "checkpoint tags"):
                    self.observe_restart(tenant, issues, inventory=replies)

    def test_restart_binds_marker_to_private_project_and_rejects_cross_copy_branch(self):
        original, rows = self.seeded()
        for name, other in ((restore.BRANCH, restore.RESTORED), (restore.RESTORED, restore.BRANCH)):
            tenant, issues = self.write(original, rows, name)
            for ident, branch in ((10, other), (13, name)):
                replies = self.inventory(tenant)
                replies[f"/projects/{ident}/repository/branches?per_page=100"].append(
                    dict(name=branch, default=False, commit=dict(id=tenant.commits[-1])))
                with self.subTest(marker=name, project=ident), self.assertRaisesRegex(ValueError, "checkpoint branches"):
                    self.observe_restart(tenant, issues, inventory=replies)

    def test_restart_accepts_only_the_exact_prior_git_writes_for_its_copy(self):
        original, rows = self.seeded()
        tenant, issues = self.write(original, rows, restore.RESTORED)
        replies = self.inventory(tenant)
        tip = "e"*40
        replies["/projects/10/repository/branches?per_page=100"].append(
            dict(name="f04-developer-restored", default=False, commit=dict(id=tip)))
        self.observe_restart(tenant, issues, inventory=replies, history={"restored": tip})
        for history in ({}, {"written": tip}, {"restored": "f"*40}):
            with self.subTest(history=history), self.assertRaisesRegex(ValueError, "checkpoint branches"):
                self.observe_restart(tenant, issues, inventory=replies, history=history)

    def test_restart_rejects_wrong_team_or_fork_membership_without_a_change_to_private_members(self):
        original, rows = self.seeded()
        tenant, issues = self.write(original, rows, restore.RESTORED)
        for path in ("/groups/24/members", "/groups/24/members/all", "/projects/13/members"):
            replies = self.grants(tenant)
            replies[path].pop()
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "checkpoint grants"):
                self.observe_restart(tenant, issues, grants=replies)

    def test_restart_rejects_changed_seed_or_marker_on_list_and_detail(self):
        original, rows = self.seeded()
        for name in (restore.BRANCH, restore.RESTORED):
            tenant, issues = self.write(original, rows, name)
            for index, row in enumerate(issues):
                stale = dict(row, updated_at="2020-01-01T00:00:00Z")
                changed = issues.copy()
                changed[index] = stale
                with self.subTest(name=name, index=index), self.assertRaisesRegex(fixtures.FixtureError, "in list"):
                    self.observe_restart(tenant, changed)
                with self.subTest(name=name, index=index), self.assertRaisesRegex(fixtures.FixtureError, "in detail"):
                    self.observe_restart(tenant, issues, detail=stale)
            with self.assertRaisesRegex(fixtures.FixtureError, "pagination"):
                self.observe_restart(tenant, issues[:1])

    def test_marker_requires_new_identity_and_its_own_creation_window(self):
        original, rows = self.seeded()
        for edits in (dict(id=rows[0]["id"]), dict(iid=rows[0]["iid"]), dict(author=dict(id=2)),
                      dict(project_id=12), dict(created_at=rows[0]["created_at"]), dict(state="closed")):
            with self.subTest(edits=edits), self.assertRaises(fixtures.FixtureError):
                self.write(original, rows, restore.RESTORED, **edits)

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
        result = restore.report(35, "small", "b"*64, "a"*64, before, after, changes, isolation=self.isolated(before))
        self.assertEqual(result["outcome"], "difference")
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertFalse(result["paired"])
        self.assertEqual(restore.replay(result, 35, "small", "b"*64), result)
        for change in (dict(differences=[]), dict(outcome="local_match"), dict(behavioral_passes=1),
                       dict(paired=True), dict(seed=36), dict(profile="capacity"), dict(binary_sha256="c"*64)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                restore.replay(result | change, 35, "small", "b"*64)
