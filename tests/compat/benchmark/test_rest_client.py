"""T02 transport, origin and single-engine regression controls without sockets."""

from dataclasses import dataclass
from email.message import Message
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import ledger
import rest_branches as adapter
import rest_client as client
import rest_local as local
import rest_requests as plan
from test_rest import ORIGINS, OID, fetch


@dataclass(frozen=True)
class Lease:
    base: str
    owner: str
    database: str
    repositories: str


def leases():
    origins, keys = {}, {}
    for side, base in ORIGINS.items():
        lease = Lease(base, side, side + "-db", side + "-repos")
        origins[side] = SimpleNamespace(lease=lease, verify=Mock(return_value=lease))
        keys[side] = dict(reporter=side + "-reader", outsider=side + "-other", anonymous="")
    return origins, keys


def mock_response(status, raw):
    headers = Message()
    headers.add_header("Content-Type", "application/json")
    headers.add_header("Set-Cookie", "unused")
    return SimpleNamespace(status=status, headers=headers, read=Mock(return_value=raw))


class Transport(unittest.TestCase):
    def setUp(self):
        self.origins, self.tokens = leases()
        mock = patch.object(client.http.client, "HTTPConnection")
        self.addCleanup(mock.stop)
        self.connect = mock.start()
        self.conn = self.connect.return_value
        self.response = mock_response(404, ledger.encode(plan.DENIED))
        self.conn.getresponse.return_value = self.response

    def callback(self):
        return client.pair(self.origins, self.tokens, lambda side, role: (True, []))

    def test_role_credentials_only_reach_current_origin(self):
        get = self.callback()
        result = get("candidate", "outsider", plan.PATH)
        self.assertEqual(result["status"], 404)
        self.assertEqual((result["method"], result["request"]), ("GET", plan.PATH))
        self.assertEqual(result["headers"], {"content-type": "application/json"})
        self.connect.assert_called_once_with("127.0.0.1", 10102, timeout=12)
        self.assertEqual(self.conn.request.call_args.args[-1]["PRIVATE-TOKEN"], "candidate-other")
        self.assertNotIn("candidate-other", str(result))
        get("reference", "anonymous", plan.PATH)
        self.assertNotIn("PRIVATE-TOKEN", self.conn.request.call_args.args[-1])
        self.assertEqual(self.conn.close.call_count, 2)

    def test_lease_change_after_construction(self):
        get = self.callback()
        self.origins["candidate"].verify.return_value = None
        with self.assertRaises(ValueError):
            get("candidate", "anonymous", plan.PATH)
        self.connect.assert_not_called()

    def test_local_foreign_and_overlapping_origins(self):
        for base in ("https://example.invalid", "http://127.0.0.1:22", "http://127.0.0.1:66666",
                     "http://127.0.0.1:9000/path", "http://a@127.0.0.1:9000", ORIGINS["reference"]):
            lease = Lease(base, "owner2", "db2", "repos2")
            self.origins["candidate"] = SimpleNamespace(lease=lease, verify=Mock(return_value=lease))
            with self.subTest(base), self.assertRaises(ValueError):
                self.callback()
        self.connect.assert_not_called()

    def test_separate_instances_and_credentials_required(self):
        candidate = self.origins["candidate"]
        candidate.lease = Lease(ORIGINS["candidate"], "other", self.origins["reference"].lease.database, "repos")
        candidate.verify.return_value = candidate.lease
        with self.assertRaises(ValueError):
            self.callback()
        self.origins, self.tokens = leases()
        self.tokens["reference"]["reporter"] = self.tokens["candidate"]["reporter"]
        with self.assertRaises(ValueError):
            self.callback()
        self.connect.assert_not_called()

    def test_only_exact_role_targets(self):
        get = self.callback()
        for path in (plan.PATH + "?per_page=a", "/api/v4/user", "//example.invalid", "../projects"):
            with self.subTest(path), self.assertRaises(ValueError):
                get("candidate", "outsider", path)
        self.connect.assert_not_called()

    def test_head_whitelist_and_unexpected_bytes(self):
        request = self.callback()
        for role, target, verb in (("reporter", plan.PATH, "HEAD"),
                                   ("reporter", plan.PATH + "/main", "DELETE"),
                                   ("anonymous", plan.PATH + "/unknown", "HEAD")):
            with self.subTest(role=role, target=target, verb=verb), self.assertRaises(ValueError):
                request("candidate", role, target, verb)
        self.connect.assert_not_called()
        self.response.status = 204
        self.response.read.return_value = b""
        self.assertIsNone(request("candidate", "reporter", plan.PATH + "/main", "HEAD")["body"])
        self.response.read.return_value = b"null"
        self.assertIsNotNone(request("candidate", "reporter", plan.PATH + "/main", "HEAD")["body"])

    def test_no_follow_and_duplicate_header_preserved(self):
        self.response.status = 302
        self.response.headers.add_header("Location", "https://example.invalid")
        self.response.headers.add_header("Link", "one")
        self.response.headers.add_header("Link", "two")
        result = self.callback()("candidate", "anonymous", plan.PATH)
        self.assertEqual(result["status"], 302)
        self.assertEqual(result["headers"]["link"], ["one", "two"])
        self.assertEqual(result["headers"]["location"], "https://example.invalid")
        self.connect.assert_called_once()

    def test_non_json_and_oversize(self):
        self.response.read.return_value = b"invalid JSON"
        get = self.callback()
        self.assertIn("non_json", get("candidate", "anonymous", plan.PATH)["body"])
        self.response.read.return_value = b"x" * (client.BOUND + 1)
        with self.assertRaises(OSError):
            get("candidate", "anonymous", plan.PATH)
        self.assertEqual(self.conn.close.call_count, 2)

    def test_observer_must_supply_results(self):
        get = client.pair(self.origins, self.tokens, lambda *args: (True, None))
        with self.assertRaises(ValueError):
            get("candidate", "anonymous", plan.PATH)

    def test_real_transport_contract_reaches_ledger_observations(self):
        def respond():
            method, path, _, headers = self.conn.request.call_args.args
            port = self.connect.call_args.args[1]
            side = "reference" if port == 10101 else "candidate"
            token = headers.get("PRIVATE-TOKEN", "")
            role = next(k for k, v in self.tokens[side].items() if v == token)
            sample = fetch(side, role, path, method)
            response = mock_response(sample["status"], b"" if method == "HEAD" else ledger.encode(sample["body"]))
            for name, value in sample["headers"].items():
                if name != "Content-Type":
                    response.headers.add_header(name, value)
            return response
        self.conn.getresponse.side_effect = respond
        rows = adapter.collect("run", self.callback())
        self.assertEqual(self.connect.call_count, 104)
        self.assertEqual(sum(event["state"] == "observed" for event, _ in rows), 104)
        self.assertEqual(sum(call.args[0] == "HEAD" for call in self.conn.request.call_args_list), 10)
        self.assertTrue(all(event["state"] == "blocked" for event, _ in rows if event["leg"] != "A"))


class Single(unittest.TestCase):
    def test_private_status_is_insufficient(self):
        step = adapter.policy(plan.profile()[2], OID)["steps"][0]
        body = fetch("candidate", "anonymous", plan.PATH)
        body["body"] = {"message": "unrecognized private diagnostic"}
        result = local.inspect(body, step, ORIGINS["candidate"], plan.PATH, "rest.branches.offset.anonymous")
        self.assertEqual(result["differences"], ["/body"])
        self.assertEqual(result["observed_error"], "other")
        self.assertNotIn("private diagnostic", str(result))

    def test_empty_filter_keeps_page_one(self):
        step = adapter.policy(plan.profile()[0], OID)["steps"][3]
        target = plan.targets("reporter", plan.ROUTE)["empty"]
        body = fetch("candidate", "reporter", target)
        def differences():
            return local.inspect(body, step, ORIGINS["candidate"], target, "rest.branches.offset.reporter")["differences"]
        self.assertFalse(differences())
        body["headers"]["x-total-pages"] = "0"
        del body["headers"]["X-Total-Pages"]
        self.assertIn("/headers/x-total-pages", differences())

    def test_single_does_not_call_pair_or_invent_ce(self):
        origin = SimpleNamespace(base=ORIGINS["candidate"])
        credentials = dict(reporter="test", outsider="other", anonymous="", maintainer="maint")
        def request(obj, key, path, *, head):
            role = next(k for k, v in credentials.items() if v == key)
            return fetch("candidate", role, path.replace("/projects/42/", "/projects/swap-lab%2Fsample/"),
                         "HEAD" if head else "GET")
        with patch.object(client, "exchange", side_effect=request), patch.object(client, "pair") as pair:
            rows, _ = local.read(origin, credentials, OID, 42)
        self.assertEqual(len(rows), 55)
        self.assertEqual({row["id"] for row in rows}, set(plan.ROUTES))
        self.assertEqual([(r["role"], r["step"]) for r in rows if r["route"] == "id"],
                         [("maintainer", "malformed"), ("anonymous", "private")])
        self.assertTrue(all(not row["differences"] for row in rows))
        pair.assert_not_called()


if __name__ == "__main__":
    unittest.main()
