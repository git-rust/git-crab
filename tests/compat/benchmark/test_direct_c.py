"""Offline Rails evidence controls with no service or external fixture dependencies."""
from copy import deepcopy
import json
import unittest

import direct_c


REVISION = "1" * 40


def response(name):
    if name in direct_c.TRANSPORT:
        return dict(kind="git", ok=True, ms=1)
    if name not in direct_c.compare.REST_CASES:
        return dict(kind="check", ok=True)
    code = direct_c.STATUS.get(name, 200)
    body = {"id": 0}
    if code == 204:
        body = None
    elif name in direct_c.LISTS:
        body = []
    if name.endswith((".note.add", ".note.list", ".note.inherited")):
        row = dict(body="Confirmed before exchange" if name.endswith("inherited") else "Confirmed after exchange")
        body = row if name.endswith("add") else [row]
    if name in ("issues.next", "issues.page.3"):
        row = dict(title="Retest permissions")
        body = row if name.endswith("next") else [row]
    family, _, step = name.partition(".")
    if family in ("issues", "mr") and step in ("read", "close", "reopen", "repeat"):
        body = dict(title="Verify guide" if family == "issues" else "Review guide",
                    state="closed" if step == "close" else "opened")
    return dict(kind="rest", status=code, headers={}, body=body, ok=True, ms=1.5)


def run(phase):
    return dict(phase=phase, started=True, errors=[], metrics=dict(samples=4, failures=0), latency_ms=[1]*4,
                cases={name: response(name) for name in direct_c.EXPECTED[phase]})


class RailsEvidence(unittest.TestCase):
    def setUp(self):
        self.c = run("replay")
        self.c.update(http=200, probes=dict(read=["transaction completed"], write=["transaction completed"]),
                      witness=dict(postgres="180007", source_postgres="170012", project_id_type="uuid",
                                   sqlx_table_before=True, git_contents_equal=True, git_head_files=1,
                                   projects=1, issues=2, merge_requests=1, tables=227))
        self.raw = dict(ce=direct_c.lab.PIN, version="19.6.2", image=direct_c.lab.IMAGE, gitcrab=REVISION,
                        source_dirty=False, binary_sha256="b"*64, expected=deepcopy(direct_c.EXPECTED),
                        runs={"rust": run("seed"), "C": self.c})

    def extract(self):
        data = direct_c.ledger.encode(self.raw)
        return direct_c.extract(data, direct_c.ledger.digest(data), REVISION)

    def test_complete_subset_does_not_claim_durable_commit_or_require_b(self):
        report = self.extract()
        self.assertIs(report["supported_evidence_complete"], True)
        self.assertIs(report["phase_c_verified"], False)
        self.assertEqual(report["write_probe"]["state"], "update_rolled_back")
        self.assertIn("committed_database_transaction", report["unproven"])
        self.assertEqual(report["counts"], {"observed": 120})
        self.assertIsNone(report["first_failed_requirement"])
        self.raw["runs"]["B"] = {"started": False}
        self.assertIs(self.extract()["supported_evidence_complete"], True)

    def test_malformed_missing_duplicate_or_failed_probes(self):
        ok = ["transaction completed"]
        for pair in (None, {}, {"read": ok}, {"write": ok}, dict(read=ok, write=["probe error"]),
                     dict(read=ok, write=ok+ok), dict(read=ok, write=True), dict(read=ok, write=ok, other=ok)):
            with self.subTest(pair=pair):
                self.c["probes"] = pair
                report = self.extract()
                self.assertIs(report["supported_evidence_complete"], False)
                self.assertIs(report["stages"]["probe_pair"], False)

    def test_refusal_retains_each_stage_and_all_blocked_selectors(self):
        self.c.update(started=False, http=502, cases={}, errors=[
            'relation "application_settings" does not exist', "PG::UndefinedTable", "raw-private-data"],
            probes=dict(read=["SQLSTATE 42703", "PG::UndefinedColumn", "column projects.path does not exist"],
                        write=["ActiveModel::UnknownAttributeError", "unknown attribute 'author_id' for SwapIssue"]))
        result = self.extract()
        self.assertEqual(result["first_failed_requirement"], "read_probe")
        self.assertEqual(result["read_probe"]["diagnostics"]["sqlstates"], ["42703"])
        self.assertEqual(result["write_probe"]["diagnostics"]["objects"], ["issues.author_id"])
        self.assertEqual(result["diagnostics"]["objects"], ["application_settings"])
        self.assertEqual(result["diagnostics"]["sqlstates"], [])
        self.assertEqual(result["counts"], {"blocked": 120})
        self.assertNotIn("raw-private-data", json.dumps(result))

    def test_started_without_readiness_does_not_credit_selectors(self):
        for started, status in ((1, 200), (True, 500), (True, 200.0), (False, 200), (True, None)):
            with self.subTest(started=started, status=status):
                self.c.update(started=started, http=status)
                report = self.extract()
                self.assertEqual(report["first_failed_requirement"], "rails_ready")
                self.assertEqual(report["counts"], {"blocked": 120})
                self.assertIs(report["stages"]["application_readback"], False)

    def test_phase_c_target_pair_includes_legacy_archives_without_labels(self):
        seed = self.raw["runs"]["rust"]
        self.assertIs(self.extract()["explicit_targets"], False)
        seed["target"], self.c["target"] = "rust", "C"
        result = self.extract()
        self.assertIs(result["explicit_targets"], True)
        self.assertIs(result["supported_evidence_complete"], True)
        self.assertIn("independent_receiver_identity", result["unproven"])
        for run, valid, gate in ((seed, "rust", "seed_identity"), (self.c, "C", "receiver_identity")):
            for label in (None, False, [], "ce", "B", "converted_reverse", "private-input"):
                with self.subTest(valid=valid, label=label):
                    run["target"] = label
                    blocked = self.extract()
                    self.assertIs(blocked["supported_evidence_complete"], False)
                    self.assertEqual(blocked["first_failed_requirement"], gate)
                    self.assertEqual(blocked["counts"], {"blocked": 120})
                    self.assertEqual(blocked["read_probe"]["state"], "read_completed")
                    self.assertNotIn("private-input", json.dumps(blocked))
            del run["target"]
            self.assertEqual(self.extract()["first_failed_requirement"], gate)
            run["target"] = valid

    def test_wrong_origin_rejected_even_with_http_200(self):
        original = self.c["witness"]
        for patch in (dict(project_id_type="bigint"), dict(sqlx_table_before=False),
                      dict(git_contents_equal=1), dict(git_head_files=0), dict(sqlx_table_after=True)):
            with self.subTest(fields=patch):
                self.c["witness"] = original | patch
                result = self.extract()
                self.assertEqual(result["first_failed_requirement"], "copy")
                self.assertEqual(result["counts"], {"blocked": 120})

    def test_empty_receiver_is_diagnostic(self):
        del self.raw["runs"]["C"]
        result = self.extract()
        self.assertIs(result["supported_evidence_complete"], False)
        self.assertEqual(result["counts"], {"blocked": 120})

    def test_malformed_responses_and_success_bits(self):
        cases = self.c["cases"]
        for name, patch in (("projects.anonymous", dict(status=200)), ("projects.read", dict(body=None)),
                            ("issues.next", dict(status=500)), ("issues.read", dict(ok=1)),
                            ("git.http.fetch_replay", dict(kind="check")),
                            ("issues.persisted", dict(kind="git")),
                            ("mr.persisted", dict(schema_errors=["untrusted"]))):
            with self.subTest(name=name):
                original = cases[name]
                cases[name] = original | patch
                result = self.extract()
                self.assertIs(result["supported_evidence_complete"], False)
                self.assertNotEqual(result["selectors"][name], "observed")
                cases[name] = original

    def test_rollback_probe_never_replaces_application_readback(self):
        cases = self.c["cases"]
        for name, body in (("issues.repeat", dict(title="Verify guide", state="closed")),
                           ("mr.note.list", []), ("issues.page.3", [dict(title="Verify guide")])):
            with self.subTest(name=name):
                original = cases[name]
                cases[name] = original | dict(body=body)
                result = self.extract()
                self.assertIs(result["stages"]["probe_pair"], True)
                self.assertEqual(result["first_failed_requirement"], "application_readback")
                self.assertIs(result["supported_evidence_complete"], False)
                cases[name] = original

    def test_partial_seed_and_untrusted_runtime_are_separate_from_readiness(self):
        self.raw["image"] = "unsupported-runtime"
        self.assertEqual(self.extract()["first_failed_requirement"], "pinned_image")
        self.raw["runs"]["rust"]["cases"]["perf.success"] = dict(kind="skip")
        self.assertEqual(self.extract()["first_failed_requirement"], "complete_seed")
        self.raw["runs"]["rust"]["cases"]["issues.create"] = dict(kind="skip")
        self.assertEqual(self.extract()["first_failed_requirement"], "rust_seed_workload")

    def test_no_sensitive_output_and_error_always_blocks(self):
        self.c["errors"] = ["PG::ForeignKeyViolation", "PG::PrivateText", "SQLSTATE 23503",
                            'relation "PrivateText" does not exist']
        self.c["cases"]["projects.read"]["body"]["note"] = "PrivateText"
        result = self.extract()
        self.assertEqual(result["diagnostics"]["classes"], ["PG::ForeignKeyViolation"])
        self.assertEqual(result["first_failed_requirement"], "receiver_errors_clear")
        self.assertNotIn("PrivateText", json.dumps(result))

    def test_reject_altered_receipts_pins_and_duplicate_json_fields(self):
        data = direct_c.ledger.encode(self.raw)
        with self.assertRaises(ValueError):
            direct_c.extract(data, "a"*64, REVISION)
        with self.assertRaises(ValueError):
            direct_c.extract(data, direct_c.ledger.digest(data), "a"*40)
        duplicate = b'{"C": {}, "C": {}}'
        with self.assertRaisesRegex(ValueError, "duplicate"):
            direct_c.extract(duplicate, direct_c.ledger.digest(duplicate), REVISION)
        self.raw["expected"]["replay"].pop()
        with self.assertRaisesRegex(ValueError, "plan"):
            self.extract()


if __name__ == "__main__":
    unittest.main()
