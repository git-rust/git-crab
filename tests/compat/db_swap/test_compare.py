"""Offline regression tests for DB swap reporting."""
import json
from pathlib import Path
import tempfile
import unittest

from compare import normalize, report


def copy_witness(label):
    shared = dict(postgres="180007", projects=2, issues=3, merge_requests=1, git_contents_equal=True)
    if label == "B":
        return dict(shared, project_id_type="bigint", sqlx_table_before=False, sqlx_table_after=False,
                    tables=1142, git_head_files=4)
    if label == "C":
        return dict(shared, project_id_type="uuid", sqlx_table_before=True, source_postgres="170012",
                    tables=227, git_head_files=2)
    raise ValueError(label)


def run():
    return {
        "started": True,
        "cases": {
            "projects.create": {"kind": "rest", "ok": True, "status": 201,
                                "body": {"name": "sample", "labels": ["abc"]},
                                "headers": {"X-Total": "1"}},
            "git": {"kind": "git", "ok": True},
            "readback": {"kind": "check", "ok": True},
        },
        "metrics": {"samples": 1, "scope": "application PSS", "p95_ms": 8.6},
    }


class Comparison(unittest.TestCase):
    def setUp(self):
        self.runs = {key: run() for key in ("ce", "rust", "B", "C")}
        for label in ("B", "C"):
            self.runs[label]["witness"] = copy_witness(label)
        self.runs["C"]["probes"] = {"read": ["transaction completed"], "write": ["transaction completed"]}
        self.data = {"runs": self.runs, "gitcrab": "sample", "ce": "reference", "version": "19.6.2"}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)

    def evaluate(self):
        result = report(self.data, self.out)
        self.assertEqual(result, json.loads((self.out / "diff.json").read_text()))
        self.markdown = (self.out / "compat_report.md").read_text()
        return result

    def test_normalization_keeps_stable_data_and_structure(self):
        def body(port, number, commit):
            base = f"http://127.0.0.1:{port}"
            raw = {"id": number, "created_at": str(number), "author": {"id": number},
                   "name": "sample", "empty": None, "path": f"{base}/projects/{number}/commits/{commit}",
                   "labels": ["one", "two"], "items": [True, 1, 0.1]}
            return normalize(raw, base)
        a = body(1234, 1, "a" * 40)
        self.assertEqual(a, body(4321, 2, "b" * 40))
        self.assertEqual(a["name"], "sample")
        self.assertIsNone(a["empty"])
        self.assertIs(type(a["id"]), int)
        self.assertIs(type(a["created_at"]), str)
        self.assertEqual(a["labels"], ["one", "two"])
        self.assertEqual([type(i) for i in a["items"]], [bool, int, float])

    def test_private_values_absent_from_both_files(self):
        case = self.runs["ce"]["cases"]["projects.create"]
        case["body"] = {"username": "private-user", "name": "private-name",
                        "author_email": "private@example.invalid",
                        "runners_token": "private-token", "password": ["private-entry"],
                        "fingerprint_sha256": "private-fingerprint",
                        "ssh_url_to_repo": "ssh://git@127.0.0.1:39111/sample.git"}
        case["headers"] = {"Authorization": "Basic private-auth", "Set-Cookie": "private-cookie"}
        self.runs["ce"]["errors"] = ["GET /user glpat-private-error", "Authorization: Basic private-value"]
        result = self.evaluate()
        output = json.dumps(result) + self.markdown
        self.assertNotIn("private", output)
        self.assertNotIn("39111", output)
        self.assertIn("/body/username", output)

    def test_ip_lists_and_work_item_ids_keep_structure_and_route(self):
        body = {"last_used_ips": ["192.0.2.1", "2001:db8::1", None, 17],
                "web_url": "/sample/-/work_items/44"}
        clean = normalize(body, "")
        self.assertEqual(clean["last_used_ips"], ["<redacted>", "<redacted>", None, 0])
        self.assertEqual(clean["web_url"], "/sample/-/work_items/<id>")
        self.runs["ce"]["cases"]["projects.create"]["body"] = body
        self.runs["rust"]["cases"]["projects.create"]["body"] = {
            "last_used_ips": ["198.51.100.1", 1, None], "web_url": "/sample/-/issues/10"}
        result = self.evaluate()
        self.assertEqual([(d["path"], d["kind"]) for d in result["differences"]],
                         [("/body/last_used_ips/1", "type"), ("/body/last_used_ips/3", "missing"),
                          ("/body/web_url", "value")])
        self.assertNotIn("192.0.2.1", self.markdown + json.dumps(result))

    def test_complete_run_ignores_timing_and_header_case(self):
        case = self.runs["ce"]["cases"]["projects.create"]
        case.update(ms=4.2, headers={"x-total": "1"})
        result = self.evaluate()
        self.assertTrue(result["passed"])
        self.assertEqual(result["differences"], [])
        self.assertIn("application PSS", self.markdown)
        self.assertIn("8.60", self.markdown)

    def test_explicit_pat_expiry_survives_recording_and_comparison(self):
        for side, expiry in (("ce", "2028-02-29"), ("rust", "2028-03-01")):
            body = {"expires_at": expiry, "created_at": side, "last_used_at": side}
            self.runs[side]["cases"]["auth.owner.self"] = {
                "kind": "rest", "ok": True, "status": 200, "body": normalize(body, ""),
            }
        result = self.evaluate()
        self.assertFalse(result["passed"])
        self.assertEqual([(d["case"], d["path"], d["left"]["value"], d["right"]["value"])
                          for d in result["differences"]],
                         [("auth.owner.self", "/body/expires_at", "2028-02-29", "2028-03-01")])
        self.assertIn("2028-02-29", self.markdown)

    def test_only_canonical_nonprivate_expiry_dates_are_retained(self):
        for value in ("2027-02-29", "2028-W01-1", "20280301", "2028-03-01T10:00:00Z",
                      "2028-03-01\n", "2028-03-01 private-value"):
            self.assertEqual(normalize({"expires_at": value}, "")["expires_at"], "<dynamic>")
        self.assertIsNone(normalize({"expires_at": None}, "")["expires_at"])
        private = normalize({"token": {"expires_at": "2028-03-01"}}, "")
        self.assertEqual(private["token"]["expires_at"], "<redacted>")

    def test_differences_by_pointer_and_failure_by_case(self):
        a = self.runs["ce"]["cases"]["projects.create"]
        a["body"]["a/~b"] = True
        b = self.runs["rust"]["cases"]["projects.create"]
        b.update(status=200, body={"name": "other", "labels": ["abc", None], "a/~b": 1},
                 headers={"X-Total": "2"})
        result = self.evaluate()
        self.assertFalse(result["passed"])
        self.assertEqual(result["pairs"]["seed"]["counts"]["failed"], 1)
        diffs = {d["path"]: d for d in result["differences"]}
        self.assertEqual(len(result["differences"]), 5)
        self.assertEqual(diffs["/body/a~1~0b"]["kind"], "type")
        self.assertEqual(diffs["/body/labels/1"]["left"], {"type": "missing"})
        self.assertEqual(diffs["/body/labels/1"]["right"], {"type": "null", "value": None})
        self.assertEqual(diffs["/body/name"]["right"]["value"], "other")
        self.assertEqual(diffs["/headers/x-total"]["left"]["value"], "1")
        self.assertEqual(diffs["/status"]["left"]["value"], 201)
        appendix = self.markdown.split("## Appendix of response differences")[1]
        for path in diffs:
            self.assertIn(path, appendix)
        self.assertIn("boolean ` true ` | integer ` 1 `", appendix)
        self.assertIn("missing | null", appendix)

    def test_appendix_groups_identical_diffs_and_only_shortens_compounds(self):
        text = "stable string " * 20
        for side in ("ce", "rust"):
            cases = self.runs[side]["cases"]
            cases["projects.read"] = cases["projects.create"]
        self.runs["ce"]["cases"]["projects.create"]["body"].update(
            title=text, extra={"summary": text + "compound end"})
        result = self.evaluate()
        self.assertEqual(len(result["differences"]), 4)
        appendix = self.markdown.split("## Appendix of response differences")[1]
        self.assertEqual(appendix.count("projects.create, projects.read"), 2)
        self.assertIn(text, appendix)
        self.assertIn("…", appendix)
        self.assertNotIn("compound end", appendix)
        self.assertIn("compound end", json.dumps(result))

    def test_schema_errors_fail_even_with_equal_payloads(self):
        errors = ["$.namespace.kind missing", "$.name expected string"]
        self.runs["rust"]["cases"]["projects.create"]["schema_errors"] = errors
        result = self.evaluate()
        self.assertFalse(result["passed"])
        self.assertEqual(result["differences"], [])
        self.assertEqual(result["runs"]["rust"]["counts"]["failed"], 1)
        case = result["pairs"]["seed"]["cases"]["projects.create"]
        self.assertEqual(case["rust"]["schema_errors"], errors)
        for message in errors:
            self.assertIn(message, self.markdown)

    def test_failures_independent_of_missing_skipped_and_blocked(self):
        for side in ("ce", "rust"):
            self.runs[side]["cases"]["readback"]["ok"] = False
        self.runs["ce"]["cases"].pop("git")
        self.runs["rust"]["cases"]["projects.create"] = {"kind": "skip", "reason": "no credentials"}
        self.runs["B"] = {"started": False, "errors": ["migration failed"]}
        del self.runs["C"]
        result = self.evaluate()
        self.assertFalse(result["passed"])
        self.assertEqual(result["runs"]["ce"]["counts"]["failed"], 1)
        self.assertEqual(result["pairs"]["seed"]["counts"],
                         dict(passed=0, failed=1, skipped=1, missing=1, blocked=0))
        self.assertEqual(result["runs"]["B"]["startup"], "startup failed")
        self.assertEqual(result["runs"]["C"]["startup"], "blocked")
        self.assertEqual(result["pairs"]["replay"]["counts"]["failed"], 0)
        self.assertEqual(result["totals"]["failed"], 1)
        self.assertEqual(result["totals"]["startup_failed"], 1)
        self.assertEqual(result["totals"]["startup_blocked"], 1)
        self.assertIn("no credentials", self.markdown)
        self.assertIn("migration failed", self.markdown)

    def test_replay_differences_and_errors_fail_independently(self):
        self.runs["B"]["cases"]["git"]["ok"] = False
        result = self.evaluate()
        self.assertFalse(result["passed"])
        self.assertEqual(result["pairs"]["replay"]["counts"]["failed"], 1)
        self.runs["B"]["cases"]["git"]["ok"] = True
        self.runs["B"]["errors"] = ["interrupted"]
        self.assertFalse(self.evaluate()["passed"])

    def test_one_failed_startup_preserves_independent_peer_outcomes(self):
        self.runs["B"] = {"started": False, "errors": ["migration failed"]}
        self.runs["C"]["cases"]["git"]["ok"] = False
        self.runs["C"]["cases"]["readback"] = {"kind": "skip", "reason": "missing fixture"}
        result = self.evaluate()
        self.assertFalse(result["passed"])
        self.assertEqual(result["differences"], [])
        self.assertEqual(result["runs"]["C"]["counts"], dict(passed=1, failed=1, skipped=1))
        self.assertEqual(result["pairs"]["replay"]["counts"]["blocked"], 3)
        self.assertIn("| C · CE on GitCrab data | started | 2 | 1 | 1 | 1 | 0 |", self.markdown)
        self.assertIn("| replay | blocked | — | — | — | — | 3 |", self.markdown)
        self.assertIn("| git | blocked | failed | blocked | — |", self.markdown)
        self.assertIn("missing fixture", self.markdown)

    def test_copy_and_probe_evidence_survives_two_failed_startups(self):
        self.runs["B"] = {"started": False, "witness": {"project_id_type": "bigint", "projects": 1}}
        self.runs["C"] = {
            "started": False,
            "witness": {"project_id_type": "integer", "projects": 2, "issues": 0},
            "probes": {"read": ["transaction completed"],
                       "write": ["PG::UndefinedColumn", "SQLSTATE 42703", "glpat-private"]},
        }
        result = self.evaluate()
        self.assertFalse(result["passed"])
        self.assertEqual(result["totals"]["startup_failed"], 2)
        self.assertEqual(result["totals"]["failed"], 0)
        self.assertEqual(result["runs"]["C"]["counts"]["passed"], 0)
        self.assertEqual(result["runs"]["C"]["witness"], self.runs["C"]["witness"])
        self.assertEqual(result["runs"]["C"]["probes"]["read"], ["transaction completed"])
        self.assertIn("**Replay blocked.**", self.markdown)
        self.assertIn("Paired contracts evaluated **3**", self.markdown)
        self.assertIn("| replay | blocked | — | — | — | — | — |", self.markdown)
        self.assertIn("| Field | B | C |", self.markdown)
        self.assertIn("| project_id_type | bigint | integer |", self.markdown)
        self.assertIn("| issues | — | 0 |", self.markdown)
        self.assertIn("| C | read | transaction completed |", self.markdown)
        self.assertIn("| C | write | PG::UndefinedColumn, SQLSTATE 42703", self.markdown)
        self.assertNotIn("glpat-private", self.markdown + json.dumps(result))

    def test_no_evidence_cannot_pass(self):
        for label in ("B", "C"):
            self.runs[label]["cases"] = {}
        self.assertFalse(self.evaluate()["passed"])
        self.data["expected"] = {"replay": ["git"]}
        self.assertEqual(self.evaluate()["pairs"]["replay"]["counts"]["missing"], 1)

    def test_seed_evidence_cannot_substitute_for_replay(self):
        self.runs["C"]["phase"] = "seed"
        self.assertFalse(self.evaluate()["passed"])

    def assert_copy_blocked(self, label, reason):
        result = self.evaluate()
        self.assertFalse(result["passed"])
        self.assertTrue(result["pairs"]["seed"]["passed"])
        replay = result["pairs"]["replay"]
        self.assertFalse(replay["ready"])
        self.assertEqual(replay["counts"]["blocked"], 3)
        self.assertEqual(replay["counts"]["passed"], 0)
        self.assertEqual(replay["cases"]["git"][label]["result"], "blocked")
        other = "C" if label == "B" else "B"
        self.assertEqual(replay["cases"]["git"][other]["result"], "passed")
        self.assertEqual(result["runs"][label]["startup"], "started")
        error, = result["runs"][label]["errors"]
        self.assertIn(reason, error)
        self.assertIn(f"- {label} — {error}", self.markdown)
        self.assertNotIn("Recorded cases passed", self.markdown)

    def test_copy_witness_required_on_each_replay_target(self):
        for label in ("B", "C"):
            run = self.runs[label]
            del run["witness"]
            self.assert_copy_blocked(label, "witness")
            for malformed in (None, {}, ["bad"], 1, "invalid"):
                with self.subTest(label=label, malformed=malformed):
                    run["witness"] = malformed
                    self.assert_copy_blocked(label, "witness")
            run["witness"] = copy_witness(label)
        self.assertTrue(self.evaluate()["passed"])

    def test_git_copy_requires_true_and_a_positive_head_count(self):
        for label in ("B", "C"):
            for key, bad in (("git_contents_equal", (False, 1, "true", None)),
                             ("git_head_files", (0, -1, True, 1.5, "1", None))):
                witness = self.runs[label]["witness"] = copy_witness(label)
                del witness[key]
                self.assert_copy_blocked(label, key)
                for value in bad:
                    with self.subTest(label=label, key=key, value=value):
                        witness[key] = value
                        self.assert_copy_blocked(label, key)
            self.runs[label]["witness"] = copy_witness(label)

    def test_database_copy_requires_typed_counts_versions_and_ledger_state(self):
        for label in ("B", "C"):
            bad = dict.fromkeys(("tables", "projects", "issues", "merge_requests"), (0, -1, True, 1.0, "1"))
            bad["postgres"] = (180007, True, "unknown", "")
            bad["sqlx_table_before"] = (label == "B", int(label == "C"), "false")
            if label == "B":
                bad["sqlx_table_after"] = (0, "false", None)
            else:
                bad["source_postgres"] = (170012, "invalid", None)
            for key, values in bad.items():
                witness = self.runs[label]["witness"] = copy_witness(label)
                del witness[key]
                self.assert_copy_blocked(label, key)
                for value in values:
                    with self.subTest(label=label, key=key, value=value):
                        witness[key] = value
                        self.assert_copy_blocked(label, key)
            self.runs[label]["witness"] = copy_witness(label)

    def test_database_copy_rejects_wrong_origin_and_mixed_witnesses(self):
        for label, other, foreign_key in (("B", "C", "source_postgres"), ("C", "B", "sqlx_table_after")):
            run = self.runs[label]
            run["witness"] = copy_witness(other)
            self.assert_copy_blocked(label, "project_id_type")
            run["witness"] = copy_witness(label)
            run["witness"][foreign_key] = copy_witness(other)[foreign_key]
            self.assert_copy_blocked(label, foreign_key)
            run["witness"] = copy_witness(label)

    def test_matching_workload_requires_both_active_record_probes(self):
        control = self.evaluate()
        self.assertTrue(control["passed"])
        good = self.runs["C"].pop("probes")
        for probes in (None, {}, {"read": good["read"]}, {"write": good["write"]},
                       {**good, "write": ["probe error"]}, {**good, "read": ["SQLSTATE 42703"]},
                       {**good, "write": ["transaction completed", "probe error"]}):
            with self.subTest(probes=probes):
                if probes is not None:
                    self.runs["C"]["probes"] = probes
                result = self.evaluate()
                self.assertFalse(result["passed"])
                self.assertEqual(result["totals"], control["totals"])
                self.assertEqual(result["runs"]["C"]["probes"], probes or {})
                self.assertIn("ActiveRecord", self.markdown)
                self.assertNotIn("Recorded cases passed", self.markdown)

    def test_failed_or_empty_sample_series_cannot_pass(self):
        for metrics in [{"samples": 1, "failures": 1}, {"samples": 0}]:
            with self.subTest(metrics=metrics):
                self.runs["B"]["metrics"] = metrics
                result = self.evaluate()
                self.assertFalse(result["passed"])
                self.assertEqual(result["totals"]["failed"], 0)

    def test_missing_body_is_different_from_recorded_null(self):
        for label in ("ce", "rust"):
            self.runs[label]["cases"]["projects.create"]["body"] = None
        self.assertTrue(self.evaluate()["passed"])
        for label in ("ce", "rust"):
            del self.runs[label]["cases"]["projects.create"]["body"]
        self.assertFalse(self.evaluate()["passed"])


if __name__ == "__main__":
    unittest.main()
