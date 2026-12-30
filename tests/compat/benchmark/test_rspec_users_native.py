"""Protocol controls with no server, user credentials or Ruby installation."""
import unittest
from unittest.mock import Mock, patch

import rspec_users_native as native

KEYS = list(native.users.MAPPING)


def frame(n, query=""):
    return {"id": KEYS[n], "method": "GET", "payload": None, "url": "/api/v4/users?" + query + "private_token="}


def results(states):
    return {"examples": [dict(id=key, line=native.users.MAPPING[key][1], result=state)
                         for key, state in zip(KEYS, states)]}


class UsersNative(unittest.TestCase):
    def test_short_reads_form_one_bounded_message(self):
        with patch.object(native.select, "select", return_value=([1], [], [])), \
                patch.object(native.os, "read", side_effect=[b'{"id":', b'1}', b'\n']):
            self.assertEqual(native.read_frame(Mock()), {"id": 1})

    def test_missing_truncated_oversize_or_extra_messages(self):
        for chunk in (b"", b"x"*4097, b"{}\n{}\n", b"{}\na", b"{bad}\n"):
            with patch.object(native.select, "select", return_value=([1], [], [])), \
                    patch.object(native.os, "read", return_value=chunk), self.assertRaises(ValueError):
                native.read_frame(Mock())

    def test_deadline_is_enforced(self):
        with patch.object(native.select, "select", return_value=([], [], [])), self.assertRaises(ValueError):
            native.read_frame(Mock())

    def test_allowed_targets(self):
        for i, query in enumerate(("", "username=swap-lab&", "username=" + "a"*20 + "&")):
            target = native.target(KEYS[i], frame(i, query))
            self.assertEqual(target, "/api/v4/users" + ("?" + query[:-1] if query else ""))

    def test_changed_name_order_and_client_fields(self):
        for n, data in ((0, frame(1)), (1, frame(1, "username=another&")), (2, frame(2, "username=abc&")),
                        (0, dict(frame(0), url="https://invalid.example/api/v4/users?private_token=")),
                        (0, dict(frame(0), url="/api/v4/users?private_token=x")),
                        (0, frame(0, "name=user&")), (0, dict(frame(0), method="POST")),
                        (0, dict(frame(0), payload={})), (0, dict(frame(0), extra=True))):
            with self.assertRaises(ValueError):
                native.target(KEYS[n], data)

    def test_success_preserves_only_the_requested_projection(self):
        body = [{"username": "swap-lab", "private": "do not log"}]
        reply = native.project(KEYS[1], 200, body)
        self.assertEqual(reply, {"status": 200, "body": [{"username": "swap-lab"}]})
        self.assertIsNone(native.project(KEYS[0], 200, body)["body"])
        self.assertNotIn("do not log", str(reply))

    def test_foreign_name_is_never_sent(self):
        projected = native.project(KEYS[1], 200, [{"username": "other"}])
        self.assertNotIn("other", str(projected))
        self.assertNotEqual(projected["body"], [{"username": "swap-lab"}])

    def test_changed_control_cannot_mask_an_existing_failure(self):
        for status, body in ((200, []), (500, [{"username": "swap-lab"}]), (200, [{"missing": "username"}])):
            with self.assertRaises(ValueError):
                native.project(KEYS[1], status, body, change=True)

    def test_wrong_response_type_does_not_turn_into_empty_list(self):
        for raw in (None, {}, "", 0, False):
            self.assertNotEqual(native.project(KEYS[2], 200, raw)["body"], [])

    def test_duplicate_accounts_are_not_collapsed(self):
        self.assertEqual(len(native.project(KEYS[1], 200, [{"username": "swap-lab"}]*2)["body"]), 2)

    def test_clean_and_changed_native_results(self):
        self.assertEqual(native.check(results(["passed"]*3), 0, False), "local_match")
        self.assertEqual(native.check(results(["passed", "failed", "passed"]), 1, True), "difference")

    def test_other_difference_stays_visible(self):
        self.assertEqual(native.check(results(["failed", "passed", "passed"]), 1, False), "difference")

    def test_unrelated_failures_never_satisfy_changed_control(self):
        for states in (["passed"]*3, ["failed", "passed", "passed"], ["failed"]*3):
            with self.assertRaises(ValueError):
                native.check(results(states), 1 if "failed" in states else 0, True)

    def test_empty_missing_pending_and_harness_exception(self):
        for states in ([], ["passed"], ["passed", "pending", "passed"], ["passed", "error", "passed"]):
            with self.assertRaises(ValueError):
                native.check(results(states), 1, False)

    def test_exit_and_identity_are_checked_separately(self):
        for key in ("id", "line", "extra"):
            data = results(["passed"]*3)
            data["examples"][1][key] = data["examples"][0].get(key)
            with self.assertRaises(ValueError):
                native.check(data, 0, False)
        with self.assertRaises(ValueError):
            native.check(results(["passed"]*3), 1, False)


if __name__ == "__main__":
    unittest.main()
