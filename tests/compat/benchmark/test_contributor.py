"""Offline R00 controls. A focused endpoint success does not prove a handoff."""
import subprocess
import unittest
from unittest.mock import patch

import contributor as c
import contributor_local as local


class Graph(unittest.TestCase):
    def setUp(self):
        self.target = dict(id=14, iid=2, project_id=9)
        self.decoy = dict(id=12, iid=1, project_id=9)
        self.mr = dict(id=32, iid=1, project_id=9)

    def test_exact_bidirectional_identity(self):
        c.link(self.target, self.mr, [self.target], [self.mr], [])

    def test_independent_success_with_wrong_issue(self):
        for row in (self.target, self.mr, self.decoy):
            self.assertEqual(c.identity(row, "W04"), row)
        with self.assertRaises(c.Handoff) as fault:
            c.link(self.target, self.mr, [self.decoy], [], [self.mr])
        self.assertEqual((fault.exception.owner, fault.exception.step), ("W05", "mr_to_issue"))

    def test_missing_backlink_or_contaminated_decoy(self):
        for back, decoy in (([], []), ([self.mr], [self.mr]), ([self.mr, self.mr], [])):
            with self.assertRaises(c.Handoff) as fault:
                c.link(self.target, self.mr, [self.target], back, decoy)
            self.assertEqual(fault.exception.owner, "W04")

    def test_same_iid_in_another_project(self):
        with self.assertRaisesRegex(c.Handoff, "mr_to_issue"):
            c.link(self.target, self.mr, [dict(self.target, project_id=10)], [self.mr], [])

    def test_bool_is_not_an_id(self):
        with self.assertRaisesRegex(c.Handoff, "resource_identity"):
            c.identity(dict(self.mr, iid=True), "W05")

    def test_wrong_parents_or_tree(self):
        base, tip, merged = ("a"*40, "b"*40, "c"*40)
        c.merge_graph(base, tip, merged, [base, tip], True)
        for parents, tree in (([tip, base], True), ([base], True), ([base, tip], False)):
            with self.assertRaises(c.Handoff) as fault:
                c.merge_graph(base, tip, merged, parents, tree)
            self.assertEqual((fault.exception.owner, fault.exception.step), ("W03", "merge_graph"))

    def test_reply_bound_to_same_diff_and_actor(self):
        journey = c.Journey(c.start("none"), {"GET "+c.reviews.THREAD})
        journey.values.update(id=9, noteable_id=1, discussion_id="discussion")
        note = dict(id=4, author={"id": 18}, position={"head_sha": "a"*40})
        journey.notes.append(note)
        stale = dict(note, resolved=True, position={"head_sha": "b"*40})
        response = dict(id="discussion", resolved=True, resolvable=True, notes=[stale])
        journey.phase("revoked", lambda *_: (200, {"Content-Type": "application/json"}, response))
        with self.assertRaisesRegex(c.Handoff, "thread_graph"):
            journey.thread()

    def test_unknown_route_cannot_send(self):
        journey = c.Journey(c.start("none"), set())
        journey.phase("initial", lambda *_: self.fail("unexpected invocation"))
        with self.assertRaises(ValueError):
            journey.call("W01", "self", c.DEV, "GET", "/other")


class Transport(unittest.TestCase):
    def test_removed_user_requires_exact_origin_or_403(self):
        remote = "http://127.0.0.1:19876/"+c.PATH+".git"

        def probe(url):
            return subprocess.CompletedProcess([], 128, stderr=f"fatal: repository '{url}/' not found\n".encode())

        self.assertTrue(local.denied_push(probe(remote), remote))
        self.assertFalse(local.denied_push(probe(remote+"other"), remote))
        lost = subprocess.CompletedProcess([], 128, stderr=b"connection refused")
        self.assertFalse(local.denied_push(lost, remote))

    def test_lfs_and_advertisement_require_fixture_origin(self):
        for remote in ("https://example.invalid/repo.git", "http://127.0.0.1:12345/wrong/project.git"):
            with patch.object(local.http.client, "HTTPConnection") as conn:
                with self.assertRaises(ValueError):
                    local.advertisement(remote, c.DEV, {})
                with self.assertRaises(ValueError):
                    local.lfs_env(remote, c.DEV, {})
                conn.assert_not_called()

    def test_lfs_expected_pointer_and_content_are_distinct(self):
        self.assertIn(c.ledger.digest(local.ARTIFACT).encode(), local.pointer())
        self.assertIn(f"size {len(local.ARTIFACT)}".encode(), local.pointer())
        self.assertNotEqual(local.ARTIFACT, local.pointer())

    def test_unexpected_ci_is_not_success(self):
        with patch.object(local.snapshot, "invoke", return_value=b"1|0\n"):
            with self.assertRaisesRegex(c.Handoff, "unexpected_ci"):
                local.no_jobs({})


class Completeness(unittest.TestCase):
    def test_no_extra_vote_or_transfer_credit(self):
        plan = c.start("none")
        self.assertEqual(plan["component_votes"], 0)
        self.assertEqual(plan["behavioral_passes"], 0)
        self.assertFalse(plan["paired"])
        self.assertEqual(plan["blocked_legs"], list(c.ledger.LEGS))
        self.assertIn("CI", plan["remaining"])

    def test_empty_or_partial_trace_fails(self):
        for steps in ([], [dict(selector="initial.self.1")]):
            with self.assertRaisesRegex(c.Handoff, "incomplete_http"):
                c.finish(dict(c.start("none"), steps=steps))

    def test_registered_selector_count_and_disjoint_phases(self):
        stages = c.timeline()
        self.assertEqual(list(stages), ["initial", "restart", "revoked"])
        self.assertEqual([len(items) for items in stages.values()], [32, 24, 13])
        self.assertEqual(sum(items.count("merge") for items in stages.values()), 1)
        self.assertEqual(sum(items.count("remove") for items in stages.values()), 1)


if __name__ == "__main__":
    unittest.main()
