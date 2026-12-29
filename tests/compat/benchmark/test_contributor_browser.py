"""R00 controls for a browser on the publication and callback timeline."""
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import contributor_browser as browser
import contributor_hook as hook
import journey_browser as ui
import ledger
import test_journey_scope as fixtures


class ContributorBrowser(unittest.TestCase):
    def setUp(self):
        self.report = fixtures.browser()["browser"]
        self.report["chromium"] = "125.0.0.0"
        self.result = hook.start("none", publication=True)
        self.result.update(graph_sha256="1"*64, commits=dict(merged="2"*40, topic="3"*40), browser=self.report)
        self.journey = SimpleNamespace(result=self.result, merged="2"*40, topic="3"*40, content=b"guide")
        self.report["checkpoints"] = [dict(phase=phase, graph_sha256="1"*64, merged="2"*40, topic="3"*40,
                                           content_sha256=ledger.digest(b"guide")) for phase in ui.SCHEDULE]

    def finish(self):
        return browser.validate(self.result, fixtures.LOCK)

    def test_all_roles_phases_and_decoy(self):
        self.finish()
        self.assertEqual(self.report["observed"], len(ui.selectors()))
        self.assertEqual(self.report["different"], [])
        self.assertEqual(self.report["component_votes"], 0)
        self.assertEqual(self.result["behavioral_passes"], 0)

    def test_wrong_merge_graph_or_content(self):
        for name in ("merged", "topic", "graph_sha256", "content_sha256"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                with patch.dict(self.report["checkpoints"][-1], {name: "c"*len(self.report["checkpoints"][-1][name])}):
                    self.finish()

    def test_changed_scope_or_missing_decoy(self):
        for change in (dict(control=None), dict(plan_sha256="f"*64), dict(scope_approved=True),
                       dict(component_votes=1), dict(chromium=""), dict(checkpoints=[])):
            with self.subTest(change=change), patch.dict(self.report, change), self.assertRaises(ValueError):
                self.finish()

    def test_access_change_cannot_relabel_a_revoked_read(self):
        row = self.report["steps"][-1]
        self.assertFalse(row["authorized"])
        with patch.dict(row, dict(authorized=True)), self.assertRaises(ValueError):
            self.finish()

    def test_changed_dom_reference_survives_good_http(self):
        row = self.report["steps"][0]
        row.update(dom_reference=False)
        row["differences"] = ui.differences(row)
        self.finish()
        self.assertEqual(self.report["different"], [row["selector"]])
        self.assertEqual(self.report["observed"], len(ui.selectors())-1)
        self.assertEqual(row["api"], 200)

    def test_cannot_hide_a_browser_difference(self):
        self.report["steps"][0]["dom_reference"] = False
        with self.assertRaises(ValueError):
            self.finish()

    def test_repeated_or_out_of_order_step(self):
        rows = self.report["steps"]
        for changed in (rows[::-1], rows + rows[:1], rows[:-1]):
            with patch.dict(self.report, steps=changed), self.assertRaises(ValueError):
                self.finish()

    def test_same_objects_reach_browser_before_sender_shutdown(self):
        order = []
        timeline = deepcopy(self.report["steps"])
        self.report.update(steps=[], checkpoints=[])

        def observe(phase, j, *args):
            self.assertIs(j, self.journey)
            order.append(("browser", phase))
            self.report["steps"].extend(r for r in timeline if r["selector"].startswith(phase+"."))

        def callback(phase, j, *args):
            self.assertIs(j, self.journey)
            order.append(("sender", phase))

        combined = browser.combine(observe, callback, self.result)
        for phase in ui.SCHEDULE:
            combined(phase, self.journey, None, None, None, None)
        self.finish()
        self.assertEqual(order, [(name, phase) for phase in ui.SCHEDULE for name in ("browser", "sender")])

    def test_incomplete_observer_cannot_advance_the_sender(self):
        self.report.update(steps=[], checkpoints=[])
        sender = Mock()
        combined = browser.combine(Mock(), sender, self.result)
        with self.assertRaises(ValueError):
            combined("merged", self.journey, None, None, None, None)
        sender.assert_not_called()

    def test_different_contribution_cannot_be_spliced_in(self):
        self.report.update(steps=[], checkpoints=[])
        self.journey.result = deepcopy(self.result)
        observe, sender = Mock(), Mock()
        with self.assertRaises(ValueError):
            browser.combine(observe, sender, self.result)("merged", self.journey, None, None, None, None)
        observe.assert_not_called()
        sender.assert_not_called()

    def test_untrusted_scope_never_starts_the_browser_binding(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(browser.browser, "bind") as bind:
            scope = Path(tmp)
            raw = ledger.encode(fixtures.LOCK)
            (scope / "scope.lock.json").write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "receipt mismatch"):
                browser.prepare(scope, "b"*64, None, {})
            bind.assert_not_called()
            digest = ledger.digest(raw)
            bind.return_value = dict(self.report, plan_sha256="6"*64)
            with self.assertRaisesRegex(ValueError, "different browser scope"):
                browser.prepare(scope, digest, None, {})
            target = {}
            bind.return_value = self.report
            self.assertEqual(browser.prepare(scope, digest, None, target), fixtures.LOCK)
            self.assertEqual(target["browser"]["scope_receipt"], digest)

    def test_browser_requires_a_publication_and_external_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = ["hook", "--ce-source", tmp+"/ce", "--binary", tmp+"/binary", "--source-sha", "a"*40,
                    "--binary-sha256", "b"*64]
            scope = ["--browser-scope", tmp+"/scope"]
            pin = ["--scope-receipt", "c"*64]
            pub = ["--publication"]
            for flags, out in [(pub+scope, "/out"), (pub+pin, "/out"), (scope+pin, "/out"),
                               (pub+pin+scope, "/scope/report")]:
                with self.subTest(flags=flags, out=out), patch("sys.argv", args+flags+["--out", tmp+out]), \
                        patch("sys.stderr") as error, self.assertRaises(SystemExit) as exc:
                    hook.main()
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("--browser-scope with --scope-receipt", error.write.call_args.args[0])
