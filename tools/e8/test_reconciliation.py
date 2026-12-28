"""Exercise reconciliation before the second E8 round, without a live lab."""

import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch


class Reconciliation(unittest.TestCase):
    def setUp(self):
        ce_dump, forge_dump, binary = "a" * 64, "b" * 64, "c" * 64
        state = {side: {"supplemental": {}} for side in ("ce", "forge")}
        self.raw = {
            "environment": {"forge": {"sha256": binary}}, "rounds": {"A": {"state": state}},
            "exchange": {"checkpoint": {"ce": {"ready": 1, "retry": 2, "schedule": 3}},
                         "ce_to_forge": {"direct": {"source_sha256": ce_dump}},
                         "forge_to_ce": {"direct": {"source_sha256": forge_dump}}},
        }
        registry = {"complete": True, "inventory_sha256": "d" * 64,
                    "packages": 102, "manifests": 102, "configs": 102, "layers": 102,
                    "reporter_publish": {"generic": 403, "oci": 401}, "outsider_read": {"generic": 404, "oci": 401}}
        self.ce = {
            "source_sha256": forge_dump, "restart_ms": 1, "complete": True,
            "data": {"projects": 4, "issues": 3, "grants": 8, "transitions": 44, "pushes": 79, "registry": registry,
                     "queues": {"measured": 2, "acknowledged": 1, "mail_held": 1, "hooks": 1},
                     "ci": {"entries": 22, "denied": 2, "traces": 44, "archives": 22}},
        }
        self.forge = {
            "source_sha256": ce_dump, "target_sha256": binary, "source_schema": "20261112221109",
            "registry": registry, "complete": True, "single_checkpoint": True, "grants": 8, "ssh_keys": 3,
            "protected_branches": 4, "events": 44,
            "links": {"schema": 320, "unvalidated": 0, "projects": [1, 2, 3, 4], "accounts": [5, 6, 7, 8]},
            "ci": {"complete": True, "single_checkpoint": True, "verified_via_api": True, "supplemented": 0,
                   "pipelines": 22, "jobs": 44, "traces": 44, "archives": 22, "indexes_preserved": 22, "unarchived": 0,
                   "queues": {"ready": 1, "mail_retries_held": 2, "scheduled": 3, "unique_ids": 6}},
        }

    def reconcile(self):
        return subprocess.run(
            ["jq", "-e", "--argjson", "ce", json.dumps([self.ce]), "--argjson", "forge", json.dumps([self.forge]),
             "-f", Path(__file__).with_name("reconciliation.jq")],
            input=json.dumps(self.raw), text=True, capture_output=True, timeout=5, check=False,
        )

    def test_forward_ci_receipt(self):
        valid = self.reconcile()
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(json.loads(valid.stdout)["ce_to_forge"]["ci"],
                         {"traces": 44, "archives": 22, "indexes_preserved": 22, "supplemented": 0, "unarchived": 0})
        # Keep the enclosing receipt valid while changing one CI field at a time.
        invalid = {key: (False, "false", None, 1) for key in ("complete", "single_checkpoint", "verified_via_api")}
        invalid.update({"pipelines": (21, "22"), "jobs": (43, "44"), "traces": (43,), "archives": (21,),
                        "indexes_preserved": (21,), "supplemented": (1,)})
        for key, values in invalid.items():
            for value in values:
                with self.subTest(key=key, value=value), patch.dict(self.forge["ci"], {key: value}):
                    rejected = self.reconcile()
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertIn("incomplete CI history", rejected.stderr)

    def test_matching_registry_receipts_must_show_access_denials(self):
        # Both receipts deliberately share the same registry, even for bad observations.
        registry = self.forge["registry"]
        valid = self.reconcile()
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(json.loads(valid.stdout)["registry"], {k: v for k, v in registry.items() if k != "complete"})
        for key, values in (
            ("complete", (False, "false", 1)),
            ("reporter_publish", (None, {"generic": 200, "oci": 401}, {"generic": 403, "oci": 200})),
            ("outsider_read", (None, {"generic": 200, "oci": 401}, {"generic": 404, "oci": 200})),
        ):
            for value in values:
                with self.subTest(key=key, value=value), patch.dict(registry):
                    if value is None:
                        del registry[key]
                    else:
                        registry[key] = value
                    rejected = self.reconcile()
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertIn("different registry contents or access decisions", rejected.stderr)

    def test_queue_counts(self):
        def reject():
            result = self.reconcile()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("queue count differs from checkpoint", result.stderr)

        reverse = self.ce["data"]["queues"]
        for key in ("hooks", "acknowledged", "mail_held"):
            for value in (None, 0, 2, "1"):
                with self.subTest(key=key, value=value), patch.dict(reverse, {key: value}):
                    reject()

        # Matching values alone are insufficient: jq adds nulls and concatenates strings.
        fence = self.raw["exchange"]["checkpoint"]["ce"]
        queues = self.forge["ci"]["queues"]
        for count, total in ((0, 0), (None, None), ("1", "111"), (-1, -3), (0.5, 1.5)):
            with self.subTest(count=count):
                fence.update(ready=count, retry=count, schedule=count)
                queues.update(ready=count, mail_retries_held=count, scheduled=count, unique_ids=total)
                if count == 0:
                    result = self.reconcile()
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    reject()


if __name__ == "__main__":
    unittest.main()
