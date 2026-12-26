"""Offline negative controls for the private CE import workflow."""
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ce_import as trial


class ImportEvidence(unittest.TestCase):
    def test_exact_test_and_all_restore_markers_required(self):
        summary = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 90 filtered out\n"
        marks = "".join(f"CE_IMPORT {marker}\n" for marker in trial.MARKERS)
        self.assertEqual(trial.evidence(marks + summary)["confirmed"], len(trial.MARKERS))
        for marker in ("restored", "issue-planning", "issue-discussions", "commit-closure", "restored-replay"):
            with self.assertRaises(ValueError):
                trial.evidence(marks.replace(f"CE_IMPORT {marker}\n", "") + summary)
        for bad in (summary, marks, marks + summary * 2, marks * 2 + summary,
                    marks + summary.replace("1 passed", "0 passed"),
                    marks + summary.replace("0 ignored", "1 ignored"),
                    marks.replace(trial.MARKERS[0], "PRIVATE-MESSAGE") + summary):
            with self.assertRaises(ValueError) as error:
                trial.evidence(bad)
            self.assertNotIn("PRIVATE-MESSAGE", str(error.exception))

    def test_identity_state_and_source_must_match(self):
        source = {"id": 6, "username": "rollbackpeer", "state": "active", "user_type": 0,
                  "verified_primary_email": None, "external": False}
        changed = source | {"state": "blocked"}
        trial.identities(source, changed, 6)
        for override in ({"state": "active"}, {"id": 7}, {"username": "other"},
                         {"verified_primary_email": "private"}, {"user_type": 6}):
            with self.assertRaises(ValueError):
                trial.identities(source, changed | override, 6)

    def test_two_private_issues_must_have_distinct_ids_and_one_iid(self):
        def row(index):
            return {"id": index, "project_id": index + 10, "iid": 1, "author_id": 6, "confidential": True,
                    "state": "closed", "title": f"Report {index}", "closed_by_id": 6,
                    "notes": [{"id": index + 100, "discussion_id": str(index) * 40,
                               "author_id": 6, "internal": True, "system": False,
                               "noteable_id": index, "project_id": index + 10}],
                    "resource_state_events": [{"id": index + 90, "state": "closed", "user_id": 6,
                                               "issue_id": index, "source_commit": None,
                                               "source_merge_request_id": None,
                                               "close_after_error_tracking_resolve": False,
                                               "close_auto_resolve_prometheus_alert": False}]}
        first, second = row(1), row(2)
        note, event = second["notes"][0], second["resource_state_events"][0]
        second["closed_by_id"] = event["user_id"] = 1
        event["source_commit"] = "b" * 40
        trial.issue_pair([first, second], 6, 1, "b" * 40)
        for bad in (None, "", "bad", "0" * 40, "a" * 40):
            with self.assertRaises(ValueError):
                trial.issue_pair([first, second], 6, 1, bad)
        for change in ({"project_id": 11}, {"id": 1}, {"iid": 2}, {"author_id": 7}, {"closed_by_id": 7}, {"notes": []},
                       {"confidential": False}, {"resource_state_events": []},
                       {"notes": [note | {"internal": False}]}, {"notes": [note | {"id": 101}]},
                       {"notes": [note | {"discussion_id": "1" * 40}]},
                       {"resource_state_events": [event | {"id": 91}]},
                       {"resource_state_events": [event | {"source_commit": None}]},
                       {"resource_state_events": [event | {"user_id": 6}]},
                       {"resource_state_events": [event | {"source_commit": "a" * 40}]},
                       {"resource_state_events": [event | {"source_merge_request_id": 123}]},
                       {"resource_state_events": [event | {"close_after_error_tracking_resolve": True}]},
                       {"resource_state_events": [event | {"close_auto_resolve_prometheus_alert": True}]}):
            with self.assertRaises(ValueError):
                trial.issue_pair([first, second | change], 6, 1, "b" * 40)

    def test_commit_closure_waits_for_the_exact_event_and_default_branch_tip(self):
        project = {"id": 12, "path_with_namespace": "root/source-second", "visibility": "private",
                   "default_branch": "stable"}
        issue = {"id": 52, "iid": 1, "project_id": 12, "state": "opened"}
        path = "/projects/12/issues/1"
        branch = "/projects/12/repository/branches/stable"
        base, head = "a" * 40, "b" * 40
        event = {"id": 90, "state": "closed", "resource_type": "Issue", "resource_id": 52, "user": {"id": 1},
                 "source_commit": head, "source_merge_request_id": None}
        closed = issue | {"state": "closed", "closed_by": {"id": 1}}

        def check(events, tip=head, saved=closed):
            tips = iter((base, tip))
            histories = iter(([], events))
            reads = iter((saved, saved))

            def owner(endpoint, method="GET", data=None, expected=200):
                if endpoint == "/projects/12":
                    return project
                if endpoint == branch:
                    return {"commit": {"id": next(tips)}}
                if endpoint == "/projects/12/repository/commits":
                    self.assertEqual((method, expected), ("POST", 201))
                    self.assertEqual((data["branch"], data["commit_message"]), ("stable", "Closes #1"))
                    return {"id": head, "parent_ids": [base], "title": data["commit_message"]}
                if endpoint == path:
                    return next(reads)
                self.assertEqual(endpoint, path + "/resource_state_events")
                return next(histories)

            def wait_for(probe, description):
                self.assertIsNone(probe())
                return probe()

            return trial.close_by_commit(owner, issue, 1, wait_for)

        self.assertEqual(check([event]), (closed, [event], head))
        for change in ({"source_commit": None}, {"source_commit": base}, {"source_merge_request_id": 80},
                       {"resource_id": 51}, {"state": "reopened"}, {"user": {"id": 6}}):
            with self.assertRaises(ValueError):
                check([event | change])
        with self.assertRaises(ValueError):
            check([event, event])
        with self.assertRaises(ValueError):
            check([event], tip=base)
        with self.assertRaises(ValueError):
            check([event], saved=closed | {"closed_by": {"id": 6}})

    def test_private_note_requires_one_stable_discussion_for_both_readers(self):
        note = {"id": 91, "project_id": 11, "noteable_id": 31, "noteable_iid": 1, "noteable_type": "Issue",
                "author": {"id": 6}, "internal": True, "system": False, "body": "private fixture",
                "created_at": "2026-03-01T08:30:01.123Z", "updated_at": "2026-03-01T08:31:00.010Z"}
        entry = {"id": "a" * 40, "individual_note": True, "notes": [note]}
        other = {"id": "b" * 40, "individual_note": True, "notes": [note | {"id": 92, "system": True}]}
        path = "/projects/11/issues/1/discussions"
        endpoint = path + "/" + entry["id"]

        def check(items, owner=entry, peer=entry):
            return trial.read_discussion(path, note, {path: items, endpoint: owner}.__getitem__,
                                         {endpoint: peer}.__getitem__)

        self.assertEqual(check([other, entry]), entry["id"])
        for items in ([other], [entry, entry], [entry | {"id": "../other"}]):
            with self.assertRaises(ValueError):
                check(items)
        for bad in (entry | {"id": other["id"]}, entry | {"individual_note": False},
                    entry | {"notes": [note, note]}, entry | {"notes": [note | {"internal": False}]},
                    entry | {"notes": [note | {"project_id": 12}]}, entry | {"notes": [note | {"author": {"id": 7}}]},
                    entry | {"notes": [note | {"body": "changed"}]}):
            for role in ("owner", "peer"):
                with self.assertRaises(ValueError) as error:
                    check([entry], **{role: bad})
                self.assertNotIn(note["body"], str(error.exception))

    def test_equal_counts_cannot_hide_a_change_between_ce_rest_and_sql(self):
        created = "2026-03-01T08:30:01.123456+00:00"
        closed = "2026-03-01T08:32:00.010+00:00"
        saved = {"id": 31, "project_id": 11, "iid": 1, "author_id": 6, "closed_by_id": 6,
                 "title": "Report", "state": "closed", "confidential": True,
                 "created_at": created, "updated_at": closed, "closed_at": closed,
                 "notes": [{"id": 90, "project_id": 11, "noteable_id": 31, "noteable_type": "Issue",
                            "author_id": 6, "internal": True, "system": False, "note": "Private",
                            "created_at": created, "updated_at": created}],
                 "resource_state_events": [{"id": 25, "issue_id": 31, "user_id": 6, "state": "closed",
                                            "created_at": closed, "source_commit": None,
                                            "source_merge_request_id": None}]}
        actor = {"id": 6}
        other = {"id": 8}
        instant = "2026-03-01T09:30:01.123+01:00"
        issue = {"id": 31, "project_id": 11, "iid": 1, "author": actor, "closed_by": actor,
                 "title": "Report", "state": "closed", "confidential": True,
                 "created_at": instant, "updated_at": closed, "closed_at": closed}
        note = {"id": 90, "project_id": 11, "noteable_id": 31, "noteable_type": "Issue", "noteable_iid": 1,
                "author": actor, "internal": True, "system": False, "body": "Private",
                "created_at": instant, "updated_at": instant}
        event = {"id": 25, "resource_id": 31, "resource_type": "Issue", "user": actor, "state": "closed",
                 "created_at": closed, "source_commit": None, "source_merge_request_id": None}
        trial.check_history(saved, issue, note, [event])
        for change in ({"author": other}, {"closed_by": other}, {"iid": 2}, {"confidential": False},
                       {"created_at": closed}, {"updated_at": instant}, {"closed_at": instant}):
            with self.assertRaises(ValueError):
                trial.check_history(saved, issue | change, note, [event])
        for change in ({"author": other}, {"noteable_id": 32}, {"noteable_iid": 2}, {"internal": False},
                       {"created_at": closed}, {"updated_at": None}, {"updated_at": "2026-03-01T08:30:01.123"}):
            with self.assertRaises(ValueError):
                trial.check_history(saved, issue, note | change, [event])
        for change in ({"id": 26}, {"resource_id": 32}, {"resource_type": "MergeRequest"}, {"user": other},
                       {"source_commit": "a" * 40}, {"source_merge_request_id": 5},
                       {"created_at": "2026-03-01T08:32:00.011Z"}):
            with self.assertRaises(ValueError):
                trial.check_history(saved, issue, note, [event | change])
        for events in ([], [event, event]):
            with self.assertRaises(ValueError):
                trial.check_history(saved, issue, note, events)

    def test_planning_links_must_belong_to_this_issue_and_project(self):
        milestone = {"id": 31, "iid": 1, "project_id": 11, "title": "Release", "description": "Planned",
                     "state": "active", "start_date": "2030-01-02", "due_date": "2030-02-01",
                     "created_at": "2026-03-01T08:30:01.123Z", "updated_at": "2026-03-01T08:31:00.010Z"}
        label = {"id": 20, "name": "import-first", "description": "Private", "color": "#248f81", "archived": False}
        saved = {"id": 20, "project_id": 11, "group_id": None, "type": "ProjectLabel", "title": "import-first",
                 "description": "Private", "color": "#248f81", "archived": False}
        link = {"label_id": 20, "target_type": "Issue", "target_id": 51, "label": saved}
        row = {"id": 51, "project_id": 11, "milestone_id": 31, "milestone": milestone | {"group_id": None},
               "label_links": [link]}
        issue = {"labels": ["import-first"], "milestone": milestone}
        trial.check_planning(row, issue, label)
        for change in ({"target_id": 52}, {"target_type": "MergeRequest"}, {"label_id": 21},
                       {"label": saved | {"project_id": 12}}, {"label": saved | {"type": "GroupLabel"}},
                       {"label": saved | {"group_id": 2}}, {"label": saved | {"archived": True}}):
            with self.assertRaises(ValueError):
                trial.check_planning(row | {"label_links": [link | change]}, issue, label)
        for change in ({"project_id": 12}, {"id": 32}, {"iid": 2}, {"due_date": "2031-02-01"},
                       {"title": "Release two"}, {"updated_at": milestone["created_at"]}):
            with self.assertRaises(ValueError):
                trial.check_planning(row, issue | {"milestone": milestone | change}, label)
        with self.assertRaises(ValueError):
            trial.check_planning(row, issue | {"labels": ["import-second"]}, label)
        with self.assertRaises(ValueError):
            trial.check_planning(row | {"milestone_id": 32}, issue, label)

    def test_blocker_or_untrusted_output_never_yields_credit(self):
        with tempfile.TemporaryDirectory() as work:
            snapshot = Path(work)
            private = {"TMPDIR": work, "PATH": "/bin", "QA_TOKEN": "private-token", "QA_PEER_PASSWORD": "private",
                       "FORGE_BIN": "/outside", "FORGE_TEST_CE_URL": "http://127.0.0.1:8000"}
            with patch.object(trial, "run", return_value="PASS: wrong case\n") as run:
                with self.assertRaises(ValueError):
                    trial.target(snapshot, private)
                self.assertEqual(run.call_count, 1)
                env = run.call_args.kwargs["env"]
                self.assertNotIn("private", json.dumps(env))
                self.assertNotIn("FORGE_TEST_CE_URL", env)
                self.assertEqual(env["FORGE_BIN"], str(trial.BINARY))

    def test_candidate_runs_after_source_cleanup_without_any_endpoint(self):
        order = []

        @contextmanager
        def lab(peer, with_container):
            self.assertTrue(peer and with_container)
            order.append("source")
            yield {"QA_TOKEN": "fixture"}, "c" * 64
            order.append("cleanup")

        def verify(path, private):
            self.assertEqual(order, ["source", "capture", "cleanup"])
            self.assertFalse(path.resolve().is_relative_to(trial.ROOT))
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            order.append("verify")
            return {"confirmed": len(trial.MARKERS)}

        with patch.dict(trial.os.environ, GITHUB_REF="refs/heads/main", GITHUB_SHA="a" * 40,
                        GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_WORKSPACE=str(trial.ROOT)), \
                patch.object(trial, "run", side_effect=["a" * 40, "", "a" * 40, ""]), \
                patch.object(trial, "digest", return_value="b" * 64), patch.object(trial, "disposable", lab), \
                patch.object(trial, "capture", side_effect=lambda *args: order.append("capture")), \
                patch.object(trial, "target", verify), patch("builtins.print") as emitted:
            trial.exercise()
        self.assertEqual(order[-1], "verify")
        self.assertNotIn("fixture", repr(emitted.call_args_list))

    def test_disallow_dirty_checkout_or_unapproved_ref(self):
        for ref, dirty in (("topic", ""), ("main", "secret")):
            with patch.dict(trial.os.environ, GITHUB_REF="refs/heads/" + ref, GITHUB_SHA="a" * 40,
                            GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_WORKSPACE=str(trial.ROOT)), \
                    patch.object(trial, "run", side_effect=["a" * 40, dirty]), patch.object(trial, "disposable") as setup:
                with self.assertRaises(ValueError):
                    trial.exercise()
                setup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
