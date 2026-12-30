"""Public inventory controls using small F01 compiler outputs and real F06 reconciliation."""
from contextlib import redirect_stdout
import csv
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import inventory
import ledger
import publication
import scope_table as table


PRIVATE = "=PRIVATE(person@example.invalid)"
REVISION = "a"*40


def entries():
    active = inventory.contract("rest", PRIVATE, PRIVATE, "W02")
    active.update(fixture="seed", roles=["owner"], clients=["http"], data_states=["seed"],
                  scenario_ids=["private-case"], implementation="partial", candidate_source=PRIVATE)
    pending = inventory.contract("rest", "unmapped", PRIVATE, "W02")
    source = inventory.contract("ce_method", "draft", PRIVATE, "W01", "T02")
    link = dict(source, id="link", disposition="linked", target=["rest", PRIVATE])
    support = dict(source, id="metadata", disposition="support", routing_hint="repository_metadata",
                   ce_source="app/models/.gitkeep#L1")
    return [active, pending, source, link, support]


def profile():
    return [dict(case_id="private-case", role="owner", data_state="seed", config="seed", domain="W02",
                 driver="contract", client="http", legs=list(ledger.LEGS), steps=[dict(id="read", kind="read")])]


def rows(files, name):
    return list(csv.DictReader(io.StringIO(files[name].decode())))


class ScopeTable(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(inventory, "EXPECTED", {"rest": (2, 0, "T02")}))

    def freeze(self, items=None, cases=None):
        scope = self.home/"scope"
        inventory.freeze(scope, entries() if items is None else items, REVISION, {"e8-plan.tsv": inventory.PLAN})
        path = self.home/"profile.json"
        path.write_bytes(ledger.encode(profile() if cases is None else cases))
        return scope, ledger.digest((scope/"scope.lock.json").read_bytes()), path, ledger.digest(path.read_bytes())

    def test_inventory_partitions_and_real_f06_review_counts(self):
        files = table.rebuild(*self.freeze())
        summary = ledger.decode(files["scope-summary.json"])
        totals = summary["totals"]
        self.assertEqual((totals["inventory"], totals["applicable"], totals["untested"]), (5, 3, 3))
        self.assertEqual((totals["reviewed"], totals["mapped"], totals["partial"]), (1, 1, 1))
        self.assertEqual(summary["bindings"], 1)
        self.assertEqual(summary["steps"], 6)
        self.assertEqual(summary["domains"]["W01"]["applicable"], 1)
        self.assertEqual(summary["kinds"]["rest"]["mapped"], 1)
        self.assertEqual(len(rows(files, "inventory.csv")), 2)
        self.assertEqual(sum(int(r["inventory"]) for r in rows(files, "coverage.csv")), 5)
        for field in ("coverage", "agreement", "compatibility"):
            self.assertEqual(summary[field], dict(numerator=0, denominator=0, percent="N/A"))
        self.assertFalse(summary["paired"])

    def test_every_applicable_id_is_unobserved_including_the_mapped_one(self):
        files = table.rebuild(*self.freeze())
        missing = rows(files, "untested.csv")
        self.assertEqual({row["id"] for row in missing},
                         {publication.alias([r["kind"], r["id"]]) for r in entries()[:3]})
        self.assertEqual({row["reason"] for row in missing},
                         {"mapped_no_observations", "no_mapping", "needs_disposition"})
        self.assertEqual(rows(files, "exclusions.csv"), [])

    def test_linked_and_support_ids_complete_the_partition(self):
        files = table.rebuild(*self.freeze())
        items = rows(files, "nonvoting.csv")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["target"], publication.alias(["rest", PRIVATE]))
        self.assertEqual(items[1]["reason"], "repository_metadata")
        ids = {r["id"] for r in items + rows(files, "untested.csv")}
        self.assertEqual(ids, {publication.alias([r["kind"], r["id"]]) for r in entries()})

    def test_plausible_duplicate_replacing_another_untested_id_is_rejected(self):
        files = table.rebuild(*self.freeze())
        old, replacement = [publication.alias(["rest", name]).encode() for name in (PRIVATE, "unmapped")]
        files["untested.csv"] = files["untested.csv"].replace(old, replacement)
        with self.assertRaises(ValueError):
            table.check_partition(files)

    def test_public_partition_recomputes_counts_by_domain_and_kind(self):
        files = table.rebuild(*self.freeze())
        for name in ("untested.csv", "nonvoting.csv", "inventory.csv", "coverage.csv"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                table.check_partition({**files, name: files[name].replace(b"W01,", b"W11,", 1)})

    def test_reviewed_support_exports_only_the_issue_and_reason_digest(self):
        items = entries()
        items[4].update(reason=PRIVATE, review="#123", routing_hint="reviewed")
        files = table.rebuild(*self.freeze(items))
        note = rows(files, "nonvoting.csv")[-1]
        self.assertEqual(note["review"], "#123")
        self.assertEqual(note["reason_sha256"], ledger.digest(PRIVATE.encode()))
        self.assertNotIn(PRIVATE.encode(), b"".join(files.values()))

    def test_unjustified_support_and_demotion_of_a_required_contract_are_rejected(self):
        for index in (1, 4):
            items = entries()
            items[index].update(disposition="support", required_legs=[], routing_hint="reviewed")
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
                table.rebuild(*self.freeze(items))

    def test_personal_data_formula_and_case_names_stay_private(self):
        data = b"".join(table.rebuild(*self.freeze()).values())
        for private in (PRIVATE.encode(), b"private-case", b"person@", b"=PRIVATE"):
            self.assertNotIn(private, data)

    def test_implementation_and_mapping_are_independent(self):
        items = entries()
        items[0]["implementation"] = "needs_review"
        items[1]["implementation"] = "absent"
        items[2]["implementation"] = "needs_tests"
        files = table.rebuild(*self.freeze(items))
        totals = ledger.decode(files["scope-summary.json"])["totals"]
        self.assertEqual((totals["reviewed"], totals["mapped"], totals["absent"], totals["needs_tests"]),
                         (2, 1, 1, 1))

    def test_rehashed_missing_family_and_inconsistent_graphql_link_stay_invalid(self):
        items = entries()
        items.pop(1)
        with self.assertRaises(ValueError):
            table.rebuild(*self.freeze(items))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        items = entries()
        operation = dict(items[1], kind="graphql_operations", id="lookup", ce_source="query.graphql#L1",
                         document_mentions_client=False, ce_blob="b"*40)
        doc = dict(items[3], kind="ce_frontend", id="query.graphql", domain="W02",
                   target=["graphql_operations", "lookup"], ce_blob="b"*40)
        items.extend([operation, doc])
        with patch.dict(inventory.EXPECTED, {"graphql_operations": (1, 0, "T03")}):
            table.rebuild(*self.freeze(items))
            self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
            doc["ce_blob"] = "c"*40
            scope, _, path, receipt = self.freeze(items)
            target = scope/"scope.lock.json"
            lock = ledger.decode(target.read_bytes())
            del lock["blockers"]["broken_link"]
            target.write_bytes(ledger.encode(lock))
            self.assertRaises(ValueError, table.rebuild, scope, ledger.digest(target.read_bytes()), path, receipt)

    def test_independent_public_checks_refuse_fabricated_rates_or_unknown_states(self):
        files = table.rebuild(*self.freeze())
        summary = ledger.decode(files["scope-summary.json"])
        summary["agreement"] = dict(numerator=1, denominator=1, percent="100%")
        with self.assertRaises(ValueError):
            table.check_partition({**files, "scope-summary.json": ledger.encode(summary)})
        with self.assertRaises(ValueError):
            table.check_partition({**files, "untested.csv": files["untested.csv"].replace(b"no_mapping", b"match")})

    def test_profile_case_reused_on_distinct_contracts_is_counted_once(self):
        items = entries()
        items[1] = dict(items[0], id="alias")
        files = table.rebuild(*self.freeze(items))
        summary = ledger.decode(files["scope-summary.json"])
        self.assertEqual((summary["bindings"], summary["totals"]["mapped"], summary["steps"]), (1, 2, 6))

    def test_cartesian_hole_cannot_be_a_complete_mapping(self):
        items = entries()
        items[0]["roles"].append("guest")
        files = table.rebuild(*self.freeze(items))
        self.assertEqual(ledger.decode(files["scope-summary.json"])["totals"]["mapped"], 0)

    def test_binding_gaps_only_list_unmapped_required_keys(self):
        args = self.freeze()
        original = table.rebuild(*args)
        self.assertNotIn("binding-gaps.csv", original)
        files = table.rebuild(*args, binding_gaps=True)
        self.assertEqual(set(files), {"binding-gaps.csv", "binding-summary.json"})
        [gap] = rows(files, "binding-gaps.csv")
        self.assertEqual(gap, dict(domain="W02", kind="rest", id=publication.alias(["rest", "unmapped"]),
                                   suite="T02", severity="P0", assigned_e8="0", missing_cells="N/A",
                                   missing_inputs="scenario_ids fixture roles clients data_states"))
        summary = ledger.decode(files["binding-summary.json"])
        self.assertEqual((summary["scope_receipt"], summary["profile_receipt"]), (args[1], args[3]))
        self.assertEqual(summary["gaps"], 1)
        self.assertEqual(summary["behavioral_passes"], 0)
        self.assertFalse(summary["paired"])
        self.assertNotIn(PRIVATE.encode(), b"".join(files.values()))

    def test_e8_assignment_and_declared_fixture_do_not_fill_an_empty_case_list(self):
        items = entries()
        items[1].update(fixture=PRIVATE, roles=["guest", "owner"], clients=["http"], data_states=["seed"],
                        e8_assignment={"scenario": PRIVATE})
        with patch.dict(inventory.EXPECTED, {"rest": (2, 1, "T02")}):
            files = table.rebuild(*self.freeze(items), binding_gaps=True)
        [gap] = rows(files, "binding-gaps.csv")
        self.assertEqual((gap["assigned_e8"], gap["missing_inputs"], gap["missing_cells"]),
                         ("1", "scenario_ids", "12"))
        self.assertEqual(ledger.decode(files["binding-summary.json"])["assigned_e8_gaps"], 1)
        self.assertNotIn(PRIVATE.encode(), b"".join(files.values()))

    def test_matrix_gaps_count_unique_cells_not_case_names_or_steps(self):
        items = entries()
        items[0].update(roles=["guest", "owner"], clients=["http", "git"],
                        scenario_ids=["private-case", "repeat", "guest-git"])
        cases = profile()
        cases.extend([dict(cases[0], case_id="repeat"),
                      dict(cases[0], case_id="guest-git", role="guest", client="git")])
        files = table.rebuild(*self.freeze(items, cases), binding_gaps=True)
        gaps = {r["id"]: r for r in rows(files, "binding-gaps.csv")}
        gap = gaps[publication.alias(["rest", PRIVATE])]
        self.assertEqual((gap["missing_inputs"], gap["missing_cells"]), ("", "12"))
        summary = ledger.decode(files["binding-summary.json"])
        self.assertEqual(summary["partial_matrix"], 1)
        self.assertEqual(summary["gaps"], 2)

    def test_binding_gaps_reject_unreviewed_public_labels(self):
        for update in (dict(suite=PRIVATE), dict(severity=PRIVATE)):
            items = entries()
            items[1].update(update)
            self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
            with self.subTest(update=update), self.assertRaises(ValueError):
                table.rebuild(*self.freeze(items), binding_gaps=True)

    def test_reconcile_gap_ids_with_the_full_unmapped_partition(self):
        files = table.rebuild(*self.freeze())
        key = ("W02", "rest", publication.alias(["rest", "unmapped"]))
        for gaps in ([], [key, key], [("W01", *key[1:])], [("W02", "rest", publication.alias(["rest", PRIVATE]))]):
            with self.subTest(gaps=gaps), self.assertRaisesRegex(ValueError, "inconsistent binding gap list"):
                table.check_partition(files, gaps)

    def test_explicit_incomplete_case_is_never_downgraded_to_a_gap(self):
        items = entries()
        items[0]["fixture"] = None
        with self.assertRaisesRegex(ValueError, "incomplete fixture"):
            table.rebuild(*self.freeze(items), binding_gaps=True)

    def test_complete_bindings_do_not_hide_pending_dispositions(self):
        items = entries()
        items[1] = dict(items[0], id="alias")
        files = table.rebuild(*self.freeze(items), binding_gaps=True)
        self.assertEqual(rows(files, "binding-gaps.csv"), [])
        summary = ledger.decode(files["binding-summary.json"])
        self.assertEqual(summary["gaps"], 0)
        self.assertEqual(summary["totals"]["needs_review"], 1)
        self.assertFalse(summary["scope_approved"])
        self.assertFalse(summary["release_verified"])

    def test_verify_binding_gap_bundle_recomputes_ids_and_pins(self):
        scope, lock, path, digest = self.freeze()
        out = self.home/"gaps"
        args = ["--binding-gaps", "--scope", str(scope), "--scope-receipt", lock,
                "--profile", str(path), "--profile-receipt", digest, "--out", str(out)]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(table.main(["write", *args]), 1)
            self.assertEqual(table.main(["verify", *args]), 1)
            self.assertEqual(table.main(["verify", *args[1:]]), 2)
            stale = args.copy()
            stale[stale.index(digest)] = "a"*64
            self.assertEqual(table.main(["verify", *stale]), 2)
            for item in out.iterdir():
                data = item.read_bytes()
                item.write_bytes(data+b" ")
                self.assertEqual(table.main(["verify", *args]), 2)
                item.write_bytes(data)

    def test_reviewed_exclusion_requires_a_nonblank_pinned_ce_line(self):
        items = entries()
        note = dict(reason="EE-only", review="#123", evidence="lib/api/api.rb#L2")
        items[2].update(disposition="excluded", exclusion=note)
        args = self.freeze(items)
        with self.assertRaises(ValueError):
            table.rebuild(*args)
        with patch.object(table.schema, "git", return_value=b"other\n   \n"), self.assertRaises(ValueError):
            table.rebuild(*args, ce_source=self.home)
        with patch.object(table.schema, "git", return_value=b"other\nprivate-source\n") as git:
            files = table.rebuild(*args, ce_source=self.home)
        git.assert_called_once_with(self.home, "cat-file", "blob", ledger.CE+":lib/api/api.rb")
        [excluded] = rows(files, "exclusions.csv")
        self.assertEqual((excluded["reason"], excluded["review"]), ("EE-only", "#123"))
        self.assertNotIn(b"private-source", b"".join(files.values()))
        self.assertEqual(len(rows(files, "untested.csv")), 2)
        summary = ledger.decode(files["scope-summary.json"])
        self.assertEqual(summary["mapping_scope"], "non_excluded_projection")
        self.assertFalse(summary["paired"])

    def test_ad_hoc_exclusion_does_not_remove_a_vote(self):
        items = entries()
        items[2].update(disposition="excluded", exclusion=dict(reason=PRIVATE, review="#123",
                                                              evidence="lib/api/api.rb#L2"))
        with self.assertRaises(ValueError):
            table.rebuild(*self.freeze(items), ce_source=self.home)

    def test_stale_scope_and_profile_and_changed_inventory(self):
        scope, lock, path, digest = self.freeze()
        for a, b in ((lock, "0"*64), ("1"*64, digest)):
            with self.assertRaises(ValueError):
                table.rebuild(scope, a, path, b)
        with (scope/"inventory.jsonl").open("ab") as stream:
            stream.write(b"\n")
        with self.assertRaises(ValueError):
            table.rebuild(scope, lock, path, digest)

    def test_misreported_lock_totals_rejected_even_with_new_digest(self):
        scope, _, path, digest = self.freeze()
        target = scope/"scope.lock.json"
        original = ledger.decode(target.read_bytes())
        for key, wrong in (("behavioral_passes", False), ("approved", True), ("blockers", {}),
                           ("dispositions", {}), ("assigned_e8", {"rest": 1}), ("counts", {"rest": 2})):
            data = ledger.encode(dict(original, **{key: wrong}))
            target.write_bytes(data)
            with self.subTest(key=key), self.assertRaises(ValueError):
                table.rebuild(scope, ledger.digest(data), path, digest)

    def test_distinct_case_wrong_role_unrelated_domain_and_dropped_leg(self):
        scope, lock, path, _ = self.freeze()
        for changed in (dict(case_id="other"), dict(role="anonymous"), dict(domain="W11"), dict(legs=["A"])):
            raw = ledger.encode([dict(profile()[0], **changed)])
            path.write_bytes(raw)
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                table.rebuild(scope, lock, path, ledger.digest(raw))

    def test_recalculated_f06_failure_cannot_be_hidden_by_consistent_inventory_counts(self):
        args = self.freeze()
        with patch.object(table.scoring, "reconcile", return_value={}), self.assertRaises(ValueError):
            table.rebuild(*args)

    def test_verify_rejects_each_modified_format_extra_file_and_replacement(self):
        scope, lock, path, digest = self.freeze()
        out = self.home/"public"
        args = ["--scope", str(scope), "--scope-receipt", lock, "--profile", str(path),
                "--profile-receipt", digest, "--out", str(out)]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(table.main(["write", *args]), 1)
            self.assertEqual(table.main(["verify", *args]), 1)
            self.assertEqual(table.main(["write", *args]), 2)
            for item in out.iterdir():
                data = item.read_bytes()
                item.write_bytes(data+b" ")
                self.assertEqual(table.main(["verify", *args]), 2)
                item.write_bytes(data)
            (out/"other").write_bytes(b"extra")
            self.assertEqual(table.main(["verify", *args]), 2)
        self.assertNotIn(PRIVATE, output.getvalue())


if __name__ == "__main__":
    unittest.main()
