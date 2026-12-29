"""D05. A pinned issue export must also match the source observed by the E8 clients."""
from pathlib import Path
import tempfile
import unittest

import conversion_copies as copies
import ledger
import test_conversion_copies as inputs


class IssueHistory(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.home/"source"
        self.source.mkdir()
        self.pins, self.raw = inputs.fixture(self.source)
        self.state = self.raw["rounds"]["A"]["state"]["ce"]

    def verify(self, rows, *, clone=False):
        data = rows if isinstance(rows, bytes) else b"".join(map(ledger.encode, rows))
        (self.source/"ce/issues").write_bytes(data)
        index = self.raw["exchange"]["checkpoint"]["sha256"]
        index["ce/issues"] = ledger.digest(data)
        (self.source/"SHA256SUMS").write_text(inputs.sums(index))
        record = ledger.encode(self.raw)
        pin = (record, ledger.digest(record))
        if clone:
            return copies.clone(self.source, self.home/"clone", pin, **self.pins)
        return copies.verify(self.source, pin, **self.pins)

    def test_gapped_ids_and_distinct_offsets_in_private_clone(self):
        rows = inputs.issue_rows()
        rows[0]["description_html"] = "private-" + "x"*4000
        self.assertGreater(len(ledger.encode(rows[0])), copies.LIMIT)
        rows[1]["description"] = ""
        result = self.verify(rows, clone=True)
        self.assertTrue(result["clone_verified"])
        self.assertEqual((result["ui_issues"], result["issue_state_events"]), (2, 44))
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertFalse(result["conversion_verified"] or result["release"])
        for value in ("private-", "e701234567", "2026-03-01", "Review **release**"):
            self.assertNotIn(value, str(result))

    def test_different_actor_in_single_event_blocks_clone_after_repinning(self):
        rows = inputs.issue_rows()
        rows[0]["resource_state_events"][21]["user_id"] = 2
        with self.assertRaises(ValueError):
            self.verify(rows, clone=True)
        self.assertFalse((self.home/"clone").exists())

    def test_manifest_projects_must_match_branch_rules_and_memberships(self):
        original = self.state["projects"]
        for change in (dict(ui=99), dict(git=11.0), dict(ci=12), dict(ui=5, ci=12), dict(ci=7, registry=5),
                       dict(git=7, registry=11)):
            self.state["projects"] = original | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.verify(inputs.issue_rows())

    def test_wrong_work_item_or_marker_observation(self):
        original = self.state["marker"]
        for change in (dict(id=3009), dict(iid=1), dict(project_id=7), dict(deleted=2), dict(outsider=200),
                       dict(retried=1)):
            self.state["marker"] = original | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.verify(inputs.issue_rows())
        self.state["marker"] = original
        for iid in (True, 1.0, 7):
            self.state["work_item"] = iid
            with self.assertRaises(ValueError):
                self.verify(inputs.issue_rows())

    def test_ui_read_must_match_scenario_and_export(self):
        original = self.state["ui"]
        for change in (dict(title="stale"), dict(description="missing"), dict(state="closed"), dict(outsider=200)):
            self.state["ui"] = original | change
            rows = inputs.issue_rows()
            rows[0].update(change)
            with self.assertRaises(ValueError):
                self.verify(rows)

    def test_both_issues_reference_one_project_namespace_and_owner(self):
        for index in (0, 1):
            for change in (dict(id=3002-index), dict(iid=3), dict(project_id=7), dict(author_id=2),
                           dict(author_id=True), dict(namespace_id=999), dict(imported_from=1), dict(title="stale"),
                           dict(confidential=True), dict(discussion_locked=True), dict(state_id=2), dict(closed_by_id=1)):
                rows = inputs.issue_rows()
                rows[index].update(change)
                with self.subTest(index=index, change=change), self.assertRaises(ValueError):
                    self.verify(rows)

    def test_no_extra_or_missing_rows_or_ambiguous_json(self):
        first, marker = map(ledger.encode, inputs.issue_rows())
        for data in (b"", first, marker+first, first+marker+marker, first+marker.rstrip(), first+b"\n"+marker,
                     first.replace(b'{"author_id":1', b'{"author_id":2,"author_id":1')+marker,
                     first+b" "*65536+marker):
            with self.assertRaises(ValueError):
                self.verify(data)

    def test_marker_cannot_receive_an_event_from_the_work_item(self):
        rows = inputs.issue_rows()
        moved = rows[0]["resource_state_events"].pop()
        rows[1]["resource_state_events"].append(moved | dict(issue_id=3002))
        with self.assertRaises(ValueError):
            self.verify(rows)

    def test_marker_must_have_no_events_or_premature_edit(self):
        for change in (dict(description="Updated after transfer"), dict(resource_state_events=[{}])):
            rows = inputs.issue_rows()
            rows[1].update(change)
            with self.assertRaises(ValueError):
                self.verify(rows)

    def test_reject_short_extra_or_reordered_history(self):
        rows = inputs.issue_rows()
        events = rows[0]["resource_state_events"]
        for altered in (events[:-2], events+events[:2], events[1:]+events[:1], events[2:]+events[:2]):
            rows[0]["resource_state_events"] = altered
            with self.assertRaises(ValueError):
                self.verify(rows)

    def test_per_event_scope_and_state(self):
        for change in (dict(id=5002), dict(id=5001), dict(user_id=True), dict(namespace_id=12),
                       dict(issue_id=3002), dict(state="closed"), dict(imported_from=1)):
            rows = inputs.issue_rows()
            rows[0]["resource_state_events"][1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.verify(rows)

    def test_incomplete_or_conflicting_event_provenance(self):
        for field in ("merge_request_id", "epic_id", "source_commit", "source_merge_request_id",
                      "close_after_error_tracking_resolve", "close_auto_resolve_prometheus_alert"):
            for missing in (True, False):
                rows = inputs.issue_rows()
                event = rows[0]["resource_state_events"][0]
                if missing:
                    del event[field]
                else:
                    event[field] = True
                with self.subTest(field=field, missing=missing), self.assertRaises((ValueError, KeyError)):
                    self.verify(rows)

    def test_ambiguous_or_reversed_timestamps(self):
        for stamp in ("2026-03-01T01:00:02", "2026-03-01T01:00:02.1234567Z", "2026-03-01T00:59:59Z",
                      "2026-03-01T10:00:01.123456+09:00", "2026-03-01T01:00:02+00:60"):
            rows = inputs.issue_rows()
            rows[0]["resource_state_events"][1]["created_at"] = stamp
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                self.verify(rows)

    def test_issue_time_must_include_offset_and_preserve_order(self):
        for change in (dict(created_at="2026-03-01T10:00:00"), dict(updated_at="2026-03-01T00:59:59+00:00"),
                       dict(created_at="2026-03-01T01:00:02Z")):
            rows = inputs.issue_rows()
            rows[0].update(change)
            with self.assertRaises(ValueError):
                self.verify(rows)

    def test_event_after_marker_creation_is_not_round_a_history(self):
        rows = inputs.issue_rows()
        rows[0]["resource_state_events"][-1]["created_at"] = "2026-03-01T01:04:01Z"
        with self.assertRaises(ValueError):
            self.verify(rows)


if __name__ == "__main__":
    unittest.main()
