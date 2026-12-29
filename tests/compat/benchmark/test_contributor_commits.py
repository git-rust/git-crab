"""Offline R00 commit and review handoff controls."""

from types import SimpleNamespace
import unittest

import contributor as c
import contributor_commits as client
import ledger

BASE, TOPIC, MERGED = "1" * 40, "2" * 40, "3" * 40


class Commits(unittest.TestCase):
    def setUp(self):
        self.report = dict(fault="none", component_votes=0, steps=[])
        self.j = SimpleNamespace(
            result=dict(
                commit_reads=self.report,
                commits=dict(base=BASE, topic=TOPIC, merged=MERGED),
                ci=dict(topic=TOPIC),
                mr_iid=4,
            ),
            values=dict(id=5, pipeline_id=91, branch="issue-2"),
            mr=dict(id=12, iid=4, project_id=5),
            base=BASE,
            topic=TOPIC,
            merged=MERGED,
            actors=dict(developer=8),
            routes={"GET " + route for route in client.ROUTES.values()},
            request=self.send,
        )
        self.started = []
        self.visit = client.combine(
            lambda phase, *_: self.started.append((phase, len(self.report["steps"])))
        )
        self.calls = []
        self.edits = {}

    def send(self, role, method, path, payload):
        self.assertEqual(method, "GET")
        self.assertIsNone(payload)
        self.calls.append((self.phase, role, path))
        shared = dict(
            id=12,
            iid=4,
            project_id=5,
            state="merged",
            source_branch="issue-2",
            target_branch="main",
            sha=TOPIC,
            merge_commit_sha=MERGED,
            author=dict(id=8),
        )
        pipeline = dict(
            id=91, project_id=5, sha=TOPIC, ref="issue-2", source="push", status="success"
        )
        forward = "/projects/5/merge_requests/4/commits"
        headers = {"Content-Type": "application/json"}
        code = 200
        if role == "developer" and self.phase.startswith("after_"):
            code, body = 404, {"message": "Not found"}
        elif path == forward:
            body = [dict(id=TOPIC, parent_ids=[BASE])]
        else:
            self.assertTrue(path.startswith("/projects/5/repository/commits/"))
            sha = path.split("/")[5]
            parents = {BASE: [], TOPIC: [BASE], MERGED: [BASE, TOPIC]}
            self.assertIn(sha, parents)
            if path.endswith("/merge_requests"):
                body = [] if sha == BASE else [shared]
            else:
                body = dict(
                    id=sha,
                    project_id=5,
                    parent_ids=parents[sha],
                    status="success" if sha == TOPIC else None,
                    last_pipeline=pipeline if sha == TOPIC else None,
                    message="private fixture",
                )
        if isinstance(body, list):
            headers["X-Total"] = str(len(body))
        response = [code, headers, body]
        if self.calls[-1] in self.edits:
            self.edits[self.calls[-1]](response)
        return tuple(response)

    def run_series(self):
        for phase in client.PHASES:
            self.phase = phase
            self.visit(phase, self.j)

    def check_fault(self, owner, selector):
        with self.assertRaises(c.Handoff) as raised:
            client.complete(self.report)
        self.assertEqual((raised.exception.owner, raised.exception.step), (owner, selector))

    def test_control_uses_both_roles_in_every_phase(self):
        self.run_series()
        client.complete(self.report)
        self.assertEqual(self.started, list(zip(client.PHASES, (14, 28, 42, 56), strict=True)))
        self.assertEqual(self.report["observed"], 56)
        self.assertEqual(sum(r["status"] == 404 for r in self.report["steps"]), 14)
        self.assertEqual(len(set(self.calls)), 56)
        self.assertNotIn(b"private fixture", ledger.encode(self.report))
        self.assertEqual(self.report["component_votes"], 0)

    def test_one_successful_base_read_breaks_reverse_edge(self):
        self.report["fault"] = "wrong-commit"
        self.run_series()
        self.check_fault("W03", client.CONTROL)
        self.assertEqual(self.report["different"], [client.CONTROL])
        self.assertEqual(self.report["observed"], 55)
        self.assertEqual(len(set(self.calls)), 55)
        row = next(r for r in self.report["steps"] if r["selector"] == client.CONTROL)
        self.assertEqual((row["target"], row["status"], row["count"]), ("base", 200, 0))

    def test_pipeline_of_another_topic(self):
        key = ("merged", "owner", "/projects/5/repository/commits/" + TOPIC)
        self.edits[key] = lambda a: a[2]["last_pipeline"].update(sha=MERGED)
        self.run_series()
        self.check_fault("W03", "merged.owner.topic")

    def test_pipeline_id_must_match_coordinator(self):
        key = ("reloaded", "developer", "/projects/5/repository/commits/" + TOPIC)
        self.edits[key] = lambda a: a[2]["last_pipeline"].update(id=92)
        self.run_series()
        self.check_fault("W03", "reloaded.developer.topic")

    def test_missing_null_pipeline(self):
        key = ("after_revoked", "owner", "/projects/5/repository/commits/" + MERGED)
        self.edits[key] = lambda a: a[2].pop("last_pipeline")
        self.run_series()
        self.check_fault("W03", "after_revoked.owner.merged")

    def test_duplicate_mr_commit(self):
        key = ("reloaded", "owner", "/projects/5/merge_requests/4/commits")

        def duplicate(answer):
            answer[2] *= 2
            answer[1]["X-Total"] = "2"

        self.edits[key] = duplicate
        self.run_series()
        self.check_fault("W05", "reloaded.owner.review_commits")

    def test_ordered_merge_parents(self):
        key = ("after_restart", "owner", "/projects/5/repository/commits/" + MERGED)
        self.edits[key] = lambda a: a[2]["parent_ids"].reverse()
        self.run_series()
        self.check_fault("W03", "after_restart.owner.merged")

    def test_reverse_link_must_belong_to_same_project(self):
        key = (
            "after_revoked",
            "owner",
            "/projects/5/repository/commits/" + TOPIC + "/merge_requests",
        )
        self.edits[key] = lambda a: a[2][0].update(project_id=6)
        self.run_series()
        self.check_fault("W03", client.CONTROL)

    def test_base_cannot_claim_topic(self):
        key = ("merged", "developer", "/projects/5/repository/commits/" + BASE + "/merge_requests")
        self.edits[key] = lambda a: a[1].update({"X-Total": "1"})
        self.run_series()
        self.check_fault("W03", "merged.developer.base_reviews")

    def test_hidden_commit_must_be_empty_of_data(self):
        key = ("after_revoked", "developer", "/projects/5/repository/commits/" + TOPIC)
        self.edits[key] = lambda a: a[2].update(content="private fixture")
        self.run_series()
        self.check_fault("W03", "after_revoked.developer.topic")
        self.assertNotIn(b"private fixture", ledger.encode(self.report))

    def test_changed_focused_status_is_blocked(self):
        self.run_series()
        self.report["steps"][0]["status"] = 404
        with self.assertRaises(ValueError):
            client.complete(self.report)

    def test_reverse_cardinality_is_rechecked(self):
        self.run_series()
        self.report["steps"][4]["count"] = False
        with self.assertRaises(ValueError):
            client.complete(self.report)

    def test_unregistered_requests_do_not_run(self):
        self.j.routes.remove("GET " + client.FORWARD)
        with self.assertRaises(ValueError):
            self.run_series()
        self.assertFalse(self.calls)

    def test_wrong_commit_cannot_be_a_failed_transport(self):
        self.report["fault"] = "wrong-commit"
        key = (
            "after_revoked",
            "owner",
            "/projects/5/repository/commits/" + BASE + "/merge_requests",
        )
        self.edits[key] = lambda response: response.__setitem__(0, 503)
        self.run_series()
        self.check_fault("R00", "missed_commit_control")

    def test_silent_omission_is_blocked(self):
        self.run_series()
        self.report["steps"].pop()
        with self.assertRaises(ValueError):
            client.complete(self.report)

    def test_repeated_phase_is_blocked(self):
        self.phase = "merged"
        self.visit("merged", self.j)
        with self.assertRaises(ValueError):
            self.visit("merged", self.j)

    def test_changed_request_receipt_is_blocked(self):
        self.run_series()
        self.report["steps"][12]["target"] = "base"
        with self.assertRaises(ValueError):
            client.complete(self.report)

    def test_changed_ci_record_prevents_reads(self):
        self.j.result["ci"]["topic"] = BASE
        with self.assertRaises(ValueError):
            self.run_series()
        self.assertFalse(self.calls)

    def test_invalid_revision_never_becomes_a_path(self):
        self.j.base = self.j.result["commits"]["base"] = "../other"
        with self.assertRaises(ValueError):
            self.run_series()
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main()
