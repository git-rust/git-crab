"""Cross-client controls for the R00 publication journey."""
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch

import contributor as c
import contributor_graphql as gql
import contributor_hook as hook
import journey_graphql as q
import ledger
import test_journey_graphql as fixture


class ContributorGraphQL(TestCase):
    def setUp(self):
        j = self.journey = fixture.fixture()
        j.topic, j.merged = "a"*40, "b"*40
        j.values["discussion_id"] = "subject"
        j.notes = [dict(id=101), dict(id=102)]
        graph = dict(project=9, target=j.issue, decoy=j.decoy, mr=j.mr, thread="subject",
                     notes=[101, 102], head=j.topic)
        self.docs = {name: "query "+name for name in q.DOCS}
        self.report = dict(fault="none", steps=[], checkpoints=[], component_votes=0,
                           scope_receipt="c"*64, plan_sha256="d"*64)
        self.result = j.result = hook.start("none", publication=True, ci=True)
        self.result.update(target_iid=2, mr_iid=1, with_lfs=True,
                           graph_sha256=ledger.digest(ledger.encode(graph)), graphql=self.report,
                           commits=dict(merged=j.merged, topic=j.topic))
        self.sender = Mock()
        self.process = Mock()
        self.process.poll.return_value = None
        self.visit = gql.combine(self.docs, self.sender, self.result)

    def send(self, origin, role, payload):
        request = ledger.decode(payload)
        name = request["operationName"]
        phase = q.LABELS[len(self.report["checkpoints"])]
        actor = q.user(self.journey, role)
        denied = role == c.DEV and phase.startswith("after_")
        if name == "currentUser":
            data = dict(currentUser=dict.fromkeys(q.inv.USER_FIELDS) | actor)
        elif name == "mergeRequestId":
            mr = dict(id=q.gid("MergeRequest", 92), preparedAt="2026-12-28T13:32:51.273Z",
                      commitCount=1, diffStatsSummary=dict(fileCount=4))
            data = dict(project=None if denied else dict(id=q.gid("Project", 9), mergeRequest=mr))
        else:
            data = fixture.wire()["data"]
            data["currentUser"] = actor
            if denied:
                data["project"] = None
            elif request["variables"]["issue"] == "1":
                data["project"]["issue"].update(id=q.gid("Issue", 12), iid="1", title="Other work item")
        return 200, "application/json", dict(data=data)

    def phases(self, phases=q.LABELS):
        with patch.object(gql.wire, "send", self.send):
            for phase in phases:
                self.visit(phase, self.journey, None, {r:r for r in (c.DEV, c.OWNER)}, self.process, Path.cwd())

    def finish(self):
        gql.validate(self.result)
        self.result.update(stage="finished", outcome="local_match")
        gql.wire.apply_outcome(self.result)

    def test_reads_finish_before_callback_in_every_phase(self):
        counts = []
        self.sender.side_effect = lambda phase, *_: counts.append((phase, len(self.report["steps"])))
        self.phases()
        self.finish()
        self.assertEqual(counts, list(zip(q.LABELS, (6, 12, 18, 24), strict=True)))
        self.assertEqual(self.report["observed"], 24)
        self.assertEqual(self.result["outcome"], "local_match")
        self.assertEqual(self.report["component_votes"], 0)

    def test_only_the_developer_join_changes_with_a_wrong_issue(self):
        self.report["fault"] = "wrong-issue"
        self.phases()
        self.finish()
        self.assertEqual(self.result["failure"], dict(owner="W04", step=gql.CONTROL))
        self.assertEqual(self.result["hooks"]["fault"], "none")
        self.assertEqual(self.report["different"], [gql.CONTROL])
        self.assertEqual(self.report["observed"], 23)
        self.assertTrue(all(r["status"] == 200 for r in self.report["steps"]))

    def test_control_cannot_pass_silently(self):
        self.phases()
        self.report["fault"] = "wrong-issue"
        with self.assertRaises(c.Handoff):
            self.finish()

    def test_refuse_different_note_despite_same_iids(self):
        self.journey.notes[-1]["id"] += 1
        with self.assertRaisesRegex(ValueError, "changed contribution"):
            self.phases()
        self.sender.assert_not_called()

    def test_missing_phase_or_duplicate(self):
        self.phases(q.LABELS[:2])
        with self.assertRaises(ValueError):
            self.finish()
        with self.assertRaises(ValueError):
            self.phases(q.LABELS[1:2])
        self.assertEqual(self.sender.call_count, 2)

    def test_row_with_wrong_request_blocks_callback(self):
        real = gql.wire.observer(self.docs, self.report)
        def changed(*args):
            real(*args)
            self.report["steps"][-1]["request_sha256"] = "0"*64
        with patch.object(gql.wire, "observer", return_value=changed):
            self.visit = gql.combine(self.docs, self.sender, self.result)
        with self.assertRaisesRegex(ValueError, "unexpected GraphQL request"):
            self.phases()
        self.sender.assert_not_called()

    def test_browser_must_use_the_same_plan_and_lock(self):
        self.phases()
        for change in (dict(scope_receipt="0"*64), dict(plan_sha256="f"*64)):
            self.result["browser"] = dict(scope_receipt="c"*64, plan_sha256="d"*64) | change
            with self.assertRaisesRegex(ValueError, "mixed browser"):
                self.finish()

    def test_wrong_receipt_cannot_load_queries(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(q, "documents") as bind:
            scope = Path(tmp)
            (scope / "scope.lock.json").write_bytes(b"{}")
            with self.assertRaises(ValueError):
                gql.prepare(scope, "a"*64, None, "none", {})
            bind.assert_not_called()

    def test_scope_and_output_are_checked_before_start(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(hook, "run") as run:
            args = ["hook", "--ce-source", tmp+"/ce", "--binary", tmp+"/binary", "--source-sha", "a"*40,
                    "--binary-sha256", "b"*64]
            scope = ["--graphql-scope", tmp+"/lock"]
            pin = ["--scope-receipt", "c"*64]
            pub = ["--publication"]
            for flags, out in [(pub+scope, "/out"), (scope+pin, "/out"), (pub+pin+scope, "/lock/report"),
                               (pub+scope+pin+["--browser-scope",tmp+"/other"], "/out"),
                               (pub+["--fault","wrong-graphql"], "/out")]:
                with patch("sys.argv", args+flags+["--out",tmp+out]), patch("sys.stderr"), self.assertRaises(SystemExit) as exc:
                    hook.main()
                self.assertEqual(exc.exception.code, 2)
            run.assert_not_called()
