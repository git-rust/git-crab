"""Offline disabled-builds controls for W02."""

import unittest
from urllib.parse import parse_qs, unquote, urlsplit

import ledger
import projects as p
import projects_local as local
import projects_policy as policy


def reply(body, status=200):
    headers = {"content-type": "application/json"}
    if isinstance(body, list):
        headers.update({"x-page": "1", "x-per-page": "1", "x-total": str(len(body))})
    return dict(status=status, headers=headers, body=body, transport=True)


class Policy(unittest.TestCase):
    def setUp(self):
        self.j = p.Journey(self.http, {"reporter": 7})
        self.j.objects.update({p.ROOT: 1, p.CHILD: 2, p.NESTED: 33})
        self.policy = policy.Policy(self.j)
        self.group = dict(
            id=3,
            parent_id=2,
            full_path=policy.GROUP,
            visibility="private",
            shared_runners_setting="enabled",
        )
        self.projects = {}
        self.runner = None
        self.edits = {}
        self.calls = []

    def http(self, role, method, url, data):
        label = self.j.rows[-1]["selector"]
        self.calls.append(label)
        answer = self.exchange(role, method, url, data)
        if label in self.edits:
            self.edits[label](answer)
        return answer

    def exchange(self, role, method, url, data):
        target = urlsplit(url)
        path = unquote(target.path.removeprefix("/api/v4/"))
        if path == "groups":
            self.assertEqual(data["parent_id"], 2)
            return reply(self.group.copy(), 201)
        if path.startswith("groups/"):
            self.assertIn(path[7:], ("3", policy.GROUP))
            if method == "PUT":
                self.assertEqual(data, {p.POLICY: p.SOFT})
                self.group.update(data)
                for obj in self.projects.values():
                    obj[p.SWITCH] = False
            return reply(self.group.copy())
        if path == "projects":
            self.assertEqual(data["namespace_id"], 3)
            self.assertEqual(data["builds_access_level"], "disabled")
            slug = policy.GROUP + "/" + data["path"]
            default = self.group[p.POLICY] == "enabled"
            obj = dict(
                p.CI,
                id=10 + len(self.projects),
                visibility="private",
                path_with_namespace=slug,
                shared_runners_enabled=data.get(p.SWITCH, default),
            )
            self.projects[slug] = obj
            return reply(obj.copy(), 201)
        if path.endswith("/members/all/7"):
            return reply(dict(id=7, username="reporter", access_level=20))
        if path == "user/runners":
            if role == "reporter" or data["runner_type"] == "instance_type":
                return reply(dict(message="denied"), 403)
            self.assertEqual(data["project_id"], 10)
            self.runner = dict(id=22, runner_type="project_type", paused=False, is_shared=False)
            return reply(dict(id=22, token="fixture-only"), 201)
        if path == "runners/verify":
            self.assertEqual(role, "anonymous")
            self.assertEqual(data["token"], "fixture-only")
            return reply(dict(id=22))
        if path.endswith("/runners"):
            self.assertIn(path, ("projects/10/runners", "projects/" + policy.CONTROL + "/runners"))
            if role != "owner":
                return reply(dict(message="denied"), 403 if role == "reporter" else 404)
            query = parse_qs(target.query)
            self.assertEqual(query["per_page"], ["1"])
            if self.runner and query["type"] == ["project_type"]:
                return reply([self.runner.copy()])
            return reply([])
        key = path.removeprefix("projects/")
        obj = next(v for k, v in self.projects.items() if key in (k, str(v["id"])))
        if method == "PUT":
            if role == "reporter":
                return reply(dict(message="denied"), 403)
            obj.update(data)
        return reply(obj.copy())

    def run_case(self):
        self.policy.seed()
        self.policy.verify("initial.verify")
        self.policy.verify("restart.verify")
        return {r["selector"]: r for r in self.j.rows}

    def test_inheritance_project_runner_and_inputs_are_distinct(self):
        rows = self.run_case()
        self.assertEqual(len(rows), len(self.j.rows))
        self.assertTrue(
            all(not r["differences"] and r["status"] != "blocked" for r in rows.values())
        )
        self.assertEqual(local.drift(self.j.rows), [])
        for name, value in (
            ("create.control", "missing"),
            ("create.on", True),
            ("create.off", False),
            ("omit", "missing"),
            ("null", "null"),
        ):
            self.assertEqual(rows["policy." + name]["sent"], value)
        self.assertEqual(rows["policy.null.readback"]["observed"], "null")
        self.assertIn("review", rows["policy.null.readback"])
        self.assertIs(rows["policy.cascade"]["observed"], False)
        self.assertIs(rows["restart.verify.policy.default.path"]["observed"], False)
        self.assertIs(rows["restart.verify.policy.override.id"]["observed"], True)
        self.assertNotIn(b"fixture-only", ledger.encode(self.j.rows))

    def test_runner_filter_is_bound_to_a_single_route(self):
        self.assertIn(
            "child%2Fpolicy%2Fcontrol/runners?type=instance_type",
            p.target(p.RUNNERS, policy.CONTROL, runner_type="instance_type"),
        )
        for route, kind in (
            (p.PROJECT, "instance_type"),
            (p.RUNNERS, None),
            (p.RUNNERS, "unknown"),
        ):
            with self.assertRaises(ValueError):
                p.target(route, 1, runner_type=kind)

    def test_no_project_from_wrong_parent(self):
        self.edits["policy.group.path"] = lambda a: a["body"].update(parent_id=1)
        rows = self.run_case()
        self.assertIn("parent_id", rows["policy.group.path"]["differences"])
        self.assertNotIn("policy.register", self.calls)
        self.assertNotIn("policy.create.control", self.calls)

    def test_cannot_rebind_existing_id(self):
        self.edits["policy.create.control"] = lambda a: a["body"].update(id=33)
        rows = self.run_case()
        self.assertIn("id", rows["policy.create.control"]["differences"])
        self.assertNotIn("policy.register", self.calls)

    def test_jobs_enabled_cannot_substitute_for_runner_policy(self):
        self.edits["policy.create.control"] = lambda a: a["body"].pop(p.SWITCH)
        rows = self.run_case()
        self.assertEqual(rows["policy.create.control"]["differences"], [p.SWITCH])
        self.assertEqual(rows["policy.create.control"]["related_issue"], 850)
        self.assertIn("policy.register", self.calls)

    def test_broken_build_state_blocks_registration(self):
        self.edits["policy.create.control.path"] = lambda a: a["body"].update(jobs_enabled=0)
        rows = self.run_case()
        self.assertIn("jobs_enabled", rows["policy.create.control.path"]["differences"])
        self.assertNotIn("policy.register", self.calls)

    def test_unconfirmed_soft_setting_blocks_dependent_creations(self):
        self.edits["policy.soft.path"] = lambda a: a["body"].update(shared_runners_setting=p.STRICT)
        rows = self.run_case()
        self.assertIn(p.POLICY, rows["policy.soft.path"]["differences"])
        self.assertNotIn("policy.create.override", self.calls)
        self.assertNotIn("policy.create.default", self.calls)

    def test_rejects_spurious_reporter_rights(self):
        self.edits["policy.reporter"] = lambda a: a["body"].update(access_level=40)
        rows = self.run_case()
        self.assertIn("access_level", rows["policy.reporter"]["differences"])
        self.assertNotIn("policy.denied.register", self.calls)
        self.assertNotIn("restart.verify.policy.reporter", self.calls)

    def test_restart_domain_and_scope_must_match(self):
        self.edits["restart.verify.policy.instance_type.id"] = lambda a: a["body"].append(
            self.runner
        )
        rows = self.run_case()
        row = rows["restart.verify.policy.instance_type.id"]
        self.assertIn("length", row["differences"])
        self.assertEqual(row["listed_type"], "project_type")
        self.assertEqual(local.drift(self.j.rows), ["policy.instance_type.id"])

    def test_no_raw_runner_values_in_receipt(self):
        self.edits["restart.verify.policy.project_type.path"] = lambda a: a["body"][0].update(
            runner_type="opaque", token="fixture-only"
        )
        rows = self.run_case()
        row = rows["restart.verify.policy.project_type.path"]
        self.assertIn("unexpected_token", row["differences"])
        self.assertEqual(row["listed_type"], "unknown")
        self.assertNotIn(b"fixture-only", ledger.encode(self.j.rows))
        self.assertNotIn(b"opaque", ledger.encode(self.j.rows))

    def test_empty_registration_is_a_difference(self):
        self.edits["policy.register"] = lambda a: a.update(body={})
        rows = self.run_case()
        self.assertIn("registration", rows["policy.register"]["differences"])
        self.assertNotIn("policy.verify", self.calls)

    def test_changed_path_cannot_lend_a_runner_list(self):
        self.edits["restart.verify.policy.control.path"] = lambda a: a["body"].update(id=999)
        rows = self.run_case()
        self.assertIn("id", rows["restart.verify.policy.control.path"]["differences"])
        self.assertNotIn("restart.verify.policy.project_type.path", self.calls)
        self.assertIn("restart.verify.policy.project_type.id", self.calls)

    def test_wrong_registration_identity_blocks_listing(self):
        self.edits["policy.verify"] = lambda a: a["body"].update(id=23)
        rows = self.run_case()
        self.assertIn("id", rows["policy.verify"]["differences"])
        self.assertNotIn("restart.verify.policy.project_type.id", self.calls)

    def test_omitted_update_must_not_reset_explicit_false(self):
        self.edits["policy.omit.readback"] = lambda a: a["body"].update(shared_runners_enabled=True)
        self.assertIn(p.SWITCH, self.run_case()["policy.omit.readback"]["differences"])

    def test_null_probe_does_not_hide_server_errors(self):
        self.edits["policy.null"] = lambda a: a.update(status=503)
        self.assertIn("status", self.run_case()["policy.null"]["differences"])

    def test_inherited_role_loss_blocks_denied_credit(self):
        self.edits["restart.verify.policy.effective"] = lambda a: a["body"].update(access_level=10)
        rows = self.run_case()
        self.assertEqual(rows["restart.verify.policy.reporter"]["status"], "blocked")

    def test_runner_from_denied_write_blocks_registration(self):
        self.edits["policy.empty"] = lambda a: a["body"].append(dict(id=23))
        rows = self.run_case()
        self.assertIn("length", rows["policy.empty"]["differences"])
        self.assertNotIn("policy.register", self.calls)

    def test_restart_rechecks_project_override(self):
        self.edits["restart.verify.policy.override.path"] = lambda a: a["body"].update(
            shared_runners_enabled=1
        )
        rows = self.run_case()
        self.assertIn(p.SWITCH, rows["restart.verify.policy.override.path"]["differences"])
        self.assertEqual(local.drift(self.j.rows), ["policy.override.path"])


if __name__ == "__main__":
    unittest.main()
