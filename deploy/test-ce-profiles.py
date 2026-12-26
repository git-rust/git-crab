"""Offline negative controls for isolated profiles. No container, database or credentials."""
from contextlib import contextmanager
import json
import os
import unittest
from unittest.mock import patch

import ce_lab as lab
import ce_profiles as profiles


SUMMARY = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 200 filtered out\n"


def markers(name):
    return "".join(f"CE_CASE {key}\n" for key in profiles.CASES[name])


@contextmanager
def sandbox():
    cwd, mode = os.getcwd(), os.umask(0o077)
    try:
        with patch.dict(os.environ), patch.object(lab, "Lab") as relay, patch("builtins.print"):
            relay.return_value.__enter__.return_value.server_address = ("127.0.0.1", 9001)
            yield
    finally:
        os.chdir(cwd)
        os.umask(mode)


class Paired(unittest.TestCase):
    def test_require_exact_rust_summary_and_both_outcomes(self):
        complete = markers("rebase") + SUMMARY
        self.assertTrue(profiles.evidence("rebase", "ce", complete, 0)["passed"])
        for bad in (SUMMARY, complete + SUMMARY, complete.replace("1 passed", "0 passed"),
                    complete.replace("0 ignored", "1 ignored"), complete.replace("0 failed", "1 failed"),
                    complete.replace("CE_CASE rebase.conflict\n", ""), complete + markers("rebase")):
            self.assertFalse(profiles.evidence("rebase", "ce", bad, 0)["passed"])
        self.assertFalse(profiles.evidence("rebase", "ce", complete, 1)["passed"])

    def test_browser_and_api_have_separate_denominators(self):
        for side in ("ce", "forge"):
            self.assertTrue(profiles.evidence("dom", side, markers("dom"), 0)["passed"])
            self.assertFalse(profiles.evidence("dom", side, markers("summary"), 0)["passed"])
            denied = profiles.evidence("dom", side, markers("dom").replace("dom.revoked", "PRIVATE_TOKEN"), 0)
            self.assertFalse(denied["passed"])
            self.assertEqual(denied["failed_at"], "dom.revoked")
            self.assertNotIn("PRIVATE_TOKEN", json.dumps(denied))
        api = markers("summary")
        self.assertTrue(profiles.evidence("summary", "ce", api, 0)["passed"])
        self.assertFalse(profiles.evidence("summary", "forge", api, 0)["passed"])
        self.assertTrue(profiles.evidence("summary", "forge", api + "CE_CASE summary.activity\n", 0)["passed"])

    def test_candidate_receives_no_lab_credentials(self):
        private = {"PATH": "/bin", "DATABASE_URL": "secret", "QA_TOKEN": "secret", "FORGE_BIN": "secret",
                   "FORGE_TEST_CE_URL": "secret", "GITHUB_TOKEN": "secret"}
        self.assertEqual(profiles.environment(private, "forge"), {"PATH": "/bin"})
        with self.assertRaises(ValueError):
            profiles.environment(private, "other")

    def test_main_manual_only(self):
        with patch.object(profiles, "run", return_value="a" * 40), patch.dict(os.environ, {
                "GITHUB_SHA": "a" * 40, "GITHUB_REF": "refs/heads/topic", "GITHUB_EVENT_NAME": "workflow_dispatch"}), \
                patch.object(profiles, "disposable") as lab_context, sandbox():
            with self.assertRaises(ValueError):
                profiles.exercise("readme")
            os.environ.update(GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="pull_request")
            with self.assertRaises(ValueError):
                profiles.exercise("readme")
            lab_context.assert_not_called()

    def test_existing_project_is_never_touched(self):
        with sandbox(), patch.object(lab, "empty", return_value=False), patch.object(lab, "run") as call:
            with self.assertRaises(ValueError), lab.disposable():
                self.fail("unexpected setup")
            call.assert_not_called()

    def test_setup_failure_cleans_only_new_project(self):
        config = {"services": {"gitlab": {"image": lab.PIN, "volumes": [{"type": "volume"}],
                                         "environment": {"GITLAB_OMNIBUS_CONFIG": ""}}}}
        with sandbox(), patch.object(lab, "empty", return_value=True) as empty, \
                patch.object(lab, "run", return_value=json.dumps(config)) as call, \
                patch.object(lab, "setup", side_effect=ValueError("private")):
            with self.assertRaises(ValueError), lab.disposable():
                self.fail("unexpected setup")
            project = empty.call_args_list[0].args[0]
            self.assertRegex(project, r"^rollback-[a-f0-9]{24}$")
            self.assertEqual(empty.call_args_list[-1].args, (project,))
            self.assertEqual([cmd.args[cmd.args.index("-p") + 1] for cmd in call.call_args_list],
                             [project] * 3)
            self.assertIn("up", call.call_args_list[1].args)
            self.assertEqual(call.call_args_list[2].args[-4:], ("down", "-v", "--timeout", "30"))


if __name__ == "__main__":
    unittest.main()
