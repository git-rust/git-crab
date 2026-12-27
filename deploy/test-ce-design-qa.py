"""Offline negative controls for the design QA evidence. No GitLab or browser required."""
from email.parser import BytesParser
from email.policy import default
from itertools import product
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

import ce_design_qa as qa

BROWSER = {"QA_BROWSER": "firefox", "SE_GECKODRIVER": "/fixture/geckodriver"}
LOCAL = "http://127.0.0.1:18765"
SANDBOX = {"id": 10, "path": "design-qa-fixture", "visibility": "public"}
PROJECT = {"id": 4, "path_with_namespace": "design-qa-fixture/design-management-01abcdef/project",
           "visibility": "public"}


class DesignChecks(unittest.TestCase):
    def test_only_the_pinned_example_with_one_live_start_and_clean_exit_counts(self):
        item = {"id": qa.EXAMPLE, "status": "passed", "full_description": "synthetic example"}
        totals = {"example_count": 1, "failure_count": 0, "pending_count": 0, "errors_outside_of_examples_count": 0}
        started = b"Starting test: synthetic example\n"

        def result(rows, summary=totals, console=started, code=0):
            return qa.verify_example(json.dumps({"examples": rows, "summary": summary}).encode(), console, code)

        passed = result([item])
        self.assertEqual(passed["status"], "passed")
        for rows in ([], [item, item], [item | {"id": "wrong"}], [item | {"status": "pending"}]):
            with self.assertRaises(ValueError):
                result(rows)
        for kwargs in ({"console": b""}, {"console": started * 2}, {"code": 1},
                       {"summary": totals | {"errors_outside_of_examples_count": 1}},
                       {"summary": totals | {"example_count": True}}):
            with self.assertRaises(ValueError):
                result([item], **kwargs)
        skipped = result([item | {"status": "pending"}], totals | {"pending_count": 1}, b"")
        self.assertEqual((skipped["status"], skipped["started"]), ("pending", 0))
        for row in (passed, skipped):
            self.assertFalse({"failure_step", "failure_kind"} & row.keys())

    def failed_example(self, exception, primary=b""):
        item = {"id": qa.EXAMPLE, "status": "failed", "full_description": "synthetic example",
                "exception": exception}
        totals = {"example_count": 1, "failure_count": 1, "pending_count": 0, "errors_outside_of_examples_count": 0}
        raw = json.dumps({"examples": [item], "summary": totals}).encode()
        return qa.verify_example(raw, b"Starting test: synthetic example\n", 1, primary)

    def test_multiple_failures_use_the_original_exception_only_for_the_same_failed_example(self):
        wrapper = {"class": "RSpec::Core::MultipleExceptionError", "backtrace": []}
        primary = {"id": qa.EXAMPLE, "class": "Selenium::WebDriver::Error::SessionNotCreatedError",
                   "backtrace": ["private.rb:99", f"{qa.SPEC}:18"], "message": "private",
                   "multiple": True, "has_frames": True}
        raw = json.dumps(primary).encode()
        row = self.failed_example(wrapper, raw)
        self.assertEqual((row["failure_step"], row["failure_kind"]), ("sign-in", "browser-session"))
        self.assertEqual((row["status"], row["failure_count"]), ("failed", 1))
        self.assertEqual((row["failure_source"], row["failure_frame"]), ("primary", "spec"))
        self.assertNotIn("private", json.dumps(row))
        self.assertNotIn(qa.SPEC, json.dumps(row))
        for invalid in (b"", b"invalid", b"[]", raw + raw, json.dumps(primary | {"id": "other"}).encode(),
                        json.dumps(primary | {"class": []}).encode()):
            row = self.failed_example(wrapper, invalid)
            self.assertEqual((row["failure_step"], row["failure_kind"]), ("unknown", "multiple-errors"))
        row = self.failed_example({"class": "Capybara::ElementNotFound", "backtrace": [f"{qa.SPEC}:25"]}, raw)
        self.assertEqual((row["failure_step"], row["failure_kind"]), ("upload", "missing-element"))

    def test_single_failure_observer_recovers_pinned_frame_when_stock_filters_it(self):
        stock = {"class": "Capybara::ElementNotFound", "backtrace": []}
        observer = {"id": qa.EXAMPLE, "class": stock["class"], "multiple": False, "has_frames": True,
                    "backtrace": [f"{qa.SPEC}:25"], "message": "private"}
        for change, source, frame, step in (
            ({}, "single", "spec", "upload"),
            ({"backtrace": []}, "single", "other", "unknown"),
            ({"backtrace": [], "has_frames": False}, "single", "empty", "unknown"),
            ({"backtrace": ["./qa/specs/spec_helper.rb:106"]}, "single", "hook", "unknown"),
            ({"id": "private"}, "stock", "empty", "unknown"),
            ({"multiple": 0}, "stock", "empty", "unknown"),
            ({"has_frames": 1}, "stock", "empty", "unknown"),
            ({"multiple": True}, "stock", "empty", "unknown"),
            ({"class": "private"}, "stock", "empty", "unknown"),
        ):
            row = self.failed_example(stock, json.dumps(observer | change).encode())
            self.assertEqual((row["failure_source"], row["failure_frame"], row["failure_step"]),
                             (source, frame, step))
            self.assertEqual((row["status"], row["failure_kind"]), ("failed", "missing-element"))
            self.assertNotIn("private", json.dumps(row))

    def test_only_known_pinned_hook_locations_are_reported(self):
        for line, step in ((83, "user-setup"), (112, "request-check"), (113, "page-check"),
                           (158, "user-reset"), (163, "browser-reset"), (999, "unknown")):
            row = self.failed_example({"class": "private", "backtrace": [
                f"./qa/specs/spec_helper.rb:{line}:in 'private'"]})
            self.assertEqual((row["failure_step"], row["failure_kind"]), (step, "unknown"))
            self.assertNotIn("private", json.dumps(row))

    def test_failure_uses_innermost_pinned_frame_and_only_fixed_categories(self):
        for line, step in ((7, "image-fixture"), (11, "issue-setup"), (13, "group-or-project-setup"),
                           (18, "sign-in"), (22, "visit-issue"), (24, "load-work-item"),
                           (25, "upload"), (26, "open-design"),
                           (27, "add-annotation"), (29, "check-annotation")):
            exception = {"class": "QA::Resource::Errors::ResourceFabricationFailedError",
                         "message": "private-secret", "backtrace": [
                             "/private/secret.rb:42", f"{qa.SPEC}:{line}:in 'private-secret'", f"{qa.SPEC}:22"]}
            row = self.failed_example(exception)
            self.assertEqual((row["failure_step"], row["failure_kind"]), (step, "resource-creation"))
            self.assertNotIn("secret", json.dumps(row))
            self.assertNotIn(qa.SPEC, json.dumps(row))
            self.assertNotIn(exception["class"], json.dumps(row))

    def test_known_failure_step_and_kind_are_independent(self):
        row = self.failed_example({"class": "QA::Runtime::User::InvalidCredentialsError"})
        self.assertEqual((row["failure_step"], row["failure_kind"]), ("unknown", "authentication"))
        row = self.failed_example({"class": "secret", "backtrace": [f"{qa.SPEC}:29"]})
        self.assertEqual((row["failure_step"], row["failure_kind"]), ("check-annotation", "unknown"))
        self.assertNotIn("secret", json.dumps(row))

    @patch.object(qa, "browser_readback")
    def test_failure_diagnostics_do_not_copy_untrusted_exception_data_or_change_result(self, readback):
        exceptions = (None, ["secret"], {"class": [], "backtrace": {}},
                      {"class": "Capybara::ElementNotFound-secret", "message": f"{qa.SPEC}:18",
                       "backtrace": [None, f"/secret/{qa.SPEC}:13", f"{qa.SPEC}:18x"]},
                      {"class": "secret", "backtrace": [f"{qa.SPEC}:999", f"{qa.SPEC}:22"]})
        for exception, outcome in product(exceptions, ("gif-with-notes", OSError("secret"))):
            readback.side_effect = [outcome]
            row = self.failed_example(exception)
            original = row.copy()
            self.assertEqual((row["failure_step"], row["failure_kind"]), ("unknown", "unknown"))
            with patch.object(qa, "replay", side_effect=[1, 2]), patch("builtins.print") as output, \
                    patch.object(qa, "browser", return_value=({}, row)), patch.object(qa, "annotated") as annotated:
                self.assertFalse(qa.measure("forge", None, {"list": ""}, b"", (LOCAL, "x", "x", "x", "x"), BROWSER))
                annotated.assert_not_called()
                public = output.call_args.args[0]
                self.assertNotIn("secret", public)
                self.assertNotIn(qa.SPEC, public)
                result = json.loads(public)
                self.assertEqual(result["qa"], original)
                self.assertEqual(result["qa"]["status"], "failed")
                self.assertEqual(result["failed_qa_readback"], outcome if isinstance(outcome, str) else "unavailable")
                self.assertFalse(result["annotated"])
                readback.assert_called_with(LOCAL, "x", "", {})

    def test_exact_wire_parts_and_byte_identity(self):
        png = b"\x89PNG\r\n\x1a\n\x00\xff"
        body, kind = qa.multipart("query", {"path_with_namespace": "a/p"}, {"iid": 4}, png)
        form = BytesParser(policy=default).parsebytes(f"Content-Type: {kind}\r\n\r\n".encode() + body)
        parts = list(form.iter_parts())
        self.assertEqual([p.get_param("name", header="content-disposition") for p in parts],
                         ["operations", "map", "0"])
        self.assertEqual(json.loads(parts[0].get_payload()), {
            "query": "query", "variables": {"projectPath": "a/p", "iid": "4", "files": [None]}})
        self.assertEqual(json.loads(parts[1].get_payload()), {"0": ["variables.files.0"]})
        self.assertEqual((parts[2].get_filename(), parts[2].get_content_type(), parts[2].get_payload(decode=True)),
                         ("testfile.png", "image/png", png))

    def test_initial_empty_and_two_independent_reads_of_the_uploaded_design(self):
        item = {"id": "design-id", "filename": "testfile.png"}
        mutation = {"designManagementUpload": {"errors": [], "skippedDesigns": [], "designs": [item]}}
        project = {"path": "design-fixture", "id": 5, "visibility": "private", "path_with_namespace": "a/p"}
        with patch.object(qa.secrets, "token_hex", return_value="fixture"), patch.object(qa.time, "sleep") as sleep:
            for rows in (([], [item], [item]), ([item], [], []), ([], [], [item]), ([], [item], []),
                         ([], [item], [item | {"id": "other"}]),
                         ([], [item], [item | {"filename": "banana_sample.gif"}])):
                with patch.object(qa, "request", side_effect=[project, {"iid": 2}, mutation]), \
                        patch.object(qa, "designs", side_effect=rows):
                    args = ("base", "token", {"list": "query", "upload": "mutation"}, b"fixture")
                    if rows == ([], [item], [item]):
                        self.assertEqual(qa.replay(*args), 5)
                        sleep.assert_called_once_with(1)
                    else:
                        with self.assertRaises(ValueError):
                            qa.replay(*args)

    def test_png_project_stays_private(self):
        with patch.object(qa.secrets, "token_hex", return_value="fixture"), \
                patch.object(qa, "request", return_value={"path": "design-fixture", "id": 5, "visibility": "public"}) as post:
            with self.assertRaises(ValueError):
                qa.replay(LOCAL, "token", {}, b"fixture")
            post.assert_called_once()
            self.assertEqual(post.call_args.args[3]["visibility"], "private")

    def test_browser_sandbox_accepts_the_pinned_public_subgroup(self):
        with tempfile.TemporaryDirectory() as work, patch.object(qa.secrets, "token_hex", return_value="fixture"), \
                patch.object(qa.subprocess, "run"), patch.object(qa.subprocess, "Popen") as start, \
                patch.object(qa, "request", return_value=SANDBOX) as post, patch.object(qa, "verify_example") as verify:
            root = Path(work)
            (root / "rspec.json").write_bytes(b"{}")
            (root / "primary.json").write_bytes(b"private")
            start.return_value.__enter__.return_value.communicate.return_value = (b"", None)
            group, _ = qa.browser(root, root, LOCAL, "user", "password", "token", BROWSER)
            self.assertEqual(group, SANDBOX)
            post.assert_called_once_with(LOCAL, "token", "/api/v4/groups", {
                "name": SANDBOX["path"], "path": SANDBOX["path"], "visibility": "public"}, created=True)
            self.assertEqual(start.call_args.kwargs["env"]["GITLAB_SANDBOX_NAME"], SANDBOX["path"])
            self.assertNotIn("QA_GROUP_VISIBILITY", start.call_args.kwargs["env"])
            self.assertEqual(start.call_args.kwargs["env"]["QA_BROWSER"], "firefox")
            self.assertEqual(start.call_args.kwargs["env"]["SE_GECKODRIVER"], "/fixture/geckodriver")
            self.assertNotIn("SE_CHROMEDRIVER", start.call_args.kwargs["env"])
            self.assertEqual(start.call_args.args[0][-7:], ["--require", qa.ROOT / "deploy/ce_design_failures.rb",
                             "--format", "GitCrabDesignFailures", "--out", root / "primary.json", qa.EXAMPLE])
            self.assertEqual(verify.call_args.args[0], b"{}")
            self.assertEqual(verify.call_args.args[-1], b"private")
            for change in ({"visibility": "private"}, {"path": "other"}):
                post.return_value = SANDBOX | change
                with self.assertRaises(ValueError):
                    qa.browser(root, root, LOCAL, "user", "password", "token", BROWSER)
            start.assert_called_once()

    def test_annotation_readback_must_belong_to_pinned_subgroup_in_new_sandbox(self):
        item = {"id": "design-id", "filename": "banana_sample.gif", "notesCount": 1}
        for change, notes in (({}, 1), ({}, 0), ({}, True), ({"visibility": "private"}, 1),
                              ({"path_with_namespace": "other/design-management-01abcdef/project"}, 1),
                              ({"path_with_namespace": "design-qa-fixture/other/project"}, 1),
                              ({"path_with_namespace": "design-qa-fixture/project"}, 1)):
            with patch.object(qa, "request", side_effect=[[PROJECT | change], [{"id": 54}]]), \
                    patch.object(qa, "designs", return_value=[item | {"notesCount": notes}]) as read:
                args = ("base", "token", "query", SANDBOX)
                if not change and type(notes) is int and notes == 1:
                    qa.annotated(*args)
                    read.assert_called_once_with("base", "token", "query", {"id": 54})
                else:
                    with self.assertRaises(ValueError):
                        qa.annotated(*args)

    def test_failed_example_readback_classifies_only_the_expected_gif(self):
        item = {"id": "design-id", "filename": "banana_sample.gif", "notesCount": 1}
        for projects, issues, designs, expected in (
            ([], [], [], "no-project"),
            ([PROJECT], [], [], "no-issue"),
            ([PROJECT], [{"id": 54}], [], "no-design"),
            ([PROJECT], [{"id": 54}], [item | {"notesCount": 0}], "gif-no-notes"),
            ([PROJECT], [{"id": 54}], [item], "gif-with-notes"),
            ([PROJECT, PROJECT], [{"id": 54}], [item], None),
            ([PROJECT], [{"id": 54}], [item | {"notesCount": -1}], None),
            ([PROJECT], [{"id": 54}], [item | {"filename": "testfile.png"}], None),
        ):
            with self.subTest(expected=expected), patch.object(qa, "request", side_effect=[projects, issues]), \
                    patch.object(qa, "designs", return_value=designs) as read:
                if expected:
                    self.assertEqual(qa.browser_readback(LOCAL, "token", "query", SANDBOX), expected)
                else:
                    with self.assertRaises(ValueError):
                        qa.browser_readback(LOCAL, "token", "query", SANDBOX)
                if not projects or not issues:
                    read.assert_not_called()

    def test_readback_only_queries_the_fresh_group_project_and_work_item(self):
        item = {"id": "design-id", "filename": "banana_sample.gif", "notesCount": 1}
        result = {"workItem": {"features": {"designs": {"designCollection": {"designs": {"nodes": [item]}}}}}}
        with patch.object(qa, "request", side_effect=[[PROJECT], [{"id": 54}], result]) as request:
            self.assertEqual(qa.browser_readback(LOCAL, "token", "query", SANDBOX), "gif-with-notes")
            self.assertEqual(request.call_args_list, [
                call(LOCAL, "token", "/api/v4/groups/10/projects?include_subgroups=true"),
                call(LOCAL, "token", "/api/v4/projects/4/issues"),
                call(LOCAL, "token", "/api/graphql", {"query": "query", "variables": {"id": "gid://gitlab/WorkItem/54"}}),
            ])

    def test_api_png_cannot_satisfy_the_browser_gif_readback(self):
        item = {"id": "design-id", "filename": "testfile.png", "notesCount": 1}
        with patch.object(qa, "request", side_effect=[[PROJECT], [{"id": 54}]]), \
                patch.object(qa, "designs", return_value=[item]), self.assertRaises(ValueError):
            qa.annotated("base", "token", "query", SANDBOX)

    def test_uploads_and_rspec_cannot_substitute_for_each_other_or_postcondition(self):
        target = (LOCAL, "owner-secret", "test", "password-secret", "private-secret")
        for items, status, fault in (((1, 2), "passed", None), ((1, 1), "passed", None),
                                     ((1, 2), "pending", None), ((1, 2), "failed", None),
                                     ((1, 2), "passed", ValueError("private-secret"))):
            with patch.object(qa, "replay", side_effect=items), patch("builtins.print") as output, \
                    patch.object(qa, "browser", return_value=({}, {"status": status})), \
                    patch.object(qa, "annotated", side_effect=fault):
                passed = qa.measure("forge", None, {"list": ""}, b"", target, BROWSER)
                self.assertEqual(json.loads(output.call_args.args[0])["browser"], "firefox")
                self.assertEqual(passed, items == (1, 2) and status == "passed" and fault is None)
                self.assertNotIn("secret", output.call_args.args[0])

    def test_reject_non_local_targets_before_any_resources_or_browser(self):
        with patch.object(qa, "HTTPConnection") as client, patch.object(qa, "replay") as replay, \
                patch.object(qa.subprocess, "run") as run, patch.object(qa.subprocess, "Popen") as start:
            for base in ("https://example.invalid", "http://example.invalid:80", "http://0.0.0.0:8080",
                         "http://127.0.0.1:8000@other", LOCAL + "/x", LOCAL + "?x", LOCAL + "#x",
                         "http://127.0.0.1:0", "http://127.0.0.1:70000", "http://127.0.0.1"):
                with self.assertRaises(ValueError):
                    qa.request(base, "private", "/api/graphql")
                with self.assertRaises(ValueError):
                    qa.measure("ce", None, {}, b"", (base, "owner", "user", "password", "token"), BROWSER)
                with self.assertRaises(ValueError):
                    qa.browser(None, None, base, "user", "password", "token", BROWSER)
            client.assert_not_called()
            replay.assert_not_called()
            run.assert_not_called()
            start.assert_not_called()

    def test_no_inherited_dry_runs_or_untrusted_workflow(self):
        with patch.dict(os.environ, {"GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
                                     "GITHUB_SHA": "a" * 40, "QA_RSPEC_DRY_RUN": "true", "SPEC_OPTS": "--dry-run",
                                     "GITLAB_PASSWORD": "private", "RUBYOPT": "-rprivate", "QA_TOKEN": "private"}), \
                patch.object(qa, "git", side_effect=lambda _, op, *_args: "a" * 40 if op == "rev-parse" else ""):
            with tempfile.TemporaryDirectory() as work:
                child = qa.environment(Path(work))
                self.assertFalse({"QA_RSPEC_DRY_RUN", "SPEC_OPTS", "GITLAB_PASSWORD", "QA_TOKEN", "RUBYOPT"} & child.keys())
            self.assertEqual(qa.trusted_revision(), "a" * 40)
            for change in ({"GITHUB_EVENT_NAME": "pull_request"}, {"GITHUB_REF": "refs/heads/other"},
                           {"GITHUB_SHA": "b" * 40}):
                with patch.dict(os.environ, change), self.assertRaises(ValueError):
                    qa.trusted_revision()


if __name__ == "__main__":
    unittest.main()
