"""Offline controls for the T03 adapter and local GraphQL observation boundary."""

from copy import deepcopy
import unittest

import graphql_inventory as gi
import ledger


class Inventory(unittest.TestCase):
    def test_exact_pins(self):
        manifest = gi.identities()
        self.assertEqual(len(manifest["graphql_operations"]), 991)
        self.assertEqual(len(manifest["graphql_roots"]), 953)
        self.assertIn("getPageInfo", manifest["graphql_operations"])
        self.assertLessEqual(gi.REGRESSION.keys(), manifest["graphql_roots"])
        self.assertEqual(
            {i for items in gi.REGRESSION.values() for i in items},
            {728, 729, 730, 769, 772, 792, 825},
        )

    def test_zero_and_two_document_fallback(self):
        manifest = gi.identities()
        for ids in ([], ["currentUser", "getUser"], sorted(manifest["graphql_operations"])[:-1]):
            with self.assertRaises(ValueError):
                gi.require_ids(ids, "graphql_operations")

    def test_duplicate_and_substituted_root(self):
        ids = sorted(gi.identities()["graphql_roots"])
        for bad in (ids + [ids[0]], ids[:-1] + ["Query.notPinned"], ids[1:]):
            with self.assertRaises(ValueError):
                gi.require_ids(bad, "graphql_roots")

    def test_source_and_dynamic_schema_are_distinct(self):
        self.assertNotEqual(gi.CE_SOURCE, gi.CONTROL["ce_schema_sha256"])
        with self.assertRaises(ValueError):
            gi.reference(b'{"data":{"__schema":{}}}')

    def test_missing_and_repeated_roots(self):
        text = '              "name": "currentUser",'
        gi.check_root("Query.currentUser", text)
        for other in ("Mutation.issue", "Query.CurrentUser"):
            with self.assertRaises(ValueError):
                gi.check_root(other, text)

    def test_fallback_capture_and_mixed_pins(self):
        candidate = "1" * 40
        run = "3b20a501-722f-4197-a217-3363c299bdb5"
        binary = "2" * 64
        report = dict(
            candidate=candidate,
            upstream=ledger.CE,
            run=run,
            binary_sha256=binary,
            page_queries=len(gi.CONTROL["browser"]["observed_operations"]),
        )
        gi.check_origin(report, candidate, run, binary)
        for name, value in (
            ("upstream", "f" * 40),
            ("run", "other"),
            ("candidate", "e" * 40),
            ("binary_sha256", "f" * 64),
            ("page_queries", 2),
        ):
            with self.subTest(field=name), self.assertRaises(ValueError):
                gi.check_origin(dict(report, **{name: value}), candidate, run, binary)

    def test_current_user_and_anonymous_shape(self):
        data = {k: "redacted" for k in ("avatarUrl", "name", "username", "webUrl", "webPath")}
        data.update(id="gid://gitlab/User/7", username="test-owner")
        owner = gi.observe(200, {"data": {"currentUser": data}}, "owner", "test-owner")
        self.assertEqual(owner["status"], "observed")
        self.assertNotIn(b"test-owner", ledger.encode(owner))
        self.assertNotIn(b"redacted", ledger.encode(owner))
        self.assertEqual(
            gi.observe(200, {"data": {"currentUser": None}}, "anonymous", "x")["status"], "observed"
        )
        for changed in (
            dict(data, username="other"),
            dict(data, id=1),
            dict(data, id="gid://gitlab/User/not-a-number"),
            dict(data, webUrl=False),
            {},
            None,
        ):
            result = gi.observe(200, {"data": {"currentUser": changed}}, "owner", "test-owner")
            self.assertEqual(result["status"], "unexpected")

    def test_positive_schema_validation_cannot_erase_a_failure(self):
        for result in (
            dict(browser={"differences": 1}, local=None),
            dict(
                browser=None, local={"results": [{"status": "observed"}, {"status": "unexpected"}]}
            ),
        ):
            self.assertTrue(gi.failed(result))

    def test_errors_with_partial_data_remain_visible(self):
        error = {"message": "sensitive", "path": ["currentUser", "name"]}
        raw = {"data": {"currentUser": {"name": None}}, "errors": [error]}
        before = deepcopy(raw)
        result = gi.observe(200, raw, "owner", "actor")
        self.assertEqual(result["status"], "unexpected")
        self.assertEqual(result["error_paths"], [["currentUser", "name"]])
        self.assertEqual(result["shape"]["name"], "null")
        self.assertNotIn(b"sensitive", ledger.encode(result))
        self.assertEqual(raw, before)

    def test_null_is_not_an_absent_anonymous_result(self):
        for result in (
            {},
            {"data": {}},
            {"data": {"currentUser": False}},
            {"data": {"currentUser": None}, "errors": [{"message": "failure"}]},
        ):
            self.assertEqual(gi.observe(200, result, "anonymous", "x")["status"], "unexpected")


if __name__ == "__main__":
    unittest.main()
