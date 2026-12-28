"""Independent offline controls for the populated CE-to-GitCrab receiver."""
from copy import deepcopy
import unittest

import direct_b_objects
import direct_c
import ledger
import test_direct_c
import test_direct_c_objects


def fixture():
    """A synthetic input with only the CE seed and the GitCrab replay on its copy."""
    model = test_direct_c.RailsEvidence()
    model.setUp()
    raw = model.raw
    source, replay = raw["runs"]["rust"], raw["runs"]["C"]
    raw["runs"] = {"ce": source, "B": replay}
    source["target"] = "ce"
    replay["target"] = "B"
    del replay["probes"], replay["http"]
    replay["witness"] = dict(postgres="180007", project_id_type="bigint", sqlx_table_before=False,
                             sqlx_table_after=False, git_contents_equal=True, git_head_files=4,
                             projects=1, issues=2, merge_requests=1, tables=1142)
    test_direct_c_objects.populate(source["cases"], False)
    test_direct_c_objects.populate(replay["cases"], True)
    return raw


REFUSAL = "incompatible schema: projects.id is bigint, GitCrab requires UUID"


class PopulatedReceiver(unittest.TestCase):
    def setUp(self):
        self.raw = fixture()
        self.seed = self.raw["runs"]["ce"]
        self.b = self.raw["runs"]["B"]

    def extract(self):
        raw = ledger.encode(self.raw)
        return direct_b_objects.extract(raw, ledger.digest(raw), test_direct_c.REVISION)

    def blocked(self, requirement):
        report = self.extract()
        self.assertEqual(report["first_failed_requirement"], requirement)
        self.assertEqual(report["counts"], {"blocked": 120})
        self.assertEqual(set(report["selectors"]), set(direct_c.EXPECTED["replay"]))
        self.assertEqual(set(report["selectors"].values()), {"blocked"})
        self.assertIs(report["supported_evidence_complete"], False)
        self.assertIs(report["phase_b_verified"], False)
        return report

    def test_independent_b_control_never_awards_a_pass(self):
        report = self.extract()
        self.assertEqual(report["counts"], {"observed": 120})
        self.assertEqual(report["seed_counts"], {"observed": 130})
        self.assertEqual(report["binary_sha256"], self.raw["binary_sha256"])
        self.assertIs(report["pinned_image"], True)
        self.assertIs(report["supported_evidence_complete"], True)
        self.assertIs(report["phase_b_verified"], False)
        self.assertEqual(report["behavioral_passes"], 0)
        self.assertIn("independent_receiver_identity", report["unproven"])
        self.assertIsNone(report["first_failed_requirement"])
        self.raw["runs"]["C"] = None
        self.raw["runs"]["rust"] = False
        # The receipt changes, but B does not depend on either foreign leg.
        self.assertEqual(self.extract()["selectors"], report["selectors"])

    def test_legacy_targets_and_seed_schema_failure_do_not_hide_startup_failure(self):
        del self.seed["target"], self.b["target"]
        self.seed["cases"]["mr.read"]["schema_errors"] = ["private-data"]
        self.b.update(started=False, cases={}, errors=[REFUSAL])
        report = self.blocked("ce_seed_workload")
        self.assertIs(report["explicit_targets"], False)
        self.assertEqual(report["seed_counts"], {"observed": 129, "failed": 1})
        self.assertEqual(report["seed_selectors"]["mr.read"], "failed")
        self.assertEqual(report["receiver_gate"], "rust_started")
        self.assertEqual(report["diagnostics"]["category"], "incompatible_project_id")
        self.assertEqual(report["diagnostics"]["objects"], ["projects.id"])
        self.assertEqual(report["diagnostics"]["sqlstates"], [])
        self.assertEqual(report["sqlx"], dict(before=False, after=False, changed=False))
        self.assertNotIn(b"private-data", ledger.encode(report))

    def test_wrong_origin_incomplete_copy_or_missing_git_cannot_be_rescued(self):
        original = self.b["witness"]
        for patch in (dict(project_id_type="uuid"), dict(source_postgres="170012"), dict(sqlx_table_before=True),
                      dict(sqlx_table_after=1), dict(sqlx_table_before=0), dict(git_contents_equal=1),
                      dict(git_head_files=0), dict(projects=True), dict(merge_requests=0), dict(tables=-1)):
            with self.subTest(patch=patch):
                self.b["witness"] = original | patch
                self.blocked("copy")
        self.b["witness"] = original.copy()
        del self.b["witness"]["sqlx_table_after"]
        self.assertEqual(self.blocked("copy")["sqlx"], dict(before=False, after=None, changed=None))
        del self.b["witness"]
        self.blocked("copy")

    def test_project_and_issue_counts(self):
        self.b["witness"]["issues"] = 1
        self.assertEqual(self.blocked("copy_counts")["copy_counts"]["issues"], "below_seed")
        self.b["witness"]["issues"] = 3
        self.assertEqual(self.extract()["first_failed_requirement"], "exact_seed_counts")
        self.b["witness"].update(issues=2, projects=2)
        self.assertIs(self.extract()["supported_evidence_complete"], False)

    def test_foreign_target_and_wrong_phase(self):
        original = self.raw["runs"]["B"]
        for patch in (dict(target="C"), dict(target=None), dict(phase="seed"), dict(http=200), dict(probes={})):
            with self.subTest(patch=patch):
                self.raw["runs"]["B"] = original | patch
                self.blocked("receiver_identity")
        self.raw["runs"]["B"] = original
        self.seed["target"] = "rust"
        self.blocked("ce_seed_workload")

    def test_missing_receiver_or_seed(self):
        del self.raw["runs"]["B"]
        self.blocked("copy")
        self.raw["runs"]["B"] = self.b
        del self.raw["runs"]["ce"]
        self.blocked("ce_seed_workload")

    def test_sqlx_table_created_on_refusal_does_not_prove_a_migration(self):
        self.b.update(errors=[REFUSAL], started=False)
        self.b["witness"]["sqlx_table_after"] = True
        report = self.blocked("rust_started")
        self.assertEqual(report["sqlx"], dict(before=False, after=True, changed=True))
        self.assertIn("sqlx_rows_and_checksums", report["unproven"])
        self.b["started"] = True
        self.blocked("no_schema_refusal")

    def test_keep_only_bounded_signatures(self):
        self.b.update(started=1, errors=["PrivateText", "SQLSTATE 42703", "ColumnDecode",
                                         'column "PrivateText" does not exist', "PG::UndefinedColumn"])
        report = self.blocked("rust_started")
        self.assertEqual(report["diagnostics"]["sqlstates"], ["42703"])
        self.assertEqual(report["diagnostics"]["categories"], ["missing_column", "serialization"])
        self.assertEqual(report["diagnostics"]["classes"], ["PG::UndefinedColumn"])
        self.assertNotIn(b"PrivateText", ledger.encode(report))
        self.b["errors"] = None
        self.assertEqual(self.blocked("rust_started")["diagnostics"], {"malformed": True})

    def test_readback_missing_and_failed_are_distinct(self):
        self.b["cases"]["issues.read"]["ok"] = False
        del self.b["cases"]["projects.repeat"]
        self.b["cases"]["git.api.file"] = dict(kind="skip")
        report = self.extract()
        self.assertEqual(report["counts"], dict(observed=117, failed=1, skipped=1, missing=1))
        self.assertEqual(report["first_failed_requirement"], "replay")
        self.assertIs(report["stages"]["application_readback"], False)

    def test_lost_old_note_and_malformed_seed_despite_success_bits(self):
        self.b["cases"]["issues.note.list"]["body"].pop()
        self.seed["cases"]["git.api.file"]["body"]["content"] = "PrivateText"
        report = self.extract()
        self.assertEqual(report["first_failed_requirement"], "object_retention")
        self.assertEqual(report["objects"]["issues.note"]["receiver"]["reason"], "old_after_missing")
        self.assertEqual(report["objects"]["git"]["receiver"]["reason"], "invalid_seed_projection")
        self.assertNotIn(b"PrivateText", ledger.encode(report))

    def test_unmeasured_or_dirty_evidence(self):
        self.raw["image"] = "private-image"
        self.assertEqual(self.extract()["first_failed_requirement"], "pinned_image")
        self.seed["latency_ms"] = []
        self.assertEqual(self.extract()["first_failed_requirement"], "complete_seed")
        self.b["metrics"]["failures"] = 1
        self.assertEqual(self.extract()["selectors"]["perf.success"], "invalid")
        self.b["errors"] = ["unknown"]
        self.assertEqual(self.extract()["first_failed_requirement"], "receiver_errors_clear")
        self.raw["source_dirty"] = True
        with self.assertRaises(ValueError):
            self.extract()

    def test_wrong_receipt_revision_pin_and_selector_plan(self):
        data = ledger.encode(self.raw)
        with self.assertRaises(ValueError):
            direct_b_objects.extract(data, "a"*64, test_direct_c.REVISION)
        with self.assertRaises(ValueError):
            direct_b_objects.extract(data, ledger.digest(data), "a"*40)
        original = deepcopy(self.raw)
        for key in ("ce", "binary_sha256", "version", "expected"):
            with self.subTest(key=key):
                self.raw = original | {key: None}
                with self.assertRaises(ValueError):
                    self.extract()


if __name__ == "__main__":
    unittest.main()
