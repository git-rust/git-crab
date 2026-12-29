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
