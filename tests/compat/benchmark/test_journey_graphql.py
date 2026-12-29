"""Offline R00 wire and identity controls."""

from types import SimpleNamespace
import unittest

import contributor as c
import journey_graphql as q
import journey_graphql_local as local


def fixture():
    return SimpleNamespace(
        values=dict(id=9, branch="issue-2"),
        actors={c.OWNER: 3, c.DEV: 8},
        issue=dict(id=13, iid=2, project_id=9),
        decoy=dict(id=12, iid=1, project_id=9),
        mr=dict(id=92, iid=1, project_id=9),
        result=dict(with_lfs=False),
    )


def wire():
    author = dict(id="gid://gitlab/User/8", username="r00dev")
    project = dict(id="gid://gitlab/Project/9", fullPath="r00owner/journey")
    issue = dict(
        id="gid://gitlab/Issue/13", iid="2", title=c.TITLE, state="opened", author=author.copy()
    )
    mr = dict(
        id="gid://gitlab/MergeRequest/92",
        iid="1",
        title=c.TITLE,
        state="merged",
        sourceBranch="issue-2",
        targetBranch="main",
        author=author.copy(),
        project=project.copy(),
    )
    return dict(
        data=dict(currentUser=author.copy(), project=dict(**project, issue=issue, mergeRequest=mr))
    )


class Wire(unittest.TestCase):
    def compare(self, body, *, step="merged", actor=c.DEV, name="R00Project", status=200):
        return q.compare(fixture(), step, actor, name, status, "application/json", body)

    def test_same_rest_graph(self):
        self.assertEqual(self.compare(wire()), [])

    def test_handoff_fault_selects_other_real_issue(self):
        old = q.variables("R00Project", fixture(), "reloaded", c.DEV, "none")
        new = q.variables("R00Project", fixture(), "reloaded", c.DEV, "wrong-issue")
        self.assertEqual(old, dict(path=c.PATH, issue="2", mr="1"))
        self.assertEqual(new, dict(old, issue="1"))
        data = wire()
        data["data"]["project"]["issue"].update(
            id="gid://gitlab/Issue/12", iid="1", title="Other work item"
        )
        self.assertEqual(self.compare(data), ["W04.issue"])

    def test_wrong_parent_and_author(self):
        data = wire()
        mr = data["data"]["project"]["mergeRequest"]
        mr["project"]["id"] = "gid://gitlab/Project/10"
        mr["author"]["id"] = "gid://gitlab/User/3"
        self.assertEqual(self.compare(data), ["W05.author", "W05.project"])

    def test_no_id_coercion(self):
        data = wire()
        data["data"]["project"]["issue"]["iid"] = 2
        self.assertEqual(self.compare(data), ["W04.issue"])

    def test_project_and_viewer(self):
        data = wire()
        data["data"]["currentUser"]["username"] = "r00owner"
        data["data"]["project"]["id"] = "gid://gitlab/Project/123"
        self.assertEqual(self.compare(data), ["W01.viewer", "W02.project"])

    def test_denial_is_present_null_for_authenticated_removed_user_only(self):
        body = wire()
        for step in ("after_restart", "after_revoked"):
            self.assertEqual(self.compare(body, step=step), ["W02.revoked"])
        body["data"]["project"] = None
        self.assertEqual(self.compare(body, step="after_revoked"), [])
        self.assertIn("W02.project", self.compare(body, step="after_revoked", actor=c.OWNER))
        del body["data"]["project"]
        self.assertTrue(self.compare(body, step="after_revoked"))

    def test_review_uses_rest_id_and_local_diff(self):
        mr = dict(
            id="gid://gitlab/MergeRequest/92",
            preparedAt="2026-12-28T13:32:51.273Z",
            commitCount=1,
            diffStatsSummary=dict(fileCount=1),
        )
        project = dict(id="gid://gitlab/Project/9", mergeRequest=mr)
        body = dict(data=dict(project=project))
        self.assertEqual(self.compare(body, name="mergeRequestId"), [])
        mr["commitCount"] = True
        self.assertEqual(self.compare(body, name="mergeRequestId"), ["W05.stats"])
        mr["commitCount"] = 1
        mr["diffStatsSummary"]["fileCount"] = 3
        self.assertEqual(self.compare(body, name="mergeRequestId"), ["W05.stats"])
        journey = fixture()
        journey.result["with_lfs"] = True
        self.assertEqual(q.review_stats(journey, project), [])
        del mr["preparedAt"]
        self.assertEqual(q.review_stats(journey, project), ["W05.preparedAt"])

    def test_config_is_a_separate_changed_file_only_for_the_coordinator_run(self):
        mr = dict(id="gid://gitlab/MergeRequest/92", preparedAt="2026-12-28T13:32:51.273Z", commitCount=1)
        project = dict(id="gid://gitlab/Project/9", mergeRequest=mr)
        j = fixture()
        j.result["ci"] = {}
        for lfs, count in ((False, 2), (True, 4)):
            j.result["with_lfs"] = lfs
            with self.subTest(lfs=lfs):
                mr["diffStatsSummary"] = dict(fileCount=count)
                self.assertEqual(q.review_stats(j, project), [])
                mr["diffStatsSummary"] = dict(fileCount=count-1)
                self.assertEqual(q.review_stats(j, project), ["W05.stats"])

    def test_closed_listener(self):
        for origin in (
            "https://example.invalid",
            "http://127.0.0.1:9090/resource",
            "http://localhost:9001",
        ):
            with self.assertRaises(ValueError):
                local.send(origin, "test", b"{}")

    def test_completed_rest_does_not_hide_graphql_difference(self):
        rows = [dict(selector=selector, differences=[]) for selector in q.selectors()]
        broken = "reloaded.developer.R00Project"
        rows[q.selectors().index(broken)]["differences"] = ["W04.issue"]
        result = c.start("none")
        result.update(outcome="local_match", stage="finished", graphql=dict(steps=rows))
        local.finish(result)
        self.assertEqual(result["outcome"], "difference")
        self.assertEqual(result["failure"], dict(owner="W04", step=broken))
        self.assertEqual(result["graphql"]["observed"], 23)
        self.assertEqual(result["behavioral_passes"], 0)

    def test_graphql_error_never_counts_as_denial(self):
        for errors in (None, [{"path": ["project"], "message": "unexpected"}], {}):
            data = wire()
            data["data"]["project"] = None
            data["errors"] = errors
            self.assertIn("T03.errors", self.compare(data, step="after_restart"))

    def test_http_and_shape(self):
        self.assertIn("T03.status", self.compare(wire(), status=403))
        for bad in ({}, None, [], dict(data=None), dict(data=dict(project=None))):
            self.assertTrue(self.compare(bad))

    def test_current_user_fragment(self):
        user = dict(
            username="r00dev",
            id="gid://gitlab/User/8",
            avatarUrl=None,
            name="r00dev",
            webPath="/r00dev",
            webUrl="/r00dev",
        )
        body = dict(data=dict(currentUser=user))
        self.assertEqual(self.compare(body, name="currentUser"), [])
        del user["webPath"]
        self.assertTrue(self.compare(body, name="currentUser"))

    def test_apollo_fields_are_never_sent(self):
        for bad in (
            "query A { something @client }",
            "query A { x @client(always: true) }",
            '#import "s.graphql"\nquery A { x }',
        ):
            with self.assertRaises(ValueError):
                q.validate_document("A", bad)

    def test_duplicate_or_missing_observations(self):
        expected = q.selectors()
        self.assertEqual(len(expected), 24)
        self.assertEqual(len(set(expected)), 24)
        with self.assertRaises(ValueError):
            q.complete(expected[:-1])
        with self.assertRaises(ValueError):
            q.complete(expected[:-1] + expected[:1])


if __name__ == "__main__":
    unittest.main()
