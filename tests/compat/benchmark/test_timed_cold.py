"""Exercise the cold application launch and first-request boundary offline."""
import unittest
from unittest.mock import patch

import ledger
import timed_cold as cold


def trial():
    record = dict(profile=cold.PROFILE, profile_sha256=cold.workload_profiles.PINS[cold.PROFILE],
                  driver_sha="d"*40, driver_dirty=False, binary_sha256="b"*64, source_sha_declared="a"*40,
                  stage="finished", postgres=170012, no_ci=True,
                  launch=dict(start_ns=100, listeners_ns=230, verified_ns=240),
                  request=dict(start_ns=260, end_ns=300, status=200, json=True, owner=True, received_bytes=71))
    record["summary"] = cold.assess(record)
    return record


def verify(record):
    return cold.verify(record, source_sha="a"*40, binary_sha256="b"*64)


class Cold(unittest.TestCase):
    def test_includes_listener_and_guard_times_without_subtraction(self):
        result = verify(ledger.decode(ledger.encode(trial())))
        self.assertEqual(result["elapsed_ns"], 200)
        self.assertEqual((result["listeners_ns"], result["verification_ns"], result["request_ns"]), (130, 10, 40))
        self.assertEqual(result["successful"], 1)
        self.assertEqual(result["sparse"], ["p50", "p95", "p99"])
        self.assertFalse(result["performance_approved"])

    def test_no_retry_after_failed_first_call(self):
        for key, value in (("status", 503), ("json", False), ("owner", False), ("received_bytes", 0)):
            r = trial()
            r["request"][key] = value
            r["summary"] = cold.assess(r)
            self.assertEqual(verify(r)["successful"], 0)

    def test_invalid_timestamps(self):
        for section, key, value in (("launch", "start_ns", True), ("launch", "listeners_ns", 90),
                                    ("launch", "verified_ns", 270), ("request", "start_ns", 200),
                                    ("request", "end_ns", 260)):
            r = trial()
            r[section][key] = value
            with self.assertRaises(ValueError):
                cold.assess(r)

    def test_untrusted_or_incomplete_runs(self):
        for k, v in (("driver_dirty", True), ("stage", "postcheck"), ("postgres", 160000),
                     ("no_ci", False), ("profile_sha256", "a"*64), ("binary_sha256", "c"*64),
                     ("source_sha_declared", "d"*40), ("profile", "unknown")):
            with self.subTest(key=k), self.assertRaises(ValueError):
                verify(trial() | {k: v})

    def test_reject_rewritten_summary_and_extra_probe(self):
        r = trial()
        r["summary"]["elapsed_ns"] -= 10
        with self.assertRaises(ValueError):
            verify(r)
        with self.assertRaises(ValueError):
            verify(trial() | {"warmup": [{}]})

    def test_single_owner_request_no_payload_or_credentials_saved(self):
        def reply(base, token, method, path, *, timeout, trace):
            self.assertEqual((base, method, path), ("http://127.0.0.1:8123", "GET", "/user"))
            trace["received_bytes"] = 37
            return 200, {"Content-Type": "application/json"}, dict(id=19, username="swapowner", note="canary")
        with patch.object(cold.local.client, "request", side_effect=reply) as get:
            r = trial()
            cold.first(None, 8123, "canary", r)
            get.assert_called_once()
            self.assertTrue(r["request"]["owner"])
            self.assertNotIn(b"canary", ledger.encode(r))

    def test_wrong_role_and_html_are_failures(self):
        def reply(*args, **kwargs):
            kwargs["trace"]["received_bytes"] = 51
            return 200, {"Content-Type": "text/html"}, dict(id=1, username="swapowner", is_admin=True)
        with patch.object(cold.local.client, "request", side_effect=reply):
            r = trial()
            cold.first(None, 8123, "canary", r)
            self.assertFalse(r["request"]["json"])
            self.assertFalse(r["request"]["owner"])


if __name__ == "__main__":
    unittest.main()
