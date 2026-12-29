"""Independent negative controls for retained D02 and empty-schema D03 evidence."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import direct_b
import ledger
import schema
import schema_receiver as receiver


def catalog(native):
    rows = [["database", "", "", "", {"version": "170012"}],
            ["table", "public", "projects", "", {"kind": "r"}],
            ["sequence", "public", "projects_id_seq", "", {"start": 1}],
            ["column", "public", "projects", "id", {"type": "uuid" if native else "bigint"}]]
    if native:
        rows.append(["table", "public", "_sqlx_migrations", "", {"kind": "r"}])
    return b"".join(ledger.encode(row) for row in rows)


class Receiver(unittest.TestCase):
    def setUp(self):
        self.expected = {1: {"sha384": "a"*96}}
        self.archive = dict(rails_source={}, sqlx_expected={"1": self.expected[1]}, sqlx_errors=[],
                            sqlx_applied=[[1, True, "a"*96]])
        empty = dict(present=False, rows=0, success=0, sha256=None)
        self.ce, rows = receiver.catalog(catalog(False), empty)
        self.rust, _ = receiver.catalog(catalog(True), receiver.history(self.archive, self.expected, {}))
        self.plan = direct_b.data_plan(rows)
        data = direct_b.data_summary(self.plan, self.plan)
        origin = dict(schema=self.ce, data=data)
        control = dict(target="native", state="ready_empty_list", target_verified=True,
                       listener=True, first_read_ns=1, first_write_ns=None,
                       before=dict(sqlx=empty, postgres="170012", project_id=None), after=self.rust)
        failure = dict(stage="schema_prepare", category="incompatible_project_id", sqlstate=None,
                       relation="projects", column="id", observed="bigint", required="uuid")
        attempts = [dict(target=name, target_verified=True, listener=False, exit=1,
                         state="exited", failure=failure, before=self.ce, after=self.ce,
                         first_read_ns=None, first_write_ns=None, repository_changed=False,
                         catalog_changed=False, counts_changed=False,
                         data_before=deepcopy(data), data_after=deepcopy(data)) for name in direct_b.COPIES]
        self.report = dict(profile=direct_b.PROFILE, source=origin, source_after=origin,
                           source_unchanged=True, control=control, attempts=attempts, exit=1,
                           outcome="refusal_unchanged", issue_249="not_observed", phase_b="not_exercised",
                           blocked=dict.fromkeys(direct_b.STEPS, "no_populated_checkpoint"))

    def check(self):
        return receiver.startup_check(self.report, self.ce, self.rust, self.plan)

    def test_refusal_and_future_readiness_remain_separate(self):
        self.assertEqual(self.check(), ("refusal_unchanged", 1))
        for item in self.report["attempts"]:
            item.update(state="ready_empty_list", listener=True, first_read_ns=2)
            del item["failure"], item["exit"]
        self.report.update(outcome="ready_ddl_only", issue_249="not_applicable", exit=0)
        self.assertEqual(self.check(), ("ready_ddl_only", 0))
        self.report["attempts"][1]["listener"] = False
        with self.assertRaises(ValueError):
            self.check()

    def test_matching_migration_counts_but_different_checksums(self):
        after = deepcopy(self.rust)
        after["sqlx"]["sha256"] = "0"*64
        self.report["control"]["after"] = after
        with self.assertRaises(ValueError):
            self.check()

    def test_cached_no_errors_cannot_hide_a_failed_migration(self):
        for row in ([1, False, "a"*96], [1, True, "b"*96], [2, True, "a"*96]):
            with self.assertRaises(ValueError):
                receiver.history(self.archive | {"sqlx_applied": [row]}, self.expected, {})

    def test_missing_ledger_relation_or_duplicate_catalog_key(self):
        for data in (catalog(False), catalog(True) * 2):
            with self.assertRaises(ValueError):
                receiver.catalog(data, self.rust["sqlx"])

    def test_origin_copy_and_change_flags_must_agree_with_snapshots(self):
        attempt = self.report["attempts"][0]
        attempt["before"] = self.rust
        with self.assertRaises(ValueError):
            self.check()
        attempt.update(before=self.ce, after=self.rust)
        with self.assertRaises(ValueError):
            self.check()
        attempt["catalog_changed"] = True
        self.report.update(outcome="refusal_with_changes", issue_249="inconclusive")
        self.assertEqual(self.check(), ("refusal_with_changes", 1))

    def test_zero_downstream_credit_after_control(self):
        self.report["phase_b"] = "match"
        with self.assertRaises(ValueError):
            self.check()
        self.report["phase_b"] = "not_exercised"
        self.report["blocked"].pop("writes")
        with self.assertRaises(ValueError):
            self.check()

    def test_d02_starts_and_all_copy_observations_are_required(self):
        for side in ("data_before", "data_after"):
            for name, value in (("tables", True), ("sequences", 0), ("sha256", "9"*64)):
                altered = deepcopy(self.report)
                altered["attempts"][0][side][name] = value
                with self.subTest(side=side, name=name), self.assertRaises(ValueError):
                    receiver.startup_check(altered, self.ce, self.rust, self.plan)
        self.plan["sequences"]["public.projects_id_seq"] = direct_b.sequence_digest([2, False])
        with self.assertRaises(ValueError):
            self.check()

    def test_reconstruct_sequence_drift_and_reject_concealed_refusal_mutations(self):
        attempt = self.report["attempts"][0]
        state = deepcopy(self.plan)
        state["sequences"]["public.projects_id_seq"] = direct_b.sequence_digest([1, True])
        attempt["data_after"] = direct_b.data_summary(self.plan, state)
        with self.assertRaises(ValueError):
            self.check()
        self.report["outcome"] = "refusal_with_changes"
        self.assertEqual(self.check(), ("refusal_with_changes", 1))
        attempt["data_after"]["changes"]["sequences"].clear()
        with self.assertRaises(ValueError):
            self.check()

    def test_aggregate_count_flag_and_typed_sparse_row_changes(self):
        attempt = self.report["attempts"][0]
        state = deepcopy(self.plan)
        self.report["outcome"] = "refusal_with_changes"
        state["tables"]["public.projects"] = 1
        attempt["data_after"] = direct_b.data_summary(self.plan, state)
        with self.assertRaises(ValueError):
            self.check()
        attempt["counts_changed"] = True
        self.assertEqual(self.check(), ("refusal_with_changes", 1))
        for value in (True, None, -1):
            state["tables"]["public.projects"] = value
            attempt["data_after"] = direct_b.data_summary(self.plan, state)
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.check()

    def test_type_error_must_match_both_catalogs(self):
        self.report["attempts"][0]["failure"]["observed"] = "integer"
        with self.assertRaises(ValueError):
            self.check()

    def test_probe_identities_and_native_controls(self):
        probes = {side: dict.fromkeys(schema.PROBES, "prepared") for side in ("ce", "rust")}
        comparison = dict(sql_shapes=schema.PROBES, read_only_prepare=probes)
        probes["ce"]["B.projects.uuid"] = "42883"
        self.assertEqual(receiver.prepare(comparison), {"B.projects.uuid": "42883"})
        probes["rust"]["B.projects.uuid"] = "42883"
        with self.assertRaises(ValueError):
            receiver.prepare(comparison)
        probes["rust"].pop("B.projects.uuid")
        with self.assertRaises(ValueError):
            receiver.prepare(comparison)

    def test_same_binary_does_not_authorize_mixed_source_or_driver(self):
        base = dict(ce=schema.CE, structure_sha256=schema.STRUCTURE, version="19.6.2",
                    candidate="1"*40, binary_sha256="b"*64, driver_clean=True, driver="2"*40)
        files = [schema.HERE / n for n in ("schema.py", "schema_inventory.sql", "snapshot.py")]
        comparison = {"metadata": dict(base, migrations_tree="3"*40,
                      driver_files={p.name: ledger.digest(p.read_bytes()) for p in files})}
        files.extend([Path(direct_b.__file__), Path(direct_b.exchange.__file__)])
        meta = base | dict(driver_files={p.name: ledger.digest(p.read_bytes()) for p in files})
        receiver.bind(comparison, {"metadata": meta}, "1"*40, "b"*64, "3"*40)
        for key, value in (("driver", "4"*40), ("candidate", "5"*40), ("driver_clean", 1)):
            with self.assertRaises(ValueError):
                receiver.bind(comparison, {"metadata": meta | {key: value}}, "1"*40, "b"*64, "3"*40)

    def test_receipt_pins_all_five_files(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            startup = folder / "direct_b.json"
            files = (*receiver.FILES, startup.name)
            for filename in files:
                (folder / filename).write_bytes(b"{}")
            digest = ledger.digest(b"{}")
            receipt = ledger.digest("".join(f"{digest}  {f}\n" for f in files).encode())
            self.assertEqual(len(receiver.evidence(folder, startup, receipt)), 5)
            startup.write_bytes(b"{} ")
            with self.assertRaises(ValueError):
                receiver.evidence(folder, startup, receipt)


if __name__ == "__main__":
    unittest.main()
