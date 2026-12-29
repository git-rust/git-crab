"""Private fork issues can look identical while the project identity differs."""

from unittest import TestCase
from unittest.mock import Mock, patch

import ledger
import pipelines_local
import rename
import rename_data as data
import rename_issues as issues
import rename_local


def issue(pid, iid, path):
    return dict(id=pid * 10 + iid, iid=iid, project_id=pid, state="opened",
                web_url=f"http://fixture/{path}/-/work_items/{iid}",
                title=data.TITLE if iid == 1 else "Pending removed")


def run(fault=False, change=None, removed=None):
    j = rename.Journey(Mock(base="http://fixture"), {"owner": 3})
    j.pid, j.copy = 8, 9
    j.issue = issue(8, 1, data.OLD)
    j.removed = issue(8, 2, data.OLD) if removed is None else removed
    j.deleted = j.removed["iid"]
    fork = [issue(9, iid, data.FORK) for iid in (1, 2)]
    writes = iter(fork)

    def reply(verb, path, actor="owner", body=None, media=None):
        if actor != "owner" or media is not None:
            raise AssertionError("unexpected caller")
        if verb == "POST":
            item = next(writes)
            if path != "/api/v4/projects/9/issues" or body != {"title": item["title"]}:
                raise AssertionError("wrong fork fixture")
            response = dict(status=201, body=item)
        else:
            if verb != "GET" or body is not None:
                raise AssertionError("unexpected mutation")
            source = issue(8, 1, data.PATHS[index])
            targets = {
                "/api/v4/projects/8/issues/1": source,
                "/api/v4/projects/9/issues/1": fork[0],
                "/api/v4/projects/9/issues/2": fork[1],
                "/api/v4/projects/8/search?scope=issues&search=Pending": [source],
                "/api/v4/projects/9/search?scope=issues&search=Pending": list(reversed(fork)),
            }
            response = dict(status=200, body=targets[path])
        return change(j.prefix, path, response) if change else response

    j.client.request.side_effect = reply
    j.record("active", "W04", 201, data.ROUTES["issue"], 201)
    j.record("remove.create", "W04", 201, data.ROUTES["issue"], 201)
    j.record("remove", "W04", 204, data.ROUTES["remove"], 204)
    issues.seed(j)
    for j.prefix, index in zip(("before", "moved", "initial.verify", "restart.verify"), (0, 1, 2, 2), strict=True):
        j.record("issue", "W04", 200, data.ROUTES["get"], 200)
        j.record("deleted", "W04", 404, data.ROUTES["get"], 404)
        j.record("search.issues", "W06", 200, expected=200, extension="GET /projects/:id/search")
        issues.observe(j, fault)
    return j


class ForkIssues(TestCase):
    def test_same_local_ids_distinct_global_ids_and_unordered_search_hits(self):
        j = run()
        issues.check(j.rows, False)
        self.assertEqual(j.client.request.call_count, 18)
        self.assertFalse(any(row["differences"] for row in j.rows))
        self.assertEqual(pipelines_local.drift(j.rows), [])
        self.assertNotIn(b"Pending", ledger.encode(j.rows))
        self.assertNotIn(b"fixture", ledger.encode(j.rows))

    def test_wrong_project_returns_a_real_issue_with_same_title_and_iid(self):
        j = run(True)
        issues.check(j.rows, True)
        (row,) = [row for row in j.rows if row["differences"]]
        self.assertEqual(row["selector"], "restart.verify.fork_issues.active")
        self.assertEqual(row["differences"], ["identity"])
        self.assertEqual(row["status"], 200)
        self.assertEqual(pipelines_local.drift(j.rows), ["fork_issues.active"])

    def test_control_requires_the_renamed_source_issue(self):
        for key in ("id", "project_id", "title", "iid", "state", "web_url"):
            def wrong(stage, path, response):
                if path == "/api/v4/projects/8/issues/1":
                    response["body"][key] = True
                return response

            with self.subTest(field=key), self.assertRaises(ValueError):
                run(True, wrong)

    def test_deleted_source_must_have_the_original_identity_before_seeding(self):
        for field, value in (("iid", 1), ("id", 81), ("project_id", 9),
                             ("state", "closed"), ("title", data.TITLE)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                run(removed=dict(issue(8, 2, data.OLD), **{field: value}))

    def test_creation_must_produce_both_twins_with_new_identities(self):
        for field, value in (("iid", True), ("iid", 3), ("project_id", 8), ("id", 81), ("id", 82),
                             ("id", 91), ("id", True), ("title", "other")):
            def wrong(stage, path, response):
                if stage == "seed" and response["body"]["iid"] == 2:
                    response["body"][field] = value
                return response

            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                run(change=wrong)

    def test_deleted_issue_reappearing_in_source_search_is_visible(self):
        def restored(stage, path, response):
            if stage == "restart.verify" and "/8/search?" in path:
                response["body"].append(issue(8, 2, data.FINAL))
            return response

        rows = run(change=restored).rows
        self.assertEqual(pipelines_local.drift(rows), ["fork_issues.source_search"])
        issues.check(rows, False)
        with self.assertRaises(ValueError):
            issues.check(run(True, restored).rows, True)

    def test_fork_search_rejects_missing_duplicate_wrong_project_or_stale_link(self):
        active, other = (issue(9, iid, data.FORK) for iid in (1, 2))
        for value in (None, {}, [active], [active, active], [active, other, other],
                      [active, issue(8, 2, data.FINAL)], [active, issue(9, 2, data.OLD)],
                      [active, dict(other, id=True)], [active, dict(other, state="closed")]):
            def wrong(stage, path, response):
                if "/9/search?" in path:
                    response["body"] = value
                return response

            with self.subTest(value=value):
                rows = run(change=wrong).rows
                self.assertEqual(sum(bool(row["differences"]) for row in rows), 4)

    def test_schedule_rejects_missing_reads_reversed_order_repeated_writes_and_wrong_binding(self):
        rows = run().rows
        for changed in (rows[1:], rows[:-1], rows[::-1], rows + rows[:1]):
            with self.assertRaises(ValueError):
                issues.check(changed, False)
        for key, value in (("domain", "W03"), ("role", "reporter"), ("extension", None),
                           ("route", data.ROUTES["get"]), ("expected_status", True)):
            changed = rows[:-1] + [dict(rows[-1], **{key: value})]
            with self.subTest(field=key), self.assertRaises(ValueError):
                issues.check(changed, False)

    def test_control_rejects_missing_fault_and_unrelated_issue_failures(self):
        with self.assertRaises(ValueError):
            issues.check(run().rows, True)
        for i in (0, 2, 3, 4, 5, 6, 7, -1):
            rows = run(True).rows
            rows[i]["differences"] = ["status"]
            with self.assertRaises(ValueError):
                issues.check(rows, True)

    def test_disabled_by_default(self):
        with patch.object(rename_local, "rename_issues") as probe:
            rename_local.verify_stage(Mock(), {"git_access": False}, "moved", 1)
            probe.observe.assert_not_called()
