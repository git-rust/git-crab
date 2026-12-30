"""Offline negative controls for the private CE import workflow."""
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import ce_external_review as external
import ce_import as trial
import ce_review_blockers as blockers
import ce_review_control as control
import ce_review_history as reviews


class ImportEvidence(unittest.TestCase):
    def test_failure_sites_only_name_the_import_drivers_and_lines(self):
        def fail():
            reviews.check_remaining_refs([{}], [], "private-target", "private-base", retained=["a", "b"])

        for action, expected in (
            (fail, r"ce_review_history\.py:[1-9][0-9]* -> ce_review_control\.py:[1-9][0-9]*"),
            (lambda: trial.evidence("private value"), r"ce_import\.py:[1-9][0-9]*"),
            (lambda: int("private value"), ""),
        ):
            with self.subTest(expected=expected):
                try:
                    action()
                except ValueError as error:
                    self.assertRegex(trial.failure_sites(error), r"\A" + expected + r"\Z")
                else:
                    self.fail("negative control did not fail")

    def test_exact_test_and_all_restore_markers_required(self):
        summary = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 90 filtered out\n"
        marks = "".join(f"CE_IMPORT {marker}\n" for marker in trial.MARKERS)
        self.assertEqual(trial.evidence(marks + summary),
                         {"confirmed": 10, "expected": 10, "skipped": 0, "active_restored": True})
        self.assertEqual(trial.MARKERS[1:4], ("active", "active-restored", "blocked"))
        for marker in trial.MARKERS:
            with self.assertRaises(ValueError):
                trial.evidence(marks.replace(f"CE_IMPORT {marker}\n", "") + summary)
        for bad in (summary, marks, marks + summary * 2, marks * 2 + summary,
                    summary + marks, marks + "CE_IMPORT\n" + summary,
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

    def test_ce_outsider_is_a_distinct_active_nonmember_with_read_only_access(self):
        base = "http://127.0.0.1:8123"
        paths = [f"/projects/{i}/issues/1{suffix}" for i in (1, 2)
                 for suffix in ("", "/notes/5", "/discussions/issue")]
        paths.extend(f"/projects/{i}/merge_requests/1{suffix}" for i in (1, 2, 3)
                     for suffix in ("", "/resource_state_events", "/versions", "/versions/1",
                                    "/versions/2", "/discussions/mr"))
        nested = paths[-1] + "/notes"
        paths.extend([nested, nested + "/10", nested + "/11"])
        paths.append("/projects/3/merge_requests/1/approvals")
        active = dict(id=11, username="reviewoutside", state="active", is_admin=False)
        grant = dict(user_id=11, scopes=["read_api"], token="fixture-read", active=True)

        def check(user=active, issued=grant, last=active, member=False, denial=404, links=paths):
            reads = []
            identities = iter([active, last])

            def request(origin, token, path, method="GET", data=None, media=None):
                self.assertEqual(origin, base)
                if method == "POST":
                    self.assertEqual(token, "fixture-owner")
                    if path == "/api/v4/users":
                        self.assertTrue(json.loads(data)["force_random_password"])
                        return 201, json.dumps(user).encode()
                    self.assertEqual(path, "/api/v4/users/11/personal_access_tokens")
                    self.assertEqual(json.loads(data)["scopes"], ["read_api"])
                    return 201, json.dumps(issued).encode()
                self.assertEqual((method, token), ("GET", "fixture-read"))
                if path == "/api/v4/user":
                    return 200, json.dumps(next(identities)).encode()
                if path == "/api/v4/projects?membership=true&per_page=1":
                    return 200, b'[{"id":1}]' if member else b"[]"
                reads.append(path)
                return (denial if path.endswith(paths[-1]) else 403), b""

            with patch("ce_package_import.request", request):
                count = trial.check_outsider(base, "fixture-owner", 1, 6, links)
            self.assertEqual(count, 28)
            self.assertEqual(reads, ["/api/v4" + path for path in paths])

        check()
        for bad in (dict(user=active | {"id": 6}), dict(user=active | {"is_admin": True}),
                    dict(issued=grant | {"user_id": 1}), dict(issued=grant | {"scopes": ["api"]}),
                    dict(issued=grant | {"active": False}), dict(issued=grant | {"token": ""}),
                    dict(member=True), dict(last=active | {"state": "blocked"}), dict(last=active | {"id": 1}),
                    dict(links=paths[:-1]), dict(links=[*paths[:-1], paths[0]]),
                    *(dict(denial=status) for status in (200, 302, 401, 500))):
            with self.assertRaises(ValueError) as error:
                check(**bad)
            self.assertNotIn("fixture", str(error.exception))
        with patch("ce_package_import.request") as request, self.assertRaises(ValueError):
            trial.check_outsider("https://example.invalid", "fixture-owner", 1, 6, paths)
        request.assert_not_called()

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
        second["closed_by_id"] = event["user_id"] = note["author_id"] = 1
        event["source_commit"] = "b" * 40
        note["created_at"] = event["created_at"] = "2026-03-01T08:30:01.123456Z"
        trial.issue_pair([first, second], 6, 1, "b" * 40)
        for bad in (None, "", "bad", "0" * 40, "a" * 40):
            with self.assertRaises(ValueError):
                trial.issue_pair([first, second], 6, 1, bad)
        for change in ({"project_id": 11}, {"id": 1}, {"iid": 2}, {"author_id": 7}, {"closed_by_id": 7}, {"notes": []},
                       {"confidential": False}, {"resource_state_events": []},
                       {"notes": [note | {"internal": False}]}, {"notes": [note | {"id": 101}]},
                       {"notes": [note | {"author_id": 6}]},
                       {"notes": [note | {"created_at": "2026-03-01T08:30:01.123455Z"}]},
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

    def test_private_note_uses_the_full_commit_closure_timestamp_and_both_readers(self):
        stamp = "2026-03-01T08:30:01.123456+00:00"
        event = {"id": 90, "resource_id": 32, "created_at": "2026-03-01T08:30:01.123Z",
                 "user": {"id": 7}, "source_commit": "b" * 40}
        note = {"id": 102, "created_at": event["created_at"], "author": {"id": 7}}
        path = "/projects/12/issues/1"

        def exercise(sql=stamp, created=note, observed=event):
            def owner(endpoint, *args):
                if endpoint == path + "/notes":
                    self.assertEqual(args, ("POST", {"internal": True, "body": "Private", "created_at": stamp}, 201))
                    return created
                self.assertEqual(endpoint, path + "/resource_state_events")
                return [event]

            with patch.object(trial, "run", return_value=json.dumps(sql)) as query:
                result = trial.note_at_close(["psql"], owner, lambda _: [observed], path, [event], "Private")
                self.assertEqual(query.call_args.args, ("psql", "-v", "issue=32", "-v", "event=90"))
                self.assertIn(b"BEGIN READ ONLY", query.call_args.kwargs["data"])
                return result

        self.assertEqual(exercise(), note)
        for change in (dict(sql="2026-03-01T08:30:01.124Z"),
                       dict(created=note | {"created_at": "2026-03-01T08:30:01.124Z"}),
                       dict(observed=event | {"id": 91}), dict(observed=event | {"user": {"id": 8}}),
                       dict(observed=event | {"source_commit": None})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                exercise(**change)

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
        detail = "/projects/11/issues/1/notes/91"

        def direct(owner=note, peer=note):
            return trial.read_note(detail, note, {detail: owner}.__getitem__, {detail: peer}.__getitem__)

        self.assertEqual(direct(), note)
        for change in ({"id": 92}, {"project_id": 12}, {"noteable_id": 32}, {"noteable_iid": 2},
                       {"author": {"id": 7}}, {"internal": False}, {"body": "changed"}, {"system": True}):
            for role in ("owner", "peer"):
                with self.assertRaises(ValueError) as error:
                    direct(**{role: note | change})
                self.assertNotIn(note["body"], str(error.exception))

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

    def test_ce_note_pages_distinguish_id_order_from_timestamps_for_both_readers(self):
        older = "2026-01-01T04:05:06.000Z"
        later = "2026-01-01T04:05:07.000Z"
        issue = dict(id=30, iid=5, project_id=9, author={"id": 6}, created_at=older)
        path = "/projects/9/issues/5"
        notes = [dict(id=i, noteable_id=30, noteable_iid=5, noteable_type="Issue", project_id=9,
                      author={"id": 6 if i == 1 else 2}, internal=i == 2, system=False, body=body,
                      created_at=stamp, updated_at=stamp)
                 for i, body, stamp in [(1, "Before", later), (2, "Internal", older), (3, "After", older)]]
        a, b, c = notes
        threads = [dict(id=str(n["id"]) * 40, individual_note=True, notes=[n]) for n in (b, c, a)]
        threads.insert(1, {"notes": [{"system": True}]})

        def run(change=None, ignored_stamp=False):
            def api(actor):
                def read(route, method="GET", body=None, expected=200):
                    if method == "POST":
                        self.assertEqual(expected, 201)
                        if route == "/projects/9/issues":
                            self.assertEqual(actor, 6)
                            return issue
                        self.assertEqual(route, path + "/notes")
                        item, = [n for n in notes if n["body"] == body["body"]]
                        self.assertEqual(actor, item["author"]["id"])
                        self.assertIs(body.get("internal", False), item["internal"])
                        self.assertEqual(body.get("created_at"), older if actor == 2 else None)
                        return item | {"created_at": later} if ignored_stamp and actor == 2 else item
                    endpoint, query = route.split("?")
                    params = parse_qs(query)
                    self.assertEqual(params["per_page"], ["1"])
                    start = int(params["page"][0]) - 1
                    if endpoint == path + "/discussions":
                        rows = threads
                    else:
                        self.assertEqual(endpoint, path + "/notes")
                        self.assertEqual(params["activity_filter"], ["only_comments"])
                        rows = {"created_at": notes, "updated_at": [b, c, a]}[params.get("order_by", ["created_at"])[0]]
                        if params.get("sort", ["desc"]) == ["desc"]:
                            rows = rows[::-1]
                    if change and actor == 6 and change[0] == endpoint and start == change[1]:
                        return change[2]
                    return rows[start:start + 1]
                return read

            return trial.check_note_order(api(2), api(6), 9, 6, 2)

        self.assertEqual(run(), 58)
        with self.assertRaises(ValueError):
            run(ignored_stamp=True)
        with self.assertRaisesRegex(ValueError, "Missing end"):
            trial.check_note_pages(lambda _: [threads[1]], path + "/discussions?", (b, c, a), {})
        for change in (("/notes", 1, []), ("/notes", 1, [b | {"internal": False}]), ("/notes", 3, [a]),
                       ("/notes", 1, [a]), ("/discussions", 0, [threads[2]]), ("/discussions", 4, [threads[0]]),
                       ("/discussions", 0, [threads[0] | {"id": "d" * 40}])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                run((path + change[0], *change[1:]))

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

    def test_native_test_selects_only_the_candidate_package(self):
        with tempfile.TemporaryDirectory() as work, patch("builtins.print"), \
                patch.object(trial, "run", side_effect=[next(iter(trial.ACCOUNT_PASS)), ""]) as run:
            with self.assertRaises(ValueError):
                trial.target(Path(work), {})
            self.assertEqual(run.call_args.args, (
                "cargo", "test", "--offline", "--locked", "--package", "forge-server", "--test", "server",
                "--", "--ignored", "--exact", trial.CASE, "--nocapture"))

    def test_blocker_or_untrusted_output_never_yields_credit(self):
        with tempfile.TemporaryDirectory() as work:
            snapshot = Path(work)
            private = {"TMPDIR": work, "PATH": "/bin", "QA_TOKEN": "private-token", "QA_PEER_PASSWORD": "private-password",
                       "FORGE_BIN": "/outside", "FORGE_TEST_CE_URL": "http://127.0.0.1:8000"}
            with patch.object(trial, "run", return_value="PASS: wrong case\n") as run:
                with self.assertRaises(ValueError):
                    trial.target(snapshot, private)
                self.assertEqual(run.call_count, 1)
                env = run.call_args.kwargs["env"]
                for key in ("QA_TOKEN", "QA_PEER_PASSWORD", "FORGE_TEST_CE_URL"):
                    self.assertNotIn(key, env)
                    self.assertNotIn(private[key], json.dumps(env))
                self.assertEqual(env["FORGE_BIN"], str(trial.BINARY))

    @staticmethod
    def complete_report():
        return {
            "confirmed": 10, "expected": 10, "skipped": 0, "active_restored": True,
            "tagged_control": {
                "projects": 1, "closed_reviews": 1, "retained_tags": 2, "versions": 2, "resolved_diff_threads": 1,
                "diff_notes": 2, "historical_approvals": 1, "replays": 2, "restored_before_replay_verified": True,
                "manual_closure_events": 1, "missing_version_rejected": True, "changed_older_patch_rejected": True,
                "ambiguous_closure_rejected": True, "unmapped_actor_rejected": True,
            },
            "blocked_control": {"local_missing_heads": 2, "fork_missing_heads": 2, "rejected_previews": 4,
                                "rejected_writes": 4, "failed_strict_audits": 4},
        }

    def exercise_report(self, result, denied=28):
        order = []

        @contextmanager
        def lab(peer, with_container):
            self.assertTrue(peer and with_container)
            order.append("source")
            yield {"QA_TOKEN": "fixture"}, "c" * 64
            order.append("cleanup")

        def capture(*args):
            order.append("capture")
            return denied

        def verify(path, private):
            self.assertEqual(order, ["source", "capture", "cleanup"])
            self.assertFalse(path.resolve().is_relative_to(trial.ROOT))
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            order.append("verify")
            return result

        with patch.dict(trial.os.environ, GITHUB_REF="refs/heads/main", GITHUB_SHA="a" * 40,
                        GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_WORKSPACE=str(trial.ROOT)), \
                patch.object(trial, "run", side_effect=["a" * 40, "", "a" * 40, ""]), \
                patch.object(trial, "digest", return_value="b" * 64), patch.object(trial, "disposable", lab), \
                patch.object(trial, "capture", capture), \
                patch.object(trial, "target", verify), patch("builtins.print") as emitted:
            try:
                trial.exercise()
            except ValueError:
                emitted.assert_not_called()
                raise
        self.assertEqual(order[-1], "verify")
        self.assertNotIn("fixture", repr(emitted.call_args_list))
        emitted.assert_called_once()
        return json.loads(emitted.call_args.args[0])

    def test_candidate_runs_after_source_cleanup_without_any_endpoint(self):
        result = self.complete_report()
        report = self.exercise_report(result)
        self.assertEqual(report.get("ce_outsider_denied_reads"), 28)
        self.assertIs(report["active_restored"], True)
        self.assertEqual(report["tagged_control"], result["tagged_control"])
        self.assertEqual(report["blocked_control"], result["blocked_control"])
        self.assertEqual(report["review_versions"], dict(total=6, restored=2, blocked=4, source_only=0))

    def test_incomplete_source_or_target_cannot_emit_a_success_report(self):
        result = self.complete_report()
        for denied in (None, 25, 27, 29, 28.0):
            with self.subTest(denied=denied), self.assertRaises(ValueError):
                self.exercise_report(result, denied)

        def corrupt(fields):
            yield "extra", fields | {"unexpected": "extra"}
            for field, value in fields.items():
                yield field + " missing", {k: v for k, v in fields.items() if k != field}
                if type(value) is int:
                    wrong, other_type = value + 1, float(value)
                elif type(value) is bool:
                    wrong, other_type = not value, int(value)
                else:
                    wrong, other_type = {}, []
                yield field + " wrong", fields | {field: wrong}
                yield field + " type", fields | {field: other_type}

        for case, broken in corrupt(result):
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.exercise_report(broken)
        for key in ("tagged_control", "blocked_control"):
            for case, broken in corrupt(result[key]):
                with self.subTest(section=key, case=case), self.assertRaises(ValueError):
                    self.exercise_report(result | {key: broken})

    def test_disallow_dirty_checkout_or_unapproved_ref(self):
        for ref, dirty in (("topic", ""), ("main", "secret")):
            with patch.dict(trial.os.environ, GITHUB_REF="refs/heads/" + ref, GITHUB_SHA="a" * 40,
                            GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_WORKSPACE=str(trial.ROOT)), \
                    patch.object(trial, "run", side_effect=["a" * 40, dirty]), patch.object(trial, "disposable") as setup:
                with self.assertRaises(ValueError):
                    trial.exercise()
                setup.assert_not_called()


class ReviewSource(unittest.TestCase):
    @patch("builtins.print")
    def test_wait_for_author_source_ref_before_single_review_request(self, output):
        from unittest.mock import Mock, call

        scope = "/projects/12"
        branch = scope + "/repository/branches/review-source"
        path = scope + "/merge_requests"
        first = "a" * 40
        absent = AssertionError(("HEAD", branch, 404, 204))
        correct = {"name": reviews.SOURCE, "commit": {"id": first}}
        proposal = {"source_branch": reviews.SOURCE, "target_branch": "main"}
        probe = call(branch, "HEAD", expected=204)
        peer = Mock()

        def wait_for(ready, description, timeout):
            self.assertEqual(timeout, 30)
            if not (ready() or ready()):
                raise TimeoutError

        def exercise(responses, payload=proposal, retained=False, head=first):
            output.reset_mock()
            peer.reset_mock()
            peer.side_effect = responses
            return reviews.create_review(peer, scope, head, payload, wait_for, retained=retained)

        for role in ("local", "fork", "retained"):
            payload = proposal | ({"target_project_id": 11} if role == "fork" else {})
            post = call(path, "POST", payload, 201)
            with self.subTest(role=role):
                result = exercise([absent, None, correct, {"id": 2}], payload, role == "retained")
                self.assertEqual(result, {"id": 2})
                self.assertEqual(peer.call_args_list, [probe, probe, call(branch), post])
                output.assert_not_called()
                with self.assertRaises(AssertionError):
                    exercise([None, correct, AssertionError(("POST", path, 422, 201))], payload, role == "retained")
                self.assertEqual(peer.call_args_list, [probe, call(branch), post])
                expected = {"stage": "ce.review_create", "role": role, "status": 422}
                output.assert_called_once_with(json.dumps(expected), flush=True)

        with self.assertRaises(TimeoutError):
            exercise([absent, absent])
        self.assertEqual(peer.call_args_list, [probe, probe])
        for bad in (("HEAD", branch, 403, 204), ("HEAD", "other", 404, 204), ("GET", branch, 404, 204)):
            with self.assertRaises(AssertionError):
                exercise([AssertionError(bad)])
            self.assertEqual(peer.call_args_list, [probe])
        for bad in (correct | {"name": "other"}, correct | {"commit": {"id": ""}},
                    correct | {"commit": {"id": "b" * 40}}):
            with self.assertRaises(ValueError):
                exercise([None, bad])
            self.assertEqual(peer.call_args_list, [probe, call(branch)])
        for bad in ("", "0" * 40):
            with self.assertRaises(ValueError):
                exercise([], head=bad)
            peer.assert_not_called()
        with self.assertRaises(ValueError):
            exercise([], proposal | {"source_branch": "other"})
        peer.assert_not_called()
        for bad in ("private", 600, 99, True, 400.0):
            with self.assertRaises(AssertionError):
                exercise([None, correct, AssertionError(("POST", path, bad, 201))])
            output.assert_not_called()

    def test_fork_is_created_once_and_must_match_the_private_parent_and_tip(self):
        target = {"id": 11, "default_branch": "main", "path_with_namespace": "root/source-second"}
        fork = {"id": 12, "default_branch": "main", "visibility": "private",
                "forked_from_project": {"id": 11}, "path_with_namespace": "rollbackpeer/source-second",
                "import_status": "finished", "empty_repo": False}
        base = "a" * 40

        def run(info=fork, head=base):
            calls = []
            replies = iter([{"id": 12}, fork | {"import_status": "started"}, info, {"commit": {"id": head}}])

            def peer(path, method="GET", body=None, expected=200):
                calls.append((path, method, body, expected))
                return next(replies)

            def wait_for(probe, _description):
                self.assertIsNone(probe())
                return probe()

            result = reviews.fork_source(peer, target, base, wait_for)
            self.assertEqual(calls, [
                ("/projects/11/fork", "POST", {"visibility": "private"}, 201),
                ("/projects/12", "GET", None, 200),
                ("/projects/12", "GET", None, 200),
                ("/projects/12/repository/branches/main", "GET", None, 200),
            ])
            return result

        self.assertEqual(run(), fork)
        for changed in ({"forked_from_project": {"id": 42}}, {"id": 11}, {"id": 15},
                        {"visibility": "public"}, {"path_with_namespace": "other/source-second"},
                        {"default_branch": "other"}, {"import_status": "failed"}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                run(fork | changed)
        with self.assertRaises(ValueError):
            run(head="b" * 40)

    def test_resolution_belongs_to_the_rewritten_line_and_ordered_authors(self):
        path = "/projects/11/merge_requests/1/discussions"
        address = "d" * 40
        endpoint = path + "/" + address
        base, head = "a" * 40, "b" * 40
        position = dict(base_sha=base, head_sha=head, start_sha=base, position_type="text",
                        old_path="review.txt", new_path="review.txt", new_line=1)
        opened = "2026-03-01T08:30:01.123Z"
        resolved = "2026-03-01T08:31:01.123Z"
        version = dict(base_commit_sha=base, start_commit_sha=base, head_commit_sha=head, created_at=opened)
        review = dict(id=41, iid=1, target_project_id=11, inline_diffs=[version], notes=[])
        thread = dict(id=address, resolvable=True, individual_note=False, resolved=True, notes=[])
        for note_id, author, body in [(81, 7, "Check the rewritten line"), (82, 6, "Checked the rewritten line")]:
            common = dict(id=note_id, project_id=11, noteable_id=41, noteable_type="MergeRequest",
                          type="DiffNote", system=False, internal=False, created_at=opened, updated_at=resolved)
            nullable = None if note_id == 81 else False
            review["notes"].append(common | dict(note=body, author_id=author, discussion_id=address,
                                                  position="opaque text", original_position="opaque text",
                                                  resolved_by_push=nullable, confidential=nullable,
                                                  resolved_by_id=7, resolved_at="2026-03-01T08:31:01.123789"))
            thread["notes"].append(common | dict(body=body, author=dict(id=author), noteable_iid=1,
                                                  confidential=False,
                                                  position=position | {"old_line": None}, resolvable=True,
                                                  resolved=True, resolved_by=dict(id=7), resolved_at=resolved))
        calls = []
        first_id, reply_id = 81, 82

        def owner(route, method, data, expected=200):
            calls.append(("owner", route, method, data, expected))
            if method == "POST":
                return dict(id=address, resolved=False, notes=[{"id": first_id}])
            return thread

        def peer(route, method, data, expected):
            calls.append(("peer", route, method, data, expected))
            return {"id": reply_id}

        saved = reviews.resolve_line(owner, peer, "/projects/11/merge_requests/1", base, head)
        self.assertEqual(saved, (endpoint, [81, 82]))
        self.assertEqual(calls, [
            ("owner", path, "POST", {"body": "Check the rewritten line", "position": position}, 201),
            ("peer", endpoint + "/notes", "POST", {"body": "Checked the rewritten line"}, 201),
            ("owner", endpoint, "PUT", {"resolved": True}, 200),
        ])

        for first_id, reply_id in ((True, 82), (81.0, 82), (81, 82.0), (81, 81)):
            with self.subTest(ids=(first_id, reply_id)), self.assertRaises(ValueError):
                reviews.resolve_line(owner, peer, "/projects/11/merge_requests/1", base, head)

        def check(row=review, data=thread):
            reviews.check_thread(row, data, saved, 6, 7)

        check()
        for key, value in (("id", "e" * 40), ("resolved", False), ("notes", thread["notes"][:1]),
                           ("notes", thread["notes"][::-1])):
            with self.subTest(key=key), self.assertRaises(ValueError):
                check(data=thread | {key: value})
        for index in (0, 1):
            for key, value in (("id", float(81 + index)), ("noteable_iid", 2),
                               ("position", position | {"head_sha": "f" * 40}),
                               ("position", position | {"new_line": True}), ("position", position | {"new_line": 1.0}),
                               ("position", position | {"new_line": 2}), ("resolved_by", {"id": 6}),
                               ("position", position | {"line_range": {"start": {}, "end": {}}}),
                               ("position", position | {"line_range": {}}),
                               ("internal", True), ("confidential", True),
                               ("resolved", False), ("resolved_at", opened), ("author", {"id": 8})):
                changed = deepcopy(thread)
                changed["notes"][index][key] = value
                with self.subTest(key=key, index=index), self.assertRaises(ValueError):
                    check(data=changed)
            for key, value in (("discussion_id", "e" * 40), ("project_id", 12), ("noteable_id", 42),
                               ("author_id", 8), ("note", "edited"), ("resolved_by_id", 6),
                               ("position", None), ("original_position", "moved"), ("resolved_by_push", True),
                               ("internal", True), ("confidential", True),
                               ("resolved_at", opened), ("created_at", resolved), ("id", 83), ("id", float(81 + index))):
                changed = deepcopy(review)
                changed["notes"][index][key] = value
                with self.subTest(key=key, index=index), self.assertRaises(ValueError):
                    check(row=changed)
            for value in (None, " ", {"new_line": 1}):
                changed = deepcopy(review)
                changed["notes"][index].update(position=value, original_position=value)
                with self.subTest(position=value, index=index), self.assertRaises(ValueError):
                    check(row=changed)

    def test_denial_covers_both_versions_and_resolved_discussion(self):
        paths = ["mr", "events", "versions", "versions/80", "versions/81", "discussions/id"]
        reviews.check_denied(paths, lambda _: 404)
        tagged = paths + ["discussions/id/notes", "discussions/id/notes/10", "discussions/id/notes/11", "mr/approvals"]
        reviews.check_denied(tagged, lambda _: 404)
        for invalid in (paths[:-1], paths[:-1] + [paths[3]], paths + ["mr/approvals"], tagged[:-1]):
            with self.assertRaises(ValueError):
                reviews.check_denied(invalid, lambda _: 404)
        for group in (paths, tagged):
            for affected in group:
                for status in (200, 302, 500):
                    with self.assertRaises(ValueError):
                        reviews.check_denied(group, lambda path: status if path == affected else 403)

    def test_tagged_ce_approval_belongs_to_the_rewritten_patch_and_reviewer(self):
        stamp = "2026-03-01T08:30:01.123456Z"
        vote = dict(project_id=5, merge_request_id=11, user_id=7, created_at=stamp, patch_id_sha="a" * 64)
        row = dict(id=11, target_project_id=5, inline_diffs=[{"patch_id_sha": "b" * 64},
                   {"patch_id_sha": vote["patch_id_sha"], "created_at": stamp}])
        entry = dict(user={"id": 7}, approved_at="2026-03-01T08:30:01.123Z")
        status = dict(approved=True, user_has_approved=True, approved_by=[entry])
        reviews.check_approval(row, vote, status, 7, True)
        reviews.check_approval(row, vote, status | {"user_has_approved": False}, 7, False)
        for change in ({"project_id": 6}, {"merge_request_id": 12}, {"user_id": 8}, {"patch_id_sha": "b" * 64}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                reviews.check_approval(row, vote | change, status, 7, True)
        for change in ({"approved": False}, {"user_has_approved": False}, {"approved_by": []},
                       {"approved_by": [entry, entry]}, {"approved_by": [entry | {"user": {"id": 8}}]},
                       {"approved_by": [entry | {"approved_at": "2026-03-01T08:30:01.124Z"}]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                reviews.check_approval(row, vote, status | change, 7, True)
        earlier = "2026-03-01T08:30:00Z"
        with self.assertRaises(ValueError):
            reviews.check_approval(row, vote | {"created_at": earlier},
                                   status | {"approved_by": [entry | {"approved_at": earlier}]}, 7, True)

    def test_tagged_control_cannot_cover_fork_or_unretained_heads(self):
        heads = ["a" * 40, "b" * 40]
        tags = [dict(name=tag, commit=dict(id=head)) for tag, head in zip(control.TAGS, heads, strict=True)]
        control.check_tags(tags[::-1], heads)
        for changes in (tags[:1], tags + tags[:1], tags * 2, tags[:1] * 2,
                        [tags[0], tags[1] | {"commit": {"id": heads[0]}}]):
            with self.assertRaises(ValueError):
                control.check_tags(changes, heads)

        line = reviews.line_position("c" * 40, heads[1])
        discussion = dict(notes=[dict(id=i, position=line) for i in [31, 32]])
        notes = [dict(id=i, position="same", original_position="same", resolved_at="2026-03-01T08:30:01.123456")
                 for i in [31, 32]]
        latest = dict(id=45, base_commit_sha="c" * 40, start_commit_sha="c" * 40, head_commit_sha=heads[1])
        row = dict(id=11, target_project_id=5, source_project_id=5, state_id=2, notes=notes,
                   inline_diffs=[{"id": 44}, latest], inline_diff_ids=[44, 45])
        event = dict(id=19, merge_request_id=11, issue_id=None, state="closed", user_id=8,
                     created_at="2026-03-01T08:31:01.012345Z", latest_closed_by_id=8,
                     latest_closed_at="2026-03-01T08:31:01.123456Z", merged_at=None,
                     source_commit=None, source_merge_request_id=None, close_after_error_tracking_resolve=False,
                     close_auto_resolve_prometheus_alert=False)
        result = control.prepare(row, event, discussion)
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["metrics"]["latest_closed_at"], event["latest_closed_at"])
        self.assertEqual(result["metrics"]["latest_closed_by_id"], 8)
        self.assertEqual(result["resource_state_events"][0]["id"], 19)
        self.assertEqual(result["resource_state_events"][0]["created_at"], event["created_at"])
        self.assertEqual(result["merge_request_diff"]["head_commit_sha"], heads[1])
        self.assertEqual(result["notes"][0]["resolved_at"], "2026-03-01T08:30:01.123456+00:00")
        self.assertEqual(result["notes"][0]["original_position"]["head_sha"], heads[1])
        self.assertEqual(row["notes"][0]["position"], "same")
        ranged = deepcopy(discussion)
        ranged["notes"][0]["position"]["line_range"] = {}
        with self.assertRaises(ValueError):
            control.prepare(row, event, ranged)
        for change in ({"source_project_id": 6}, {"state_id": 1}, {"inline_diffs": [latest]},
                       {"inline_diff_ids": [45]}, {"notes": notes[::-1]},
                       {"notes": [notes[0] | {"original_position": "moved"}, notes[1]]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                control.prepare(row | change, event, discussion)
        for change in ({"merge_request_id": 12}, {"id": 0}, {"latest_closed_by_id": 9}):
            with self.assertRaises(ValueError):
                control.prepare(row, event | change, discussion)

    def test_blocker_requires_each_missing_head_and_its_ce_identity(self):
        for fork in (False, True):
            with tempfile.TemporaryDirectory() as work:
                source = Path(work)
                author, reviewer = 6, 8
                ids = dict(source=12 if fork else 11, project=11, review=41, iid=7, author=author, reviewer=reviewer,
                           event=19, discussion="d" * 40, notes=[31, 32])
                notes = [dict(id=key, discussion_id=ids["discussion"], author_id=user, resolved_by_id=reviewer)
                         for key, user in ((31, reviewer), (32, author))]
                versions = [dict(id=i, head_commit_sha=sha * 40) for i, sha in ((80, "a"), (81, "b"))]
                row = dict(id=41, iid=7, target_project_id=11, source_project_id=ids["source"], author_id=author,
                           notes=notes, metrics={"latest_closed_by_id": reviewer},
                           resource_state_events=[{"id": 19, "user_id": reviewer}], inline_diff_ids=[80, 81],
                           inline_diffs=versions)
                missing = [dict(merge_request_id=41, iid=7, version_id=v["id"], field="head_commit_sha",
                                sha=v["head_commit_sha"]) for v in versions]
                identities = source / "review-identities.json"
                identities.write_text(json.dumps(ids | {"missing": missing}))
                self.assertEqual(control.source_users(source, row, blocked=True), (author, reviewer))
                for change in (dict(source_project_id=13), dict(target_project_id=12), dict(author_id=7),
                               dict(approvals=[{"user_id": reviewer}]), dict(inline_diffs=versions[:1])):
                    with self.assertRaises(ValueError):
                        control.source_users(source, row | change, blocked=True)
                for change in (dict(merge_request_id=42), dict(iid=8), dict(version_id=81),
                               dict(field="start_commit_sha"), dict(sha="c" * 40)):
                    identities.write_text(json.dumps(ids | {"missing": [missing[0] | change, missing[1]]}))
                    with self.assertRaises(ValueError):
                        control.source_users(source, row, blocked=True)

    def test_failed_import_requires_exact_cli_and_audit_reasons(self):
        from unittest.mock import Mock

        for fork in (False, True):
            row = dict(id=41, target_project_id=11, source_project_id=12 if fork else 11, inline_diff_ids=[80, 81])
            rejection = (b"unsupported inline diff history for a fork" if fork else
                         b"closed review diff version 80 is not reachable through project branches or tags")
            expected = ({"unsupported": {"unsupported_fork_inline_history": 1}} if fork else
                        {"absent": {"no_import_receipt": 1}})
            relations = {"merge_requests": {"outcomes": expected}, "merge_request_state_events": {"outcomes": expected}}
            if not fork:
                relations[control.VERSIONS] = control.inventory(["41:80", "41:81"]) | {
                    "source": "present", "outcomes": {"absent": {"no_import_receipt": 2}}}
            failed = subprocess.CompletedProcess([], 1, stderr=rejection)

            def exercise(preview=failed, write=failed, report=relations):
                result = json.dumps({"reconciliation": {"passed": False, "relations": report}})
                cli = Mock(side_effect=[preview, write, subprocess.CompletedProcess([], 1, stdout=result)])
                blockers.reject(cli, blockers.Case(row, "/scope", [], ["load"], ["audit"]), "repos")
                self.assertEqual([x.args for x in cli.call_args_list],
                                 [("load", "--repos", "repos", "--dry-run"), ("load", "--repos", "repos"), ("audit",)])

            exercise()
            for bad in (subprocess.CompletedProcess([], 1, stderr=b"unrelated failure"),
                        subprocess.CompletedProcess([], 0, stderr=rejection)):
                with self.assertRaises(ValueError):
                    exercise(preview=bad)
                with self.assertRaises(ValueError):
                    exercise(write=bad)
            for key in relations:
                with self.assertRaises(ValueError):
                    exercise(report=relations | {key: {"outcomes": {"verified": {"matched": 1}}}})

    def test_tagged_control_requires_three_authenticated_readers_after_restore(self):
        users = ["owner", "rollbackpeer", "outside"]
        profiles = [{"id": i, "username": name} for i, name in enumerate(users, 11)]

        def check(rows, status=200):
            replies = [(status if i == 2 else 200, json.dumps(row).encode()) for i, row in enumerate(rows)]
            with patch("ce_package_import.request", side_effect=replies) as get:
                result = control.reader_ids("unused", "first", "second", "third")
                self.assertEqual([call.args[:3] for call in get.call_args_list],
                                 [("unused", token, "/api/v4/user") for token in ("first", "second", "third")])
                return result

        self.assertEqual(check(profiles), (11, 12, 13))
        with self.assertRaises(ValueError):
            check(profiles, 401)
        for index in range(3):
            for change in ({"username": "other"}, {"id": 0}, {"id": profiles[(index + 1) % 3]["id"]}):
                altered = deepcopy(profiles)
                altered[index].update(change)
                with self.subTest(index=index, change=change), self.assertRaises(ValueError):
                    check(altered)

    @staticmethod
    def tagged_receipts():
        target = dict(id="14", iid=7)
        return [dict(object=kind, source_id=source, action="verified", target=actual)
                for kind, source, actual in (
                    ("merge_requests", "41", target),
                    ("merge_request_notes", "32", {"id": "10"}),
                    ("merge_request_notes", "31", {"id": "11"}),
                    ("merge_request_approvals", "41:user:8", target),
                    ("merge_request_state_events", "19", {"id": "51"}),
                    ("merge_request_diff_versions", "41:81", {"id": "81"}),
                    ("merge_request_diff_versions", "41:80", {"id": "80"}))]

    def test_tagged_review_and_ordered_notes_must_match_private_receipts(self):
        row = dict(id=41, iid=7, notes=[{"id": 31}, {"id": 32}], approvals=[{"user_id": 8}],
                   resource_state_events=[{"id": 19}])
        versions = {"41:80": {"id": "80"}, "41:81": {"id": "81"}}
        receipts = self.tagged_receipts()
        target = receipts[0]["target"]
        observed = (14, [11, 10], 51)
        control.check_receipts(row, observed, receipts, versions)
        for change in ((15, [11, 10], 51), (14, [10, 11], 51), (14, ["11", 10], 51), (14, [11, 10], 52)):
            with self.assertRaises(ValueError):
                control.check_receipts(row, change, receipts, versions)
        for incomplete in (receipts[:-1], receipts[:-2], receipts + receipts[-1:]):
            with self.assertRaises(ValueError):
                control.check_receipts(row, observed, incomplete, versions)
        for index, patch_row in [(0, {"target": target | {"iid": 8}}), (1, receipts[2]),
                                 (2, {"action": "changed"}), (3, {"source_id": "41:user:9"}),
                                 (3, {"target": target | {"id": "15"}}), (4, {"source_id": "20"}),
                                 (5, {"source_id": "14:81"}), (5, {"action": "changed"}),
                                 (5, {"target": {"id": "81", "iid": 7}}), (6, {"target": {"id": "81"}}),
                                 (6, {"target": {"id": 80}}), (6, receipts[5])]:
            changed = deepcopy(receipts)
            changed[index].update(patch_row)
            with self.subTest(index=index), self.assertRaises(ValueError):
                control.check_receipts(row, observed, changed, versions)

    def test_tagged_source_versions_are_independent_of_the_prepared_review(self):
        listing = [dict(merge_request_id=41, id=i) for i in (81, 80)]
        row = dict(id=41, inline_diff_ids=[80, 81])
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            control.save_versions(directory, listing)
            self.assertEqual(control.version_targets(directory, row), {"41:80": {"id": "80"}, "41:81": {"id": "81"}})
            for changed in ({"id": 42}, {"inline_diff_ids": [81]}, {"inline_diff_ids": [79, 81]}):
                with self.subTest(change=changed), self.assertRaises(ValueError):
                    control.version_targets(directory, row | changed)
            for items in (listing[:1], listing[::-1], listing[:1] * 2, listing + listing[:1],
                          [listing[0], listing[1] | {"merge_request_id": 14}],
                          [listing[0], listing[1] | {"id": 80.0}]):
                with self.subTest(items=items), self.assertRaises(ValueError):
                    control.save_versions(directory, items)
                    control.version_targets(directory, row)

    def test_tagged_manifest_survives_omission_replay_and_restore(self):
        from contextlib import nullcontext
        from hashlib import sha256
        from types import SimpleNamespace

        listing = [dict(merge_request_id=41, id=i) for i in (81, 80)]
        captured = dict(project=5, review=41, iid=7, author=6, reviewer=8, event=19,
                        discussion="d" * 40, notes=[31, 32])
        relation = "merge_request_diff_versions"
        expected = dict(records=2, identities_sha256=sha256(b"41:80\n41:81\n").hexdigest())

        remaining = dict(records=1, identities_sha256=sha256(b"41:81\n").hexdigest(), source="present",
                         outcomes={"changed": {"diff_version_set_differs": 1}})

        def exercise(*, lost_receipt=None, bad_summary=False, missing_problem=False, partial=remaining,
                     author=6, reviewer=8, discussion="d" * 40, bad_reason=None):
            # All input roles and receipts agree even when a CE identity has been replaced.
            notes = [dict(id=key, discussion_id=discussion, author_id=user, resolved_by_id=reviewer)
                     for key, user in ((31, reviewer), (32, author))]
            row = dict(id=41, iid=7, target_project_id=5, source_project_id=5, author_id=author, notes=notes,
                       metrics={"latest_closed_by_id": reviewer}, approvals=[{"user_id": reviewer}],
                       resource_state_events=[{"id": 19, "user_id": reviewer}], inline_diff_ids=[80, 81],
                       inline_diffs=[item | {"head_commit_sha": str(item["id"]) * 20} for item in reversed(listing)])
            row["inline_diffs"][0]["files"] = [{"diff": "First change"}]
            phases, omissions, rejected = [], [], []

            def run(binary, command, *args, env, check):
                if command != "audit-project-export":
                    return SimpleNamespace(stdout=args[0].encode() if command == "create-user" else b"")
                manifest = json.loads(args[args.index("--manifest") + 1].read_text())
                self.assertEqual(manifest["projects"][0]["relations"][relation], expected)
                source = args[args.index("--source") + 1] / "merge_requests.ndjson"
                data = json.loads(source.read_text())
                if data["resource_state_events"] != row["resource_state_events"]:
                    reason = "ambiguous_manual_closure" if len(data["resource_state_events"]) == 2 else "unmapped_user"
                    if reason == "unmapped_user":
                        self.assertEqual(data["metrics"]["latest_closed_by_id"], data["resource_state_events"][0]["user_id"])
                        self.assertNotIn(data["metrics"]["latest_closed_by_id"], (author, reviewer))
                    key = "merge_requests" if reason == "unmapped_user" else "merge_request_state_events"
                    rejected.append(reason)
                    problem = dict(relation=key, problem="source_unreadable",
                                   reason="unexpected" if bad_reason == reason else reason)
                    report = dict(passed=False, problems=[problem], relations={key: {"source": "unreadable"}})
                elif data != row and len(data["inline_diffs"]) == 2:
                    self.assertEqual(data["inline_diffs"][0]["files"], [{"diff": "Other change"}])
                    self.assertEqual(data["inline_diffs"][1], row["inline_diffs"][1])
                    reason = "diff_version_content_differs"
                    rejected.append(reason)
                    changed = {"changed": {reason: 1 if bad_reason == reason else 2}}
                    report = dict(passed=False, relations={
                        "merge_requests": {"outcomes": {"changed": {reason: 1}}},
                        relation: expected | dict(source="present", outcomes=changed)})
                elif data != row:
                    self.assertEqual(data["inline_diffs"], row["inline_diffs"][1:])
                    omissions.append((env["DATABASE_URL"], len(phases), data["inline_diff_ids"]))
                    both = data["inline_diff_ids"] == [81]
                    reason = "diff_version_set_differs" if both else "invalid_inline_diff_history"
                    problem = dict(relation=relation, problem="record_count_differs", expected=2, actual=1)
                    report = dict(passed=False, problems=[] if missing_problem or not both else [problem],
                                  relations={"merge_requests": {"outcomes": {"changed": {reason: 1}}}})
                    if both and partial is not None:
                        report["relations"][relation] = partial
                else:
                    phases.append(env["DATABASE_URL"])
                    saved = self.tagged_receipts()
                    saved[3]["source_id"] = f"41:user:{reviewer}"
                    if lost_receipt == len(phases):
                        saved.pop()
                    details = args[args.index("--details") + 1]
                    details.write_text("".join(json.dumps(entry) + "\n" for entry in saved))
                    summary = expected | dict(source="present", outcomes={"verified": {"matched": 2}})
                    if bad_summary:
                        summary["identities_sha256"] = "0" * 64
                    report = dict(passed=True, relations={relation: summary})
                return SimpleNamespace(returncode=int(not report["passed"]),
                                       stdout=json.dumps({"reconciliation": report}))

            smoke = SimpleNamespace(run=run, cluster=lambda root, env: nullcontext(root.name),
                                    application=lambda *args, **kw: nullcontext("unused"))
            with tempfile.TemporaryDirectory() as work, \
                    patch.dict("sys.modules", ci_migration_drain=SimpleNamespace(smoke=smoke)), \
                    patch("ce_package_import.api", return_value={"id": 13, "visibility": "private"}), \
                    patch("ce_package_import.request", return_value=(404, b"")), \
                    patch.object(control, "check_tags"), \
                    patch.object(control, "reader_ids", return_value=(14, 15, 16)), \
                    patch.object(control, "observe", return_value=((14, [11, 10], 51), ["/fixture"])) as observe:
                directory = Path(work)
                control.save_versions(directory, listing)
                (directory / "review-identities.json").write_text(json.dumps(captured))
                (directory / "review.ndjson").write_text(json.dumps(row))
                commits = [[{"id": item["head_commit_sha"]}] for item in row["inline_diffs"]]
                commits[1].append({"id": "d" * 40})
                (directory / "review-commits.json").write_text(json.dumps(commits))
                result = control.target(directory, {}, "unused")
                self.assertEqual(observe.call_count, 8)
                for observed in observe.call_args_list:
                    self.assertEqual(observed.args[4:], ((14, 15, 16), commits))
            self.assertEqual(phases, ["review-converted"] * 2 + ["review-restored"] * 2)
            self.assertEqual(rejected, ["diff_version_content_differs", "ambiguous_manual_closure", "unmapped_user"] * 2)
            self.assertTrue(result["missing_version_rejected"])
            self.assertEqual(result["versions"], 2)
            return omissions

        omissions = exercise()
        for change in (dict(reviewer=9), dict(author=7), dict(discussion="e" * 40),
                       dict(missing_problem=True), dict(bad_summary=True), dict(partial=None),
                       dict(partial=remaining | {"identities_sha256": sha256(b"41:80\n").hexdigest()}),
                       dict(partial=remaining | {"outcomes": {"verified": {"matched": 1}}}),
                       dict(partial=remaining | {"records": True}),
                       dict(bad_reason="diff_version_content_differs"), dict(bad_reason="ambiguous_manual_closure"),
                       dict(bad_reason="unmapped_user"), *(dict(lost_receipt=i) for i in range(1, 5))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                exercise(**change)
        self.assertEqual(omissions, [("review-converted", 0, [80, 81]), ("review-converted", 0, [81]),
                                     ("review-restored", 2, [81])])

    def test_version_inventory_consumes_source_identities_once(self):
        ids = ["41:81", "41:80"]
        self.assertEqual(control.inventory(iter(ids)), control.inventory(ids[::-1]))

    def test_tagged_target_checks_mapped_patch_and_thread_after_restore(self):
        stamp = "2026-03-01T08:30:01.123456Z"
        times = dict(created_at=stamp, updated_at=stamp)
        base, head, middle = "a" * 40, "b" * 40, "e" * 40
        address = "d" * 40
        fields = [dict(id=i, state="collected", real_size="1", created_at=stamp, patch_id_sha=str(i) * 64,
                       base_commit_sha=base, head_commit_sha=sha, start_commit_sha=base)
                  for i, sha in [(1, "c" * 40), (2, head)]]
        versions = [item | dict(files=[{"diff": "+" + str(item["id"]), "new_file": True}],
                                commits=[item["head_commit_sha"]])
                    for item in fields]
        versions[1]["commits"].append(middle)
        position = reviews.line_position(base, head) | {"old_line": None}
        notes = [times | dict(discussion_id=address, note=text, position=position, resolved_at=stamp)
                 for text in reviews.COMMENTS]
        source = times | dict(id=41, source_project_id=11, target_project_id=11,
                              title="Review", iid=7, merge_request_diff=fields[-1],
                              metrics={"latest_closed_at": stamp}, inline_diff_ids=[1, 2], inline_diffs=versions,
                              notes=notes, approvals=[{"created_at": stamp}],
                              resource_state_events=[{"id": 19, "created_at": stamp}])
        mr = times | dict(id=14, project_id=42, source_project_id=42, target_project_id=42,
                          title="Review", iid=7, author={"id": 16, "username": "rollbackpeer"}, sha=head,
                          diff_refs=dict(base_sha=base, start_sha=base, head_sha=head),
                          state="closed", closed_at=stamp, closed_by={"id": 15}, has_imported_approvals=True)
        thread = dict(id=address, individual_note=False, resolvable=True, resolved=True, notes=[
            times | dict(id=i + 10, author={"id": i + 15, "username": username}, body=notes[i]["note"],
                         project_id=42, noteable_id=14, noteable_iid=7, noteable_type="MergeRequest",
                         type="DiffNote", system=False, internal=False, confidential=False, resolvable=True,
                         position=notes[i]["position"], resolved=True, resolved_at=stamp,
                         resolved_by={"id": 15, "username": "owner"})
            for i, username in enumerate(("owner", "rollbackpeer"))])
        summaries = [item | dict(merge_request_id=14) for item in fields]

        def commit(sha, parent, title):
            return {"id": sha, "parent_ids": [parent], "title": title, "author_name": "Developer",
                    "authored_date": stamp, "committed_date": stamp}

        commits = [[commit("c" * 40, base, "First change")],
                   [commit(head, middle, "Rewritten change"), commit(middle, base, "Prepare rewrite")]]
        details = [summary | {"diffs": item["files"], "commits": deepcopy(expected)}
                   for summary, item, expected in zip(summaries, versions, commits, strict=True)]
        votes = [dict(user={"id": 15, "username": "owner"}, approved_at=stamp)]
        status = dict(approved=True, user_has_approved=True, user_can_approve=False, approved_by=votes)
        event = dict(id=51, user={"id": 15}, created_at=stamp, state="closed", resource_id=14,
                     resource_type="MergeRequest", source_commit=None, source_merge_request_id=None)
        replies = [mr, summaries[::-1], *details, thread, [thread], votes, status, [event], event]

        def check(data, *, reviewer=True, children=None, pages=None):
            # Keep all routes consistent unless testing a single endpoint.
            if children is None:
                notes = data[4]["notes"]
                children = [notes, *notes]
            if pages is None:
                pages = [data[1][i:i + 1] for i in range(3)]
            with patch("ce_package_import.api", side_effect=data[:2] + pages + data[2:] + children):
                return control.observe("unused", "fixture", "/projects/42", source, (15, 16, 17), commits,
                                       reviewer=reviewer)

        found, paths = check(replies)
        self.assertEqual(found, (14, [10, 11], 51))
        self.assertEqual(paths[2:5], [f"{paths[1]}?per_page=1&page={i}" for i in range(1, 4)])
        for pages in ([[summaries[0]], [summaries[1]], []], [[summaries[1]], [summaries[1]], []],
                      [[summaries[1]], [summaries[0]], [summaries[0]]]):
            with self.assertRaises(ValueError):
                check(replies, pages=pages)
        peer = deepcopy(replies)
        peer[7]["user_has_approved"] = False
        self.assertEqual(check(peer, reviewer=False), (found, paths))
        path = "/projects/42/merge_requests/7"
        endpoint = path + "/discussions/" + address
        nested = endpoint + "/notes"
        reads = [deepcopy(thread["notes"]), *deepcopy(thread["notes"])]
        for invalid in (True, 10.0, 0, "10", 11):
            changed = deepcopy(replies)
            changed[4]["notes"][0]["id"] = invalid
            with self.subTest(note_id=invalid), self.assertRaises(ValueError):
                check(changed)
        for i in range(2):
            changed = deepcopy(reads)
            changed[i + 1]["position"] = position | {"head_sha": fields[0]["head_commit_sha"]}
            with self.subTest(detail=i), self.assertRaises(ValueError):
                check(replies, children=changed)
        for changed in ([reads[0][::-1], *reads[1:]], [reads[0], reads[1], reads[1]],
                        [reads[0], reads[1], reads[2] | {"id": reads[1]["id"]}]):
            with self.assertRaises(ValueError):
                check(replies, children=changed)
        self.assertEqual(paths[-9:], [endpoint, path + "/discussions", path + "/imported_approvals",
                                     path + "/approvals", path + "/resource_state_events",
                                     path + "/resource_state_events/51", nested, nested + "/10", nested + "/11"])
        for change in ({"resource_id": 13}, {"state": "reopened"}, {"user": {"id": 16}},
                       {"source_commit": head}, {"created_at": "2026-03-01T08:30:01.123Z"}):
            with self.assertRaises(ValueError):
                check(replies[:-2] + [[event | change], event | change])
        with self.assertRaises(ValueError):
            check(replies[:-1] + [event | {"id": 52}])
        for key, value in (("head_commit_sha", base), ("merge_request_id", 15), ("patch_id_sha", None)):
            changed = deepcopy(replies)
            changed[1][0][key] = value
            with self.subTest(summary=key), self.assertRaises(ValueError):
                check(changed)
        for key, value in (("state", "empty"), ("real_size", "2")):
            changed = deepcopy(replies)
            changed[1][0][key] = changed[3][key] = value
            with self.subTest(version=key), self.assertRaises(ValueError):
                check(changed)
        for listing in ([], [thread, thread], [thread | {"resolved": False}]):
            changed = deepcopy(replies)
            changed[5] = listing
            with self.subTest(count=len(listing)), self.assertRaises(ValueError):
                check(changed)
        for index, key, value in [(0, "sha", base), (0, "closed_by", {"id": 16}),
                                  (2, "diffs", []), (2, "id", 2), (3, "merge_request_id", 15),
                                  (4, "resolvable", False), (4, "resolved", False),
                                  (4, "notes", thread["notes"][::-1]), (0, "has_imported_approvals", False),
                                  (7, "user_can_approve", True), (7, "user_has_approved", False), (7, "approved_by", [])]:
            changed = deepcopy(replies)
            changed[index][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                check(changed)
        for change in ({"user": {"id": 16, "username": "owner"}}, {"approved_at": "2026-03-01T08:30:01.123Z"}):
            changed = deepcopy(replies)
            changed[6][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                check(changed)
        for key, value in (("id", head), ("title", "other"), ("author_name", "Other"),
                           ("authored_date", "2026-03-01T08:30:00Z"), ("committed_date", "2026-03-01T08:30:00Z")):
            changed = deepcopy(replies)
            changed[2]["commits"][0][key] = value
            with self.subTest(commit=key), self.assertRaises(ValueError):
                check(changed)
        for stale in (commits[1][::-1], commits[1][:1], commits[1][:1] * 2):
            changed = deepcopy(replies)
            changed[3]["commits"] = stale
            with self.assertRaises(ValueError):
                check(changed)
        for key, value in (("parent_ids", [head]), ("title", "other"), ("author_name", "Other"),
                           ("authored_date", "2026-03-01T08:30:00Z"), ("committed_date", "2026-03-01T08:30:00Z")):
            changed = deepcopy(replies)
            changed[3]["commits"][1][key] = value
            with self.subTest(middle=key), self.assertRaises(ValueError):
                check(changed)
        for index, key in [(None, "author"), (0, "author"), (1, "author"), (0, "resolved_by"), (1, "resolved_by")]:
            changed = deepcopy(replies)
            actor = changed[0] if index is None else changed[4]["notes"][index]
            actor[key]["id"] = 17
            with self.subTest(index=index, role=key), self.assertRaises(ValueError):
                check(changed)
        for path in [(0, "author"), (0, "closed_by"), (4, "notes", 0, "author"), (4, "notes", 1, "author"),
                     (4, "notes", 0, "resolved_by"), (4, "notes", 1, "resolved_by"), (6, 0, "user"),
                     (8, 0, "user"), (1, 1), (2,)]:
            changed = deepcopy(replies)
            actor = changed
            for key in path:
                actor = actor[key]
            actor["id"] = True if actor["id"] == 1 else float(actor["id"])
            with self.subTest(non_integer_id=path), self.assertRaises(ValueError):
                check(changed)
        for key in ("project_id", "source_project_id", "target_project_id"):
            changed = deepcopy(replies)
            changed[0][key] = source["target_project_id"]
            with self.subTest(project=key), self.assertRaises(ValueError):
                check(changed)
        for key in ("base_sha", "start_sha", "head_sha"):
            changed = deepcopy(replies)
            changed[0]["diff_refs"][key] = fields[0]["head_commit_sha"]
            with self.subTest(ref=key), self.assertRaises(ValueError):
                check(changed)
        for index in (2, 3):
            changed = deepcopy(replies)
            changed[index]["diffs"][0]["new_file"] = 1
            with self.subTest(version=index), self.assertRaises(ValueError):
                check(changed)
        # Change both list and detail together. The mapped parent and the source
        # position still have to match for the opening comment and the reply.
        for index in (0, 1):
            for key, value in (("project_id", source["target_project_id"]), ("noteable_id", source["id"]),
                               ("noteable_iid", mr["id"]), ("noteable_type", "Issue"), ("type", "DiscussionNote"),
                               ("internal", True), ("confidential", True), ("system", True), ("resolvable", False),
                               ("position", position | {"new_line": True}), ("position", position | {"new_line": 1.0}),
                               ("position", position | {"head_sha": fields[0]["head_commit_sha"]}),
                               ("position", position | {"new_path": "other.txt"})):
                changed = deepcopy(replies)
                changed[4]["notes"][index][key] = value
                self.assertEqual(changed[5], [changed[4]])
                with self.subTest(index=index, field=key, value=value), self.assertRaises(ValueError):
                    check(changed)
        for key, value in [("position", {}), ("id", 10), ("resolved_by", {"id": 15, "username": "rollbackpeer"}),
                           ("resolved_at", "2026-03-01T08:30:00Z")]:
            changed = deepcopy(replies)
            changed[4]["notes"][1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                check(changed)

    def test_rewritten_heads_have_no_surviving_project_ref(self):
        branch = {"name": "main", "commit": {"id": "a" * 40}}
        extra = {"name": "hidden-copy", "commit": {"id": "b" * 40}}
        reviews.check_remaining_refs([branch], [], "main", "a" * 40)
        for branches, tags in (
            ([], []), ([branch, extra], []), ([branch], [extra]), ([extra], []),
            ([branch | {"commit": extra["commit"]}], []),
        ):
            with self.assertRaises(ValueError):
                reviews.check_remaining_refs(branches, tags, "main", "a" * 40)

    def test_review_head_precheck_lists_every_blocker_without_publishing_revisions(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            repo = root / "project.git"
            env = dict(PATH=os.environ["PATH"], GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                       GIT_ALLOW_PROTOCOL="file", GIT_AUTHOR_NAME="Fixture", GIT_COMMITTER_NAME="Fixture",
                       GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_EMAIL="fixture@example.invalid")

            def git(*args):
                return subprocess.run(["git", *args], cwd=repo, env=env, input="", text=True,
                                      capture_output=True, check=True).stdout.strip()

            repo.mkdir()
            git("init", "--bare", "--initial-branch=main")
            tree = git("mktree")
            base = git("commit-tree", tree, "-m", "base")
            git("update-ref", "refs/heads/main", base)
            first, last = [git("commit-tree", tree, "-p", base, "-m", message) for message in reviews.MESSAGES]
            git("update-ref", "refs/merge-requests/1/head", last)
            versions = [dict(id=i, project_id=11, merge_request_id=41, diff_type=1, stored_externally=False,
                             base_commit_sha=base, start_commit_sha=base, head_commit_sha=head)
                        for i, head in enumerate((first, last), 80)]
            row = dict(id=41, iid=1, target_project_id=11, source_project_id=11, title="private title",
                       latest_merge_request_diff_id=81, inline_diff_ids=[80, 81], inline_diffs=versions)
            inventory, source = root / "inventory.json", root / "reviews.ndjson"
            inventory.write_text(json.dumps(control.inventory(["41:80", "41:81"])))

            def check(data, expected):
                source.write_text(json.dumps(data) + "\n")
                with tempfile.TemporaryDirectory(dir=root) as workdir:
                    report = Path(workdir) / "private.json"
                    before = git("show-ref")
                    result = subprocess.run([sys.executable, "-B", trial.ROOT / "scripts/check_review_heads.py",
                                             "--project", "11", "--repository", repo, "--source", source,
                                             "--inventory", inventory, "--report", report],
                                            env=env, text=True, capture_output=True)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertEqual(git("show-ref"), before)
                    for value in (base, first, last, "private title", work):
                        self.assertNotIn(value, result.stdout + result.stderr)
                    if expected == 2:
                        self.assertFalse(report.exists())
                        return None
                    self.assertEqual(report.stat().st_mode & 0o777, 0o600)
                    output = json.loads(report.read_text())
                    for value in ("private thread", "private text"):
                        self.assertNotIn(value, result.stdout + result.stderr + report.read_text())
                    self.assertEqual(json.loads(result.stdout), output["counts"])
                    return output

            # Both objects exist, but only one has a private ref and neither has a branch or tag.
            missing = check(row, 1)
            self.assertEqual(missing["unreachable"],
                             [dict(merge_request_id=41, iid=1, version_id=i, field="head_commit_sha", sha=sha)
                              for i, sha in ((80, first), (81, last))])
            self.assertEqual(missing["counts"], dict(reviews=1, versions=2, unreachable=2, forks=0, base_mismatches=0))
            self.assertEqual(missing["base_mismatches"], [])
            self.assertEqual(missing["version_reachability"],
                             dict(both_reachable=0, missing_start_only=0, missing_head_only=2, missing_both=0))
            # One missing SHA can affect several versions and both fields of one version.
            shared = [versions[0] | {"start_commit_sha": last}, versions[1]]
            mixed = check(row | {"inline_diffs": shared}, 1)
            self.assertEqual(mixed["counts"]["unreachable"], 3)
            self.assertEqual(mixed["version_reachability"],
                             dict(both_reachable=0, missing_start_only=0, missing_head_only=1, missing_both=1))
            # Count an affected review once even if both heads and its fork are blocked.
            unknown = dict(merge_request_id=41, iid=1, version_ids=[80, 81], diff_notes=None, diff_threads=None)
            self.assertEqual(missing["blocked_history"], [unknown])
            self.assertEqual(check(row | {"notes": None}, 1)["blocked_history"],
                             [unknown | dict(diff_notes=0, diff_threads=0)])
            note = dict(project_id=11, noteable_type="MergeRequest", noteable_id=41, type="DiffNote",
                        discussion_id="private thread", system=False, note="private text")
            notes = [note | {"id": 101}, note | {"id": 102}, note | {"id": 103, "type": None}]
            affected = unknown | dict(diff_notes=2, diff_threads=1)
            row = row | {"notes": notes}
            fork = row | {"source_project_id": 12}
            both = check(fork, 1)
            self.assertEqual(both["unreachable"], missing["unreachable"])
            self.assertEqual(both["blocked_history"], [affected])
            for bad in ({"id": 102}, {"id": True}, {"project_id": 12}, {"noteable_id": 42},
                        {"noteable_type": "Issue"}, {"discussion_id": ""}, {"system": True}):
                with self.subTest(bad=bad):
                    check(row | {"notes": [notes[0] | bad, notes[1]]}, 2)
            # A descendant and an annotated tag both retain their histories.
            child = git("commit-tree", tree, "-p", first, "-m", "descendant")
            git("update-ref", "refs/heads/other", child)
            partial = check(row, 1)
            self.assertEqual(partial["unreachable"], missing["unreachable"][1:])
            self.assertEqual(partial["blocked_history"], [affected])
            git("tag", "-a", "kept", last, "-m", "kept")
            retained = check(row, 0)
            self.assertEqual(retained["unreachable"], [])
            self.assertEqual(retained["blocked_history"], [])
            # Both tips are reachable. Substituting another reachable commit as the
            # older base must still block the whole MR, including its newer version.
            wrong = row | {"inline_diffs": [versions[0] | {"base_commit_sha": last}, versions[1]]}
            mismatch = check(wrong, 1)
            self.assertEqual(mismatch["unreachable"], [])
            self.assertEqual(mismatch["blocked_history"], [affected])
            self.assertEqual(mismatch["base_mismatches"], [
                dict(merge_request_id=41, iid=1, version_id=80, expected=last, actual=base)])
            self.assertEqual(mismatch["counts"]["base_mismatches"], 1)
            self.assertEqual(retained["base_mismatches"], [])
            # A different start is valid when the tips still have the recorded base.
            divergent = row | {"inline_diffs": [versions[0] | {"start_commit_sha": last}, versions[1]]}
            check(divergent, 0)
            orphan = git("commit-tree", tree, "-m", "unrelated")
            git("update-ref", "refs/heads/orphan", orphan)
            unrelated = row | {"inline_diffs": [versions[0] | {"start_commit_sha": orphan}, versions[1]]}
            self.assertIsNone(check(unrelated, 1)["base_mismatches"][0]["actual"])
            for value in (None, "0" * 40, "bad"):
                check(row | {"inline_diffs": [versions[0] | {"base_commit_sha": value}, versions[1]]}, 2)
            invalid = deepcopy(row)
            del invalid["inline_diffs"][1]["base_commit_sha"]
            check(invalid, 2)
            retained_fork = check(fork, 1)
            self.assertEqual(retained_fork["blocked_history"], [affected])
            self.assertEqual(retained_fork["version_reachability"],
                             dict(both_reachable=2, missing_start_only=0, missing_head_only=0, missing_both=0))
            self.assertEqual(retained_fork["unsupported_fork_inline_history"],
                             [dict(merge_request_id=41, iid=1, source_project_id=12)])
            absent = "c" * 40
            changed = row | {"inline_diffs": [versions[0] | {"start_commit_sha": absent}, versions[1]]}
            result = check(changed, 1)
            self.assertEqual(result["version_reachability"],
                             dict(both_reachable=1, missing_start_only=1, missing_head_only=0, missing_both=0))
            self.assertEqual(result["unreachable"],
                             [dict(merge_request_id=41, iid=1, version_id=80, field="start_commit_sha", sha=absent)])
            check(row | {"inline_diff_ids": [81], "inline_diffs": versions[1:]}, 2)
            for fields in ({"merge_request_id": 42}, {"project_id": 12}, {"head_commit_sha": "bad"},
                           {"diff_type": True}, {"stored_externally": True}):
                with self.subTest(fields=fields):
                    check(row | {"inline_diffs": [versions[0] | fields, versions[1]]}, 2)
            # A stale commit-graph can still list a missing parent through its descendant.
            git("commit-graph", "write", "--reachable")
            obj = repo / "objects" / first[:2] / first[2:]
            saved = obj.rename(root / "omitted-commit")
            check(row, 2)
            saved.rename(obj)
            (repo / "shallow").write_text(base + "\n")
            check(row, 2)

    def test_force_push_is_a_rewrite_with_a_lease(self):
        with tempfile.TemporaryDirectory() as work:
            checkout = Path(work) / "work"
            checkout.mkdir()
            remote = Path(work) / "origin.git"
            env = dict(PATH=os.environ["PATH"], HOME=work, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                       GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")

            def run_git(cwd, *args):
                return subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                       *args], cwd=cwd, env=env,
                                      capture_output=True, check=True, text=True).stdout.strip()

            def git(*args):
                return run_git(checkout, *args)

            git("init", "--bare", str(remote))
            git("init", "-b", "main")
            git("remote", "add", "origin", str(remote))
            git("commit", "--allow-empty", "-m", "Initial")
            base = git("rev-parse", "HEAD")
            first = reviews.push(git, checkout, base, 0)
            with self.assertRaises(subprocess.CalledProcessError):
                reviews.push(git, checkout, base, 1, base)
            self.assertEqual(git("ls-remote", "origin", "refs/heads/" + reviews.SOURCE).split()[0], first)
            last = reviews.push(git, checkout, base, 1, first, stacked=True)
            self.assertNotEqual(first, last)
            self.assertEqual(git("ls-remote", "origin", "refs/heads/" + reviews.SOURCE).split()[0], last)
            middle = git("rev-parse", last + "^")
            self.assertEqual(git("rev-parse", first + "^"), base)
            self.assertEqual(git("rev-parse", middle + "^"), base)
            for head, message in zip((first, last), reviews.MESSAGES, strict=True):
                self.assertEqual(git("show", head + ":" + reviews.FILE), message)
            stack = reviews.pushed_commits(git, base, last, "Fixture", stacked=True)
            self.assertEqual([c["id"] for c in stack], [last, middle])
            self.assertEqual([c["parent_ids"] for c in stack], [[middle], [base]])
            with self.assertRaises(ValueError):
                reviews.pushed_commits(git, base, first, "Fixture", stacked=True)

            # Export from surviving remote refs only, after deleting the proposal.
            heads = [first, last]
            tags = ["refs/tags/" + tag for tag in control.TAGS]
            git("push", "origin", "main", *(f"{sha}:{ref}" for sha, ref in zip(heads, tags, strict=True)))
            git("push", "origin", "--delete", reviews.SOURCE)
            export = Path(work) / "export"
            export.mkdir()
            versions = [dict(id=i, project_id=11, merge_request_id=41, diff_type=1, stored_externally=False,
                             base_commit_sha=base, start_commit_sha=base, head_commit_sha=head)
                        for i, head in enumerate(heads, 80)]
            notes = [dict(id=i, project_id=11, noteable_type="MergeRequest", noteable_id=41, type="DiffNote",
                          discussion_id="same-thread", system=False) for i in (101, 102)]
            row = dict(id=41, iid=1, target_project_id=11, source_project_id=11,
                       notes=notes, latest_merge_request_diff_id=81, inline_diff_ids=[80, 81], inline_diffs=versions)
            listing = control.inventory(["41:80", "41:81"])

            def bundle(directory, review=row, inventory=listing):
                project = dict(id=11, default_branch="main", path_with_namespace="origin")
                reviews.verify_target(directory, run_git, Path(work).as_uri(), project, base, heads,
                                      source=11, retained=True, review_line=json.dumps(review),
                                      inventory=json.dumps(inventory))

            bundle(export)
            restored = export / "restored.git"
            git("clone", "--bare", export / "review.bundle", restored)
            run_git(restored, "fsck", "--strict", "--full")
            self.assertCountEqual(run_git(restored, "show-ref").splitlines(),
                                  [f"{base} refs/heads/main", f"{first} {tags[0]}", f"{last} {tags[1]}"])

            # Keep the refs intact and change only the independent CE evidence.
            cases = [(row, control.inventory(["41:79", "41:81"])), (row | {"source_project_id": 12}, listing)]
            cases.extend([(row | {"notes": notes[:1]}, listing),
                          (row | {"notes": [notes[0], notes[1] | {"discussion_id": "different-thread"}]}, listing)])
            for index in (0, 1):
                for field in ("start_commit_sha", "head_commit_sha"):
                    changed = deepcopy(row)
                    changed["inline_diffs"][index][field] = "f" * 40
                    cases.append((changed, listing))
            for index, (review, inventory) in enumerate(cases):
                with self.subTest(case=index), tempfile.TemporaryDirectory(dir=work) as temp:
                    with self.assertRaises(ValueError):
                        bundle(Path(temp), review, inventory)
                    self.assertEqual(list(Path(temp).iterdir()), [])

            # The two rejected cases have a target with just the original default branch.
            upstream = Path(work) / "upstream.git"
            git("init", "--bare", str(upstream))
            git("push", str(upstream), "main")
            target = dict(id=11, default_branch="main", path_with_namespace="upstream")

            def unretained(review=row, inventory=listing, source=11, project=target):
                with tempfile.TemporaryDirectory(dir=work) as temp:
                    missing = reviews.verify_target(Path(temp), run_git, Path(work).as_uri(), project, base, heads,
                                                    source=source, retained=False, review_line=json.dumps(review),
                                                    inventory=json.dumps(inventory))
                    self.assertEqual(missing, [dict(merge_request_id=41, iid=1, version_id=i,
                                                    field="head_commit_sha", sha=head)
                                               for i, head in enumerate(heads, 80)])
                    self.assertEqual(run_git(temp, "bundle", "list-heads", Path(temp) / "review.bundle"),
                                     f"{base} refs/heads/main")

            unretained()
            unretained(row | {"source_project_id": 12}, source=12)
            for index, (review, inventory) in enumerate(cases):
                with self.subTest(source_only=index), self.assertRaises(ValueError):
                    unretained(review, inventory)
            with self.assertRaises(ValueError):
                unretained(project=target | {"path_with_namespace": "origin"})
            with self.assertRaises(ValueError):
                unretained(row | {"source_project_id": 12}, source=12,
                           project=target | {"path_with_namespace": "origin"})
            with self.assertRaises(ValueError):
                unretained(row | {"source_project_id": 12}, source=13)

            # The author still has both objects. Neither a missing nor a moved tag may pass.
            for index, tag in enumerate(tags):
                for wrong in (None, base):
                    git("push", "origin", "--delete", tag)
                    if wrong:
                        git("push", "origin", f"{wrong}:{tag}")
                    with self.subTest(tag=tag, moved=bool(wrong)), tempfile.TemporaryDirectory(dir=work) as temp:
                        with self.assertRaises(ValueError if wrong else subprocess.CalledProcessError):
                            bundle(Path(temp))
                        self.assertFalse((Path(temp) / "review.bundle").exists())
                    git("push", "origin", f"+{heads[index]}:{tag}")

    @staticmethod
    def version_pair():
        created = "2026-03-01T08:30:01.123456Z"
        base, heads = "a" * 40, ["b" * 40, "c" * 40]
        saved, listing, details = [], [], []
        for i, (head, title) in enumerate(zip(heads, reviews.MESSAGES, strict=True)):
            summary = {"id": 80 + i, "merge_request_id": 41, "created_at": "2026-03-01T08:30:01.123Z",
                       "head_commit_sha": head, "base_commit_sha": base, "start_commit_sha": base,
                       "patch_id_sha": str(i + 1) * 64, "real_size": "1", "state": "collected"}
            files = [{"new_path": "review.txt", "new_file": True, "diff": f"@@ -0,0 +1 @@\n+{title}\n"}]
            saved.append(summary | {"project_id": 11, "created_at": created, "diff_type": 1,
                                    "stored_externally": False, "files": files, "files_count": 1,
                                    "commits": [head], "commits_count": 1})
            listing.insert(0, summary)
            details.insert(0, summary | {"diffs": files, "commits": [{"id": head, "title": title,
                                                                       "author_name": "Developer"}]})
        row = {"id": 41, "target_project_id": 11, "created_at": created, "latest_merge_request_diff_id": 81,
               "inline_diff_ids": [80, 81], "inline_diffs": saved,
               "source_branch_sha": heads[1], "target_branch_sha": base}
        for detail in details:
            detail["commits"][0].update(parent_ids=[base], authored_date=created, committed_date=created)
        pushed = [deepcopy(detail["commits"]) for detail in reversed(details)]

        return row, listing, details, base, heads, pushed

    def test_external_object_must_agree_with_ce_sql_rest_and_commits(self):
        from hashlib import sha256

        row, listing, details, base, heads, pushed = self.version_pair()
        blobs, records = {}, []
        for saved, detail in zip(row["inline_diffs"], reversed(details), strict=True):
            name = f"external-diff-{saved['id']}.bin"
            file = saved["files"][0]
            blob = file["diff"].encode()
            blobs[name] = blob
            saved["stored_externally"] = True
            saved["files"] = [file | {"diff": None}]
            record = {key: detail[key] for key in ("created_at", "base_commit_sha", "start_commit_sha", "head_commit_sha")}
            metadata = {k: detail[k] for k in ("state", "patch_id_sha", "real_size", "commits")}
            metadata["files"] = [dict(new_path="review.txt", new_file=True, offset=0, size=len(blob), binary=False)]
            records.append(record | dict(metadata=metadata, version_id=saved["id"], blob=name, source_project=11,
                                         source_review=41, sha256=sha256(blob).hexdigest(), size=len(blob)))

        def check(source=row, exported=records, objects=blobs, api=details):
            observed, original = deepcopy(source), deepcopy(exported)
            with tempfile.TemporaryDirectory() as work:
                prepared = external.compare(observed, api, exported, objects.__getitem__, Path(work))
                self.assertEqual(exported, original)
                for saved, item, version in zip(source["inline_diffs"], prepared, observed["inline_diffs"], strict=True):
                    self.assertEqual(version["created_at"], saved["created_at"])
                    self.assertEqual(item["created_at"], saved["created_at"])
                summaries = [item | {"created_at": detail["created_at"]} for item, detail in zip(listing, api, strict=True)]
                reviews.check_versions(observed, summaries, api, base, heads, pushed, stored_externally=True)
                self.assertEqual({p.name: p.read_bytes() for p in Path(work).iterdir()}, blobs)

        check()
        raw = "".join(json.dumps(item, separators=(",", ":")) + "\n" for item in records)
        responses = ["", raw, *(blob.decode() for blob in blobs.values())]
        with tempfile.TemporaryDirectory() as work, patch.object(external, "EXPORTER", Path(__file__)), \
                patch.object(external, "run", side_effect=responses):
            directory = Path(work)
            external.export(directory, "a" * 64, deepcopy(row), details)
            original = directory / external.ORIGINAL
            self.assertEqual(original.read_bytes(), raw.encode())
            self.assertEqual(original.stat().st_mode & 0o777, 0o400)
            actual = [json.loads(line) for line in (directory / external.MANIFEST).read_bytes().splitlines()]
            expected = [record | {"created_at": saved["created_at"]}
                        for record, saved in zip(records, row["inline_diffs"], strict=True)]
            self.assertTrue(control.same_payload(actual, expected))

        for microseconds in (123456, 123455):
            stamp = f"2026-03-01T08:30:01.{microseconds}Z"
            api = [details[0], details[1] | {"created_at": stamp}]
            exported = [records[0] | {"created_at": stamp}, records[1]]
            if microseconds == 123456:
                check(api=api, exported=exported)
            else:
                with self.assertRaises(ValueError):
                    check(api=api, exported=exported)
        for exported in (records[:1], records[::-1], records * 2):
            with self.assertRaises(ValueError):
                check(exported=exported)
        for field, value in (("source_project", 12), ("source_review", 42), ("version_id", 81), ("blob", "../moved"),
                             ("sha256", "0" * 64), ("size", 0), ("head_commit_sha", base),
                             ("created_at", "2026-03-01T08:30:01.124Z")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                check(exported=[records[0] | {field: value}, records[1]])
        for key in ("offset", "size", "binary", "new_file"):
            changed = deepcopy(records)
            changed[0]["metadata"]["files"][0][key] = 1
            with self.subTest(key=key), self.assertRaises(ValueError):
                check(exported=changed)
        stale = deepcopy(records)
        stale[0]["metadata"]["commits"] = stale[1]["metadata"]["commits"]
        with self.assertRaises(ValueError):
            check(exported=stale)
        first = records[0]["blob"]
        other = blobs[first].replace(b"First change", b"Other change")
        with self.assertRaises(ValueError):
            check(objects=blobs | {first: other},
                  exported=[records[0] | {"sha256": sha256(other).hexdigest()}, records[1]])
        inline = deepcopy(row)
        inline["inline_diffs"][1]["stored_externally"] = False
        with self.assertRaises(ValueError):
            check(source=inline)

    def test_external_negative_controls_restore_original_files_even_after_failure(self):
        from hashlib import sha256

        row = dict(inline_diff_ids=[80, 81])
        original = b"+First change\n"
        records = [dict(version_id=key, sha256=sha256(original).hexdigest()) for key in (80, 81)]
        data = "".join(json.dumps(record) + "\n" for record in records).encode()
        with tempfile.TemporaryDirectory() as work:
            manifest = Path(work) / external.MANIFEST
            older = Path(work) / "external-diff-80.bin"
            manifest.write_bytes(data)
            older.write_bytes(original)

            def audit(source, reason):
                self.assertEqual(source, row)
                if reason == "diff_version_set_differs":
                    self.assertEqual(json.loads(manifest.read_bytes()), records[1])
                elif reason == "missing_or_invalid_external_diff_blob":
                    self.assertEqual(manifest.read_bytes(), data)
                    self.assertFalse(older.exists() and older.read_bytes() == original)
                else:
                    self.assertEqual(reason, "diff_version_content_differs")
                    self.assertEqual(older.read_bytes(), b"+Other change\n")
                    first = json.loads(manifest.read_bytes().splitlines()[0])
                    self.assertEqual(first["sha256"], sha256(older.read_bytes()).hexdigest())

            def cli(*args, check):
                self.assertFalse(check)
                error = b"external diff blob checksum mismatch" if older.exists() else b"open external diff blob"
                return subprocess.CompletedProcess(args, 1, stderr=error)

            control.reject_external(manifest, row, audit, cli, ["load"])
            self.assertEqual((older.read_bytes(), manifest.read_bytes()), (original, data))
            with self.assertRaises(ValueError):
                control.reject_external(manifest, row, audit, lambda **kw: subprocess.CompletedProcess([], 0), [])
            self.assertEqual((older.read_bytes(), manifest.read_bytes()), (original, data))

    def test_missing_or_changed_version_fails_even_with_an_intact_review(self):
        row, listing, details, base, heads, pushed = self.version_pair()
        saved = row["inline_diffs"]

        def check(source=row, versions=listing, records=details):
            reviews.check_versions(source, versions, records, base, heads, pushed)

        check()
        for change in ({"inline_diff_ids": [81], "inline_diffs": saved[1:]}, {"inline_diff_ids": [81, 80]},
                       {"inline_diffs": saved[1:]}, {"inline_diffs": saved[::-1]}, {"latest_merge_request_diff_id": 80},
                       {"target_project_id": 12}, {"id": 42}, {"source_branch_sha": heads[0]}):
            with self.assertRaises(ValueError):
                check(row | change)
        for change in ({"merge_request_id": 42}, {"project_id": 12}, {"head_commit_sha": heads[1]},
                       {"base_commit_sha": heads[1]}, {"start_commit_sha": heads[0]}, {"commits": [heads[1]]},
                       {"stored_externally": True}, {"patch_id_sha": "f" * 64}, {"diff_type": 2},
                       {"created_at": "2026-03-01T08:30:01.124Z"}):
            with self.assertRaises(ValueError):
                check(row | {"inline_diffs": [saved[0] | change, saved[1]]})
        for key in ("diff_type", "files_count", "commits_count"):
            for value in (True, 1.0):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    check(row | {"inline_diffs": [saved[0] | {key: value}, saved[1]]})
        for items in (listing[:1], listing[::-1], [listing[0], listing[0]]):
            with self.assertRaises(ValueError):
                check(versions=items)
        for change in ({"commits": [details[1]["commits"][0] | {"author_name": "Other"}]},
                       {"diffs": [saved[0]["files"][0] | {"new_file": 1}]},
                       {"commits": details[0]["commits"]}, {"diffs": details[0]["diffs"]}):
            with self.assertRaises(ValueError):
                check(records=[details[0], details[1] | change])
        # A mutually consistent SQL and REST substitution still differs from the pushed file.
        wrong = [saved[0]["files"][0] | {"diff": "redacted"}]
        with self.assertRaises(ValueError):
            check(row | {"inline_diffs": [saved[0] | {"files": wrong}, saved[1]]},
                  records=[details[0], details[1] | {"diffs": wrong}])

        # Only the tagged rewrite sends two commits in one push. Both CE surfaces
        # must still agree with Git if they omit or reorder the same commit.
        middle = "d" * 40
        pushed[1][0]["parent_ids"] = [middle]
        pushed[1].append(pushed[0][0] | {"id": middle, "title": "Prepare rewrite",
                                          "authored_date": "2026-03-01T10:29:58+02:00",
                                          "committed_date": "2026-03-01T08:29:59+00:00"})
        saved[1].update(commits=[heads[1], middle], commits_count=2)
        details[0]["commits"] = deepcopy(pushed[1])
        details[0]["commits"][1].update(authored_date="2026-03-01T08:29:58.000Z",
                                        committed_date="2026-03-01T09:29:59.000+01:00")
        check()
        for stale in (pushed[1][::-1], pushed[1][:1], pushed[1][:1] * 2):
            sql = saved[1] | {"commits": [c["id"] for c in stale], "commits_count": len(stale)}
            api = details[0] | {"commits": stale}
            with self.assertRaises(ValueError):
                check(row | {"inline_diffs": [saved[0], sql]})
            with self.assertRaises(ValueError):
                check(records=[api, details[1]])
            with self.assertRaises(ValueError):
                check(row | {"inline_diffs": [saved[0], sql]}, records=[api, details[1]])
        with self.assertRaises(ValueError):
            check(row | {"inline_diffs": [saved[0], saved[1] | {"commits_count": 1}]})
        for key, value in (("parent_ids", [heads[0]]), ("authored_date", "2026-03-01T08:29:59Z"),
                           ("committed_date", "2026-03-01T08:29:58Z")):
            changed = deepcopy(details)
            changed[0]["commits"][1][key] = value
            with self.subTest(middle=key), self.assertRaises(ValueError):
                check(records=changed)

    def test_manual_close_must_belong_to_the_same_review_and_actor(self):
        created, closed = "2026-03-01T08:30:01.123Z", "2026-03-01T08:31:01.123Z"
        original = {"id": 41, "iid": 1, "source_project_id": 11, "target_project_id": 11, "created_at": created,
                    "title": "Review", "source_branch": "review-source", "target_branch": "main"}
        review = original | {"project_id": 11, "author": {"id": 6}, "state": "opened"}
        refs = {"base_sha": "a" * 40, "head_sha": "c" * 40, "start_sha": "a" * 40}
        detail = review | {"state": "closed", "closed_by": {"id": 7}, "closed_at": closed, "updated_at": closed,
                           "sha": "c" * 40, "diff_refs": refs}
        row = original | {"author_id": 6, "state_id": 2, "updated_at": closed, "inline_diffs": [
            {"base_commit_sha": "a" * 40, "start_commit_sha": "a" * 40, "head_commit_sha": "c" * 40,
             "created_at": "2026-03-01T08:31:00.998765Z"}]}
        # CE records the event and the MR metric separately, with independent timestamps.
        common = {"id": 30, "state": "closed", "created_at": "2026-03-01T08:31:01.134Z",
                  "source_commit": None, "source_merge_request_id": None}
        saved = common | {"merge_request_id": 41, "issue_id": None, "user_id": 7,
                          "metrics_project_id": 11, "latest_closed_by_id": 7,
                          "latest_closed_at": "2026-03-01T08:31:01.123987Z", "merged_at": None,
                          "close_after_error_tracking_resolve": False, "close_auto_resolve_prometheus_alert": False}
        event = common | {"resource_id": 41, "resource_type": "MergeRequest", "user": {"id": 7}}

        def check(info=detail, sql=saved, events=(event,)):
            reviews.check_closure(row, info, review, events, [sql], 11, 6, 7)

        check()
        fork = {"source_project_id": 12}
        reviews.check_closure(row | fork, detail | fork, review | fork, [event], [saved], 11, 6, 7, source=12)
        for source in (11, 42):
            with self.assertRaises(ValueError):
                reviews.check_closure(row | fork, detail | fork, review | fork, [event], [saved],
                                      11, 6, 7, source=source)
        with self.assertRaises(ValueError):
            check(info=detail | {"closed_at": "2026-03-01T08:31:01.124Z"})
        with self.assertRaises(ValueError):
            reviews.check_closure(row | {"state_id": 1}, detail, review, [event], [saved], 11, 6, 7)
        for change in ({"author": {"id": 7}}, {"closed_by": {"id": 6}}, {"project_id": 12}, {"iid": 2},
                       {"diff_refs": refs | {"head_sha": "b" * 40}},
                       {"target_branch": "other"}, {"state": "opened"}, {"updated_at": created}, {"sha": "b" * 40},
                       {"closed_at": created}):
            with self.assertRaises(ValueError):
                check(info=detail | change)
        for change in ({"user_id": 6}, {"issue_id": 41}, {"merge_request_id": 42},
                       {"metrics_project_id": 12}, {"latest_closed_by_id": 6},
                       {"latest_closed_at": None}, {"merged_at": closed},
                       {"close_after_error_tracking_resolve": True}, {"close_auto_resolve_prometheus_alert": True},
                       {"created_at": created}, {"source_commit": "a" * 40}, {"source_merge_request_id": 1}):
            with self.assertRaises(ValueError):
                check(sql=saved | change)
        with self.assertRaises(ValueError):
            check(sql=saved | {"created_at": created}, events=[event | {"created_at": created}])
        for changed in ([], [event, event], [event | {"resource_type": "Issue"}], [event | {"id": 31}]):
            with self.assertRaises(ValueError):
                check(events=changed)


if __name__ == "__main__":
    unittest.main()
