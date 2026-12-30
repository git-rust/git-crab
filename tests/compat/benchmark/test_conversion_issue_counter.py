"""D05. High-water recovery must survive a real allocation and an independent read."""

from contextlib import redirect_stdout
from dataclasses import replace
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import conversion_issue_counter as counter
import conversion_issue_history as history
import conversion_keys as keys
import ledger
import test_conversion_copies as inputs
from test_conversion_packages import section

ITEM = history.Plan("run", "owner", 1, 12, 3, inputs.issue_rows())


class CounterDump(unittest.TestCase):
    def setUp(self):
        self.projects = [dict(id=12, namespace_id=19, project_namespace_id=27),
                         dict(id=13, namespace_id=19, project_namespace_id=28)]
        self.issues = [dict(id=3002, project_id=12, namespace_id=27, author_id=1, iid=2),
                       dict(id=3001, project_id=12, namespace_id=27, author_id=1, iid=1),
                       dict(id=3003, project_id=13, namespace_id=28, author_id=2, iid=3)]
        target = dict(id=1, project_id=r"\N", usage=0, last_value=3, namespace_id=27)
        self.counters = [target, dict(target, id=2, usage=1, last_value=100),
                         dict(target, id=3, namespace_id=19, last_value=101),
                         dict(target, id=4, namespace_id=28, last_value=102)]

    def dump(self):
        return (section("internal_ids", self.counters) + section("issues", self.issues)
                + section("projects", self.projects))

    def check(self, item=ITEM):
        sql = self.dump()
        return counter.source(io.BytesIO(sql), ledger.digest(sql), item)

    def test_select_project_namespace_and_usage_even_when_dump_is_unsorted(self):
        self.assertEqual(self.check(), 3)
        self.counters[0]["last_value"] = 79
        self.assertEqual(self.check(replace(ITEM, deleted=79)), 79)

    def test_recomputed_digest_does_not_authorize_the_wrong_counter(self):
        good = self.counters[0]
        for change in (dict(usage=1), dict(namespace_id=19), dict(project_id=12),
                       dict(last_value=2), dict(last_value=4), dict(last_value="03")):
            self.counters[0] = dict(good, **change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check()
        self.counters[0] = good
        self.counters.append(dict(good, id=5))
        with self.assertRaises(ValueError):
            self.check()

    def test_conflicting_project_or_namespace_invalidates_the_scope(self):
        good = self.projects[0]
        for change in (dict(id=17), dict(project_namespace_id=19)):
            self.projects[0] = dict(good, **change)
            with self.assertRaises(ValueError):
                self.check()
        self.projects[0] = good
        self.projects.append(dict(good, id=14))
        with self.assertRaises(ValueError):
            self.check()

    def test_duplicate_missing_or_misbound_live_issue(self):
        good = self.issues[0]
        for change in (dict(id=3001), dict(iid=3), dict(project_id=13), dict(namespace_id=19), dict(author_id=2)):
            self.issues[0] = dict(good, **change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check()
        self.issues.pop(0)
        with self.assertRaises(ValueError):
            self.check()
        self.issues.extend([good, dict(good, id=3040, iid=3)])
        with self.assertRaises(ValueError):
            self.check()

    def test_every_section_and_the_complete_digest_are_required(self):
        sql = self.dump()
        for data in (sql+section("projects", self.projects), sql[:-4], sql[sql.index(b"COPY public.issues"):]):
            with self.assertRaises(ValueError):
                counter.source(io.BytesIO(data), ledger.digest(data), ITEM)
        with self.assertRaises(ValueError):
            counter.source(io.BytesIO(sql+b"-- extra\n"), ledger.digest(sql), ITEM)

    def test_rehashed_stale_dump_stops_before_creating_a_database(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pins, raw = inputs.fixture(root)
        self.counters[0]["last_value"] = 2
        (root/"direct/ce.sql").write_bytes(self.dump())
        raw["exchange"]["ce_to_forge"]["direct"]["source_sha256"] = ledger.digest(self.dump())
        checksums = {side+".sql": ledger.digest((root/"direct"/(side+".sql")).read_bytes()) for side in ("ce", "forge")}
        (root/"direct/SHA256SUMS").write_text(inputs.sums(checksums))
        data = ledger.encode(raw)
        with patch.object(keys.lab_driver, "sqlx_digest"), patch.object(keys.lab, "cluster") as cluster:
            with self.assertRaisesRegex(ValueError, "wrong UI counter"):
                keys.exercise(root, None, (data, ledger.digest(data)), **pins, project_grants=True,
                              project_issues=True, issue_counter="transfer")
            cluster.assert_not_called()


class CounterTarget(unittest.TestCase):
    def setUp(self):
        self.verify = self.enterContext(patch.object(counter.local, "verify_database"))
        self.pg = self.enterContext(patch.object(counter.local, "pg"))
        self.invoke = self.enterContext(patch.object(counter.snapshot, "invoke", return_value=b"3\n"))

    def reserve(self, mode="transfer"):
        return counter.reserve("home", {}, ITEM, ITEM.deleted, mode)

    def test_compare_and_set_only_the_imported_project(self):
        self.pg.side_effect = [b"[[12,2]]", b"[[12,3]]"]
        self.assertEqual(self.reserve(), 3)
        self.verify.assert_called_with("home", {})
        self.invoke.assert_called_once()
        for pin in ("project=12", "visible=2", "high=3"):
            self.assertIn(pin, self.invoke.call_args.args)
        self.assertIn(b"c.last_iid=:'visible'", self.invoke.call_args.kwargs["data"])

    def test_stale_missing_or_foreign_counter_blocks_a_write(self):
        for data in (None, [[12, 3]], [[11, 2]], [[12, 2.0]], [[12, 2], [12, 2]]):
            self.pg.return_value = ledger.encode(data)
            with self.assertRaises(ValueError):
                self.reserve()
        self.invoke.assert_not_called()

    def test_transfer_requires_one_row_and_a_matching_read(self):
        self.pg.return_value = b"[[12,2]]"
        for result in (b"", b"3\n3\n", b"2\n", b"3\n"):
            self.invoke.return_value = result
            with self.subTest(result=result), self.assertRaises(ValueError):
                self.reserve()

    def test_omission_reports_an_unreserved_gap_separately_from_reuse(self):
        self.pg.return_value = b"[[12,2]]"
        self.assertEqual(self.reserve("omit-control"), 2)
        self.invoke.assert_not_called()
        control = counter.measure(ITEM, 3, 2, 3)
        self.assertIs(control["reused_deleted_iid"], True)
        self.assertIs(control["deleted_iid_reservation_verified"], False)
        gap = counter.measure(replace(ITEM, deleted=6), 6, 2, 3)
        self.assertIs(gap["reused_deleted_iid"], False)
        self.assertIs(gap["deleted_iid_reservation_verified"], False)
        self.assertEqual(gap["iid_gap_before_write"], 4)
        full = counter.measure(replace(ITEM, deleted=6), 6, 6, 7)
        self.assertEqual((full["iid_gap_after_import"], full["iid_gap_before_write"]), (4, 0))
        self.assertIs(full["deleted_iid_reservation_verified"], True)
        with self.assertRaises(ValueError):
            counter.measure(ITEM, 3, 3, 3)

    def test_counter_requires_history_and_known_mode(self):
        for options in (dict(issue_counter="transfer"), dict(issue_counter="other", project_issues=True)):
            with self.assertRaises(ValueError):
                keys.exercise(None, None, None, None, None, None, None, project_grants=True, **options)

    def test_missing_reservation_and_invalid_proof_have_different_exit_codes(self):
        args = [part for option in ("source", "binary", "driver", "attempt", "checkpoint", "executable")
                for part in ("--"+option, "fixture")]
        args += ["--e8", "file", "digest", "--project-grants", "--project-issues", "--issue-counter"]
        with patch.object(keys.copies.stages, "read"), patch.object(keys, "exercise") as run:
            for mode, code in (("transfer", 0), ("omit-control", 1), ("transfer", 2)):
                run.return_value = dict(project_issues=dict(deleted_iid_reservation_verified=code == 0))
                run.side_effect = None if code != 2 else ValueError("private failure")
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(keys.main([*args, mode]), code)
                self.assertEqual(run.call_args.kwargs["issue_counter"], mode)
                self.assertNotIn("private failure", out.getvalue())
                self.assertIs(ledger.decode(out.getvalue()).get("invalid", False), code == 2)


class FreshIssue(unittest.TestCase):
    def setUp(self):
        self.app = SimpleNamespace(base="http://fixture")
        self.session = self.app, {"owner": "mapped"}, {"owner": "owner"}, {"owner": 71}
        self.users = self.enterContext(patch.object(counter.readers, "check_users"))
        self.exchange = self.enterContext(patch.object(counter.rest_client, "resource_exchange"))
        self.headers = {"content-type": "application/json"}
        self.stamp = "2026-03-03T12:34:56.123456Z"
        self.row = dict(id=103, iid=4, project_id=12, title="Write after migration", description=None,
                        author=dict(id=71, username="owner"), state="opened", imported=False, imported_from="none",
                        confidential=False, closed_at=None, closed_by=None, created_at=self.stamp, updated_at=self.stamp,
                        web_url="http://fixture/owner/d05-12/-/work_items/4")

    def test_one_write_then_fresh_read_and_deleted_404(self):
        self.exchange.side_effect = [(201, self.headers, ledger.encode(self.row)),
                                     (200, self.headers, ledger.encode(self.row)),
                                     (404, self.headers, ledger.encode({"message": "404 Not found"}))]
        created = counter.allocation(*self.session, ITEM, 4, create=True)
        observed = counter.allocation(*self.session, ITEM, 4, create=False)
        self.assertEqual(created, observed)
        self.assertEqual(self.users.call_count, 2)
        path = "/api/v4/projects/12/issues"
        self.assertEqual([call.args[1:] for call in self.exchange.call_args_list],
                         [("mapped", "POST", path, {"title": "Write after migration"}),
                          ("mapped", "GET", path+"/4", None), ("mapped", "GET", path+"/3", None)])

    def test_reused_deleted_iid_must_resolve_to_the_new_issue(self):
        row = dict(self.row, iid=3, web_url="http://fixture/owner/d05-12/-/work_items/3")
        self.exchange.return_value = (200, self.headers, ledger.encode(row))
        self.assertEqual(counter.allocation(*self.session, ITEM, 3, create=False).iid, 3)
        self.exchange.assert_called_once_with(self.app, "mapped", "GET", "/api/v4/projects/12/issues/3", None)
        self.exchange.return_value = (404, self.headers, ledger.encode({"message": "404 Not found"}))
        with self.assertRaises(ValueError):
            counter.allocation(*self.session, ITEM, 3, create=False)

    def test_wrong_actor_issue_or_ambiguous_response_cannot_confirm_the_write(self):
        for change in (dict(iid=3), dict(iid=4.0), dict(id=True), dict(id=0), dict(project_id=13), dict(title="other"),
                       dict(imported=True), dict(author=dict(username="owner", id=1)), dict(web_url="other"),
                       dict(updated_at="2026-03-03T12:34:56.123455Z")):
            self.exchange.return_value = (201, self.headers, ledger.encode(dict(self.row, **change)))
            with self.subTest(change=change), self.assertRaises(ValueError):
                counter.allocation(*self.session, ITEM, 4, create=True)
        for code, headers in ((200, self.headers), (201, {}), (201, dict(self.headers, location="/moved"))):
            self.exchange.return_value = (code, headers, ledger.encode(self.row))
            with self.assertRaises(ValueError):
                counter.allocation(*self.session, ITEM, 4, create=True)

    def test_no_alias_or_extra_data_at_the_deleted_iid(self):
        for status, value in ((200, self.row), (404, dict(message="404 Not found", id=103))):
            self.exchange.side_effect = [(200, self.headers, ledger.encode(self.row)),
                                         (status, self.headers, ledger.encode(value))]
            with self.assertRaises(ValueError):
                counter.allocation(*self.session, ITEM, 4, create=False)

    def test_readback_requires_exactly_one_new_row_and_advanced_counter(self):
        self.exchange.return_value = (201, self.headers, ledger.encode(self.row))
        created = counter.allocation(*self.session, ITEM, 4, create=True)
        row = [103, 12, 4, "owner", "Write after migration", self.stamp, "2026-03-03T13:34:56.123456+01:00"]
        with patch.object(counter.local, "verify_database"), patch.object(counter.local, "pg") as pg:
            pg.side_effect = [b"[[12,4]]", ledger.encode([row])]
            counter.readback("home", {}, ITEM, created)
            for last, data in ((3, [row]), (4, []), (4, [row, row]), (4, [[104, *row[1:]]]),
                               (4, [[*row[:2], 3, *row[3:]]]), (4, [[*row[:-1], "2026-03-03T12:34:56.123Z"]])):
                pg.side_effect = [ledger.encode([[12, last]]), ledger.encode(data)]
                with self.assertRaises(ValueError):
                    counter.readback("home", {}, ITEM, created)
