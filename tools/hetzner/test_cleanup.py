"""Exercise the cleanup command against an in-memory Hetzner project."""
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import cleanup


NOW = 1_800_000_000
SELECTOR = "managed_by=gitcrab-e8,repository=git-rust-git-crab"
EXACT = ["--run", "123", "--attempt", "2"]
PATHS = ["/v1/servers/1", "/v1/primary_ips/4", "/v1/firewalls/2", "/v1/ssh_keys/3"]


def group(run="123", attempt="2", born=NOW - 21600):
    info = {"name": f"gc-e8-{run}-{attempt}", "labels": {
        "managed_by": "gitcrab-e8", "repository": "git-rust-git-crab",
        "run_id": run, "attempt": attempt, "born": str(born)}}
    return {
        "servers": dict(deepcopy(info), id=1, created="2027-01-15T02:00:00Z"),
        "primary_ips": dict(deepcopy(info), id=4, type="ipv4", created="2027-01-15T02:00:00Z",
                            assignee_id=None, assignee_type="unassigned"),
        "firewalls": dict(deepcopy(info), id=2, applied_to=[]),
        "ssh_keys": dict(deepcopy(info), id=3),
    }


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.items = {k: [v] for k, v in group().items()}
        self.calls = []
        self.failures = {}
        self.start = patch.object(cleanup, "HTTPSConnection", side_effect=self.connect)
        self.client = self.start.start()
        self.addCleanup(self.start.stop)
        self.enterContext(patch.object(cleanup.time, "sleep"))
        self.enterContext(patch.object(cleanup.time, "time", return_value=NOW))
        self.enterContext(patch.dict(os.environ, {"HCLOUD_TOKEN": "private-token"}))

    def connect(self, host, timeout):
        self.assertEqual(host, "api.hetzner.cloud")
        self.assertGreater(timeout, 0)
        conn = Mock()
        conn.request.side_effect = lambda method, path, headers: self.route(conn, method, path, headers)
        return conn

    def route(self, conn, method, path, headers):
        self.assertEqual(headers["Authorization"], "Bearer private-token")
        url = urlsplit(path)
        root, version, kind, *ids = url.path.split("/")
        self.assertEqual((root, version), ("", "v1"))
        self.assertIn(kind, self.items)
        rows = self.items[kind]
        call = (method, url.path)
        self.calls.append(call)
        code, result = 200, {}
        failures = self.failures.get(call, [])
        if failures:
            code = failures.pop(0)
            if isinstance(code, Exception):
                raise code
            result = {"message": "private-response 192.0.2.1"}
        elif not ids:
            self.assertEqual(method, "GET")
            query = parse_qs(url.query)
            self.assertEqual(query["label_selector"], [self.selector])
            page = int(query["page"][0])
            result = {kind: rows[page - 1:page], "meta": {"pagination": {
                "page": page, "next_page": page + 1 if page < len(rows) else None}}}
        else:
            ident, = ids
            item = next((r for r in rows if str(r["id"]) == ident), None)
            if item is None:
                code = 404
            elif method == "GET":
                result = {kind[:-1]: item}
            else:
                self.assertEqual(method, "DELETE")
                rows.remove(item)
                code = 204 if kind != "servers" else 200
        response = conn.getresponse.return_value
        response.status = code
        response.read.return_value = b"" if code == 204 else json.dumps(result).encode()

    def check(self, args=("--expired",), ok=True):
        self.selector = SELECTOR + (",run_id=123,attempt=2" if args == EXACT else "")
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = cleanup.main(args)
        self.assertEqual(status == 0, ok)
        for value in ("private-token", "private-response", "192.0.2.1"):
            self.assertNotIn(value, output.getvalue())
        return [path for method, path in self.calls if method == "DELETE"]

    def test_expired_order_and_independent_confirmation(self):
        self.assertEqual(self.check(), PATHS)
        for path in PATHS:
            idx = self.calls.index(("DELETE", path))
            self.assertIn(("GET", path), self.calls[:idx])
            self.assertIn(("GET", path), self.calls[idx+1:])
        self.calls.clear()
        self.assertEqual(self.check(), [])

    def test_only_exact_attempt_including_partial_creation(self):
        self.items["servers"] = []
        self.items["primary_ips"] = []
        self.items["firewalls"] = [group(attempt="3")["firewalls"], group(run="124")["firewalls"]]
        self.items["ssh_keys"] = [group(born=NOW)["ssh_keys"]]
        self.assertEqual(self.check(EXACT), ["/v1/ssh_keys/3"])

    def test_server_creation_or_newer_birth_keeps_the_group_alive(self):
        self.items["servers"][0]["created"] = "2027-01-15T02:00:01+00:00"
        self.assertEqual(self.check(), [])
        self.items = {k: [v] for k, v in group(born=NOW - 21599).items()}
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(EXACT), PATHS)

    def test_key_and_firewall_ttl_without_creation_fields(self):
        self.items["servers"] = []
        self.items["primary_ips"] = []
        self.assertEqual(self.check(), ["/v1/firewalls/2", "/v1/ssh_keys/3"])

    def test_unrelated_rows_ignored_even_if_selector_returns_them(self):
        self.items["servers"] = []
        self.items["primary_ips"] = []
        self.items["firewalls"] = []
        key = self.items["ssh_keys"][0]
        self.items["ssh_keys"] = [
            dict(key, name="other"),
            dict(key, name="gc-e8-123-02"),
            dict(key, labels={}),
            *[dict(key, labels=key["labels"] | {field: "other"})
              for field in ("managed_by", "repository", "attempt", "run_id", "born", "extra")],
        ]
        self.assertEqual(self.check(), [])

    def test_pagination_is_complete_before_removing_anything(self):
        other = group("124")["primary_ips"]
        other["id"] = 5
        self.items = {"servers": [], "firewalls": [], "ssh_keys": [],
                      "primary_ips": [*self.items["primary_ips"], other]}
        self.assertEqual(self.check(), ["/v1/primary_ips/4", "/v1/primary_ips/5"])

    def test_primary_ip_is_already_gone_or_waits_for_detachment(self):
        route = self.route
        for auto_delete in (True, False):
            with self.subTest(auto_delete=auto_delete):
                self.calls.clear()
                self.items = {k: [v] for k, v in group().items()}
                ip = self.items["primary_ips"][0]
                ip.update(assignee_type="server", assignee_id=1)

                def detach(conn, method, path, headers):
                    if auto_delete and ("DELETE", PATHS[0]) in self.calls:
                        self.items["primary_ips"].clear()
                    elif ("GET", PATHS[1]) in self.calls:
                        ip.update(assignee_type="unassigned", assignee_id=None)
                    route(conn, method, path, headers)

                with patch.object(self, "route", detach):
                    self.assertEqual(self.check(), [PATHS[0], *PATHS[2:]] if auto_delete else PATHS)
                self.assertEqual(self.calls.count(("GET", PATHS[1])), 1 if auto_delete else 3)

    def test_reassigned_primary_ip_is_not_deleted_on_retry(self):
        delete = ("DELETE", PATHS[1])
        self.failures[delete] = [409]
        route = self.route

        def reassign(conn, method, path, headers):
            if delete in self.calls:
                self.items["primary_ips"][0].update(assignee_type="server", assignee_id=45)
            route(conn, method, path, headers)

        with patch.object(self, "route", reassign):
            self.assertEqual(self.check(EXACT, ok=False).count(PATHS[1]), 1)

    def test_primary_ip_requires_an_unassigned_ipv4_and_an_old_api_timestamp(self):
        self.items = {"servers": [], "firewalls": [], "ssh_keys": [], "primary_ips": []}
        for changes in ({"type": "ipv6"}, {"assignee_id": 45}, {"assignee_type": "server"},
                        {"assignee_type": "load_balancer", "assignee_id": 77}, {"created": None}):
            with self.subTest(changes=changes):
                self.items["primary_ips"] = [group()["primary_ips"] | changes]
                self.assertEqual(self.check(ok=False), [])
        self.items["primary_ips"] = [group()["primary_ips"] | {"created": "2027-01-15T02:00:01Z"}]
        self.assertEqual(self.check(), [])

    def test_attached_firewall_is_never_detached(self):
        self.items["servers"] = []
        self.items["firewalls"][0]["applied_to"] = [{"type": "server", "server": {"id": 99}}]
        self.assertNotIn("/v1/firewalls/2", self.check(EXACT, ok=False))

    def test_transient_failures_are_bounded_and_recheck_ownership(self):
        self.failures = {("GET", "/v1/servers"): [TimeoutError(), 429, 503],
                         ("DELETE", "/v1/servers/1"): [409]}
        deleted = self.check()
        self.assertEqual(deleted.count("/v1/servers/1"), 2)
        self.assertGreaterEqual(self.calls.count(("GET", "/v1/servers/1")), 3)

    def test_unverified_removal_stops_dependent_cleanup(self):
        self.failures = {("DELETE", "/v1/servers/1"): [200] * 100}
        self.assertEqual(self.check(ok=False), ["/v1/servers/1"])

    def test_no_redirect_or_unsanitized_error(self):
        for status in (301, 401, 403, 503):
            with self.subTest(status=status):
                self.calls.clear()
                self.failures = {("GET", "/v1/servers"): [status] * 100}
                self.assertEqual(self.check(ok=False), [])
                self.assertLess(len(self.calls), 20)

    def test_changed_ownership_after_retry_prevents_further_deletes(self):
        delete = ("DELETE", "/v1/servers/1")
        self.failures[delete] = [409]
        route = self.route

        def reassign(conn, method, path, headers):
            if delete in self.calls:
                self.items["servers"][0]["labels"]["attempt"] = "3"
            route(conn, method, path, headers)

        with patch.object(self, "route", reassign):
            self.assertEqual(self.check(ok=False), [delete[1]])

    def test_mixed_ages_and_colliding_names_are_not_a_safe_group(self):
        self.items["firewalls"][0]["created"] = "2027-01-15T02:00:01Z"
        self.assertEqual(self.check(), [])
        self.items["firewalls"][0]["labels"]["born"] = str(NOW - 100)
        self.assertEqual(self.check(EXACT, ok=False), [])
        self.items["firewalls"][0]["labels"] = {}
        self.assertEqual(self.check(EXACT, ok=False), [])

    def test_invalid_server_creation_is_not_replaced_by_a_label(self):
        for stamp in ("2027-01-15T01:00:00", None, "invalid"):
            self.items["servers"][0]["created"] = stamp
            self.assertEqual(self.check(ok=False), [])

    def test_missing_resource_path_needs_a_final_empty_inventory(self):
        self.failures[("GET", "/v1/ssh_keys/3")] = [404]
        self.assertEqual(self.check(ok=False), PATHS[:-1])

    def test_detachment_must_be_observed_before_firewall_delete(self):
        self.items["firewalls"][0]["applied_to"] = [{"type": "server", "server": {"id": 1}}]
        route = self.route

        def detach(conn, method, path, headers):
            if ("GET", "/v1/firewalls/2") in self.calls and self.items["firewalls"]:
                self.items["firewalls"][0]["applied_to"] = []
            route(conn, method, path, headers)

        with patch.object(self, "route", detach):
            self.assertEqual(self.check(), PATHS)
        self.assertEqual(self.calls.count(("GET", "/v1/firewalls/2")), 3)

    def test_invalid_args_and_missing_token_never_connect(self):
        for args in ([], ["--run", "123"], ["--expired", "--attempt", "2"],
                     ["--run", "1,other", "--attempt", "1"], ["--run", "2", "--attempt", "0"],
                     ["--run", "2", "--attempt", "1" * 11], ["--run", "1" * 21, "--attempt", "1"]):
            self.check(args, ok=False)
        del os.environ["HCLOUD_TOKEN"]
        self.check(ok=False)
        self.client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
