import base64
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import lab

GROUP = "cb676a46-66fd-4dfb-b839-443f2e6c0b60"
INSTANCE = "4f0f12e5-1f84-404f-aa84-85f431ea5ec2"
NAME = "gitcrab-e8-123-2"
RULES = f"firewalls/{GROUP}/rules"
IP = "8.8.8.8"


def page(key, items, cursor=""):
    return {key: items, "meta": {"total": len(items), "links": {"next": cursor, "prev": ""}}}


class Provision(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        for key, value in {"host": "host-private", "host.pub": "host-public", "client": "client-private",
                           "client.pub": "client-public", "runner-ip": IP}.items():
            (self.base / key).write_text(value + "\n")
        self.plan = {"id": lab.PLAN, "vcpu_count": 8, "ram": 32768, "disk": 160, "hourly_cost": 0.329,
                     "location_cost": {}, "locations": ["fra"]}
        self.rule = {"ip_type": "v4", "protocol": "tcp", "port": "22", "subnet": IP, "subnet_size": 32}
        self.group = {"id": GROUP, "description": NAME, "instance_count": 0}
        self.vm = {"id": INSTANCE, "status": "active", "power_status": "running", "server_status": "ok",
                   "tags": list(reversed(lab.TAGS)), "label": NAME, "firewall_group_id": GROUP,
                   "main_ip": "1.1.1.1", "region": "fra", "plan": lab.PLAN, "os_id": 2284}
        self.responses = {
            "plans?per_page=500": page("plans", [self.plan]),
            "regions/fra/availability?type=voc": {"available_plans": [lab.PLAN]},
            "instances?per_page=500": page("instances", []),
            "firewalls?per_page=500": page("firewall_groups", []),
            RULES + "?per_page=500": page("firewall_rules", [dict(self.rule, action="accept")]),
        }
        self.posts = []
        self.polls = [{"instance": {"status": "pending"}}, {"instance": self.vm}]
        self.start_patch("lab.time.sleep")
        self.start_patch("sys.stdout", new_callable=io.StringIO)
        self.start_patch("lab.request", side_effect=self.api)

    def start_patch(self, *args, **kwargs):
        p = patch(*args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def api(self, method, path, payload=None):
        if method == "GET":
            if path == "instances/" + INSTANCE:
                return self.polls.pop(0)
            return self.responses[path]
        self.assertEqual(method, "POST")
        self.posts.append((path, payload))
        if path == "firewalls":
            return {"firewall_group": self.group}
        if path == RULES:
            return {"firewall_rule": self.rule}
        self.assertEqual(path, "instances")
        return {"instance": {"id": INSTANCE, "default_password": "unused"}}

    def test_one_vm_and_pinned_host_without_client_secret(self):
        lab.provision(self.base, NAME)
        self.assertEqual(self.posts[:2], [("firewalls", {"description": NAME}), (RULES, self.rule)])
        self.assertEqual(len(self.posts), 3)
        path, payload = self.posts[2]
        self.assertEqual(path, "instances")
        config = base64.b64decode(payload.pop("user_data"), validate=True).decode()
        self.assertEqual(payload, {
            "region": "fra", "plan": "voc-g-8c-32gb-160s-amd", "os_id": 2284, "label": NAME, "hostname": NAME,
            "tags": lab.TAGS, "firewall_group_id": GROUP, "backups": "disabled", "enable_ipv6": False,
            "ddos_protection": False, "activation_email": False, "user_scheme": "root",
        })
        self.assertTrue(config.startswith("#cloud-config\n"))
        cloud = json.loads(config.split("\n", 1)[1])
        self.assertEqual(cloud["ssh_keys"], {"ed25519_private": "host-private\n", "ed25519_public": "host-public"})
        self.assertFalse(cloud["ssh_pwauth"])
        self.assertFalse(cloud["allow_public_ssh_keys"])
        self.assertIn("client-public", config)
        self.assertNotIn("client-private", config)
        self.assertEqual((self.base / "known_hosts").read_text(), "1.1.1.1 host-public\n")
        self.assertEqual((self.base / "ip").read_text(), "1.1.1.1\n")

    def test_no_spend_for_unexpected_plan_or_regional_price(self):
        for change in ({"hourly_cost": 0.331}, {"location_cost": {"fra": {"hourly_cost": 0.45}}},
                       {"disk": 80}, {"ram": 8192}, {"vcpu_count": 4}, {"locations": ["ewr"]}):
            with self.subTest(change=change), patch.dict(self.plan, change), self.assertRaises(ValueError):
                lab.provision(self.base, NAME)
        self.responses["regions/fra/availability?type=voc"]["available_plans"] = []
        with self.assertRaises(ValueError):
            lab.provision(self.base, NAME)
        self.assertFalse(self.posts)

    def test_never_rent_over_a_previous_run_on_another_page(self):
        self.responses["instances?per_page=500"] = page("instances", [{"label": "unrelated"}], "a+/=")
        self.responses["instances?per_page=500&cursor=a%2B%2F%3D"] = page("instances", [dict(self.vm, label="old")])
        with self.assertRaises(ValueError):
            lab.provision(self.base, NAME)
        self.assertFalse(self.posts)

    def test_unexpected_firewall_blocks_paid_request(self):
        for rules in ([], [dict(self.rule, action="accept", subnet_size=0)], [self.rule, self.rule],
                      [dict(self.rule, action="accept", source="cloudflare")]):
            self.responses[RULES + "?per_page=500"] = page("firewall_rules", rules)
            with self.assertRaises(ValueError):
                lab.provision(self.base, NAME)
        self.assertNotIn("instances", [path for path, body in self.posts])

    def test_no_retry_after_ambiguous_create(self):
        def timeout(method, path, payload=None):
            result = self.api(method, path, payload)
            if path == "instances":
                raise TimeoutError
            return result

        with patch("lab.request", side_effect=timeout), self.assertRaises(TimeoutError):
            lab.provision(self.base, NAME)
        self.assertEqual(sum(path == "instances" for path, body in self.posts), 1)

    def test_no_ssh_if_server_changed(self):
        self.vm["firewall_group_id"] = ""
        with self.assertRaises(ValueError):
            lab.provision(self.base, NAME)
        self.assertFalse((self.base / "ip").exists())

    def test_no_provision_without_authorized_dispatch(self):
        env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
               "GITHUB_REPOSITORY": "git-rust/git-crab", "GITHUB_REF_PROTECTED": "true",
               "CONFIRMED": "true", "VULTR_API_KEY": "synthetic"}
        for key in env:
            with patch.dict(os.environ, {**env, key: ""}, clear=True), redirect_stderr(io.StringIO()):
                self.assertEqual(lab.main(), 2)
        self.assertFalse(self.posts)


class Transport(unittest.TestCase):
    def test_api_origin_auth_and_redaction(self):
        err = io.StringIO()
        with patch("lab.HTTPSConnection") as connection, patch.dict(os.environ, VULTR_API_KEY="synthetic"):
            response = connection.return_value.getresponse.return_value
            response.status = 403
            response.read.return_value = b'{"error":"sensitive"}'
            with self.assertRaises(ValueError), redirect_stderr(err):
                lab.request("POST", "instances", {"user_data": "private"})
            self.assertEqual(connection.call_args.args[0], "api.vultr.com")
            method, path, body, headers = connection.return_value.request.call_args.args
            self.assertEqual((method, path), ("POST", "/v2/instances"))
            self.assertEqual(headers["Authorization"], "Bearer synthetic")
            self.assertEqual(json.loads(body), {"user_data": "private"})
            self.assertEqual(err.getvalue(), "Vultr POST instances returned HTTP 403\n")

    def test_paginated_inventory_rejects_repeated_cursor(self):
        with patch("lab.request", return_value=page("firewall_groups", [], "again")), self.assertRaises(ValueError):
            list(lab.inventory("firewalls"))
