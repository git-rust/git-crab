"""Offline Terraform planning gates. No provider credentials or network access."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import lab


def page(kind, items, cursor="", total=None):
    return {kind: items, "meta": {"total": len(items) if total is None else total, "links": {"next": cursor}}}


class Provision(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(temp) / "vultr"
        self.base.mkdir()
        self.env = dict(RUNNER_TEMP=temp, MODE="smoke", GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="2",
                        GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main",
                        GITHUB_REPOSITORY="git-rust/git-crab", GITHUB_REF_PROTECTED="true",
                        CONFIRMED="true", VULTR_API_KEY="synthetic-key")
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.cloud = self.enterContext(patch("lab.cli", side_effect=self.cli))
        self.tf = self.enterContext(patch("lab.terraform", side_effect=self.terraform))
        self.name = "gitcrab-e8-123-2"
        self.group = dict(id="ab12cd34", description=self.name, instance_count=0)
        self.vm = dict(id="00000000-0000-0000-0000-000000000001", label=self.name, tags=lab.TAGS,
                       firewall_group_id=self.group["id"], main_ip="1.1.1.1", plan=lab.PLAN, region="fra")
        self.rules = [dict(id=1, source="", ip_type="v4", protocol="tcp", action="accept",
                           port="22", subnet="8.8.8.8", subnet_size=32)]
        self.plan = dict(id=lab.PLAN, vcpu_count=8, ram=32768, disk=160, hourly_cost=0.329,
                         location_cost={}, locations=["fra"])
        self.available = [lab.PLAN]
        self.instances = []
        self.groups = []
        self.actions = []
        self.vm_action = ["create"]
        for file in ("host", "host.pub", "client", "client.pub", "main.tf", ".terraform.lock.hcl", ".terraform"):
            (self.base / file).write_text("synthetic-" + file + "\n")
        (self.base / "runner-ip").write_text("8.8.8.8\n")

    def cli(self, *args):
        if args == ("regions", "availability", "fra"):
            return {"available_plans": {"available_plans": self.available}}
        if args[:2] == ("instance", "list"):
            return page("instances", self.instances)
        if args[:3] == ("firewall", "group", "list"):
            return page("firewall_groups", self.groups)
        self.assertEqual(args[:4], ("firewall", "rule", "list", self.group["id"]))
        return page("firewall_rules", self.rules)

    def terraform(self, work, command, *args):
        self.assertEqual(work, self.base / self.name)
        if command == "plan":
            self.assertEqual("-var=firewall_only=true" in args, not self.actions)
            return ""
        if command == "show":
            if self.actions:
                changes = [{"address": lab.VM, "change": {"actions": self.vm_action, "after": self.vm}}]
            else:
                changes = [{"address": addr, "change": {"actions": ["create"]}} for addr in [lab.GROUP, lab.RULE]]
            return json.dumps({"resource_changes": changes})
        if command == "output":
            self.assertEqual(args, ("-raw", "ipv4"))
            return "1.1.1.1"
        self.assertEqual(command, "apply")
        self.assertEqual(args[-1], "lab.tfplan")
        if self.actions:
            self.actions.append(lab.VM)
            self.instances.append(self.vm)
        else:
            self.actions.append(lab.GROUP)
            self.groups.append(self.group)
        return ""

    def check(self, expected):
        (self.base / "catalog.json").write_text(json.dumps(page("plans", [self.plan])))
        logs = io.StringIO()
        with redirect_stderr(logs), redirect_stdout(logs):
            self.assertEqual(lab.main(), expected, logs.getvalue())
        self.assertNotIn("synthetic-", logs.getvalue())
        return logs.getvalue()

    def test_two_saved_plans_and_pinned_ssh(self):
        self.check(0)
        self.assertEqual(self.actions, [lab.GROUP, lab.VM])
        self.assertEqual((self.base / "ip").read_text(), "1.1.1.1\n")
        self.assertEqual((self.base / "known_hosts").read_text(), "1.1.1.1 synthetic-host.pub\n")
        variables = json.loads((self.base / self.name / "lab.auto.tfvars.json").read_text())
        self.assertTrue(variables["confirmed"])
        self.assertEqual(variables["host_private"], "synthetic-host\n")
        self.assertNotIn("synthetic-client", variables.values())
        self.assertNotIn(self.env["VULTR_API_KEY"], variables.values())

    def test_dispatch_and_confirmation_required(self):
        for key in ("GITHUB_EVENT_NAME", "GITHUB_REF", "GITHUB_REF_PROTECTED", "GITHUB_REPOSITORY",
                    "CONFIRMED", "VULTR_API_KEY"):
            with self.subTest(key=key), patch.dict(os.environ, {key: ""}):
                self.check(2)
        self.tf.assert_not_called()
        self.cloud.assert_not_called()

    def test_firewall_only_has_no_compute_consent_or_keys(self):
        with patch.dict(os.environ, MODE="firewall", CONFIRMED="false"):
            self.assertIn("firewall verified", self.check(0))
        self.assertEqual(self.actions, [lab.GROUP])
        self.assertFalse((self.base / "ip").exists())
        variables = json.loads((self.base / self.name / "lab.auto.tfvars.json").read_text())
        self.assertFalse(variables["confirmed"])
        self.assertTrue(variables["firewall_only"])
        self.assertEqual(variables["host_private"], "")
        self.assertEqual(sum(call.args[1] == "plan" for call in self.tf.call_args_list), 1)

    def test_mode_and_billing_gate_must_agree(self):
        for mode, consent in (("firewall", "true"), ("smoke", "false"), ("other", "true"),
                              ("firewall", ""), ("firewall", "false ")):
            with self.subTest(mode=mode), patch.dict(os.environ, MODE=mode, CONFIRMED=consent):
                self.check(2)
        self.tf.assert_not_called()
        self.cloud.assert_not_called()

    def test_firewall_mode_refuses_unexpected_vm_in_plan(self):
        def extra_instance(work, command, *args):
            if command == "show":
                return json.dumps({"resource_changes": [{"address": addr, "change": {"actions": ["create"]}}
                                                        for addr in [lab.GROUP, lab.RULE, lab.VM]]})
            return self.terraform(work, command, *args)
        self.tf.side_effect = extra_instance
        with patch.dict(os.environ, MODE="firewall", CONFIRMED="false"):
            self.assertIn("unexpected Terraform changes", self.check(1))
        self.assertEqual(self.actions, [])

    def test_computed_source_matches_the_runner(self):
        self.rules[0]["source"] = "8.8.8.8/32"
        self.check(0)
        self.assertEqual(self.actions, [lab.GROUP, lab.VM])

    def test_no_spend_for_unexpected_plan_or_regional_price(self):
        for change in ({"hourly_cost": 0.331}, {"location_cost": {"fra": {"hourly_cost": 0.45}}},
                       {"disk": 80}, {"ram": 8192}, {"vcpu_count": 4}, {"locations": ["ewr"]}):
            with self.subTest(change=change), patch.dict(self.plan, change):
                self.check(1)
        self.available = []
        self.check(1)
        self.tf.assert_not_called()

    def test_collision_prevents_apply(self):
        self.instances.append(dict(self.vm, label="older"))
        self.check(1)
        self.instances.clear()
        self.groups.append(self.group)
        self.check(1)
        self.tf.assert_not_called()

    def test_ssh_rule_drift_blocks_vm(self):
        for change in (dict(subnet_size=0), dict(source="cloudflare"), dict(port="80"),
                       dict(source="0.0.0.0/0"), dict(source="8.8.8.9/32"), dict(source="8.8.8.8/24"),
                       dict(port="22:23"), dict(port="21:22"), dict(port=""), dict(action="drop")):
            with self.subTest(change=change), patch.dict(self.rules[0], change):
                self.assertIn("SSH rule", self.check(1))
                self.assertEqual(self.actions, [lab.GROUP])
                self.actions.clear()
                self.groups.clear()
        self.rules = []
        self.check(1)
        self.assertEqual(self.actions, [lab.GROUP])

    def test_failed_apply_reads_back_drift_but_never_continues(self):
        def failed(work, command, *args):
            result = self.terraform(work, command, *args)
            if command == "apply":
                raise lab.LabError("Terraform apply failed (exit 1)")
            return result
        self.tf.side_effect = failed
        self.rules[0].update(source="synthetic-private", subnet="192.0.2.2")
        log = self.check(1)
        self.assertIn("Terraform apply failed", log)
        self.assertIn("source", log)
        self.assertIn("subnet", log)
        self.assertNotIn("192.0.2.2", log)
        self.assertEqual(self.actions, [lab.GROUP])

    def test_replacement_and_wrong_plan_refused(self):
        self.vm_action = ["delete", "create"]
        self.check(1)
        self.assertEqual(self.actions, [lab.GROUP])
        self.groups.clear()
        self.actions.clear()
        self.vm_action = ["create"]
        self.vm["plan"] = "other"
        self.check(1)
        self.assertEqual(self.actions, [lab.GROUP])

    def test_never_retry_uncertain_vm_apply(self):
        def uncertain(work, command, *args):
            result = self.terraform(work, command, *args)
            if self.actions == [lab.GROUP, lab.VM]:
                raise lab.LabError("Terraform apply failed")
            return result
        self.tf.side_effect = uncertain
        self.assertIn("Terraform apply failed", self.check(1))
        self.assertEqual(self.actions, [lab.GROUP, lab.VM])
        self.assertFalse((self.base / "ip").exists())

    def test_wrong_firewall_prevents_ssh(self):
        self.vm["firewall_group_id"] = ""
        self.check(1)
        self.assertFalse((self.base / "known_hosts").exists())


class Inventory(unittest.TestCase):
    def test_distinguish_terraform_errors_without_leaking_provider_context(self):
        with patch.dict(os.environ, RUNNER_TEMP="."), patch("lab.subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stdout = "sensitive"
            for raw, reason in [
                ('Error: Resource postcondition failed\n  on main.tf line 120, in resource "vultr_firewall_rule" "ssh":',
                 "postcondition"),
                ("Error: Provider produced inconsistent result after apply\nWhen applying changes to "
                 "vultr_firewall_rule.ssh, provider returned an\nunexpected new value: Root object was present, "
                 "but now absent.", "absent"),
            ]:
                run.return_value.stderr = raw + "\nprivate"
                with self.assertRaises(lab.LabError) as error:
                    lab.invoke("terraform", "apply", cwd=Path("."), stage="Terraform apply")
                self.assertIn(reason, str(error.exception))
                self.assertIn(lab.RULE, str(error.exception))
                self.assertNotIn("sensitive", str(error.exception))
                self.assertNotIn("private", str(error.exception))

    def test_all_pages_and_opaque_cursor(self):
        pages = [page("instances", [{"id": 1}], "a+/=", 2), page("instances", [{"id": 2}], total=2)]
        with patch("lab.cli", side_effect=pages) as cli:
            self.assertEqual(lab.inventory("instances"), [{"id": 1}, {"id": 2}])
            self.assertIn("--cursor=a+/=", cli.call_args.args)

    def test_cli_null_slice_requires_an_explicit_zero_total(self):
        for count in (0, 1):
            with patch("lab.cli", return_value={"instances": None, "meta": {"total": count, "links": None}}):
                if count:
                    with self.assertRaises(lab.LabError):
                        lab.inventory("instances")
                else:
                    self.assertEqual(lab.inventory("instances"), [])

    def test_refuse_partial_and_duplicate_pages(self):
        for data in (page("instances", [], "again"), page("instances", [], total=1),
                     page("instances", [{"id": 1}, {"id": 1}])):
            with self.subTest(data=data), patch("lab.cli", return_value=data), self.assertRaises(lab.LabError):
                lab.inventory("instances")

    def test_safe_diagnostics_without_guessing_http_status(self):
        with patch.dict(os.environ, RUNNER_TEMP="."), patch("lab.subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "with vultr_instance.bench[0],\nsecret"
            run.return_value.stdout = "sensitive"
            with self.assertRaises(lab.LabError) as error:
                lab.invoke("terraform", "apply", cwd=Path("."), stage="Terraform apply")
            self.assertEqual(str(error.exception), "Terraform apply failed (exit 1 on vultr_instance.bench[0])")
            run.return_value.stderr = r'last error: "{\"status\": 429, \"error\": \"sensitive\"}"'
            with self.assertRaises(lab.LabError) as error:
                lab.invoke("vultr-cli", cwd=Path("."), stage="Vultr inventory")
            self.assertEqual(str(error.exception), "Vultr inventory failed (HTTP 429)")
