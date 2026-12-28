"""W05 offline state machine and merge graph controls."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import clients_git as t05
import ledger
import reviews
import reviews_local as local

BASE, FIRST, NEXT, MERGED = (s * 40 for s in "abcd")
ACTORS = dict(owner=11, reporter=12)
HEADERS = {"Content-Type": "application/json", "X-Total": "1", "X-Per-Page": "20", "Link": [], "X-Page": "1"}
CLOCK = "2024-02-01T04:20:00Z"


def timeline():
    rows = [dict(case_id="w05." + case, status=reviews.CASES[case][2], step=f"{stage}.{n}", differences=[])
            for stage, cases in reviews.STAGES.items() for n, case in enumerate(cases)]
    order = ("initial", "updated", "before_merge", "denied", "stale", "after_merge", "persisted")
    git = [dict(step=step, graph="local_match", source=FIRST if n == 0 else NEXT, target="merge" if n >= 5 else "main")
           for n, step in enumerate(order)]
    return dict(git=git, topic=FIRST, records=rows)


class Review(unittest.TestCase):
    def setUp(self):
        self.mr = reviews.Review(BASE, FIRST, 9, ACTORS)
        self.mr.ids = {"id": 13, "iid": 4}
        self.mr.thread = "thread-7"
        self.request = Mock()
        self.mr.start("open", self.request)

    def test_exact_profile_and_labels(self):
        result = timeline()
        steps = list(ledger.plan_steps(list(reviews.profile())))
        self.assertEqual(len(result["records"]), 62)
        self.assertEqual(len(steps), 62 * len(ledger.LEGS))
        self.assertCountEqual([(key, step) for key, leg, step in steps if leg == "A"],
                              [(row["case_id"], row["step"]) for row in result["records"]])
        self.assertEqual(local.complete(result), "local_match")

    def test_absent_and_json_inputs_are_separate(self):
        self.request.return_value = (400, HEADERS, {"error": "unused"})
        self.mr.call("reply.absent")
        self.mr.call("reply.empty", {})
        for item, payload in zip(self.request.call_args_list, (None, {}), strict=True):
            self.assertEqual(item.args, ("owner", "POST", "/projects/9/merge_requests/4/discussions/thread-7/notes",
                                         payload))
        self.assertEqual(self.mr.errors, [])

    def test_rejected_operation_must_match_status(self):
        for name, status in (("start.absent", 415), ("reply.empty", 422), ("resolve.empty", 422)):
            self.request.return_value = status, HEADERS, {"message": "never-export"}
            self.mr.call(name)
            self.assertEqual(self.mr.errors, ["status"])
            self.assertEqual(self.mr.rows[-1]["envelope"], "message")
        self.assertNotIn(b"never-export", ledger.encode(self.mr.rows))

    def test_denial_and_stale_use_distinct_identities_and_commits(self):
        self.mr.heads.insert(0, NEXT)
        self.request.side_effect = [(401, HEADERS, {"message": "401 Unauthorized"}),
                                    (409, HEADERS, {"message": "SHA does not match HEAD of source branch"})]
        for case in ("denied", "stale"):
            self.mr.accept(case)
            self.assertEqual(self.mr.errors, [])
        self.assertEqual([(c.args[0], c.args[3]["sha"]) for c in self.request.call_args_list],
                         [("reporter", NEXT), ("owner", FIRST)])
        self.assertIsNone(self.mr.merged)

    def test_stale_status_alone_insufficient(self):
        self.request.return_value = 409, HEADERS, {"message": "Service busy"}
        self.mr.accept("stale")
        self.assertEqual(self.mr.errors, ["stale_message"])

    def test_ready_read_is_bounded_and_mutations_never_retry(self):
        self.request.return_value = 200, HEADERS, {}
        with patch.object(reviews.time, "monotonic", side_effect=[1.0, 12.0]):
            self.mr.call("detail", ready=lambda _: False)
        self.assertEqual(self.mr.errors, ["readiness_timeout"])
        with self.assertRaisesRegex(ValueError, "no mutation retries"):
            self.mr.call("merge", ready=lambda _: True)
        self.assertEqual(self.request.call_count, 1)

    def test_never_replace_old_patch_with_new(self):
        row = dict(old_path=reviews.GUIDE, new_path=reviews.GUIDE, new_file=False, deleted_file=False,
                   renamed_file=False, diff="+Review the changes.\n")
        self.assertEqual(reviews.diff_errors([row], False), [])
        self.assertEqual(reviews.diff_errors([row], True), ["patch"])
        row["diff"] += "+Read back the new branch.\n"
        self.assertEqual(reviews.diff_errors([row], True), [])
        self.assertEqual(reviews.diff_errors([row], False), ["patch"])

    def test_reused_version_id_fails_before_detail(self):
        self.mr.heads.insert(0, NEXT)
        history = [dict(id=123, head_commit_sha=head, state="collected") for head in self.mr.heads]
        self.request.side_effect = [(200, HEADERS, []), (200, HEADERS, history)]
        with patch.object(self.mr, "detail"), self.assertRaisesRegex(t05.Difference, "version_replaced"):
            self.mr.history()

    def test_rejected_reply_must_not_add_note(self):
        thread = dict(id=self.mr.thread, individual_note=False, resolvable=True, resolved=False, notes=[])
        self.request.side_effect = [(400, HEADERS, {}), (200, HEADERS, thread),
                                    (400, HEADERS, {}), (200, HEADERS, thread | {"notes": [{}]})]
        self.mr.reject("reply")
        self.assertIn("/notes:length", self.mr.errors)

    def test_repeated_resolution_and_changed_positions(self):
        note = dict(id=19, body="Reply", type="DiffNote", author=dict(id=11))
        self.mr.notes = [note]
        note = note | dict(resolved=True, resolved_at=CLOCK, position=dict(self.mr.position))
        current = dict(id=self.mr.thread, notes=[note], individual_note=False, resolvable=True, resolved=True)
        self.request.return_value = (200, HEADERS, current)
        self.mr.discussion("resolve")
        self.assertEqual(self.mr.errors, [])
        note["position"]["head_sha"] = MERGED
        note["resolved_at"] = None
        self.mr.discussion()
        self.assertCountEqual(self.mr.errors, ["resolution_time", "position_head"])

    def test_no_success_for_absent_merge_witness(self):
        for row in ({"state": "merged"}, {"merged_at": CLOCK, "merge_commit_sha": True}):
            self.request.return_value = 200, HEADERS, row
            with self.assertRaisesRegex(t05.Difference, "merge_identity"):
                self.mr.accept("merge")

    def test_readback_requires_same_merge_and_actor(self):
        self.mr.merged = dict(merge_commit_sha=MERGED, merged_at=CLOCK)
        data = dict(id=13, iid=4, project_id=9, title=reviews.TITLE, state="merged", target_branch="main",
                    source_branch="topic", author=dict(id=11), sha=FIRST, merge_user=dict(id=11),
                    diff_refs=dict(base_sha=BASE, start_sha=BASE, head_sha=FIRST), **self.mr.merged)
        self.request.return_value = 200, HEADERS, data
        self.mr.detail()
        self.assertEqual(self.mr.errors, [])
        data.update(merge_commit_sha=FIRST, merge_user=dict(id=12))
        self.mr.detail()
        self.assertCountEqual(self.mr.errors, ["/merge_commit_sha:value", "/merge_user/id:value"])

    def test_incomplete_or_reordered_evidence(self):
        for key in ("git", "records"):
            report = timeline()
            report[key].pop()
            with self.assertRaises(ValueError):
                local.complete(report)
        report = timeline()
        report["records"][0]["status"] = 422
        self.assertEqual(local.complete(report), "difference")
        report["git"][4]["target"] = "merge"
        with self.assertRaisesRegex(t05.Difference, "git_mismatch"):
            local.complete(report)

    def test_reject_one_parent_commit_with_matching_bytes(self):
        git = t05.git_ops
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            env = git._environment(root)
            src = root / "repo"
            base, topic = git._fixture(src, env)
            tip = git._commit(src, env, "topic", git.REPLAY)
            git._local(src, env, "update-ref", "refs/remotes/origin/topic", tip)
            with self.assertRaisesRegex(t05.Difference, "merge_parents"):
                local.verify_graph(src, env, base, topic, tip, tip)
            git._local(src, env, "switch", "main")
            git._local(src, env, "merge", "--no-ff", "-m", "Merge topic", "topic")
            merged = git._local(src, env, "rev-parse", "HEAD").decode().strip()
            local.verify_graph(src, env, base, topic, tip, merged)


if __name__ == "__main__":
    unittest.main()
