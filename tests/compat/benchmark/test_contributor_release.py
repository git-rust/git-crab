"""R00 controls for the owner release write and its independent tag and release views."""
from contextlib import chdir
import fcntl
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call

import contributor as c
import contributor_hook as hook
import contributor_publish as pub
import ledger

JSON = {"Content-Type": "application/json"}
MERGE, TOPIC, BASE = ("a"*40, "b"*40, "c"*40)
TAG_PATH = "/projects/3/repository/tags"
RELEASE_PATH = "/projects/3/releases"


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        routes = {"PUT "+pub.GENERIC, "POST "+pub.TAGS, "POST "+pub.RELEASES,
                  "GET "+pub.TAGS+"/:tag_name", "GET "+pub.RELEASES+"/:tag_name",
                  "POST "+pub.ENVIRONMENTS, "POST "+pub.DEPLOYMENTS}
        self.journey = c.Journey(c.start("none"), routes)
        self.journey.values["id"] = 3
        self.journey.merged, self.journey.topic, self.journey.base = MERGE, TOPIC, BASE
        self.journey.actors = {c.OWNER: 1, c.DEV: 9}
        self.journey.request = Mock()
        self.p = pub.Publication(self.journey, "fixture", b"new", b"old", "none")
        self.p.phase = "published"
        self.p.binary = Mock(return_value=(201, {}, None))
        self.p.asset = dict(name="Merged guide", url=self.p.links[pub.BINARY], link_type="package")
        self.tag = dict(name=pub.TAG, target=MERGE, release=None, commit=dict(id=MERGE, parent_ids=[BASE, TOPIC]))
        self.linked = dict(self.tag, release=dict(tag_name=pub.TAG, description=""))
        self.release = dict(tag_name=pub.TAG, name=pub.RELEASE_NAME, description="", author=dict(id=1),
                            commit=dict(id=MERGE, parent_ids=[BASE, TOPIC]),
                            assets=dict(links=[dict(self.p.asset, id=6)]))
        self.environment = dict(id=8, name=pub.ENVIRONMENT, state="available", tier="testing")
        self.deployment = dict(id=11, iid=2, ref=pub.TAG, sha=MERGE, status="success", deployable=None,
                               user=dict(id=1, username=c.NAMES[c.OWNER]), environment=dict(id=8, name=pub.ENVIRONMENT))

    def create_records(self, environment, deployment):
        self.journey.request.side_effect = [(201, JSON, row) for row in
                                            (self.tag, self.release, environment, deployment)]
        self.p.create()

    def test_environment_write_must_identify_the_active_test_target(self):
        for change in (dict(name="other"), dict(tier="production"), dict(state="stopped")):
            with self.subTest(change=change):
                self.journey.request.reset_mock()
                with self.assertRaisesRegex(c.Handoff, "environment_binding"):
                    self.create_records(self.environment | change, self.deployment)
                self.assertEqual(self.journey.request.call_count, 3)
                self.assertNotIn("environment_id", self.p.summary)

    def test_manual_deployment_write_is_bound_before_any_read(self):
        for change in (dict(ref="main"), dict(sha=TOPIC), dict(status="failed"), dict(deployable=dict(id=3)),
                       dict(user=dict(id=True, username=c.NAMES[c.OWNER])),
                       dict(user=dict(id=9, username=c.NAMES[c.DEV])),
                       dict(environment=dict(id=7, name=pub.ENVIRONMENT))):
            with self.subTest(change=change), self.assertRaisesRegex(c.Handoff, "deployment_binding"):
                self.create_records(self.environment, self.deployment | change)
            self.assertNotIn("deployment_id", self.p.summary)

    def test_manual_deployment_requires_a_positive_project_iid(self):
        for value in (None, 0, True, 2.0, "2"):
            with self.subTest(value=value), self.assertRaisesRegex(c.Handoff, "deployment_iid"):
                self.create_records(self.environment, dict(self.deployment, iid=value))
            self.assertNotIn("binding", self.p.summary["steps"][-1])

    def test_valid_metadata_writes_bind_both_ids_and_project_iid(self):
        self.create_records(self.environment, self.deployment)
        self.assertEqual(self.p.summary["deployment_iid"], 2)
        self.assertEqual(self.p.summary["deployment_id"], 11)
        self.assertEqual(self.p.summary["environment_id"], 8)
        for row in self.p.summary["steps"][-2:]:
            self.assertIs(row["binding"], True)
        self.assertNotIn(c.NAMES[c.OWNER].encode(), ledger.encode(self.p.summary))

    def conflict(self, response, tag, release):
        self.journey.request.side_effect = [(201, JSON, self.tag), response, tag, release]
        with self.assertRaises(c.Handoff) as fault:
            self.p.create()
        self.assertEqual((fault.exception.owner, fault.exception.step), ("W09", "release_status"))
        self.assertEqual(self.journey.request.call_args_list, [
            call(c.OWNER, "POST", TAG_PATH, dict(tag_name=pub.TAG, ref=MERGE)),
            call(c.OWNER, "POST", RELEASE_PATH, dict(tag_name=pub.TAG, name=pub.RELEASE_NAME,
                                                    assets=dict(links=[self.p.asset]))),
            call(c.OWNER, "GET", TAG_PATH+"/"+pub.TAG, None),
            call(c.OWNER, "GET", RELEASE_PATH+"/"+pub.TAG, None),
        ])
        self.assertEqual(self.p.summary["verified"], [])
        self.assertNotIn("link_id", self.p.summary)
        self.assertIs(self.p.summary["steps"][2]["binding"], True)
        return [(r["status"], r.get("state")) for r in self.p.summary["steps"][3:]]

    def test_conflict_after_valid_tag_never_retries(self):
        rows = self.conflict((409, JSON, dict(message="Repository is busy; retry")), (200, JSON, self.tag),
                             (404, JSON, dict(message="Not found")))
        self.assertEqual(rows, [(409, None), (200, "tag_without_release"), (404, "not_found")])
        self.assertEqual(self.p.summary["release_conflict"], "repository_busy")

    def test_duplicate_with_both_views_still_fails(self):
        rows = self.conflict((409, JSON, dict(message="Release already exists")), (200, JSON, self.linked),
                             (200, JSON, self.release))
        self.assertEqual(rows, [(409, None), (200, "bound"), (200, "bound")])
        self.assertEqual(self.p.summary["release_conflict"], "duplicate_release")

    def test_transaction_error_does_not_prove_a_changed_tag(self):
        rows = self.conflict((409, JSON, dict(message="Tag changed during release creation")),
                             (200, JSON, self.tag), (200, JSON, dict(self.release, author=dict(id=9))))
        self.assertEqual(rows, [(409, None), (200, "tag_without_release"), (200, "mismatch")])
        self.assertEqual(self.p.summary["release_conflict"], "ref_transaction")

    def test_unknown_response_and_failed_diagnostic_keep_original_failure_private(self):
        rows = self.conflict((409, JSON, dict(message="Release already exists", extra="untrusted")),
                             TimeoutError("untrusted"), (404, JSON, dict(message="untrusted")))
        self.assertEqual(rows, [(409, None), (None, "unavailable"), (404, "unexpected_response")])
        self.assertEqual(self.p.summary["release_conflict"], "unclassified")
        self.assertNotIn(b"untrusted", ledger.encode(self.journey.result))

    def test_wrong_content_type_and_wrong_tag_are_not_positive_evidence(self):
        rows = self.conflict((409, {}, dict(message="Repository is busy; retry")),
                             (200, JSON, dict(self.tag, target=TOPIC)), (200, {}, self.release))
        self.assertEqual(rows, [(409, None), (200, "mismatch"), (200, "unexpected_response")])
        self.assertEqual(self.p.summary["release_conflict"], "unclassified")

    def test_other_failures_do_not_trigger_conflict_reads(self):
        self.journey.request.side_effect = [(201, JSON, self.tag), (500, JSON, {})]
        with self.assertRaisesRegex(c.Handoff, "release_status"):
            self.p.create()
        self.assertEqual(self.journey.request.call_count, 2)
        self.assertNotIn("release_conflict", self.p.summary)

    def test_invalid_tag_write_stops_before_release(self):
        for tag in (dict(self.tag, target=TOPIC), self.linked, {k: v for k, v in self.tag.items() if k != "release"}):
            with self.subTest(tag=tag):
                self.journey.request.reset_mock()
                self.journey.request.return_value = (201, JSON, tag)
                with self.assertRaisesRegex(c.Handoff, "tag_binding"):
                    self.p.create()
                self.journey.request.assert_called_once()

    def test_bad_release_creation_stops_before_deployment(self):
        for update in (dict(author=dict(id=True)), dict(author=dict(id=9)), dict(tag_name="other"),
                       dict(commit=dict(id=MERGE, parent_ids=[TOPIC, BASE])), dict(assets=dict(links=[]))):
            self.journey.request.side_effect = [(201, JSON, self.tag), (201, JSON, dict(self.release, **update))]
            with self.assertRaisesRegex(c.Handoff, "release_binding"):
                self.p.create()
            self.assertNotIn("link_id", self.p.summary)

    def test_tag_target_and_backlink_are_independent_of_commit_id(self):
        for phase in pub.PHASES:
            self.p.phase = phase
            for tag in (self.tag, dict(self.linked, target=TOPIC),
                        dict(self.linked, release=dict(tag_name="other", description=""))):
                self.journey.request.return_value = (200, JSON, tag)
                with self.assertRaisesRegex(c.Handoff, "tag_detail_binding"):
                    self.p.verify_release()

    def test_created_link_id_is_required_on_first_read(self):
        self.journey.request.return_value = (201, JSON, self.release)
        self.p.call("release", "POST", pub.RELEASES)
        self.release["assets"]["links"][0]["id"] = 7
        self.journey.request.side_effect = [(200, JSON, self.linked), (200, JSON, self.release)]
        with self.assertRaisesRegex(c.Handoff, "link_id"):
            self.p.verify_release()
        self.assertEqual(self.p.summary["link_id"], 6)

    def test_busy_control_requires_publication(self):
        with self.assertRaises(ValueError):
            hook.start("busy-release")
        trace = hook.start("busy-release", publication=True)
        self.assertEqual(hook.Observer(trace["hooks"], None, None).publisher.fault, "busy-release")

    def test_control_holds_lock_only_during_the_single_post(self):
        def respond(actor, method, path, body):
            fd = os.open(repo, os.O_DIRECTORY | os.O_RDONLY)
            try:
                if method == "POST":
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    return 409, JSON, dict(message="Repository is busy; retry")
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return (200, JSON, self.tag) if path.startswith(TAG_PATH) else (404, JSON, dict(message="Not found"))
            finally:
                os.close(fd)

        with tempfile.TemporaryDirectory(prefix="r00h-") as raw, chdir(raw):
            self.p.root = Path.cwd()
            repo = self.p.root/"repos"/"00000000-0000-0000-0000-000000000003.git"
            repo.mkdir(parents=True)
            (repo.parent/".metadata").touch()
            self.p.summary["fault"] = "busy-release"
            self.journey.request.side_effect = respond
            with self.assertRaisesRegex(c.Handoff, "release_status"):
                self.p.call("release", "POST", pub.RELEASES)
            self.assertEqual([row["status"] for row in self.p.summary["steps"]], [409, 200, 404])

    def test_lock_control_rejects_ambiguous_or_redirected_repositories(self):
        with tempfile.TemporaryDirectory(prefix="r00h-") as raw, chdir(raw):
            root = Path.cwd()
            parent = root/"repos"
            parent.mkdir()
            first = parent/("a"*36+".git")
            first.symlink_to(root, target_is_directory=True)
            with self.assertRaises(OSError), pub.hold_repository(root):
                self.fail("followed a symlink")
            (parent/("b"*36+".git")).mkdir()
            with self.assertRaises(ValueError), pub.hold_repository(root):
                self.fail("selected a repository")


if __name__ == "__main__":
    unittest.main()
