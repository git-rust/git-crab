"""F04 overlapping membership and access evidence controls."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import fixtures
import fixtures_local as local
import fixtures_overlap as grants
import ledger


class Overlap(unittest.TestCase):
    def setUp(self):
        self.graph = fixtures.plan(35)
        self.access = {side: deepcopy(self.graph["roles"]) for side in fixtures.SIDES}
        self.rows = {side: {key: grants.expected(key) for key in grants.PHASES} for side in fixtures.SIDES}
        self.actor = SimpleNamespace(side="candidate", ids=dict(users=dict(outsider=8), groups=dict(team=9)),
                                     graph=self.graph, project="/projects/11", request=Mock(), check_members=Mock())

    def test_strongest_level_survives_each_order_of_removal(self):
        phases = list(self.rows["candidate"].values())
        self.assertEqual([row["level"] for row in phases], [None, 20, 30, 20, 40, 40, 30, None, 30, None])
        self.assertEqual([row["can_push"] for row in phases], [None, False, True, False, True, True, True, None, True, None])
        self.assertEqual([row["listed"] for row in phases], [row["level"] for row in phases])
        self.assertTrue(all(row["personal"] == 404 for row in phases))
        self.assertEqual(grants.differences(self.rows), [])

    def test_one_origin_loses_fallback_without_masking_other_grants(self):
        self.rows["reference"]["direct_fallback"].update(effective=404, level=None, listed=None)
        changes = grants.differences(self.rows)
        self.assertEqual({item["probe"] for item in changes}, {"level", "listed", "effective"})
        self.assertEqual({item["side"] for item in changes}, {"reference"})

    def test_lower_direct_level_cannot_hide_lost_push_permission(self):
        self.rows["candidate"]["stronger_team"].update(level=20, can_push=False)
        self.assertEqual([r["probe"] for r in grants.differences(self.rows)], ["level", "can_push"])

    def test_listing_detail_and_branch_are_independent(self):
        self.rows["candidate"]["team_fallback"].update(listed=40, main=404, main_push=None, main_protected=None)
        self.assertEqual({r["probe"] for r in grants.differences(self.rows)}, {"listed", "main", "main_push", "main_protected"})

    def test_private_fork_and_revocation_visibility_block_both_tenants(self):
        for phases in self.rows.values():
            phases["revoked"].update(private=200, personal=200)
        self.assertEqual(len(grants.differences(self.rows)), 4)

    def test_reject_substituted_or_missing_preconditions(self):
        for change in (dict(direct=20.0), dict(inherited=20), dict(can_push=1), dict(level=True),
                       dict(listed=3), dict(effective=404), dict(main=404), dict(private="200"), dict(extra=True)):
            rows = deepcopy(self.rows)
            rows["candidate"]["stronger_team"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                grants.differences(rows)
        del self.rows["candidate"]["promoted"]
        with self.assertRaises(ValueError):
            grants.differences(self.rows)

    def test_identity_scope_level_and_expiry(self):
        row = dict(id=8, username=self.graph["users"]["outsider"], access_level=20)
        self.assertEqual(grants.member(self.actor, row), 20)
        for change in (dict(id=7), dict(username="other"), dict(access_level=True), dict(is_admin=True),
                       dict(access_level=20.0), dict(expires_at="2027-01-01")):
            with self.subTest(change=change), self.assertRaises(fixtures.FixtureError):
                grants.member(self.actor, row | change)

    def test_never_touch_preexisting_membership(self):
        with patch.object(grants, "observe", side_effect=fixtures.FixtureError("unexpected direct grant")):
            with self.assertRaises(fixtures.FixtureError):
                grants.cycle([self.actor], {})
        self.actor.request.assert_not_called()

    def test_interruption_unwinds_both_outstanding_grants(self):
        with patch.object(grants, "observe", side_effect=[{}, {}, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                grants.cycle([self.actor], {})
        self.assertEqual([call.args[2] for call in self.actor.request.call_args_list if call.args[1] == "DELETE"],
                         ["/groups/9/members/8?skip_subresources=true", "/projects/11/members/8"])

    def test_replay_keeps_a_difference_after_rehash(self):
        self.rows["candidate"]["team_fallback"].update(listed=40)
        result = local.report(self.graph, self.access, "a"*64, overlap=self.rows)
        self.assertEqual((result["format_version"], result["paired"], result["behavioral_passes"]), (8, False, 0))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "matrix.json"
        path.write_bytes(ledger.encode(result))
        args = SimpleNamespace(profile="small", seed=35, shard=0, binary_sha256="a"*64, verify=path,
                               admin_cycle=False, share_cycle=False, expiry_cycle=False, bot_cycle=False,
                               overlap_cycle=True, sha256=ledger.digest(path.read_bytes()))
        self.assertEqual(local.verify(args), result)
        for change in (dict(outcome="local_match"), dict(differences=[]), dict(paired=True),
                       dict(format_version=7), dict(behavioral_passes=1)):
            path.write_bytes(ledger.encode(result | change))
            args.sha256 = ledger.digest(path.read_bytes())
            with self.subTest(change=change), self.assertRaises(ValueError):
                local.verify(args)

    def test_must_not_combine_cycles(self):
        with self.assertRaises(ValueError):
            local.report(self.graph, self.access, "a"*64, overlap=self.rows, service={})

    def test_default_removal_and_skip_subresources_are_distinct(self):
        with patch.object(grants, "observe", return_value={}):
            grants.cycle([self.actor], {})
        paths = [call.args[2] for call in self.actor.request.call_args_list if call.args[1] == "DELETE"]
        self.assertEqual(paths, ["/groups/9/members/8?skip_subresources=true", "/projects/11/members/8",
                                 "/groups/9/members/8?skip_subresources=true", "/groups/9/members/8"])

    def test_earlier_point_does_not_substitute_for_protected_main(self):
        self.actor.commits = ["1"*40, "2"*40, "3"*40]
        row = dict(name="main", commit=dict(id="3"*40), protected=True, can_push=False)
        self.actor._exchange = Mock(return_value=(200, row))
        self.assertEqual(grants.branch(self.actor, "main"), (200, True, False))
        row["name"] = "point-000"
        with self.assertRaises(fixtures.FixtureError):
            grants.branch(self.actor, "point-000")
        row["commit"]["id"] = "1"*40
        row.update(protected=False, can_push=True)
        self.assertEqual(grants.branch(self.actor, "point-000"), (200, False, True))

    def test_inherited_developer_does_not_imply_a_protected_push(self):
        self.rows["candidate"]["stronger_team"].update(main_push=True)
        change, = grants.differences(self.rows)
        self.assertEqual((change["probe"], change["observed"], change["expected"]), ("main_push", True, False))

    def test_hidden_branch_cannot_include_a_commit(self):
        self.actor._exchange = Mock(return_value=(404, dict(message="hidden", commit=dict(id="1"*40))))
        with self.assertRaises(fixtures.FixtureError):
            grants.branch(self.actor, "main")


class BranchWrites(unittest.TestCase):
    def setUp(self):
        self.graph = fixtures.plan(35)
        self.access = {side: deepcopy(self.graph["roles"]) for side in fixtures.SIDES}
        self.actor = SimpleNamespace(ids=dict(projects=dict(personal=12)), project="/projects/11",
                                     commits=["1"*40, "2"*40, "3"*40], _exchange=Mock(side_effect=self.exchange))
        self.branch = None
        self.create, self.delete = 201, 204
        self.apply_create = self.apply_delete = True
        self.in_fork = False
        self.substitute = {}

    def exchange(self, role, method, path, body=None):
        denied = dict(message="private denial")
        if method == "GET":
            self.assertEqual(role, "owner")
            if path.startswith("/projects/12/") and not self.in_fork:
                return 404, denied
            return (200, self.branch) if self.branch else (404, denied)
        self.assertTrue(path.startswith("/projects/11/repository/branches"))
        if method == "POST":
            self.assertEqual(body["ref"], self.actor.commits[0])
            self.assertIsNone(self.branch)
            row = dict(name=body["branch"], commit=dict(id=body["ref"]), protected=False)
            if role == "owner" or self.apply_create:
                self.branch = row
            if role == "owner":
                return 201, row
            return self.create, (row if self.create == 201 else denied) | self.substitute
        self.assertEqual(method, "DELETE")
        self.assertTrue(path.endswith("/"+self.branch["name"]))
        if role == "owner" or self.apply_delete:
            self.branch = None
        return (204, None) if role == "owner" or self.delete == 204 else (self.delete, denied)

    def test_allowed_and_denied_writes_leave_no_temporary_branch(self):
        for phase in grants.PHASES:
            row = grants.expected(phase, writes=True)
            self.create, self.delete = row["create"], row["delete"]
            self.apply_create = self.create == 201
            self.apply_delete = self.delete == 204
            actual = grants.write_probe(self.actor, phase)
            self.assertEqual(actual, {k: row[k] for k in ("create", "after_create", "delete", "after_delete")})
            self.assertIsNone(self.branch)
        calls = self.actor._exchange.call_args_list
        for method in ("POST", "DELETE"):
            self.assertEqual(len([c for c in calls if c.args[:2] == ("outsider", method)]), 10)

    def test_owner_checks_persistence_independently_of_success_responses(self):
        self.apply_create = self.apply_delete = False
        observed = grants.write_probe(self.actor, "promoted")
        self.assertEqual(observed, dict(create=201, after_create=404, delete=204, after_delete=200))
        self.assertIsNone(self.branch)

    def test_denial_with_a_side_effect_cannot_match(self):
        self.create = self.delete = 403
        observed = grants.write_probe(self.actor, "direct_fallback")
        self.assertEqual(observed, dict(create=403, after_create=200, delete=403, after_delete=404))

    def test_preexisting_branch_blocks_before_any_mutation(self):
        self.branch = dict(name="unexpected", commit=dict(id="1"*40), protected=False)
        with self.assertRaises(fixtures.FixtureError):
            grants.write_probe(self.actor, "direct")
        self.assertTrue(all(c.args[1] == "GET" for c in self.actor._exchange.call_args_list))

    def test_branch_must_not_appear_on_fork(self):
        self.in_fork = True
        with self.assertRaises(fixtures.FixtureError):
            grants.write_probe(self.actor, "promoted")

    def test_wrong_tip_protection_or_leaked_error_body_blocks(self):
        for self.create, self.substitute in ((201, dict(commit=dict(id="3"*40))), (201, dict(protected=True)),
                                             (201, dict(name="other")), (404, dict(commit=dict(id="1"*40)))):
            self.branch = None
            with self.assertRaises(fixtures.FixtureError):
                grants.write_probe(self.actor, "promoted")

    def matrix(self):
        return {s: {k: grants.expected(k, writes=True) for k in grants.PHASES} for s in fixtures.SIDES}

    def test_reporter_forbidden_after_downgrade_and_revoked_actor_hidden(self):
        phases = list(self.matrix()["reference"].values())
        self.assertEqual([r["create"] for r in phases], [404, 403, 201, 403, 201, 201, 201, 404, 201, 404])
        self.assertEqual([r["delete"] for r in phases], [404, 403, 204, 403, 204, 204, 204, 404, 204, 404])
        self.assertEqual(grants.differences(self.matrix(), writes=True), [])

    def test_can_push_and_http_codes_do_not_mask_wrong_state(self):
        rows = self.matrix()
        rows["reference"]["team_fallback"]["after_create"] = 404
        rows["candidate"]["cascade"]["after_delete"] = 404
        delta = grants.differences(rows, writes=True)
        self.assertEqual([(r["side"], r["phase"], r["probe"]) for r in delta],
                         [("reference", "team_fallback", "after_create"), ("candidate", "cascade", "after_delete")])

    def test_read_only_and_write_cycles_are_not_interchangeable(self):
        with self.assertRaises(ValueError):
            grants.differences(self.matrix())
        rows = {s: {k: grants.expected(k) for k in grants.PHASES} for s in fixtures.SIDES}
        with self.assertRaises(ValueError):
            grants.differences(rows, writes=True)
        with self.assertRaises(ValueError):
            local.report(self.graph, self.access, "a"*64, branch=True)

    def test_partial_or_malformed_status_records_are_invalid(self):
        for key, value in (("after_create", 403), ("after_delete", True), ("create", 201.0), ("delete", "404")):
            rows = self.matrix()
            rows["reference"]["promoted"][key] = value
            with self.assertRaises(ValueError):
                grants.differences(rows, writes=True)
        del rows["reference"]["promoted"][key]
        with self.assertRaises(ValueError):
            grants.differences(rows, writes=True)

    def test_offline_replay_preserves_admin_and_mutation_differences(self):
        rows = self.matrix()
        for side in fixtures.SIDES:
            self.access[side]["admin"].update(private=404, personal=404)
        rows["candidate"]["stronger_team"]["delete"] = 403
        result = local.report(self.graph, self.access, "a"*64, overlap=rows, branch=True)
        self.assertEqual((result["format_version"], result["paired"], result["behavioral_passes"]), (9, False, 0))
        self.assertEqual(len(result["differences"]), 5)
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))/"writes.json"
        args = SimpleNamespace(profile="small", seed=35, shard=0, binary_sha256="a"*64, verify=path,
                               admin_cycle=False, share_cycle=False, expiry_cycle=False, bot_cycle=False,
                               branch_cycle=True)

        def replay():
            path.write_bytes(ledger.encode(result))
            args.sha256 = ledger.digest(path.read_bytes())
            return local.verify(args)

        self.assertEqual(replay(), result)
        result["differences"].pop()
        with self.assertRaises(ValueError):
            replay()
