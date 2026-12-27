"""Offline controls for the synthetic paired REST client. No servers or credentials."""
from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import route_inventory as inventory
import route_observations as client


def cases():
    report = {}
    for signature in (client.PROJECT, client.GROUP, client.ARTIFACT, client.HEAD):
        headers = {"type": "application/json"}
        body = dict.fromkeys(("slug", "active", "events", "properties", "redacted"), True)
        persisted = body.copy()
        if signature == client.ARTIFACT:
            headers = {"type": "application/octet-stream", "etag": "match"}
            body, persisted = {"bytes": True}, {"archive": True}
        if signature == client.HEAD:
            headers = dict.fromkeys(inventory.FILE_HEADERS, "match")
            body, persisted = {"empty": True}, {"unchanged": True}
        report[signature] = {"status": 200, "response": body, "headers": headers,
                             "denied": 404, "denial_redacted": True, "persisted": persisted | {"status": 200}}
    report[client.PROJECT]["unknown_slug"] = {
        "status": 404, "headers": {"type": "application/json"}, "denied": 401,
        "response": {"empty": False, "redacted": True}, "persisted": {"lookup": 400, "unchanged": True},
    }
    return report


class RouteObservations(unittest.TestCase):
    def compare(self, current, expected):
        with redirect_stdout(io.StringIO()):
            return client.compare(current, expected, "a" * 40, "b" * 64)

    def test_unknown_slug_is_a_control_not_an_extra_route(self):
        rows = [{"method": method, "template": template} for method, template in cases()]
        before = inventory.digest_routes(cases())
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "paired.json"
            for change in (None, "body", "unknown", "header", "denied", "persisted"):
                candidate = deepcopy(cases())
                if change == "body":
                    candidate[client.ARTIFACT]["response"]["bytes"] = False
                if change == "unknown":
                    candidate[client.PROJECT]["unknown_slug"]["status"] = 200
                if change == "header":
                    candidate[client.HEAD]["headers"]["file-path"] = "different"
                if change == "denied":
                    candidate[client.GROUP]["denied"] = 200
                if change == "persisted":
                    candidate[client.PROJECT]["persisted"]["status"] = 404
                data, code = self.compare(candidate, cases())
                self.assertEqual(code, int(bool(change)))
                path.write_text(json.dumps(data))
                observed = deepcopy(rows)
                binding = inventory.apply_observations(observed, path, "a" * 40, False)
                self.assertEqual(binding, {"scenario": "ce.route_observations", "forge_binary_sha256": "b" * 64,
                                           "observations_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
                self.assertEqual(sum(row["behavior"] == "verified" for row in observed), 3 if change else 4)
                self.assertEqual(inventory.digest_routes([(r["method"], r["template"]) for r in observed]), before)
                self.assertEqual(len(observed), 4)

    def test_no_credit_for_local_run_or_broken_reference(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "local.json"
            data, _ = self.compare(cases(), None)
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "clean revisions"):
                inventory.apply_observations([], path, "a" * 40, False)
        invalid = cases()
        invalid[client.PROJECT]["unknown_slug"]["persisted"]["unchanged"] = False
        report, code = self.compare(invalid, invalid)
        self.assertEqual(code, 1)
        self.assertEqual(inventory.behavior(report["cases"][0]), "untested")
        self.assertEqual([inventory.behavior(case) for case in report["cases"][1:]], ["verified"] * 3)

        # A stale PASS label cannot authorize a different pair of observations.
        original, _ = self.compare(cases(), cases())
        for index, change in (
            (0, lambda row: row.pop("unknown_slug")),
            (0, lambda row: row["unknown_slug"]["persisted"].update(unchanged=False)),
            (1, lambda row: row.update(denial_redacted=False)),
            (2, lambda row: row["persisted"].update(archive=False)),
            (3, lambda row: row["headers"].update(size="different")),
        ):
            case = deepcopy(original["cases"][index])
            for side in ("ce", "forge"):
                change(case[side])
            self.assertEqual(inventory.behavior(case), "untested")
        project = original["cases"][0]
        self.assertEqual(inventory.behavior(project | {"probes": project["probes"][:1]}), "untested")
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "ce.route_observations.json"
            for change in ({"forge_binary_sha256": "invalid"}, {"cases": original["cases"][:-1]},
                           {"cases": original["cases"][::-1]}):
                path.write_text(json.dumps(original | change))
                rows = [{"method": method, "template": template} for method, template in cases()]
                with self.assertRaises(ValueError):
                    inventory.apply_observations(rows, path, "a" * 40, False)

    def test_attachment_type_and_etag_come_from_the_slash_ref_download(self):
        archive = b"fixture-archive"
        digest = hashlib.sha256(archive).hexdigest()
        tag = hashlib.sha256(f"{digest}:{client.FILE}".encode()).hexdigest()
        for mime, expected in (("Application/Octet-Stream; private=FIXTURE", "application/octet-stream"),
                               ("text/plain; charset=utf-8", "text/plain"), ("FIXTURE", "other"), ("", "absent")):
            headers = {"Content-Type": mime, "ETag": f'"{tag}"'}
            replies = [(200, headers, client.CONTENT), (404, {}, b"not found"), (200, {}, archive)]
            with patch.object(client, "registry_request", side_effect=replies) as calls:
                row = client.artifact("http://127.0.0.1:1", "FIXTURE", "/projects/5", 7, archive)
            path = ("/projects/5/jobs/artifacts/route/fixture/raw/nested/value.txt"
                    "?job=produce&search_recent_successful_pipelines=false")
            self.assertEqual([c.args[1] for c in calls.call_args_list], [path, path, "/projects/5/jobs/7/artifacts"])
            self.assertEqual(row["headers"], {"type": expected, "etag": "match"})
            self.assertEqual(inventory.checks("artifact", row)["headers"], expected == "application/octet-stream")
            self.assertNotIn("FIXTURE", json.dumps(row))

    def test_by_ref_attachment_type_is_required_even_when_the_payload_matches(self):
        candidate, reference = cases(), cases()
        candidate[client.ARTIFACT]["headers"]["type"] = "text/plain"
        data, code = self.compare(candidate, reference)
        self.assertEqual(code, 1)
        case = data["cases"][2]
        self.assertEqual(inventory.behavior(case), "divergent")
        probe, = case["probes"]
        self.assertEqual(probe["different_headers"], ["type"])
        self.assertEqual(probe["ce_failed"], [])
        self.assertEqual(probe["forge_failed"], ["headers"])
        # A broken reference cannot certify the same mistake on the candidate.
        data, code = self.compare(candidate, candidate)
        self.assertEqual(code, 1)
        self.assertEqual(inventory.behavior(data["cases"][2]), "untested")

    def test_reference_failure_preserves_five_probes_and_independent_head(self):
        reference, candidate = cases(), cases()
        reference[client.PROJECT]["unknown_slug"]["denied"] = 404
        reference[client.ARTIFACT]["headers"]["etag"] = "different"
        candidate[client.HEAD]["response"]["empty"] = 1  # JSON integer, not true
        log = io.StringIO()
        with redirect_stdout(log):
            data, code = client.compare(candidate, reference, "a" * 40, "b" * 64)
        self.assertEqual(code, 1)
        self.assertEqual(log.getvalue().splitlines(), ["PASS project", "FAIL unknown_slug", "PASS group",
                                                      "FAIL artifact", "FAIL file_head"])
        probes = [probe for case in data["cases"] for probe in case["probes"]]
        self.assertEqual(probes[1]["different"], ["denied"])
        self.assertEqual(probes[3]["ce_failed"], ["headers"])
        self.assertEqual(probes[3]["different_headers"], ["etag"])
        self.assertEqual(probes[4]["forge_failed"], ["response"])
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "paired.json"
            path.write_text(json.dumps(data))
            rows = [{"method": method, "template": template} for method, template in cases()]
            inventory.apply_observations(rows, path, "a" * 40, False)
            self.assertEqual([row["behavior"] for row in rows], ["divergent", "verified", "untested", "divergent"])
            self.assertEqual([row["evidence"] for row in rows], [f"paired.json#/cases/{i}" for i in range(4)])

    def test_file_head_cannot_confirm_an_incorrect_but_stable_get(self):
        # git hash-object --stdin for the exact route-probe fixture, including the newline.
        blob = "b4430e5dc75d5cd75fd4ff2b2c34730741c29bfb"
        commit = "c" * 40
        saved = {"blob_id": blob, "encoding": "base64", "content": "cm91dGUtcHJvYmUK", "execute_filemode": False}
        for change, override, denied, failed in (
            ({}, {}, {}, []),
            ({"content": saved["content"] + "\n"}, {}, {}, []),
            ({"blob_id": "0" * 40}, {}, {}, ["headers", "persisted"]),
            ({"content": "UNCHANGED-WRONG-FILE"}, {}, {}, ["persisted"]),
            ({"encoding": "text"}, {}, {}, ["persisted"]),
            ({"execute_filemode": True}, {}, {}, ["persisted"]),
            ({}, {"encoding": "text"}, {}, ["headers"]),
            ({}, {"execute-filemode": "true"}, {}, ["headers"]),
            ({}, {}, {"X-Gitlab-encoding": "base64"}, ["denial_redacted"]),
            ({}, {}, {"X-Gitlab-execute-filemode": "false"}, ["denial_redacted"]),
        ):
            row = saved | change
            fields = {"file-path": client.FILE, "file-name": "value.txt", "size": "12", "ref": client.BRANCH,
                      "blob-id": row["blob_id"], "commit-id": commit, "last-commit-id": commit,
                      "encoding": "base64", "execute-filemode": "false",
                      "content-sha256": hashlib.sha256(client.CONTENT).hexdigest()} | override
            headers = {"X-Gitlab-" + key: value for key, value in fields.items()}
            with patch.object(client, "api", return_value=(200, row)), \
                    patch.object(client, "registry_request", side_effect=[(200, headers, b""), (404, denied, b"")]):
                result = client.file_head("http://127.0.0.1:1", "FIXTURE", "/projects/5", commit)
            candidate = cases()
            candidate[client.HEAD] = result
            report, code = self.compare(candidate, cases())
            self.assertEqual(code, int(bool(failed)))
            case = report["cases"][3]
            self.assertEqual(case["probes"][0]["forge_failed"], failed)
            self.assertEqual(inventory.behavior(case), "divergent" if failed else "verified")
            self.assertNotIn("UNCHANGED-WRONG-FILE", json.dumps(report))
            if failed:
                report, code = self.compare(candidate, candidate)
                self.assertEqual(code, 1)
                self.assertEqual(inventory.behavior(report["cases"][3]), "untested")

    def test_never_copy_arbitrary_responses_headers_or_fixture_credentials(self):
        sentinel = "PRIVATE-CONTROL"
        good = {"slug": "asana", "active": True, "push_events": True, "title": sentinel,
                "properties": {"restrict_to_branch": client.BRANCHES}}
        raw = json.dumps(good).encode()
        headers = {"X-Private": sentinel, "Content-Type": sentinel}
        codes = [200, 401, 200, 404, 401, 400, 200]
        with patch.object(client, "registry_request", side_effect=[(code, headers, raw) for code in codes]), \
                patch.object(client.secrets, "token_hex", return_value=sentinel), redirect_stdout(io.StringIO()):
            report = client.integration("http://127.0.0.1:1", sentinel, "/" + sentinel)
        self.assertNotIn(sentinel, json.dumps(report))
        self.assertFalse(report["response"]["redacted"])
        self.assertFalse(report["denial_redacted"])
        self.assertFalse(report["unknown_slug"]["response"]["redacted"])

    def test_wrong_ce_origin_or_revision_cannot_reach_fixture_writes(self):
        with patch.object(client, "observe") as write, patch.object(client, "checked") as read:
            for origin in ("https://example.invalid", "http://127.0.0.1:1/other", "http://localhost:0"):
                with self.assertRaises(ValueError):
                    client.reference(origin, "test", "test")
            read.assert_not_called()
            for version, revision, edition in [("19.6.1", client.PIN, False), ("19.6.2", "", False),
                                               ("19.6.2", client.PIN, True)]:
                read.return_value = {"version": version, "revision": revision, "enterprise": edition}
                with self.assertRaises(ValueError):
                    client.reference("http://127.0.0.1:1", "test", "test")
            write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
