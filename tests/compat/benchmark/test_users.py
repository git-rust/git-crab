"""Offline controls for the W01 single-engine diagnostic."""

import unittest
from unittest.mock import patch

import ledger
import users
import users_local as local

IDS = {"owner": 17, "peer": 23}
HEADERS = {"Content-Type": "application/json", "X-Total": "1", "X-Page": "1", "X-Per-Page": "20",
           "X-Total-Pages": "1", "X-Next-Page": "", "X-Prev-Page": "", "Link": ["first", "last"]}
BASIC = dict(type=["object", "null"], required=["id", "username"],
             properties=dict(id=dict(type="integer"), username=dict(type="string")))
SCHEMAS = dict(basic=BASIC, basics={"type": "array", "items": {"$ref": "basic.json"}},
               public=dict(type="object", required=["active"], properties=dict(active=dict(type="boolean"))))


def account(actor):
    return dict(username=users.ACTORS[actor], id=IDS[actor], active=True)


class Users(unittest.TestCase):
    def setUp(self):
        self.rows = {row["case_id"]: row for row in users.plan()}
        self.prefs = {role: dict(user_id=value, id=None, emoji_skin_tone="default",
                                 view_diffs_file_by_file=False, show_whitespace_in_diffs=True)
                      for role, value in IDS.items()}
        self.state, self.records = {}, []

    def fixture(self, role, method, path, payload):
        if path == "/users":
            return 403, HEADERS, {}
        if path == "/users/17":
            return 200, HEADERS, account("owner")
        if path.startswith("/users?username="):
            return 200, HEADERS, [] if path.endswith("w01unused") else [account("peer")]
        if role == "anonymous":
            return 401, HEADERS, {}
        if path == "/user":
            return 200, HEADERS, account(role)
        self.assertEqual(path, "/user/preferences")
        if method == "PUT":
            self.assertEqual(role, "owner")
            if not payload or "jawn" in payload or payload.get("view_diffs_file_by_file") == 3:
                return 400, HEADERS, {}
            if payload.get("emoji_skin_tone") == "purple":
                return 400, HEADERS, {"error": users.ERROR}
            self.prefs[role].update(payload, id=44)
        return 200, HEADERS, self.prefs[role].copy()

    def stage(self, stage="seed", request=None):
        local.execute(stage, request or self.fixture, IDS, SCHEMAS, self.records, self.state)
        return {r["case_id"]: r for r in self.records if r["stage"] == stage}

    def test_selectors_profile_and_review(self):
        reviews = list(users.reviews())
        self.assertEqual(len(reviews), 5)
        self.assertEqual(len(self.rows), 35)
        self.assertCountEqual([c for row in reviews for c in row["scenario_ids"]], self.rows)
        self.assertEqual(len(set(ledger.plan_steps(users.profile()))), 49 * len(ledger.LEGS))
        for row in self.rows.values():
            self.assertRegex(row["selector"], r"^spec/requests/api/users(_preferences)?_spec\.rb#L[1-9]\d*$")
        self.assertEqual(users.target(self.rows["w01.folded.anonymous"], IDS), ("GET", "/users?username=SWAPREADER"))

    def test_local_only_positive_control_and_complete_replay(self):
        self.stage()
        self.stage("restart")
        self.assertEqual(len(self.records), 49)
        self.assertEqual(local.complete(self.records), "local_match")
        self.assertEqual(self.prefs["owner"]["emoji_skin_tone"], "dark")
        self.assertIs(self.prefs["owner"]["view_diffs_file_by_file"], False)
        for incomplete in (self.records[:-1], self.records + self.records[:1], self.records[::-1]):
            with self.assertRaises(ValueError):
                local.complete(incomplete)

    def test_failed_write_cannot_pass_even_for_default(self):
        def reject(role, method, path, payload):
            if payload and "emoji_skin_tone" in payload:
                return 400, HEADERS, {"error": "Expected diff preferences"}
            return self.fixture(role, method, path, payload)

        results = self.stage(request=reject)
        restarted = self.stage("restart")
        for tone in users.TONES:
            name = "w01.tone." + tone
            self.assertIs(results[name]["diff_preferences_only"], True)
            self.assertEqual(results[name]["outcome"], "difference")
            self.assertEqual(results[name + ".read"]["outcome"], "blocked")
        self.assertEqual(results["w01.invalid.tone"]["differences"], ["field.error"])
        self.assertEqual(restarted["w01.saved"]["outcome"], "blocked")
        self.assertEqual(local.complete(self.records), "difference")

    def test_restart_continuity_for_both_roles(self):
        self.stage()
        self.prefs["owner"].update(id=45, emoji_skin_tone="default")
        self.prefs["peer"]["show_whitespace_in_diffs"] = 1
        results = self.stage("restart")
        self.assertIn("changed_preference_id", results["w01.saved"]["differences"])
        self.assertIn("restart_changed", results["w01.saved"]["differences"])
        self.assertIn("peer_changed", results["w01.peer.unchanged"]["differences"])

    def test_no_response_values_in_diagnostic(self):
        body = {"username": "never-export", "extra-never-export": 1}
        for name, status in (("w01.self", 200), ("w01.invalid.tone", 400)):
            result = users.assess(self.rows[name], status, HEADERS, body, IDS, SCHEMAS)
            self.assertGreater(len(result["differences"]), 0)
            self.assertNotIn(b"never-export", ledger.encode(result))

    def test_relations_required_with_typed_ids(self):
        for body in (None, dict(id=True, username=users.ACTORS["owner"]), account("peer")):
            result = users.assess(self.rows["w01.detail"], 200, HEADERS, body, IDS, SCHEMAS)
            self.assertIn("identity", result["differences"])
        body = dict(users.DIFFS, user_id=IDS["peer"], view_diffs_file_by_file=1)
        result = users.assess(self.rows["w01.diff.read"], 200, HEADERS, body, IDS, SCHEMAS)
        self.assertCountEqual(result["differences"], ["field.view_diffs_file_by_file", "preference_owner"])

    def test_missing_null_bool_datetime_and_ref(self):
        rule = dict(type="object", required=["flag", "when"],
                    properties=dict(flag=dict(type="boolean"), when=dict(type=["null", "string"], format="date-time")))
        self.assertEqual(users.schema_errors(dict(when=None), rule, {}), ["/flag:missing"])
        self.assertEqual(users.schema_errors(dict(flag=0, when="yesterday"), rule, {}),
                         ["/flag:type", "/when:date-time"])
        self.assertEqual(users.schema_errors([{}], SCHEMAS["basics"], SCHEMAS),
                         ["/*/id:missing", "/*/username:missing"])
        with self.assertRaises(ValueError):
            users.schema_errors({}, {"$ref": "elsewhere.json"}, SCHEMAS)

    def test_list_cardinality_headers_and_media_type(self):
        row = self.rows["w01.exact"]
        self.assertIn("pagination", users.assess(row, 200, {"Content-Type": "application/json"},
                                               [account("peer")], IDS, SCHEMAS)["differences"])
        self.assertIn("count", users.assess(row, 200, HEADERS, [], IDS, SCHEMAS)["differences"])
        self.assertIn("media_type", users.assess(row, 200, {}, [], IDS, SCHEMAS)["differences"])

    def test_only_ordinary_distinct_identities(self):
        for patch_fields in (dict(id=17), dict(id=True), dict(id=0), dict(is_admin=True), dict(username="other")):
            replies = [(200, HEADERS, account("owner")), (200, HEADERS, account("peer") | patch_fields)]
            with patch.object(local, "observe", side_effect=replies), self.assertRaises(ValueError):
                local.actors(None, {})

    def test_write_guard_precedes_transport(self):
        for role, method, path in (("owner", "DELETE", "/user"), ("owner", "PUT", "/user"),
                                   ("peer", "PUT", "/user/preferences")):
            with self.assertRaises(ValueError):
                local.observe(None, {}, role, method, path)

    def test_unexpected_ce_pin_stops_before_measurement(self):
        with patch.object(users.ce_sources, "git", return_value=["git"]), \
                patch.object(users.subprocess, "check_output", return_value="0" * 40), self.assertRaises(ValueError):
            users.sources(None)


if __name__ == "__main__":
    unittest.main()
