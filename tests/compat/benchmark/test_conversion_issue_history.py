"""D05. Check target history even when a flat event comparison would pass."""

from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import conversion_issue_history as history
import conversion_keys as keys
import ledger
import test_conversion_copies as inputs


CLOSE = "2026-03-02T00:00:01.123456+00:00"


def stored(item):
    issues = [dict(id=100+row["iid"], iid=row["iid"], project=12, owner=item.owner, name="d05-12",
                   run=item.run, source=row["id"], origin="none", author=item.owner, title=row["title"],
                   description=row["description"] or "", null_description=row["description"] is None,
                   created=row["created_at"], updated=row["updated_at"], closed=False, closed_at=None, by=None)
              for row in item.issues]
    events = [dict(id=101+3*i, issue=101, source=row["id"], author=item.owner, state=row["state"],
                   created=row["created_at"], commit=None)
              for i, row in enumerate(item.issues[0]["resource_state_events"])]
    return dict(counts=[2, 2, 44], issues=issues, events=events)


def closed(before):
    result = deepcopy(before)
    work = result["issues"][0]
    work.update(closed=True, by=work["author"], closed_at=CLOSE, updated=CLOSE)
    result["events"].append(dict(id=500, issue=101, source=None, author=work["author"],
                                 state="closed", created="2026-03-02T00:00:02Z", commit=None))
    result["counts"][-1] += 1
    return result


class ImportHistory(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = self.home/"source"
        folder.mkdir()
        _, self.raw = inputs.fixture(folder)
        self.folder = folder/"ce"
        self.accounts = keys.expected(self.folder, self.raw)
        self.item = history.plan(self.folder, self.raw, self.accounts)
        self.before = stored(self.item)
        self.after = closed(self.before)

    def test_target_ids_are_local_and_source_history_keeps_its_offsets_and_gaps(self):
        self.before["issues"][0]["created"] = "2026-03-01T01:00:00Z"
        history.reconcile(self.item, self.before)
        history.after_close(self.before, closed(self.before), history.instant(CLOSE))
        self.assertNotEqual(self.before["issues"][0]["id"], self.item.issues[0]["id"])
        self.assertEqual(self.before["events"][-1]["source"], 5088)

    def test_replaced_export_or_owner_rejected_before_replay(self):
        account = self.accounts["accounts"][0]
        account[1] += 1
        with self.assertRaises(ValueError):
            history.plan(self.folder, self.raw, self.accounts)
        account[1] -= 1
        (self.folder/"issues").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed issue export"):
            history.plan(self.folder, self.raw, self.accounts)

    def test_reparenting_one_event_preserves_flat_export(self):
        moved = deepcopy(self.before)
        moved["events"][17]["issue"] = 102

        def flat(data):
            return [(r["source"], r["author"], r["state"], r["created"]) for r in data["events"]]

        self.assertEqual(flat(self.before), flat(moved))
        with self.assertRaises(ValueError):
            history.reconcile(self.item, moved)

    def test_control_requires_one_move_and_cannot_ignore_an_accepting_checker(self):
        moved = deepcopy(self.before)
        moved["events"][0]["issue"] = 102
        with patch.object(history.local, "verify_database"), patch.object(history.local, "pg") as pg:
            pg.return_value = ledger.encode(moved)
            history.control(self.home, {}, self.item, self.before)
            self.assertIn("ROLLBACK", pg.call_args.args[-1])
            with patch.object(history, "reconcile"), self.assertRaisesRegex(ValueError, "undetected"):
                history.control(self.home, {}, self.item, self.before)
            for wrong in (self.before, closed(moved)):
                pg.return_value = ledger.encode(wrong)
                with self.assertRaisesRegex(ValueError, "wrong event control"):
                    history.control(self.home, {}, self.item, self.before)

    def test_issue_identity_and_metadata(self):
        for field, value in (("id", 101), ("id", True), ("source", 3001), ("project", 11), ("iid", 1),
                             ("run", "other"), ("origin", "git"), ("name", "d05-11"), ("author", "other"),
                             ("title", "changed"), ("description", "changed"), ("null_description", False),
                             ("created", CLOSE), ("updated", CLOSE), ("closed", 0), ("by", self.item.owner)):
            rows = deepcopy(self.before)
            rows["issues"][1][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                history.reconcile(self.item, rows)

    def test_event_identity_order_provenance_and_precision(self):
        for field, value in (("id", 101), ("id", True), ("source", 5002), ("author", "other"),
                             ("commit", "a"*40), ("state", "closed"), ("created", "2026-03-01T01:00:02.123455Z")):
            rows = deepcopy(self.before)
            rows["events"][1][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                history.reconcile(self.item, rows)

    def test_reject_partial_or_duplicated_history(self):
        for group in ("issues", "events"):
            rows = self.before[group]
            for changed in (None, rows[1:], rows+[rows[-1]], rows[::-1], rows[:-1]+rows[:1]):
                with self.subTest(group=group), self.assertRaises(ValueError):
                    history.reconcile(self.item, self.before | {group: changed})
        for totals in ([2, 2, 44.0], [2, 3, 44], [2, 2, 46]):
            with self.assertRaises(ValueError):
                history.reconcile(self.item, self.before | dict(counts=totals))

    def test_only_a_local_close_can_extend_the_imported_history(self):
        for group, index, change in (("events", -1, dict(source=5003)), ("events", -1, dict(issue=102)),
                                     ("events", -1, dict(created="2026-03-01T01:00:00Z")),
                                     ("events", -1, dict(id=101)), ("events", 20, dict(id=160)),
                                     ("issues", 0, dict(by="another")), ("issues", 1, dict(id=103))):
            wrong = deepcopy(self.after)
            wrong[group][index].update(change)
            with self.subTest(group=group, change=change), self.assertRaises(ValueError):
                history.after_close(self.before, wrong, history.instant(CLOSE))
        with self.assertRaises(ValueError):
            history.after_close(self.before, self.before, history.instant(CLOSE))

    def run_history(self, snapshots, *, skip=False, **options):
        mapping = b"synthetic mapping"
        (self.home/"mapped-users.tsv").write_bytes(mapping)
        self.enterContext(patch.object(history.local, "verify_database"))
        self.enterContext(patch.object(history.local, "pg", side_effect=map(ledger.encode, snapshots)))
        self.cli = self.enterContext(patch.object(history.snapshot, "invoke"))
        start = self.enterContext(patch.object(history.readers, "prepare"))
        start.return_value = lambda: nullcontext(tuple())
        self.observe = self.enterContext(patch.object(history, "observe", side_effect=[history.instant(CLOSE), None]))

        def result(issues, retries, events, skipped):
            return (f"{issues} issues imported, {retries} previously imported, 0 notes imported; "
                    "0 foreign issues, 0 restricted or unsupported issues, 0 notes and 0 external relations skipped; "
                    f"{events} state events imported, {skipped} unverified or unsupported state events skipped\n").encode()

        self.cli.side_effect = [result(2, 0, 44, int(skip)), result(0, 2, 0, 0), result(0, 2, 0, 0)]
        return history.exercise(self.home, {}, self.home/"binary", self.folder, self.raw, self.accounts, mapping, **options)

    def snapshots(self):
        moved = deepcopy(self.before)
        moved["events"][0]["issue"] = 102
        return [self.before, self.before, moved, self.before, self.after, self.after, self.after]

    def test_retry_and_restart_keep_target_identity_without_reporting_private_history(self):
        result = self.run_history(self.snapshots())
        self.assertEqual(self.cli.call_count, 3)
        for call in self.cli.call_args_list:
            self.assertIn("import-issues", call.args)
            self.assertIn(self.folder/"issues", call.args)
            self.assertIn("d05-12", call.args)
        self.assertEqual([c.kwargs["close"] for c in self.observe.call_args_list], [True, False])
        self.assertIs(result["wrong_parent_rejected"], True)
        self.assertIs(result["deleted_iid_reservation_verified"], False)
        self.assertEqual((result["imported_events"], result["native_closures"]), (44, 1))
        for value in (self.item.owner, self.item.run, self.item.issues[0]["title"], "2026-03-01"):
            self.assertNotIn(value, str(result))

    def test_first_import_with_skipped_events_blocks_all_application_writes(self):
        with self.assertRaisesRegex(ValueError, "incomplete issue import"):
            self.run_history(self.snapshots(), skip=True)
        self.observe.assert_not_called()
        self.cli.assert_called_once()

    def test_changed_target_after_retry_blocks_application(self):
        snapshots = self.snapshots()
        snapshots[1] = deepcopy(self.before)
        snapshots[1]["issues"][1]["id"] = 900
        with self.assertRaisesRegex(ValueError, "changed on retry"):
            self.run_history(snapshots)
        self.observe.assert_not_called()

    def test_reimport_cannot_reopen_the_locally_closed_work_item(self):
        snapshots = self.snapshots()
        snapshots[-2] = self.before
        with self.assertRaisesRegex(ValueError, "overwrote local edit"):
            self.run_history(snapshots)
        self.observe.assert_called_once()

    def run_counter(self, *, changed_id=103, changed_iid=4, mode="transfer"):
        stamp = history.instant("2026-03-03T00:00:00Z")
        before = 3 if mode == "transfer" else 2
        stored = dict(self.after, counts=[3, 2, 45])
        created = history.counter.Allocation(103, before+1, stamp, stamp)
        read = history.counter.Allocation(changed_id, changed_iid, stamp, stamp)
        with patch.object(history.counter, "reserve", return_value=before), patch.object(history.counter, "verify"), \
                patch.object(history.counter, "allocation", side_effect=[created, read]) as api, \
                patch.object(history.counter, "readback") as sql:
            result = self.run_history([*self.snapshots(), stored, stored], high=3, mode=mode)
            self.assertEqual([call.kwargs["create"] for call in api.call_args_list], [True, False])
            self.assertEqual(sql.call_count, 2)
            return result

    def test_fresh_creation_does_not_hide_counter_loss_after_restart(self):
        full = self.run_counter()
        self.assertEqual((full["starts"], full["native_creations"], full["iid_gap_before_write"]), (3, 1, 0))
        self.assertIs(full["deleted_iid_reservation_verified"], True)

    def test_omitted_transfer_proves_reuse_after_restart(self):
        control = self.run_counter(changed_iid=3, mode="omit-control")
        self.assertEqual(control["iid_gap_before_write"], 1)
        self.assertIs(control["reused_deleted_iid"], True)
        self.assertIs(control["deleted_iid_reservation_verified"], False)

    def test_replaced_target_id_after_restart_fails(self):
        with self.assertRaisesRegex(ValueError, "changed local issue"):
            self.run_counter(changed_id=104)

    def test_requires_project_grants_and_one_credential_issuance(self):
        for option in (dict(), dict(project_grants=True, project_upload=True, upload_api=True)):
            with self.assertRaises(ValueError):
                keys.exercise(None, None, None, None, None, None, None, project_issues=True, **option)


class IssueReads(unittest.TestCase):
    def setUp(self):
        self.app = SimpleNamespace(base="http://fixture")
        self.tokens = {role: role for role in history.readers.ROLES}
        self.ids = dict(owner=71)
        self.item = history.Plan("run", "owner", 1, 12, 3, inputs.issue_rows())
        self.before = stored(self.item)
        self.after = closed(self.before)
        actor = dict(id=71, username="owner")
        self.targets = {}
        for dim, data in ((False, self.before), (True, self.after)):
            for row in data["issues"]:
                iid = row["iid"]
                self.targets[dim, str(iid)] = dict(id=row["id"], iid=iid, title=row["title"],
                    description=None if row["null_description"] else row["description"], project_id=12,
                    imported=False, imported_from="none", state="closed" if row["closed"] else "opened",
                    confidential=False, author=actor, created_at=row["created"], updated_at=row["updated"],
                    closed_at=row["closed_at"], closed_by=actor if row["closed"] else None,
                    web_url=f"http://fixture/owner/d05-12/-/work_items/{iid}")
                self.targets[dim, f"{iid}/resource_state_events?per_page=100"] = [
                    dict(id=e["id"], state=e["state"], user=actor, created_at=e["created"], resource_id=e["issue"],
                         resource_type="Issue", source_commit=None, source_merge_request_id=None)
                    for e in data["events"] if e["issue"] == row["id"]]
        self.enterContext(patch.object(history.readers, "check_users"))
        self.enterContext(patch.object(history.rest_client, "resource_exchange", side_effect=self.reply))
        self.calls = []
        self.denied = (404, {"message": "Not found"})
        self.deleted = (404, {"message": "404 Not found"})

    def reply(self, app, role, method, url, payload):
        self.assertIs(app, self.app)
        root = "/api/v4/projects/12/issues/"
        path = url.removeprefix(root)
        self.calls.append((role, method, path))
        if role != "owner":
            self.assertEqual((method, path), ("GET", "1/resource_state_events"))
            code, value = self.denied if role else (401, {"message": "Credentials required"})
        elif path == "3":
            code, value = self.deleted
        elif method == "PUT":
            self.assertEqual((path, payload), ("1", {"state_event": "close"}))
            code, value = 200, self.targets[True, "1"]
        else:
            self.assertEqual(method, "GET")
            code, value = 200, self.targets[self.restarted, path]
        return code, {"content-type": "application/json"}, ledger.encode(value)

    def observe(self, restarted=False):
        self.restarted = restarted
        return history.observe(self.app, self.tokens, self.tokens, self.ids, self.item,
                               self.after if restarted else self.before, close=not restarted)

    def test_exactly_one_write_with_two_independent_reads(self):
        self.assertEqual(self.observe(), history.instant(CLOSE))
        self.assertIsNone(self.observe(True))
        self.assertEqual(len(self.calls), 19)
        self.assertEqual([row for row in self.calls if row[1] == "PUT"], [("owner", "PUT", "1")])

    def test_incomplete_or_misbound_timeline_cannot_authorize_a_write(self):
        key = False, "1/resource_state_events?per_page=100"
        events = self.targets[key]
        for changed in (events[1:], events[::-1], events+events[:1], [dict(events[0], resource_id=102), *events[1:]],
                        [dict(events[0], user=dict(id=1, username="owner")), *events[1:]]):
            self.targets[key] = changed
            with self.assertRaises(ValueError):
                self.observe()
        self.assertNotIn(("owner", "PUT", "1"), self.calls)

    def test_deleted_issue_or_failed_denial_blocks_mutation(self):
        self.deleted = 200, self.targets[False, "1"]
        with self.assertRaises(ValueError):
            self.observe()
        self.deleted = 404, {"message": "404 Not found"}
        self.denied = 404, dict(message="Not found", id=101)
        with self.assertRaises(ValueError):
            self.observe()
        self.assertNotIn(("owner", "PUT", "1"), self.calls)

    def test_restored_event_must_remain_local_and_at_the_tail(self):
        self.targets[True, "1/resource_state_events?per_page=100"].pop()
        with self.assertRaises(ValueError):
            self.observe(True)

    def test_marker_keeps_its_own_identity_and_empty_timeline(self):
        self.targets[True, "2/resource_state_events?per_page=100"] = self.targets[True, "1/resource_state_events?per_page=100"][:1]
        with self.assertRaises(ValueError):
            self.observe(True)
        self.targets[True, "2/resource_state_events?per_page=100"] = []
        self.targets[True, "2"]["web_url"] = self.targets[True, "1"]["web_url"]
        with self.assertRaises(ValueError):
            self.observe(True)
