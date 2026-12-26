"""Offline negative controls for the design QA evidence. No GitLab or browser required."""
from email.parser import BytesParser
from email.policy import default
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ce_design_qa as qa


class DesignChecks(unittest.TestCase):
    def test_only_the_pinned_example_with_one_live_start_and_clean_exit_counts(self):
        item = {"id": qa.EXAMPLE, "status": "passed", "full_description": "synthetic example"}
        totals = {"example_count": 1, "failure_count": 0, "pending_count": 0, "errors_outside_of_examples_count": 0}
        started = b"Starting test: synthetic example\n"

        def result(rows, summary=totals, console=started, code=0):
            return qa.verify_example(json.dumps({"examples": rows, "summary": summary}).encode(), console, code)

        self.assertEqual(result([item])["status"], "passed")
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

    def test_annotation_readback_must_belong_to_new_private_qa_project(self):
        project = {"path_with_namespace": "qa/private", "visibility": "private", "id": 4}
        item = {"id": "design-id", "filename": "banana_sample.gif", "notesCount": 1}
        for change, notes in (({}, 1), ({}, 0), ({}, True), ({"visibility": "public"}, 1),
                              ({"path_with_namespace": "other/project"}, 1)):
            with patch.object(qa, "request", side_effect=[[project | change], [{"id": 54}]]), \
                    patch.object(qa, "designs", return_value=[item | {"notesCount": notes}]) as read:
                args = ("base", "token", "query", {"id": 10, "path": "qa"})
                if not change and type(notes) is int and notes == 1:
                    qa.annotated(*args)
                    read.assert_called_once_with("base", "token", "query", {"id": 54})
                else:
                    with self.assertRaises(ValueError):
                        qa.annotated(*args)

    def test_api_png_cannot_satisfy_the_browser_gif_readback(self):
        project = {"path_with_namespace": "qa/private", "visibility": "private", "id": 4}
        item = {"id": "design-id", "filename": "testfile.png", "notesCount": 1}
        with patch.object(qa, "request", side_effect=[[project], [{"id": 54}]]), \
                patch.object(qa, "designs", return_value=[item]), self.assertRaises(ValueError):
            qa.annotated("base", "token", "query", {"id": 10, "path": "qa"})

    def test_uploads_and_rspec_cannot_substitute_for_each_other_or_postcondition(self):
        target = ("base", "owner-secret", "test", "password-secret", "private-secret")
        for items, status, fault in (((1, 2), "passed", None), ((1, 1), "passed", None),
                                     ((1, 2), "pending", None), ((1, 2), "failed", None),
                                     ((1, 2), "passed", ValueError("private-secret"))):
            with patch.object(qa, "replay", side_effect=items), patch("builtins.print") as output, \
                    patch.object(qa, "browser", return_value=({}, {"status": status})), \
                    patch.object(qa, "annotated", side_effect=fault):
                passed = qa.measure("forge", None, {"list": ""}, b"", target)
                self.assertEqual(passed, items == (1, 2) and status == "passed" and fault is None)
                self.assertNotIn("secret", output.call_args.args[0])

    def test_no_external_endpoints_inherited_dry_runs_or_untrusted_workflow(self):
        with patch.object(qa, "HTTPConnection") as client:
            for base in ("https://example.invalid", "http://127.0.0.1:8000@other", "http://127.0.0.1:1000/x"):
                with self.assertRaises(ValueError):
                    qa.request(base, "private", "/api/graphql")
            client.assert_not_called()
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
