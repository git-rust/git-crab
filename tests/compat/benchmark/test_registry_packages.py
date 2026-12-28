"""Offline registry controls. All fixtures are inert bytes."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import ledger
import registry_packages as registry
import registry_packages_local as local

JSON = {"content-type": "application/json", "x-page": "1"}
VERSIONS = {registry.V1: 17, registry.V2: 25}
IDS = {"first": 101, "replacement": 103, "second": 107}


def metadata(version, variant):
    payload = registry.PAYLOADS[variant]
    return dict(id=IDS[variant], package_id=VERSIONS[version], file_name=registry.FILENAME,
                size=len(payload), file_sha256=ledger.digest(payload))


def package(version):
    return dict(id=VERSIONS[version], name=registry.NAME, version=version, status="default", package_type="generic")


def fixture(row):
    op, version, variant = row["operation"], row["version"], row["variant"]
    status = registry.ROUTES[op][2]
    if status >= 400:
        return status, JSON, b'{"message":"unused"}'
    if status == 204:
        return status, {}, b""
    if op in ("file", "download"):
        raw = registry.PAYLOADS[variant]
        return status, {"content-type": "application/octet-stream", "content-length": str(len(raw)),
                        "x-checksum-sha256": ledger.digest(raw)}, raw
    if op == "list":
        body = [package(v) for v in version]
    elif op == "filter":
        body = [package(version)]
    elif op == "files":
        body = [metadata(version, key) for key in variant]
    elif op == "detail":
        body = package(version)
    elif op == "select":
        body = {"id": IDS[variant]}
    else:
        body = {"message": "201 Created"}
    return status, JSON | {"x-total": str(len(body))}, ledger.encode(body)


class Packages(unittest.TestCase):
    def setUp(self):
        self.store = registry.Registry()
        self.plan = registry.plan()

    def timeline(self):
        records = []
        request = Mock(side_effect=[fixture(row) for row in self.plan])
        for stage in ("initial", "restarted", "deleted"):
            registry.execute(stage, self.store, request, records)
        self.assertEqual(request.call_count, len(self.plan))
        return records

    def test_complete_local_lifecycle(self):
        records = self.timeline()
        self.assertEqual(registry.complete(records), "local_match")
        self.assertEqual(len(records), 58)
        self.assertEqual(self.store.files, IDS)
        self.assertEqual(self.store.packages, VERSIONS)
        self.assertEqual(sum(r.get("content_equal") is True for r in records), 17)
        self.assertEqual(sum(r.get("checksum_equal") is True for r in records), 7)

    def test_profile_and_routes(self):
        self.assertEqual(len(set(ledger.plan_steps(list(registry.profile())))), 58 * len(ledger.LEGS))
        catalog = {k: {"route": method + " " + route} for k, (method, route, *_) in registry.ROUTES.items()}
        links = list(registry.mappings(catalog))
        self.assertEqual(len(links), 8)
        self.assertCountEqual([c for row in links for c in row["scenario_ids"]], [r["case_id"] for r in self.plan])

    def test_rejected_role_and_delete_replay(self):
        self.timeline()
        for row in self.plan:
            op = row["operation"]
            if op in ("deny_package", "deny_file"):
                self.assertEqual(row["role"], "developer")
            if op == "denied":
                self.assertEqual(row["role"], "reporter")
            if op == "retry_file":
                self.assertEqual(self.store.path(row), "/17/package_files/103")
            if op == "gone":
                self.assertEqual(self.store.path(row), f"/17/package_files/{IDS[row['variant']]}/download")

    def test_duplicate_lifecycle_uses_latest_then_reverts(self):
        reads = [r for r in self.plan if r["operation"] == "download" and r["version"] == registry.V1]
        self.assertEqual([r["variant"] for r in reads], ["first", "replacement", "replacement", "replacement", "first"])
        self.assertEqual(len({self.store.path(r) for r in reads}), 1)
        self.assertIn("bytes", self.store.examine(reads[1], *fixture(reads[0])))

    def test_missing_transfer_or_evidence_never_passes(self):
        records = self.timeline()
        with self.assertRaises(ValueError):
            registry.complete(records[:-1])
        with self.assertRaises(ValueError):
            registry.complete(records[::-1])
        records[-1].pop("checksum_equal")
        self.assertEqual(registry.complete(records), "blocked")
        records[0]["differences"].append("count")
        self.assertEqual(registry.complete(records), "difference")

    def test_metadata_does_not_replace_payload(self):
        row = next(r for r in self.plan if r["operation"] == "download")
        status, headers, raw = fixture(row)
        self.assertEqual(self.store.examine(row, status, headers, b""), ["bytes"])
        for header, reason in (("x-checksum-sha256", "checksum"), ("content-type", "media_type"),
                               ("content-length", "length")):
            self.assertEqual(self.store.examine(row, status, headers | {header: "wrong"}, raw), [reason])

    def test_metadata_requires_distinct_and_stable_ids(self):
        problems = []
        self.store.metadata(metadata(registry.V1, "first"), registry.V1, "first", problems)
        duplicate = metadata(registry.V1, "replacement") | {"id": IDS["first"]}
        self.store.metadata(duplicate, registry.V1, "replacement", problems)
        self.store.package(package(registry.V1) | {"id": 29}, registry.V1, problems)
        self.assertEqual(problems, ["identity", "changed_identity"])
        self.assertNotIn("replacement", self.store.files)
        self.assertEqual(self.store.packages[registry.V1], 17)

    def test_no_synthetic_fallback_for_bad_rows(self):
        problems = []
        self.store.package(package(registry.V1) | {"id": True}, registry.V1, problems)
        self.assertEqual(problems, ["identity"])
        self.assertEqual(self.store.packages, {})
        row = next(r for r in self.plan if r["operation"] == "detail")
        self.assertIsNone(self.store.path(row))

    def test_wrong_version_names_types_and_pagination(self):
        row = next(r for r in self.plan if r["operation"] == "filter")
        self.assertEqual(self.store.examine(row, 200, JSON, b"[]"), ["count"])
        data = package(registry.V1) | {"name": "never-export"}
        problems = self.store.examine(row, 200, JSON, ledger.encode([data]))
        self.assertCountEqual(problems, ["field.version", "field.name", "pagination"])
        self.assertNotIn(b"never-export", ledger.encode(problems))

    def test_no_content_and_failure_status(self):
        row = next(r for r in self.plan if r["operation"] == "delete_package")
        self.assertEqual(self.store.examine(row, 204, {}, b"unexpected"), ["body"])
        self.assertEqual(self.store.examine(row, 403, JSON, b"{}"), ["status"])

    def test_response_decoder_keeps_only_contract_headers(self):
        raw = b"\xff\x00\r\n\r\n"
        status, headers, data = local.decode(
            b"HTTP/1.1 200 OK\r\nSet-Cookie: never-export\r\nContent-Length: 6\r\n\r\n" + raw)
        self.assertEqual((status, headers, data), (200, {"content-length": "6"}, raw))
        with self.assertRaises(ValueError):
            local.decode(b"HTTP/1.1 200 OK\r\nX-Page: 1\r\nX-Page: 2\r\n\r\n")
        with self.assertRaises(ValueError):
            local.decode(b"broken")

    def test_transport_never_exports_auth_in_command_or_environment(self):
        with tempfile.TemporaryDirectory() as root, patch.object(local.subprocess, "run") as run:
            proc = Mock()
            proc.poll.return_value = None
            run.return_value.stdout = b"HTTP/1.1 201 Created\r\n\r\n"
            local.exchange("curl", Path(root), proc, 18117, 7, "synthetic-only", "PUT",
                           "/generic/test/1/fixture.bin", registry.PAYLOADS["first"])
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[1], "-q")
            self.assertNotIn("--location", cmd)
            self.assertTrue(cmd[-1].startswith("http://127.0.0.1:18117/api/v4/projects/7/packages/"))
            self.assertNotIn("synthetic-only", str(cmd))
            self.assertNotIn("synthetic-only", str(run.call_args.kwargs["env"]))
            self.assertEqual(run.call_args.kwargs["input"], b"PRIVATE-TOKEN: synthetic-only\n")
            self.assertEqual((Path(root) / registry.FILENAME).read_bytes(), registry.PAYLOADS["first"])

    def test_dead_lease_and_nonfixture_upload(self):
        proc = Mock()
        proc.poll.return_value = 1
        with self.assertRaises(ValueError):
            local.exchange("curl", None, proc, 18117, 7, "", "GET", "/generic/fixture", None)
        proc.poll.return_value = None
        with self.assertRaises(ValueError):
            local.exchange("curl", None, proc, 18117, 7, "", "PUT", "/generic/fixture", b"unplanned")

    def test_mismatched_curl_version_is_blocked(self):
        with patch.object(local.subprocess, "run") as run:
            run.return_value.stdout = "curl 8.0.0 (synthetic)"
            with self.assertRaisesRegex(ValueError, "version"):
                local.curl_version("curl", "8.14.1")


if __name__ == "__main__":
    unittest.main()
