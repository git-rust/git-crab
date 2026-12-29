"""Offline controls for the package to OCI handoff."""
import gzip
from io import BytesIO
import tarfile
import unittest
from unittest.mock import patch

import contributor as c
import contributor_hook as hooks
import contributor_oci as registry
import ledger
import oci_local as oci


class Transfer(unittest.TestCase):
    def setUp(self):
        self.merge = "d"*40
        self.content = b"fixture\n"
        self.publication = dict(merge_sha=self.merge, sha256=ledger.digest(self.content))
        self.report = registry.start()
        for label in hooks.PHASES:
            removed = label in hooks.PHASES[2:]
            self.report["checks"].append(dict(stage=label, merge_sha=self.merge, sha256=self.publication["sha256"],
                manifest="sha256:"+"3"*64, pushed=label == "merged", pulled=True, repository_id=17,
                developer_read=401 if removed else 200, developer_upload=403 if removed else None))

    def complete(self):
        registry.complete(self.report, self.publication, hooks.PHASES)

    def test_oci_layer_contains_package_and_config_names_commit(self):
        image = oci.image(self.merge, self.content)
        record = ledger.decode(image["manifest.json"])
        config = ledger.decode(image[record["config"]["digest"][7:]])
        self.assertEqual(config["config"]["Labels"]["fixture"], self.merge)
        raw = gzip.decompress(image[record["layers"][0]["digest"][7:]])
        self.assertEqual(config["rootfs"]["diff_ids"], ["sha256:"+ledger.digest(raw)])
        with tarfile.open(fileobj=BytesIO(raw)) as archive:
            self.assertEqual(archive.getnames(), ["payload.txt"])
            self.assertEqual(archive.extractfile("payload.txt").read(), self.content)
        self.assertNotEqual(oci.image(self.merge, b"baseline"), image)

    def test_four_handoffs(self):
        self.complete()
        self.assertFalse(self.report["paired"])

    def test_prior_artifact_everywhere(self):
        for row in self.report["checks"]:
            row["sha256"] = ledger.digest(b"baseline")
        with self.assertRaisesRegex(c.Handoff, "oci_to_package"):
            self.complete()

    def test_different_commit_even_with_same_package(self):
        self.report["checks"][1]["merge_sha"] = "f"*40
        with self.assertRaises(c.Handoff):
            self.complete()

    def test_replaced_repository_or_image_after_restart(self):
        for key, value in (("repository_id", 19), ("manifest", "sha256:"+"a"*64), ("pushed", True), ("pulled", False)):
            row = self.report["checks"][-1]
            original, row[key] = row[key], value
            with self.assertRaises(c.Handoff):
                self.complete()
            row[key] = original

    def test_denied_too_early_or_authorized_after_removal(self):
        for i, key, value in ((0, "developer_read", 403), (2, "developer_read", 200), (3, "developer_upload", 202),
                              (3, "developer_read", 500), (2, "developer_upload", None)):
            row = self.report["checks"][i]
            original, row[key] = row[key], value
            with self.assertRaises(c.Handoff):
                self.complete()
            row[key] = original

    def test_missing_phase(self):
        self.report["checks"].pop(1)
        with self.assertRaises(c.Handoff):
            self.complete()

    def test_no_fallback_on_missing_tool_or_publication(self):
        for args in ((True, False, True), (False, True, True), (True, True, False), (False, False, True)):
            with self.assertRaises(ValueError):
                registry.requested(*args, "wrong-oci")
        self.assertTrue(registry.requested(True, True, True, "wrong-oci"))
        self.assertFalse(registry.requested(False, False, True, "none"))

    def test_reject_wrong_repository_before_starting_client(self):
        with patch.object(oci.subprocess, "run") as run, self.assertRaises(oci.snapshot.CheckpointError):
            oci.copy(None, None, {}, ":merged", {}, None, push=True, target=oci.Target("../repo", "a", "b"))
        run.assert_not_called()

    def test_cannot_drop_a_pin(self):
        self.report["skopeo_sha256"] = None
        with self.assertRaises(c.Handoff):
            self.complete()
