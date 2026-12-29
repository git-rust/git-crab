"""F04 direct, shared and inherited group access on a pair of synthetic tenants."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import fixtures
import fixtures_group_share as group
import fixtures_local as local
import ledger


class Access(unittest.TestCase):
    def setUp(self):
        self.graph = fixtures.plan(35)
        self.access = {side: deepcopy(self.graph["roles"]) for side in fixtures.SIDES}
        self.rows = {side: {phase: group.expected(phase) for phase in group.PHASES} for side in fixtures.SIDES}

    def test_only_the_intersection_gives_reporter(self):
        phases = self.rows["candidate"]
        self.assertEqual([row["main"] for row in phases.values()], [404, 200, 404, 200, 404])
        self.assertEqual([row["effective_level"] for row in phases.values()], [None, 20, None, 20, None])
        self.assertEqual([row["member"] for row in phases.values()], [30, 30, None, 30, 30])
        self.assertEqual([row["share"] for row in phases.values()], [None, 20, 20, 20, None])
        self.assertEqual(group.differences(self.rows), [])

    def test_lost_or_swapped_membership_cannot_become_a_valid_access_result(self):
        for phase, key, value in (("detached", "member", 30), ("shared", "member", 20),
                                  ("restored", "share", 30), ("revoked", "share", 20)):
            data = deepcopy(self.rows)
            data["reference"][phase][key] = value
            with self.assertRaises(ValueError):
                group.differences(data)

    def test_effective_too_high_and_wrong_push_are_distinct(self):
        self.rows["candidate"]["shared"].update(can_push=True, effective_level=30, team_level=30)
        diffs = group.differences(self.rows)
        self.assertEqual({item["probe"] for item in diffs}, {"can_push", "effective_level", "team_level"})

    def test_invisible_team_and_repository_must_not_carry_permissions(self):
        for key, value in (("team_level", 20), ("effective_level", 20), ("can_push", False), ("main", True),
                           ("effective", 0), ("private", 200.0), ("personal", "404")):
            data = deepcopy(self.rows)
            data["candidate"]["revoked"][key] = value
            with self.assertRaises(ValueError):
                group.differences(data)

    def test_deleted_link_and_missing_phase(self):
        del self.rows["reference"]["revoked"]
        with self.assertRaises(ValueError):
            group.differences(self.rows)

    def test_link_identity_checks_both_namespaces(self):
        tenant = SimpleNamespace(ids={"groups": dict(team=12, empty=19)},
                                 paths=dict(team="test/private/team", empty="test/empty"))
        link = dict(group_id=19, group_full_path="test/empty", group_access_level=20, expires_at=None)
        src = dict(id=12, full_path="test/private/team", shared_with_groups=[link])
        group.check_link(tenant, src, True)
        for changed in (dict(group_id=12), dict(group_full_path="test/private/team"),
                        dict(group_access_level=30), dict(expires_at="2030-01-01")):
            with self.assertRaises(fixtures.FixtureError):
                group.check_link(tenant, dict(src, shared_with_groups=[link | changed]), True)
        with self.assertRaises(fixtures.FixtureError):
            group.check_link(tenant, src, False)

    def test_replay_requires_own_format_and_fresh_verdict(self):
        for side in fixtures.SIDES:
            self.rows[side]["detached"]["private"] = 200
        report = local.report(self.graph, self.access, "a"*64, group_share=self.rows)
        self.assertEqual((report["format_version"], len(report["differences"])), (6, 2))
        self.assertFalse(report["paired"])
        self.assertEqual(report["behavioral_passes"], 0)
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))/"group.json"
        path.write_bytes(ledger.encode(report))
        args = SimpleNamespace(profile="small", seed=35, shard=0, binary_sha256="a"*64, verify=path,
                               admin_cycle=False, share_cycle=False, expiry_cycle=False, bot_cycle=False,
                               group_share_cycle=True, sha256=ledger.digest(path.read_bytes()))
        self.assertEqual(local.verify(args), report)
        path.write_bytes(ledger.encode(dict(report, differences=[])))
        args.sha256 = ledger.digest(path.read_bytes())
        with self.assertRaises(ValueError):
            local.verify(args)

    def test_failure_after_detaching_still_revokes_link(self):
        tenant = SimpleNamespace(side="reference", ids={"groups": dict(team=1, empty=2), "users": dict(outsider=3)},
                                 request=Mock())
        with patch.object(group, "observe", side_effect=[{}, {}, fixtures.FixtureError("stopped")]):
            with self.assertRaisesRegex(fixtures.FixtureError, "stopped"):
                group.cycle([tenant], {})
        deleted = [call.args[:3] for call in tenant.request.call_args_list if call.args[1] == "DELETE"]
        self.assertEqual(deleted, [("outsider", "DELETE", "/groups/1/share/2"),
                                   ("owner", "DELETE", "/groups/2/members/3"),
                                   ("owner", "DELETE", "/groups/1/share/2")])

    def test_failure_after_restore_also_removes_reinstated_member(self):
        tenant = SimpleNamespace(side="candidate", ids={"groups": dict(team=12, empty=13), "users": dict(outsider=44)},
                                 request=Mock())
        with patch.object(group, "observe", side_effect=[{}, {}, {}, fixtures.FixtureError("stopped")]):
            with self.assertRaisesRegex(fixtures.FixtureError, "stopped"):
                group.cycle([tenant], {})
        self.assertEqual([call.args[:3] for call in tenant.request.call_args_list[-2:]],
                         [("owner", "DELETE", "/groups/12/share/13"), ("owner", "DELETE", "/groups/13/members/44")])

    def test_symmetric_failure_still_fails_and_keeps_original_administrator_mismatch(self):
        for side in fixtures.SIDES:
            self.access[side]["admin"]["personal"] = 404
            self.rows[side]["restored"].update(main=404, can_push=None)
        report = local.report(self.graph, self.access, "a"*64, group_share=self.rows)
        self.assertEqual(report["outcome"], "difference")
        self.assertEqual(len(report["differences"]), 6)
        for side in fixtures.SIDES:
            self.assertEqual({row.get("probe", row.get("project")) for row in report["differences"]
                              if row["side"] == side}, {"personal", "main", "can_push"})

    def test_mixed_access_cycles_are_rejected(self):
        with self.assertRaises(ValueError):
            local.report(self.graph, self.access, "a"*64, group_share=self.rows, bot={})
