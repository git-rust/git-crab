"""Private synthetic CI artifact retention controls for R00."""
from copy import deepcopy
from types import SimpleNamespace
import unittest

import clients_git as t05
import contributor as c
import contributor_artifacts as lifecycle
import contributor_ci as ci
import contributor_publish as publish
import ledger
import runner_data as data


class Artifacts(unittest.TestCase):
    def setUp(self):
        self.payload = b"reviewed file"
        self.topic = "b"*40
        self.job = SimpleNamespace(pid=42, job=7, pipeline=8, topic=self.topic, artifact=self.payload, owner_id=12)
        self.archive = data.archive(self.payload)
        self.file = dict(filename="artifacts.zip", size=len(self.archive))
        self.zip = dict(**self.file, file_type="archive", file_format="zip")
        self.log = dict(file_type="trace", file_format="raw", filename="job.log", size=len(ci.TRACE))
        self.stored = dict(id=7, name="receipt", status="success", pipeline=dict(id=8, sha=self.topic),
                           created_at="2026-01-01T00:00:00Z",
                           artifacts=[self.zip, self.log], artifacts_file=self.file, artifacts_expire_at=None)
        self.gone = dict(self.stored, artifacts=[self.log])
        del self.gone["artifacts_file"]
        self.origin = "http://127.0.0.1:12345"
        self.link = dict(id=4, url=self.origin+"/api/v4"+publish.upload_path(42, publish.BINARY), link_type="package")
        self.merge = "d"*40
        self.publication = dict(sha256=ledger.digest(self.payload), link_id=4, environment_id=5,
                                deployment_id=6, deployment_iid=2, merge_sha=self.merge)
        last = dict(id=6, iid=2, ref=publish.TAG, sha=self.merge, status="success", deployable=None,
                    user=dict(id=12, username=c.NAMES[c.OWNER]))
        environment = dict(id=5, name=publish.ENVIRONMENT)
        self.records = {
            "repository/tags/r00": dict(name=publish.TAG, commit=dict(id=self.merge)),
            "releases/r00": dict(name=publish.RELEASE_NAME, tag_name=publish.TAG, commit=dict(id=self.merge),
                                 author=dict(id=12),
                                 assets=dict(links=[dict(self.link)])),
            "environments/5": dict(**environment, tier="testing", state="available", last_deployment=dict(last)),
            "deployments/6": dict(**last, environment=environment),
        }
        self.report = dict(steps=[], checked=[], control="none")
        self.client = lifecycle.Probe(self.report)
        self.routes = set(lifecycle.ROUTES.values())

    def send(self, role, method, path, body, headers):
        self.assertIsNone(body)
        self.assertEqual(headers, {})
        if method == "DELETE":
            return {"owner": 204, "anonymous": 401, "developer": 404 if self.removed else 403}[role], {}, b""
        if path.endswith("/keep"):
            return (404, {}, b"") if self.removed else (200, {}, ledger.encode(self.stored))
        if path.endswith("/jobs/7"):
            item = self.gone if self.deleted else self.stored
            if len(self.report["steps"]) == 0:
                item = dict(item, artifacts_expire_at="2027-01-01T00:00:00Z")
            return 200, {}, ledger.encode(item)
        if path.endswith("/trace"):
            return 200, {}, ci.TRACE
        detail = path.removeprefix("/api/v4/projects/42/")
        if detail in self.records:
            return 200, {}, ledger.encode(self.records[detail])
        if path.endswith("/releases/r00/assets/links/4"):
            return 200, {}, ledger.encode(self.link)
        if path.endswith("/guide.bin"):
            return 200, {}, self.payload
        if path.endswith("/baseline.txt"):
            return 200, {}, t05.git_ops.MAIN
        if path.endswith(("/artifacts", "/tree", "/receipt.txt")):
            return (404, {}, b"") if self.deleted else (200, {}, self.archive)
        raise AssertionError("unexpected request")

    def phases(self):
        def exchange(role, method, path, body, headers):
            if method == "DELETE" and role == c.OWNER:
                self.deleted = True
            return self.send(role, method, path, body, headers)

        self.deleted = False
        for phase in lifecycle.PHASES:
            self.removed = phase != "member"
            self.client.observe(phase, self.job, self.publication, self.routes, self.origin, exchange)

    def test_exact_delivery_survives_two_deletes(self):
        self.phases()
        lifecycle.complete(self.report, self.publication)
        self.assertEqual(self.report["checked"], list(lifecycle.PHASES))
        self.assertEqual(sum(r["status"] == 204 for r in self.report["steps"]), 2)
        self.assertNotIn(t05.git_ops.MAIN, ledger.encode(self.report))
        self.assertNotIn(self.origin.encode(), ledger.encode(self.report))

    def test_deletion_must_clear_the_archive_and_leave_the_trace(self):
        for changed in (dict(artifacts_file=self.file), dict(artifacts=[]),
                        dict(artifacts=[self.zip, self.log]), dict(artifacts=[dict(self.log, size=1)]),
                        dict(artifacts=[self.log, self.log])):
            with self.subTest(changed=changed), self.assertRaises(c.Handoff):
                lifecycle.job_state(self.job, self.gone | changed, "deleted")

    def test_identity_is_pinned_before_and_after_deletion(self):
        for phase, item in (("kept", self.stored), ("deleted", self.gone)):
            for change in (dict(id=8), dict(pipeline=dict(id=8, sha="a"*40)), dict(status="failed"),
                           dict(artifacts_expire_at="2026-01-01T00:00:00Z")):
                with self.subTest(phase=phase, changed=change), self.assertRaises(c.Handoff):
                    lifecycle.job_state(self.job, item | change, phase)

    def test_cannot_claim_a_keep_without_an_initial_expiry(self):
        for stamp in (None, "", 42, "not a date", "2027-01-01", "2026-01-01T00:00:00Z", "2025-12-31T23:59:59Z"):
            with self.subTest(stamp=stamp), self.assertRaises(c.Handoff):
                lifecycle.job_state(self.job, dict(self.stored, artifacts_expire_at=stamp), "expiring")

    def test_kept_archive_must_still_have_correct_size_and_filename(self):
        for change in (dict(artifacts=[self.log]), dict(artifacts_file=dict(self.file, size=1)),
                       dict(artifacts=[dict(self.zip, filename="other.zip"), self.log])):
            with self.subTest(change=change), self.assertRaises(c.Handoff):
                lifecycle.job_state(self.job, self.stored | change, "kept")

    def test_each_record_is_required_in_order(self):
        self.phases()
        for i in range(len(self.report["steps"])):
            for field, value in (("status", 202), ("role", "other"), ("route", ""), ("selector", "other")):
                altered = deepcopy(self.report)
                altered["steps"][i][field] = value
                with self.assertRaises(c.Handoff):
                    lifecycle.complete(altered, self.publication)
        self.report["checked"].pop()
        with self.assertRaises(c.Handoff):
            lifecycle.complete(self.report, self.publication)

    def test_archive_body_on_a_not_found_response_does_not_count_as_deletion(self):
        original = self.send

        def leak(role, method, path, body, headers):
            status, received, raw = original(role, method, path, body, headers)
            return status, received, self.archive if path.endswith("/artifacts") and status == 404 else raw

        self.send = leak
        with self.assertRaises(c.Handoff):
            self.phases()

    def test_trace_must_match_at_each_read(self):
        original = self.send

        def altered(role, method, path, body, headers):
            status, received, raw = original(role, method, path, body, headers)
            return status, received, raw[::-1] if path.endswith("/trace") else raw

        self.send = altered
        with self.assertRaises(c.Handoff):
            self.phases()

    def test_release_may_only_reference_the_pinned_package(self):
        for field, value in (("id", 5), ("url", "https://example.invalid"), ("link_type", "other")):
            with self.subTest(field=field), self.assertRaises(c.Handoff):
                self.setUp()
                self.link[field] = value
                self.phases()

    def test_valid_baseline_cannot_substitute_for_current_publication(self):
        self.report["control"] = "wrong-retained-file"
        self.phases()
        with self.assertRaises(c.Handoff) as failed:
            lifecycle.complete(self.report, self.publication)
        self.assertEqual((failed.exception.owner, failed.exception.step), ("W08", "restarted.package"))
        self.assertEqual(self.report["steps"][-1]["status"], 200)

    def test_an_unrelated_200_cannot_stand_in_for_the_expected_negative_control(self):
        self.report["control"] = "wrong-retained-file"
        original = self.send

        def unrelated(role, method, path, body, headers):
            if path.endswith("/baseline.txt"):
                return 200, {}, b"other bytes"
            return original(role, method, path, body, headers)

        self.send = unrelated
        with self.assertRaises(ValueError):
            self.phases()

    def test_consistent_actor_substitution_after_restart_still_breaks_ownership(self):
        self.records["releases/r00"]["author"] = dict(id=13)
        for row in (self.records["deployments/6"], self.records["environments/5"]["last_deployment"]):
            row["user"] = dict(id=13, username=c.NAMES[c.OWNER])
        with self.assertRaisesRegex(c.Handoff, "release_to_tag"):
            self.phases()
        self.assertEqual(self.report["checked"], ["member", "revoked"])

    def test_matching_bytes_do_not_pin_the_deployment_to_the_merge(self):
        for endpoint, key, field, step in (
            ("deployments/6", None, "sha", "deployment_to_tag"),
            ("environments/5", "last_deployment", "sha", "environment_to_deployment"),
            ("releases/r00", "commit", "id", "release_to_tag"),
            ("repository/tags/r00", "commit", "id", "tag_to_merge"),
        ):
            self.setUp()
            record = self.records[endpoint]
            (record if key is None else record[key])[field] = self.topic
            with self.subTest(path=endpoint):
                with self.assertRaises(c.Handoff) as failed:
                    self.phases()
                self.assertEqual((failed.exception.owner, failed.exception.step), ("W09", step))
                self.assertFalse(any("merge_sha" in row for row in self.report["steps"]))

    def test_detail_and_release_link_must_identify_the_same_asset(self):
        self.records["releases/r00"]["assets"]["links"][0]["id"] = 5
        with self.assertRaises(c.Handoff) as failed:
            self.phases()
        self.assertEqual(failed.exception.step, "retained_release_link")

    def test_restart_reconciles_every_reference_with_the_original_publication(self):
        self.phases()
        with self.assertRaises(c.Handoff):
            lifecycle.complete(self.report, dict(self.publication, merge_sha=self.topic))
        for kind in ("tag", "release", "environment", "deployment"):
            changed = deepcopy(self.report)
            row, = [r for r in changed["steps"] if r["selector"] == "restarted."+kind]
            self.assertEqual(row["merge_sha"], self.merge)
            row["merge_sha"] = self.topic
            with self.assertRaises(c.Handoff):
                lifecycle.complete(changed, self.publication)

    def test_missing_coverage_cannot_trigger_an_unregistered_write(self):
        self.routes.remove(lifecycle.ROUTES["delete"])
        with self.assertRaises(ValueError):
            self.phases()
        self.assertFalse(self.deleted)
