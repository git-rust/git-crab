"""R00 push history across project transfer and restart."""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import ledger
import pipelines_local
import rename
import rename_data as data
import rename_events as pages
import rename_local

FIRST = dict(
    id=8,
    author_id=3,
    project_id=23,
    push_data=dict(ref="main", ref_type="branch", commit_from=None, commit_to="a" * 40),
)
SECOND = dict(
    id=12,
    author_id=3,
    project_id=23,
    push_data=dict(
        ref="main", ref_type="branch", commit_from="a" * 40, commit_to="b" * 40
    ),
)


def read(verb, path, role, body, media):
    query = parse_qs(urlsplit(path).query, strict_parsing=True)
    assert (verb, urlsplit(path).path, role, body, media) == (
        "GET",
        "/api/v4/projects/23/events",
        "owner",
        None,
        None,
    )
    assert query["action"] == ["pushed"] and query["per_page"] == ["1"]
    index = int(query["page"][0]) - 1
    events = [FIRST, SECOND] if query["sort"] == ["asc"] else [SECOND, FIRST]
    return dict(status=200, body=deepcopy(events[index : index + 1]))


def run(fault=False, responder=read):
    j = rename.Journey(Mock(), {"owner": 3})
    j.client.request.side_effect = responder
    j.pid, j.start, j.head = 23, "a" * 40, "b" * 40
    j.tracked.update(push0=12, push1=8)
    for j.prefix in ("before", "moved", "initial.verify", "restart.verify"):
        j.record("events", "W06", 200, data.ROUTES["events"], 200)
        pages.observe(j, fault)
    return j


class EventPages(TestCase):
    def test_two_orders_and_empty_tail_at_all_boundaries(self):
        j = run()
        pages.check(j.rows, False)
        self.assertEqual(j.client.request.call_count, 24)
        self.assertFalse(any(r["differences"] for r in j.rows))
        self.assertEqual(pipelines_local.drift(j.rows), [])
        self.assertNotIn(j.head.encode(), ledger.encode(j.rows))

    def test_valid_repeated_page_is_detected_only_after_restart(self):
        j = run(True)
        pages.check(j.rows, True)
        self.assertEqual(pipelines_local.drift(j.rows), ["event_pages.asc.2"])
        (row,) = [r for r in j.rows if r["differences"]]
        self.assertEqual(row["differences"], ["event"])
        self.assertEqual(row["requested_page"], 1)
        self.assertEqual(row["domain"], "W06")

    def test_invalid_event_never_counts_as_a_page(self):
        for field in (
            "id",
            "project_id",
            "author_id",
            "ref",
            "ref_type",
            "commit_from",
            "commit_to",
        ):

            def wrong(*args):
                reply = read(*args)
                for event in reply["body"]:
                    target = event if field in event else event["push_data"]
                    target[field] = True
                return reply

            with self.subTest(field=field):
                rows = run(responder=wrong).rows
                self.assertEqual(sum(bool(r["differences"]) for r in rows), 16)

    def test_extra_or_missing_events_and_invalid_page_types(self):
        for value in (None, {}, [], [FIRST, SECOND], [None]):
            with self.subTest(value=type(value)):
                rows = run(responder=lambda *_: dict(status=200, body=value)).rows
                self.assertEqual(
                    sum(bool(r["differences"]) for r in rows), 16 if value == [] else 24
                )

    def test_repeated_page_must_be_the_same_real_event(self):
        count = 0

        def wrong(*args):
            nonlocal count
            count += 1
            result = read(*args)
            if count == 20:
                result["body"][0]["id"] = 98
            return result

        with self.assertRaises(ValueError):
            run(True, wrong)

    def test_schedule_rejects_missing_repeated_or_reordered_reads(self):
        rows = run().rows
        for changed in (rows[:-1], rows + rows[-1:], rows[::-1], rows[1:]):
            with self.assertRaises(ValueError):
                pages.check(changed, False)

    def test_wrong_owner_route_and_position_cannot_replace_a_page(self):
        for key, value in (
            ("domain", "W03"),
            ("role", "reporter"),
            ("route", None),
            ("requested_page", True),
        ):
            rows = run().rows
            rows[1][key] = value
            with self.assertRaises(ValueError):
                pages.check(rows, False)

    def test_fault_rejects_unrelated_event_failures(self):
        for pos in (0, 1, -1):
            rows = run(True).rows
            rows[pos]["differences"] = ["status"]
            with self.assertRaises(ValueError):
                pages.check(rows, True)

    def test_healthy_pages_cannot_prove_the_fault(self):
        with self.assertRaises(ValueError):
            pages.check(run().rows, True)

    def test_opt_in_requires_flag(self):
        with patch.object(rename_local, "rename_events") as probe:
            rename_local.verify_stage(Mock(), {"git_access": False}, "moved", 1)
            probe.observe.assert_not_called()
