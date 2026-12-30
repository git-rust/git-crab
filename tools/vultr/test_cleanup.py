"""Rehearse Terraform recovery with an isolated state and a synthetic CLI inventory."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cleanup
from lab import GROUP, RULE, TAGS, VM, LabError

NAME = "gitcrab-e8-52554870142-2"
EXACT = ["--run", "52554870142", "--attempt", "2"]
NOW = 1_800_000_000
CREATED = "2027-01-15T02:00:00Z"
FIREWALL = "cc9c1263-5a84-4ecf-a272-28e6c8b8d674"
INSTANCE = "0a0953c6-b056-4f82-b125-29eaf4aeb73b"


class Recovery(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(temp) / "vultr"
        self.base.mkdir()
        (self.base / ".terraform").mkdir()
        (self.base / "main.tf").touch()
        (self.base / ".terraform.lock.hcl").touch()
        self.enterContext(patch.dict(os.environ, RUNNER_TEMP=temp, VULTR_API_KEY="synthetic-key"))
        self.enterContext(patch("time.sleep"))
        self.enterContext(patch("time.time", return_value=NOW))
        self.enterContext(patch.object(cleanup, "inventory", side_effect=self.inventory))
        self.enterContext(patch.object(cleanup, "terraform", side_effect=self.terraform))
        self.firewall = dict(id=FIREWALL, description=NAME, date_created=CREATED, instance_count=0, rule_count=1)
        self.groups = [self.firewall]
        self.instances = []
        self.tracked = {}
        self.actions = []

    def add_vm(self):
        self.firewall["instance_count"] = 1
        self.instances.append(dict(id=INSTANCE, label=NAME, tags=list(reversed(TAGS)),
                                   date_created=CREATED, firewall_group_id=FIREWALL))

    def inventory(self, kind):
        return deepcopy({"instances": self.instances, "firewall_groups": self.groups}[kind])

    def terraform(self, work, command, *args):
        self.assertEqual(work, self.base / NAME)
        settings = json.loads((work / "lab.auto.tfvars.json").read_text())
        self.assertFalse(settings["confirmed"])
        self.assertEqual(settings["host_private"], "")
        if command == "show":
            rows = [{"address": k, "values": v} for k, v in self.tracked.items()]
            return json.dumps({"values": {"root_module": {"resources": rows}}})
        if command == "import":
            address, ident = args[-2:]
            self.actions.append(("import", address, ident))
            self.tracked[address] = {"id": ident}
            return ""
        self.assertEqual(command, "destroy")
        self.assertIn("-refresh=false", args)
        if f"-target={VM}" in args:
            self.actions.append(("destroy", VM))
            del self.tracked[VM]
            self.instances.clear()
            self.firewall["instance_count"] = 0
        else:
            self.assertFalse(self.instances)
            self.assertEqual(self.firewall["instance_count"], 0)
            self.actions.append(("destroy", GROUP))
            self.groups.remove(self.firewall)
            self.tracked.clear()
        return ""

    def check(self, args=EXACT, *, ok=True):
        self.actions.clear()
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = cleanup.main(args)
        self.assertEqual(result == 0, ok, output.getvalue())
        self.assertNotIn("synthetic-key", output.getvalue())
        return self.actions.copy()

    def test_run_5_attempt_2_orphan_with_one_rule_and_no_instances(self):
        self.groups.append(dict(self.firewall, description="gitcrab-e8-52554870142-1", id="1234abcd"))
        self.assertEqual(self.check(), [("import", GROUP, FIREWALL), ("destroy", GROUP)])
        self.assertEqual(self.groups[0]["description"], "gitcrab-e8-52554870142-1")
        self.assertEqual(self.check(), [])

    def test_partial_apply_in_local_state(self):
        self.tracked = {GROUP: {"id": FIREWALL}, RULE: {"id": "1", "firewall_group_id": FIREWALL}}
        self.assertEqual(self.check(), [("destroy", GROUP)])

    def test_exact_firewall_recovery_without_an_offset(self):
        for stamp in ("2026-12-30 09:43:30", "2026-12-30T09:43:30.123"):
            with self.subTest(stamp=stamp):
                self.firewall.update(date_created=stamp)
                self.groups = [self.firewall]
                self.assertEqual(self.check(["--expired"], ok=False), [])
                self.assertEqual(self.check(), [("import", GROUP, FIREWALL), ("destroy", GROUP)])
                self.assertEqual(self.check(), [])

    def test_no_offset_does_not_relax_attachment_or_vm_checks(self):
        self.firewall.update(date_created="2026-12-30 09:43:30", instance_count=1)
        self.assertNotIn(("destroy", GROUP), self.check(ok=False))
        self.add_vm()
        self.instances[0]["date_created"] = self.firewall["date_created"]
        self.assertEqual(self.check(ok=False), [])

    def test_creation_time_must_still_match_after_import(self):
        self.firewall["date_created"] = "2026-12-30 09:43:30"

        def changed(kind):
            if self.actions:
                self.firewall["date_created"] = "2026-12-30 09:43:31"
            return self.inventory(kind)

        with patch.object(cleanup, "inventory", side_effect=changed):
            self.assertEqual(self.check(ok=False), [("import", GROUP, FIREWALL)])

    def test_fresh_runner_recovers_instance_first(self):
        self.add_vm()
        self.assertEqual(self.check(), [
            ("import", VM, INSTANCE), ("destroy", VM),
            ("import", GROUP, FIREWALL), ("destroy", GROUP),
        ])
        self.assertEqual(self.check(), [])

    def test_state_survived_only_firewall_creation(self):
        self.add_vm()
        self.tracked[GROUP] = {"id": FIREWALL}
        self.assertEqual(self.check(), [("import", VM, INSTANCE), ("destroy", VM), ("destroy", GROUP)])

    def test_exact_vm_reference_with_zero_firewall_counter(self):
        self.add_vm()
        self.firewall["instance_count"] = 0
        self.assertEqual(self.check(), [
            ("import", VM, INSTANCE), ("destroy", VM),
            ("import", GROUP, FIREWALL), ("destroy", GROUP),
        ])
        self.assertEqual(self.check(), [])

    def test_other_vm_reference_blocks_cleanup_even_if_counter_is_zero(self):
        self.add_vm()
        self.firewall["instance_count"] = 0
        self.instances.append(dict(label="not-a-lab", id="unrelated", firewall_group_id=FIREWALL))
        self.assertEqual(self.check(ok=False), [])

    def test_no_group_destroy_when_counter_stays_nonzero_after_vm_deletion(self):
        self.add_vm()

        def delayed(kind):
            if not self.instances:
                self.firewall["instance_count"] = 1
            return self.inventory(kind)

        with patch.object(cleanup, "inventory", side_effect=delayed):
            self.assertEqual(self.check(ok=False), [("import", VM, INSTANCE), ("destroy", VM)])

    def test_attached_or_ambiguous_group_is_never_destroyed(self):
        for count in (1, -1, "0", False, None):
            self.firewall["instance_count"] = count
            self.assertNotIn(("destroy", GROUP), self.check(ok=False))
        self.firewall["instance_count"] = 0
        self.groups.append(dict(self.firewall, id="aabbccdd"))
        self.assertEqual(self.check(ok=False), [])

    def test_other_instance_even_if_attachment_count_is_stale(self):
        self.instances.append(dict(label="not-a-lab", id=INSTANCE, firewall_group_id=FIREWALL))
        self.assertEqual(self.check(ok=False), [])

    def test_identity_change_after_import(self):
        def changed(kind):
            if self.actions:
                self.firewall["description"] = "reassigned"
            return self.inventory(kind)
        with patch.object(cleanup, "inventory", side_effect=changed):
            self.assertEqual(self.check(ok=False), [("import", GROUP, FIREWALL)])

    def test_state_cannot_expand_deletion_scope(self):
        for tracked in ({GROUP: {"id": "aabbccdd"}}, {RULE: {"firewall_group_id": "aabbccdd"}},
                        {VM: {"id": INSTANCE}}, {"unexpected": {"id": "other"}}):
            self.tracked = tracked
            self.assertNotIn(("destroy", GROUP), self.check(ok=False))

    def test_renamed_group_is_not_proof_of_deletion(self):
        def renamed(work, command, *args):
            if command == "destroy":
                self.firewall["description"] = "reassigned"
                return ""
            return self.terraform(work, command, *args)
        with patch.object(cleanup, "terraform", side_effect=renamed):
            self.assertEqual(self.check(ok=False), [("import", GROUP, FIREWALL)])

    def test_no_firewall_deletion_if_vm_still_visible(self):
        self.add_vm()
        def stale(work, command, *args):
            if command == "destroy":
                self.assertIn(f"-target={VM}", args)
                return ""
            return self.terraform(work, command, *args)
        with patch.object(cleanup, "terraform", side_effect=stale):
            self.assertEqual(self.check(ok=False), [("import", VM, INSTANCE)])

    def test_terraform_error_does_not_count_as_clean(self):
        with patch.object(cleanup, "terraform", side_effect=LabError("Terraform import failed")):
            self.assertEqual(self.check(ok=False), [])

    def test_sweep_requires_both_resources_old(self):
        self.add_vm()
        for row in (self.instances[0], self.firewall):
            row["date_created"] = "2027-01-15T03:00:01+01:00"
            self.assertEqual(self.check(["--expired"]), [])
            row["date_created"] = CREATED
        self.assertIn(("destroy", GROUP), self.check(["--expired"]))

    def test_missing_tags_or_wrong_firewall(self):
        self.add_vm()
        for tags in ([], TAGS[:1], TAGS + ["other"], dict.fromkeys(TAGS), None):
            self.instances[0]["tags"] = tags
            self.assertEqual(self.check(ok=False), [])
        self.instances[0].update(tags=TAGS, firewall_group_id="aabbccdd")
        self.assertEqual(self.check(ok=False), [])

    def test_only_exact_ids_and_valid_timestamps(self):
        for name in (NAME + "-extra", "gitcrab-e8-0-1", "other", NAME + "\n"):
            self.firewall["description"] = name
            self.assertEqual(self.check(["--expired"]), [])
        self.firewall["description"] = NAME
        self.firewall["date_created"] = "2026-01-01"
        self.assertEqual(self.check(ok=False), [])
        self.firewall.update(date_created=CREATED, id="../instances")
        self.assertEqual(self.check(ok=False), [])
        self.firewall.update(id="a1b2c3d4", rule_count=0)
        self.assertEqual(self.check(), [("import", GROUP, "a1b2c3d4"), ("destroy", GROUP)])

    def test_bad_args_or_missing_token(self):
        with patch.object(cleanup, "inventory") as items:
            for args in ([], ["--run", "1"], ["--run", "../", "--attempt", "1"], EXACT + ["--expired"]):
                self.check(args, ok=False)
            del os.environ["VULTR_API_KEY"]
            self.check(ok=False)
            items.assert_not_called()
