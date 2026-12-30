"""R00 push history across project transfer and restart."""

from collections import Counter
from copy import deepcopy
from io import StringIO
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import ledger
import pipelines_local
import rename
import rename_data as data
import rename_events as pages
import rename_local
from rest_requests import DENIED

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
REPLACEMENT = dict(
    id=16,
    author_id=3,
    project_id=32,
    push_data=dict(ref="main", ref_type="branch", commit_from=None, commit_to="c" * 40),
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


def reclaimed(wrong_event=False, change=None, *, access=False):
    j = run()
    j.copy = 29
    j.tracked.update(replacement=32, replacement_tip="c" * 40)
    targets = {
        "23": ([FIRST, SECOND], {"owner"}),
        "29": ([], {"owner"}),
        "32": ([REPLACEMENT], {"owner"}),
        "qa-target%2Frenamed": ([FIRST, SECOND], {"owner", "maintainer"}),
        "swap-lab%2Fprivate-copy": ([], {"owner"}),
        "qa-source%2Forigin": ([REPLACEMENT], {"owner", "reporter"}),
    }

    def reply(verb, path, role):
        target = urlsplit(path)
        project = target.path.split("/")[4]
        assert verb == "GET" and target.path == f"/api/v4/projects/{project}/events"
        query = parse_qs(target.query, strict_parsing=True)
        page = int(query["page"][0])
        assert query == dict(action=["pushed"], sort=["asc"], per_page=["1"], page=[str(page)])
        events, readers = targets[project]
        if role in readers:
            response = dict(status=200, body=deepcopy(events[page - 1:page]), location=None)
        else:
            response = dict(status=404, body=deepcopy(DENIED), location=None)
        if change:
            change(j.prefix, project, page, role, response)
        return response

    j.client.request.reset_mock()
    j.client.request.side_effect = reply
    for j.prefix in ("reclaimed.initial", "reclaimed.restart"):
        pages.observe_claim(j, wrong_event, access=access)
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


class ReclaimedEvents(TestCase):
    def test_id_path_and_inherited_history_including_empty_tails(self):
        j = reclaimed()
        self.assertEqual(pages.check(j.rows, False, reclaimed=True), [])
        self.assertEqual(j.client.request.call_count, 34)
        self.assertEqual(j.tracked["replacement_push"], REPLACEMENT["id"])
        for stage in ("initial", "restart"):
            rows = [r for r in j.rows if r["selector"].startswith(f"reclaimed.{stage}.")]
            self.assertEqual(Counter(r["role"] for r in rows), {"owner": 12, "reporter": 2, "maintainer": 3})
            self.assertEqual(Counter(r["requested_project"] for r in rows), {"source": 9, "fork": 2, "replacement": 6})
            self.assertEqual(Counter(r["requested_page"] for r in rows), {1: 8, 2: 6, 3: 3})
        self.assertFalse(any(r["differences"] for r in j.rows))
        for value in (j.start, j.head, j.tracked["replacement_tip"], "push_data", "author_id"):
            self.assertNotIn(value.encode(), ledger.encode(j.rows))

    def test_another_real_singleton_first_push_is_a_difference(self):
        j = reclaimed(True)
        self.assertEqual(pages.check(j.rows, False, reclaimed=True, wrong_event=True),
                         ["claim_events.replacement.path.owner.1"])
        row, = [r for r in j.rows if r["differences"]]
        self.assertEqual(row["selector"], "reclaimed.restart.claim_events.replacement.path.owner.1")
        self.assertEqual((row["status"], row["requested_page"], row["requested_project"], row["differences"]),
                         (200, 1, "source", ["event"]))
        with self.assertRaises(ValueError):
            pages.check(j.rows, False, reclaimed=True)
        with self.assertRaises(ValueError):
            pages.check(reclaimed().rows, False, reclaimed=True, wrong_event=True)

    def test_control_needs_the_original_first_push_after_restart(self):
        for change in (dict(status=404), dict(location="/moved"), dict(body=[]), dict(body=[SECOND]),
                       dict(body=[REPLACEMENT]), dict(body=[dict(FIRST, id=70)])):
            calls = []

            def corrupt(stage, project, page, role, response):
                if stage == "reclaimed.restart" and (project, page, role) == ("qa-target%2Frenamed", 1, "owner"):
                    calls.append(page)
                    if len(calls) == 2:
                        response.update(change)

            with self.subTest(change=change), self.assertRaises(ValueError):
                reclaimed(True, corrupt)

    def test_replacement_event_id_must_be_distinct_positive_and_stable(self):
        for new_id in (None, True, FIRST["id"], SECOND["id"], 99):
            def corrupt(stage, project, page, role, response):
                if project in ("32", "qa-source%2Forigin") and page == 1:
                    if new_id != 99 or stage == "reclaimed.restart":
                        response["body"][0]["id"] = new_id

            with self.subTest(event=new_id):
                rows = reclaimed(change=corrupt).rows
                self.assertEqual(sum(bool(r["differences"]) for r in rows), 3 if new_id == 99 else 6)
                self.assertEqual(len(pages.check(rows, False, reclaimed=True)), 3 if new_id == 99 else 0)

    def test_single_replacement_event_does_not_prove_project_author_or_commit(self):
        for field, value in (("project_id", 23), ("author_id", 9), ("ref", "topic"), ("ref_type", "tag"),
                             ("commit_from", "a" * 40), ("commit_to", "b" * 40)):
            def corrupt(stage, project, page, role, response):
                if stage == "reclaimed.restart" and (project, page, role) == ("qa-source%2Forigin", 1, "reporter"):
                    item = response["body"][0]
                    target = item if field in item else item["push_data"]
                    target[field] = value

            with self.subTest(field=field):
                rows = reclaimed(change=corrupt).rows
                self.assertEqual(pages.check(rows, False, reclaimed=True), ["claim_events.replacement.path.reporter.1"])
                with self.assertRaises(ValueError):
                    pages.check(reclaimed(True, corrupt).rows, False, reclaimed=True, wrong_event=True)

    def test_missing_duplicate_and_extra_rows_including_fork_and_empty_tail(self):
        for project, page, body in (("23", 2, []), ("23", 2, [FIRST]), ("29", 1, [FIRST]),
                                    ("32", 1, None), ("32", 1, [None]), ("32", 1, [FIRST, SECOND]),
                                    ("32", 2, [REPLACEMENT])):
            def corrupt(stage, key, index, role, response):
                if stage == "reclaimed.restart" and (key, index) == (project, page):
                    response["body"] = body

            with self.subTest(project=project, page=page, body=body):
                rows = reclaimed(change=corrupt).rows
                self.assertEqual(len(pages.check(rows, False, reclaimed=True)), 1)
                self.assertEqual([r["differences"] for r in rows if r["differences"]], [["event"]])

    def test_strict_denials_for_other_groups_and_outsider(self):
        rows = reclaimed(access=True).rows
        self.assertEqual(pages.check(rows, False, reclaimed=True, access=True), [])
        denied = [r for r in rows if r["status"] == 404]
        self.assertEqual(Counter(r["role"] for r in denied), {"outsider": 6, "reporter": 4, "maintainer": 4})
        self.assertEqual({r["denial_shape"] for r in denied}, {"project"})
        self.assertFalse(any(r["differences"] for r in rows))
        for change in (dict(status=200), dict(location="/moved"), dict(body=[FIRST]),
                       dict(body=dict(message="Not found")), dict(body=dict(DENIED, id=23))):
            def corrupt(stage, project, page, role, response):
                if stage == "reclaimed.restart" and project == "qa-source%2Forigin" and role == "maintainer":
                    response.update(change)

            with self.subTest(change=change):
                rows = reclaimed(change=corrupt, access=True).rows
                self.assertEqual(pages.check(rows, False, reclaimed=True, access=True),
                                 ["claim_events.replacement.path.maintainer.1"])
                with self.assertRaises(ValueError):
                    pages.check(reclaimed(True, corrupt, access=True).rows, False, reclaimed=True,
                                wrong_event=True, access=True)

    def test_missing_duplicate_reordered_or_misbound_claim_probes_are_incomplete(self):
        rows = reclaimed(access=True).rows
        for damaged in (rows[:-1], rows + rows[-1:], rows[:-2] + rows[-2:][::-1], rows[:-24]):
            with self.assertRaises(ValueError):
                pages.check(damaged, False, reclaimed=True, access=True)
        for change in (dict(role="owner"), dict(domain="W03"), dict(route=None), dict(requested_project="fork"),
                       dict(denial_shape="generic"), dict(denial_shape="unexpected"), dict(denial_shape="private"),
                       dict(requested_page=True), dict(status=True), dict(expected_status=200), dict(status=200)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                pages.check(rows[:-1] + [rows[-1] | change], False, reclaimed=True, access=True)
        with self.assertRaises(ValueError):
            pages.check(rows, False, reclaimed=True)
        with self.assertRaises(ValueError):
            pages.check(reclaimed().rows, False)
        with self.assertRaises(ValueError):
            pages.check(run().rows, False, access=True)
        with self.assertRaises(ValueError):
            pages.check(run().rows, False, wrong_event=True)

    def test_generic_not_found_is_a_stable_difference_before_and_after_restart(self):
        def generic(stage, project, page, role, response):
            if response["status"] == 404:
                response["body"] = {"message": "Not found"}

        rows = reclaimed(change=generic, access=True).rows
        self.assertEqual(pages.check(rows, False, reclaimed=True, access=True), [])
        self.assertEqual([(r["denial_shape"], r["differences"]) for r in rows if r["differences"]],
                         [("generic", ["hidden"])] * 14)
        self.assertNotIn(b"Not found", ledger.encode(rows))

    def test_incomplete_cli_options_fail_before_accessing_the_binary(self):
        args = ["rename_local.py", "--source-sha", "rev", "--binary-sha256", "digest",
                "--binary", "bin", "--scope", "lock", "--ce-source", "ce", "--out", "out"]
        for options in (["--reclaim-events", "--event-pages"], ["--reclaim-events", "--reclaim-path"],
                        ["--reclaim-event-access"], ["--fault", "wrong-reclaimed-event"]):
            with self.subTest(options=options), patch("sys.argv", args + options), patch("sys.stderr", StringIO()) as err:
                with self.assertRaises(SystemExit) as result:
                    rename_local.main()
                self.assertEqual(result.exception.code, 2)
                self.assertIn("requires", err.getvalue())
