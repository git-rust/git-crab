"""Offline negative controls for W08O. No registry, server, client or PG needed."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import oci_local as oci


class Bytes(unittest.TestCase):
    def setUp(self):
        self.stable = oci.image("stable")
        self.raw = self.stable["manifest.json"]
        self.manifest = oci.ledger.decode(self.raw)
        self.layer = self.manifest["layers"][0]["digest"][7:]

    def test_exact_bytes_and_shared_layer(self):
        self.assertEqual(oci.check_image(self.stable, oci.image("stable")), oci.checkpoint.digest(self.raw))
        latest = oci.image("latest")
        self.assertNotEqual(self.raw, latest["manifest.json"])
        self.assertEqual(self.stable[self.layer], latest[self.layer])

    def test_missing_extra_or_corrupted_blob(self):
        missing = dict(self.stable)
        missing.pop(self.layer)
        for actual in (missing, dict(self.stable, extra=b""), {**self.stable, self.layer: b"bad"}):
            with self.assertRaises(oci.snapshot.CheckpointError):
                oci.check_image(self.stable, actual)

    def test_invalid_descriptor_even_when_source_and_copy_agree(self):
        self.manifest["config"]["size"] += 1
        self.stable["manifest.json"] = oci.ledger.encode(self.manifest)
        with self.assertRaises(oci.snapshot.CheckpointError):
            oci.check_image(self.stable, self.stable)

    def test_two_platforms_match_declared_content(self):
        files = oci.multi()
        index = oci.ledger.decode(files["manifest.json"])
        self.assertEqual(index["mediaType"], oci.INDEX)
        self.assertEqual([x["platform"]["architecture"] for x in index["manifests"]], ["amd64", "arm64"])
        for entry in index["manifests"]:
            raw = files[entry["digest"][7:]+".manifest.json"]
            manifest = oci.ledger.decode(raw)
            self.assertEqual(oci.checkpoint.digest(raw), entry["digest"])
            self.assertEqual(len(raw), entry["size"])
            self.assertEqual(manifest["layers"], self.manifest["layers"])
            config = oci.ledger.decode(files[manifest["config"]["digest"][7:]])
            self.assertEqual(config["architecture"], entry["platform"]["architecture"])
            self.assertEqual(config["os"], "linux")

    def test_byte_range_is_checked(self):
        digest = oci.checkpoint.digest(self.raw)

        def reply(_registry, path, *, headers, **_):
            if "/manifests/" in path:
                return 200, {"Docker-Content-Digest": digest, "Content-Type": oci.checkpoint.MANIFEST}, self.raw
            ref = path.split("/")[-1]
            data = self.stable[ref[7:]]
            if "Range" in headers:
                return 206, {"Content-Range": f"bytes 0-7/{len(data)}"}, data[1:9]
            return 200, {"Docker-Content-Digest": ref}, data

        with patch.object(oci, "exchange", reply), self.assertRaises(oci.snapshot.CheckpointError):
            oci.manifest(None, {}, "stable", self.stable)


class Metadata(unittest.TestCase):
    def test_stale_digest_in_live_looking_listing(self):
        pages = [[{"path": oci.REPO, "id": 8}], [{"name": "stable"}], {"name": "stable", "digest": "old"}]
        page = {"status": 200, "body": pages[1], "headers": {"x-total": "1", "x-page": "1"}}
        with patch.object(oci.rest_local, "api", side_effect=pages), patch.object(
                oci.rest_client, "exchange", return_value=page), self.assertRaisesRegex(
                    oci.snapshot.CheckpointError, "stale REST digest"):
            oci.metadata(None, {"reporter": "local"}, 1, {"stable": "new"})

    @staticmethod
    def page(tags, fields=None):
        return 200, fields or {}, oci.ledger.encode(dict(name=oci.REPO, tags=tags))

    def test_missing_pagination_is_explicit(self):
        tags = ["latest", "stable"]
        with patch.object(oci, "exchange", return_value=self.page(tags)):
            self.assertEqual(oci.tags(None, {}, tags), "distribution_ignored_limit")

    def test_duplicate_or_repeated_page_rejected(self):
        tags = ["latest", "stable"]
        first = self.page(tags[:1], {"Link": '<next>; rel="next"'})
        for pages in ([self.page(["latest", "latest"])], [self.page(tags), first, first]):
            with patch.object(oci, "exchange", side_effect=pages), self.assertRaises(oci.snapshot.CheckpointError):
                oci.tags(None, {}, tags)

    def test_unrelated_error_is_not_a_deleted_manifest(self):
        missing = oci.ledger.encode({"errors": [{"code": "NAME_UNKNOWN"}]})
        with patch.object(oci, "exchange", return_value=(404, {}, missing)), self.assertRaises(
                oci.snapshot.CheckpointError):
            oci.absent(None, {}, "retired")


class Isolation(unittest.TestCase):
    def test_wrong_executable_fails(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/"fixture"
            path.write_bytes(b"fixture")
            oci.verify(path, oci.ledger.digest(b"fixture"))
            with self.assertRaises(oci.snapshot.CheckpointError):
                oci.verify(path, oci.DIST)

    def test_no_external_destination_or_unrelated_reference(self):
        origin = oci.rest_local.Local("https://example.invalid", None)
        with patch.object(oci.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                oci.copy(None, origin, {}, ":stable", {}, None, push=True)
            for ref, files in ((":extra/path", {}), (":stable", {"../outside": b""})):
                with self.assertRaises(oci.snapshot.CheckpointError):
                    oci.copy(None, origin, {}, ref, files, None, push=True)
            run.assert_not_called()

    def test_no_compatibility_credit(self):
        result = oci.plan()
        self.assertFalse(result["paired"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertCountEqual(result["blocked_legs"], oci.ledger.LEGS)
        self.assertEqual(result["clients"]["oci.index"]["tools"], {"skopeo": "1.18.0"})
        self.assertIn("oci.docker", result["blocked"])
        self.assertNotEqual(result["required_registry_sha256"], result["distribution_sha256"])


if __name__ == "__main__":
    unittest.main()
