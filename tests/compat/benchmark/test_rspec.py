"""Offline RSpec discovery, translation and paired evidence controls."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ingest
import ledger
import oracle
import rspec as rs
import rspec_users as users


def example(index, selection="ready"):
    return dict(
        id="./qa/specs/features/api/pr_spec.rb[1:%d:1]" % index,
        file="./qa/specs/features/shared_contexts/common.rb",
        line=12,
        included=["./qa/specs/features/api/pr_spec.rb:%d" % (index + 1)],
        title="reads one project",
        selection=selection,
        category="projects",
        tags=["requires_admin"],
        flags={"name": "sample"},
    )


class Catalog(unittest.TestCase):
    def test_pinned_ids(self):
        names = rs.pinned()
        self.assertEqual(len(names), 368)
        self.assertLessEqual(users.MAPPING.keys(), names)
        self.assertEqual(sum("/browser_ui/" in name for name in names), 275)

    def test_shared_definition_and_filtered_context(self):
        first, second = example(1), example(2, "filtered")
        rows = rs.resolve([second, first], {first["id"], second["id"]})
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["definition"], rows[1]["definition"])
        self.assertNotEqual(rows[0]["included"], rows[1]["included"])
        self.assertEqual(rows[0]["flags"], {"name": "sample"})
        counts = rs.totals(rows)["api"]
        self.assertEqual((counts["collected"], counts["skipped"], counts["unassigned"]), (2, 1, 2))
        self.assertEqual(counts["attempted"], 0)

    def test_pending_and_skipped_never_count_as_attempts(self):
        examples = [example(1), example(2, "pending"), example(3, "skipped")]
        rows = rs.resolve(examples, {e["id"] for e in examples})
        totals = rs.totals(rows)["api"]
        self.assertEqual((totals["skipped"], totals["attempted"]), (2, 0))
        self.assertTrue(all(row["result"] == "not_run" for row in rows))

    def test_zero_selected_duplicates_and_drift(self):
        for rows in (
            [],
            [example(1), example(1)],
            [example(2)],
            [example(1, "filtered")],
            [example(1, "skipped")],
            [example(1, "passed")],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                rs.resolve(rows, {example(1)["id"]})

    def test_invalid_source_and_unexpected_attempts(self):
        for field, value in (
            ("file", "../wrong.rb"),
            ("line", False),
            ("included", ["/tmp/test.rb:8"]),
        ):
            bad = example(1)
            bad[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                rs.resolve([bad], {bad["id"]})

    def test_mapped_source_line_drift(self):
        key = next(iter(users.MAPPING))
        row = dict(example(1), id=key, file=users.SOURCE)
        with self.assertRaises(ValueError):
            rs.resolve([row], {key})

    def test_missing_gem_is_a_blocker(self):
        with patch("rspec.subprocess.run", side_effect=FileNotFoundError("bundle")):
            with self.assertRaisesRegex(ValueError, "bundle"):
                rs.command(["bundle", "check"], Path("."), {}, "bundle")


class Users(unittest.TestCase):
    def setUp(self):
        self.scope = dict(
            format_version=1,
            ce_version="19.6.2",
            ce_sha=ledger.CE,
            gitcrab_sha="1" * 40,
            plan_sha256="2" * 64,
            approved=False,
            blockers={"missing_case": 1},
            behavioral_passes=0,
        )
        self.profile = [users.case(name) for name in users.MAPPING]
        self.run = dict.fromkeys(ledger.RUN_HASHES, "a" * 64)
        self.run.update(
            version=1,
            image_sha256=ledger.IMAGE_SHA256,
            run_id="offline",
            ce_sha=ledger.CE,
            gitcrab_sha=self.scope["gitcrab_sha"],
            source_dirty=False,
            driver_sha="3" * 40,
            plan_sha256=self.scope["plan_sha256"],
            scope_sha256=ledger.digest(ledger.encode(self.scope)),
            runtime="python3",
            fixture_seed="seed-42",
            clock="monotonic_ns",
        )
        self.bind()
        self.names = list(users.MAPPING)

    def bind(self):
        self.run["profile_sha256"] = ledger.digest(ledger.encode(self.profile))

    def produce(self, side, changed=None):
        def read(path, query):
            if path == "/api/v4/user":
                return 200, {"username": "private-owner"}
            self.assertEqual(path, "/api/v4/users")
            if changed and query.get("username") == "private-owner":
                return changed
            return 200, [] if query.get("username") == "absent" else [
                {"username": "private-owner", "id": 9}
            ]

        return users.produce(
            self.run, self.scope, self.profile, side, read, "private-owner", "absent"
        )

    def compare(self, ce=None, candidate=None):
        shards = [self.produce("reference", ce), self.produce("candidate", candidate)]
        self.assertNotIn(b"private-owner", ledger.encode(shards))
        records = list(ingest.collect(self.run, self.profile, shards))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "evidence"
            receipt = ledger.seal(out, self.run, self.scope, self.profile, records)
            events = ledger.verify(out, receipt)[3]
        return [
            oracle.compare_events(events, users.policy(name), leg="A", attempt=1)["status"]
            for name in self.names
        ]

    def test_paired_and_deliberately_changed_responses(self):
        self.assertEqual(self.compare(), ["match"] * 3)
        for changed in (
            (200, []),
            (200, [{}]),
            (200, [{"username": "private-owner"}] * 2),
            (200, [{"username": "wrong"}]),
            (404, {}),
        ):
            with self.subTest(response=changed):
                self.assertEqual(self.compare(candidate=changed), ["match", "difference", "match"])

    def test_failed_reference_cannot_be_a_match(self):
        for bad in ((500, {}), (200, [])):
            self.assertEqual(self.compare(ce=bad), ["match", "invalid_oracle", "match"])
            self.assertEqual(self.compare(ce=bad, candidate=bad)[1], "invalid_oracle")

    def test_refuse_wrong_role_client_leg_state_and_pins(self):
        for key, value in (
            ("client", "other"),
            ("role", "guest"),
            ("data_state", "other"),
            ("legs", ["C"]),
            ("case_id", "other"),
        ):
            original = deepcopy(self.profile)
            self.profile[0][key] = value
            self.bind()
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.produce("candidate")
            self.profile = original
        self.bind()
        self.run["source_dirty"] = True
        with self.assertRaises(ValueError):
            self.produce("candidate")

    def test_fixture_precondition_and_absent_name(self):
        with self.assertRaises(ValueError):
            users.produce(self.run, self.scope, self.profile, "reference", None, "owner", "owner")

    def test_unverified_owner_never_gets_credit(self):
        for side, state in (("reference", "invalid_oracle"), ("candidate", "lab_error")):
            calls = []

            def guest(path, query):
                calls.append(path)
                return 200, {"username": "guest"}

            shard = users.produce(
                self.run, self.scope, self.profile, side, guest, "owner", "absent"
            )
            self.assertEqual(calls, ["/api/v4/user"])
            self.assertEqual([r["event"]["state"] for r in shard["records"]], [state] * 3)

    def test_missing_transport_is_a_lab_blocker(self):
        def offline(*_):
            raise TimeoutError

        shard = users.produce(
            self.run, self.scope, self.profile, "candidate", offline, "owner", "absent"
        )
        self.assertEqual([r["event"]["state"] for r in shard["records"]], ["lab_error"] * 3)


if __name__ == "__main__":
    unittest.main()
