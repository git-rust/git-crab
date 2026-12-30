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


def reclaimed(fault=False, change=None):
    j = run()
    j.prefix = "handoff"
    j.ids["reporter"] = 5
    j.tracked["replacement"] = 10

    def item(pid, iid, path, author=3):
        return dict(issue(pid, iid, path), author=dict(id=author, name="private marker"))

    projects = {
        8: ("qa-target%2Frenamed", "maintainer", [item(8, 1, data.FINAL)]),
        9: ("swap-lab%2Fprivate-copy", None, [item(9, 2, data.FORK), item(9, 1, data.FORK)]),
        10: ("qa-source%2Forigin", "reporter", [item(10, 1, data.OLD, 5)]),
    }

    def reply(verb, path, actor, body=None, media=None):
        if verb == "POST":
            if (path, actor, body, media) != (
                "/api/v4/projects/qa-source%2Forigin/issues", "reporter", {"title": data.TITLE}, None
            ):
                raise AssertionError("wrong replacement issue")
            response = dict(status=201, body=projects[10][2][0], location=None)
        else:
            if verb != "GET" or body is not None:
                raise AssertionError("unexpected mutation")
            targets = {}
            for pid, (slug, inherited, items) in projects.items():
                targets[f"/api/v4/projects/{slug}/issues/1"] = (inherited, items[-1])
                targets[f"/api/v4/projects/{pid}/search?scope=issues&search=Pending"] = (inherited, items)
            role, value = targets[path]
            if actor == "owner" or actor == role:
                response = dict(status=200, body=value, location=None)
            else:
                response = dict(status=404, body={"message": "404 Project Not Found"}, location=None)
        if change:
            change(j.prefix, path, actor, response)
        return response

    j.client.request.reset_mock()
    j.client.request.side_effect = reply
    issues.claim(j)
    for j.prefix in ("reclaimed.initial", "reclaimed.restart"):
        issues.observe_claim(j, fault)
    return j


class ClaimedIssues(TestCase):
    def test_reporter_creates_third_twin_then_four_roles_read_by_path_and_search_by_id(self):
        j = reclaimed()
        self.assertEqual(issues.check(j.rows, False, reclaimed=True), [])
        self.assertEqual(j.client.request.call_count, 49)
        self.assertEqual(j.rows[-49]["role"], "reporter")
        self.assertEqual(j.rows[-49]["status"], 201)
        self.assertEqual([r["selector"] for r in j.rows if r["differences"]], [])
        for group in (j.rows[-48:-24], j.rows[-24:]):
            for role, allowed in (("owner", 6), ("reporter", 2), ("maintainer", 2), ("outsider", 0)):
                statuses = [r["status"] for r in group if r["role"] == role]
                self.assertCountEqual(statuses, [200]*allowed + [404]*(6-allowed))
        for private in (b"fixture", b"Pending", b"private marker"):
            self.assertNotIn(private, ledger.encode(j.rows))

    def test_same_title_iid_and_success_cannot_substitute_the_renamed_source(self):
        j = reclaimed(True)
        self.assertEqual(issues.check(j.rows, False, reclaimed=True, wrong_search=True),
                         ["claim_issues.replacement.owner.search"])
        row, = [r for r in j.rows if r["differences"]]
        self.assertEqual(row["selector"], "reclaimed.restart.claim_issues.replacement.owner.search")
        self.assertEqual((row["status"], row["requested_project"], row["differences"]),
                         (200, "source", ["identities"]))
        with self.assertRaises(ValueError):
            issues.check(j.rows, False, reclaimed=True)
        with self.assertRaises(ValueError):
            issues.check(reclaimed().rows, False, reclaimed=True, wrong_search=True)

    def test_bad_or_repeated_creation_stops_before_readback(self):
        for field, value in (("id", 81), ("id", 82), ("id", 91), ("id", 92), ("id", True),
                             ("author", {"id": 3}), ("project_id", 8), ("iid", 2), ("state", "closed"),
                             ("title", data.REMOVED), ("web_url", "old")):
            def change(stage, path, actor, response):
                if stage == "handoff":
                    response["body"][field] = value

            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                reclaimed(change=change)
        j = reclaimed()
        j.prefix = "handoff"
        j.client.request.reset_mock()
        with self.assertRaises(ValueError):
            issues.claim(j)
        j.client.request.assert_not_called()

    def test_readback_rejects_wrong_project_links_ids_and_authors(self):
        for key, value in (("id", 81), ("iid", True), ("project_id", 8), ("author", {"id": 3}),
                           ("web_url", "stale"), ("state", "closed"), ("title", data.REMOVED)):
            def change(stage, path, actor, response):
                if stage == "reclaimed.restart" and actor == "reporter" and "qa-source" in path:
                    response["body"] = dict(response["body"], **{key: value})

            with self.subTest(field=key):
                rows = reclaimed(change=change).rows
                self.assertEqual(issues.check(rows, False, reclaimed=True),
                                 ["claim_issues.replacement.reporter.detail"])
                with self.assertRaises(ValueError):
                    issues.check(reclaimed(True, change).rows, False, reclaimed=True, wrong_search=True)

    def test_missing_duplicated_or_wrong_fork_search_hit_is_visible(self):
        for replacement in ([], None, [0], [0, 0], [0, 1, 1]):
            def change(stage, path, actor, response):
                if stage == "reclaimed.restart" and actor == "owner" and "/9/search?" in path:
                    response["body"] = None if replacement is None else [response["body"][i] for i in replacement]

            with self.subTest(replacement=replacement):
                self.assertEqual(issues.check(reclaimed(change=change).rows, False, reclaimed=True),
                                 ["claim_issues.fork.owner.search"])

    def test_control_needs_real_source_hit_including_author(self):
        for key, value in (("status", 404), ("location", "/redirect"), ("body", []),
                           ("body", [dict(issue(8, 1, data.FINAL), author=dict(id=5))])):
            def change(stage, path, actor, response):
                if stage == "reclaimed.restart" and actor == "owner" and "/8/search?" in path:
                    response[key] = value

            with self.subTest(field=key), self.assertRaises(ValueError):
                reclaimed(True, change)

    def test_no_redirect_or_data_for_denied_roles(self):
        for altered in (dict(location="/old"), dict(body={"message": "404 Project Not Found", "id": 81}),
                        dict(status=200)):
            def change(stage, path, actor, response):
                if stage == "reclaimed.restart" and actor == "outsider" and "/8/search?" in path:
                    response.update(altered)

            with self.subTest(altered=altered):
                self.assertEqual(issues.check(reclaimed(change=change).rows, False, reclaimed=True),
                                 ["claim_issues.source.outsider.search"])

    def test_missing_write_read_restart_or_role_binding_is_incomplete(self):
        rows = reclaimed().rows
        for damaged in (rows[:-49]+rows[-48:], rows[:-24], rows+rows[-1:], rows[:-2]+rows[:-3:-1]):
            with self.assertRaises(ValueError):
                issues.check(damaged, False, reclaimed=True)
        for change in (dict(role="reporter"), dict(domain="W04"), dict(extension=None), dict(status=True),
                       dict(requested_project="fork"), dict(expected_status=200), dict(route=data.ROUTES["get"])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                issues.check(rows[:-1]+[rows[-1] | change], False, reclaimed=True)
        with self.assertRaises(ValueError):
            issues.check(rows, False)
        with self.assertRaises(ValueError):
            issues.check(run().rows, False, reclaimed=True)

    def test_lost_claim_response_must_not_allow_a_second_write(self):
        j = run()
        j.prefix = "handoff"
        j.ids["reporter"] = 5
        j.tracked["replacement"] = 10
        j.client.request.reset_mock()
        j.client.request.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            issues.claim(j)
        with self.assertRaises(ValueError):
            issues.claim(j)
        j.prefix = "reclaimed.initial"
        with self.assertRaises(ValueError):
            issues.observe_claim(j, False)
        j.client.request.assert_called_once()
