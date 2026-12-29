"""Exercise cleanup against an in-memory Vultr account."""
import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from unittest.mock import patch

import cleanup


NOW = 1_800_000_000
EXACT = ["--run", "123", "--attempt", "2"]
NAME = "gitcrab-e8-123-2"
INSTANCE = "0a0953c6-b056-4f82-b125-29eaf4aeb73b"
FIREWALL = "cc9c1263-5a84-4ecf-a272-28e6c8b8d674"
VM = f"instances/{INSTANCE}"
FW = f"firewalls/{FIREWALL}"


def account():
    return {
        "instances": [dict(id=INSTANCE, label=NAME, firewall_group_id=FIREWALL,
                           tags=["git-rust-git-crab", "gitcrab-e8"],
                           date_created="2027-01-15T02:00:00Z")],
        "firewalls": [dict(id=FIREWALL, description=NAME, instance_count=1,
                           date_created="2027-01-15T02:00:00+00:00")],
    }


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.items = account()
        self.calls = []
        self.responses = {}
        self.enterContext(patch.object(cleanup, "inventory", side_effect=self.inventory))
        self.enterContext(patch.object(cleanup, "request", side_effect=self.request))
        self.enterContext(patch("time.sleep"))
        self.enterContext(patch("time.time", return_value=NOW))
        self.enterContext(patch.dict(os.environ, {"VULTR_API_KEY": "private-token"}))

    def inventory(self, kind):
        self.calls.append(("LIST", kind))
        yield from deepcopy(self.items[kind])

    def request(self, method, path):
        call = method, path
        self.calls.append(call)
        responses = self.responses.get(call)
        if responses:
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        kind, ident = path.split("/")
        rows = self.items[kind]
        item = next((row for row in rows if row["id"] == ident), None)
        if item is None:
            return None
        if method == "GET":
            return {"instance" if kind == "instances" else "firewall_group": deepcopy(item)}
        self.assertEqual(method, "DELETE")
        rows.remove(item)
        if kind == "instances":
            for firewall in self.items["firewalls"]:
                if firewall["id"] == item["firewall_group_id"]:
                    firewall["instance_count"] -= 1
        else:
            self.assertEqual(item["instance_count"], 0)
        return None

    def check(self, args=("--expired",), status=0):
        self.calls.clear()
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = cleanup.main(args)
        self.assertEqual(result, status, output.getvalue())
        for value in ("private-token", "private-response", "192.0.2.1"):
            self.assertNotIn(value, output.getvalue())
        return [path for method, path in self.calls if method == "DELETE"]

    def test_expired_order_confirmation_and_idempotence(self):
        self.assertEqual(self.check(), [VM, FW])
        self.assertEqual(self.calls, [
            ("LIST", "instances"), ("LIST", "firewalls"),
            ("GET", VM), ("DELETE", VM), ("GET", VM),
            ("LIST", "instances"), ("GET", FW), ("DELETE", FW), ("GET", FW),
            ("LIST", "instances"), ("LIST", "firewalls"),
        ])
        self.assertEqual(self.check(), [])

    def test_only_exact_attempt_including_partial_creation(self):
        self.items["instances"].clear()
        group = self.items["firewalls"][0]
        group.update(instance_count=0, date_created="2027-01-15T07:00:00Z")
        self.items["firewalls"].extend([
            dict(group, description="gitcrab-e8-123-3", id="a1b2c3d4"),
            dict(group, description="gitcrab-e8-124-2", id="a1b2c3d5"),
        ])
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(EXACT), [FW])

    def test_partial_labs(self):
        self.items["instances"].clear()
        self.items["firewalls"][0].update(id="a1b2c3d4", instance_count=0)
        self.assertEqual(self.check(), ["firewalls/a1b2c3d4"])
        self.items["instances"] = [dict(account()["instances"][0], firewall_group_id="")]
        self.assertEqual(self.check(), [VM])

    def test_both_resources_must_be_six_hours_old(self):
        for kind in self.items:
            with self.subTest(kind=kind):
                self.items = account()
                self.items[kind][0]["date_created"] = "2027-01-15T03:00:01+01:00"
                self.assertEqual(self.check(), [])
                self.assertEqual(self.check(EXACT), [VM, FW])

    def test_invalid_creation_does_not_establish_expiry(self):
        for stamp in ("2027-01-15T01:00:00", None, "invalid"):
            with self.subTest(stamp=stamp):
                self.items["firewalls"][0]["date_created"] = stamp
                self.assertEqual(self.check(status=1), [])

    def test_unrelated_names_are_ignored(self):
        for name in ("other", "gitcrab-e8-0123-2", "gitcrab-e8-123-02", NAME + "-extra", NAME + "\n"):
            with self.subTest(name=name):
                self.items["instances"][0]["label"] = name
                self.items["firewalls"][0]["description"] = name
                self.assertEqual(self.check(), [])

    def test_missing_or_extra_tags_block_the_whole_group(self):
        for tags in ([], ["gitcrab-e8"], cleanup.TAGS + ["extra"], dict.fromkeys(cleanup.TAGS), None):
            with self.subTest(tags=tags):
                self.items["instances"][0]["tags"] = tags
                self.assertEqual(self.check(EXACT, status=1), [])

    def test_ambiguous_names_and_invalid_resource_paths(self):
        for kind in self.items:
            with self.subTest(kind=kind):
                self.items = account()
                self.items[kind].append(dict(self.items[kind][0], id="3345e738-b1a1-4f2d-bdaa-2b084ea6d28f"))
                self.assertEqual(self.check(status=1), [])
                self.items = account()
                self.items[kind][0]["id"] = "../instances"
                self.assertEqual(self.check(status=1), [])
                self.assertFalse(any(method == "GET" for method, _ in self.calls))

    def test_cross_linked_or_shared_firewall_blocks_the_whole_group(self):
        instance = self.items["instances"][0]
        instance["firewall_group_id"] = "a1b2c3d4"
        self.assertEqual(self.check(EXACT, status=1), [])
        instance["firewall_group_id"] = FIREWALL
        self.items["instances"].append(dict(instance, id="unrelated", label="other", tags=[]))
        self.assertEqual(self.check(EXACT, status=1), [])
        self.items["instances"].remove(instance)
        self.items["firewalls"][0]["instance_count"] = 0
        self.assertEqual(self.check(EXACT, status=1), [])

    def test_firewall_needs_zero_confirmed_attachments(self):
        self.items["instances"].clear()
        for count in (1, "0", False, -1, None):
            with self.subTest(count=count):
                self.items["firewalls"][0]["instance_count"] = count
                self.assertEqual(self.check(status=1), [])

    def test_detachment_must_be_observed_before_firewall_delete(self):
        self.responses["GET", FW] = [{"firewall_group": deepcopy(self.items["firewalls"][0])}]
        self.assertEqual(self.check(), [VM, FW])
        self.assertEqual(self.calls.count(("GET", FW)), 3)

    def test_transient_failures_retry_with_a_fresh_read(self):
        self.responses["GET", VM] = [TimeoutError(), cleanup.Temporary()]
        self.responses["DELETE", VM] = [cleanup.Temporary()]
        self.assertEqual(self.check(), [VM, VM, FW])
        first = self.calls.index(("DELETE", VM))
        self.assertEqual(self.calls[first + 1], ("GET", VM))

    def test_changed_instance_after_retry_prevents_further_deletes(self):
        instance = self.items["instances"][0]
        for changes in (dict(label="other"), dict(tags=[]), dict(firewall_group_id=""),
                        dict(date_created="2027-01-15T00:00:00Z"), dict(id=FIREWALL)):
            with self.subTest(changes=changes):
                self.responses["GET", VM] = [{"instance": instance}, {"instance": instance | changes}]
                self.responses["DELETE", VM] = [cleanup.Temporary()]
                self.assertEqual(self.check(status=1), [VM])

    def test_new_attachment_prevents_delete_despite_stale_firewall_count(self):
        def inventory(kind):
            if kind == "instances" and ("DELETE", VM) in self.calls:
                yield dict(label="other", id="unrelated", firewall_group_id=FIREWALL)
            yield from self.inventory(kind)

        with patch.object(cleanup, "inventory", side_effect=inventory):
            self.assertEqual(self.check(status=1), [VM])

    def test_changed_firewall_description_prevents_delete(self):
        current = dict(self.items["firewalls"][0], description="other", instance_count=0)
        self.responses["GET", FW] = [{"firewall_group": current}]
        self.assertEqual(self.check(status=1), [VM])

    def test_firewall_reassignment_on_retry_blocks_delete(self):
        self.items["instances"].clear()
        firewall = self.items["firewalls"][0]
        firewall["instance_count"] = 0
        self.responses["GET", FW] = [{"firewall_group": firewall}]
        self.responses["DELETE", FW] = [cleanup.Temporary()]
        self.responses["GET", FW] += [{"firewall_group": dict(firewall, instance_count=1)}] * 20
        self.assertEqual(self.check(status=1), [FW])

    def test_unverified_removal_stops_dependent_cleanup(self):
        self.responses["DELETE", VM] = [None]
        self.assertEqual(self.check(status=1), [VM])
        self.assertLess(self.calls.count(("GET", VM)), 20)

    def test_missing_resource_path_needs_a_final_empty_inventory(self):
        self.responses["GET", FW] = [None]
        self.assertEqual(self.check(status=1), [VM])

    def test_failure_is_sanitized(self):
        self.responses["GET", VM] = [ValueError("private-response 192.0.2.1")]
        self.assertEqual(self.check(status=1), [])

    def test_invalid_args_and_missing_token_never_connect(self):
        for args in ([], ["--run", "123"], ["--expired", "--attempt", "2"],
                     ["--run", "1,other", "--attempt", "1"], ["--run", "2", "--attempt", "0"],
                     ["--run", "2", "--attempt", "1" * 11], ["--run", "1" * 21, "--attempt", "1"]):
            self.assertEqual(self.check(args, status=2), [])
            self.assertEqual(self.calls, [])
        del os.environ["VULTR_API_KEY"]
        self.assertEqual(self.check(status=2), [])
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
