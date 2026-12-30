"""Offline negative controls for isolated profiles. No container, database or credentials."""
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ce_lab as lab
import ce_profiles as profiles


spec = importlib.util.spec_from_file_location("compat", profiles.ROOT / "scripts/compat.py")
matrix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(matrix)


SUMMARY = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 200 filtered out\n"


def markers(name):
    log = ""
    for key in profiles.CASES[name]:
        log += f"CE_CASE {key}\n"
        if name in profiles.RUST and key in ("rebase.clean", "rebase.conflict", profiles.CASES[name][-1]):
            log += "CE_PROJECT_DELETE 202\n"
    return log


def graphql_run():
    ready = "REST merge request diff ready in 200 ms\n"
    counts = "Checked 66 page queries and 136 GraphQL requests\n"
    probes = "".join(f"GQL_PROBE {number}\n" for number in range(1, 137))
    captures = "GQL_CAPTURE responses\nGQL_CAPTURE schema\n"
    return ready + markers("graphql").replace("CE_CASE graphql.operations", probes + counts + captures
                                               + "CE_CASE graphql.operations") + SUMMARY


@contextmanager
def sandbox():
    cwd, mode = os.getcwd(), os.umask(0o077)
    try:
        with patch.dict(os.environ), patch.object(lab, "Lab") as relay, patch("builtins.print"):
            relay.return_value.__enter__.return_value.server_address = ("127.0.0.1", 9001)
            yield
    finally:
        os.chdir(cwd)
        os.umask(mode)


class Paired(unittest.TestCase):
    def test_require_exact_rust_summary_and_both_outcomes(self):
        complete = markers("rebase") + SUMMARY
        self.assertTrue(profiles.evidence("rebase", "ce", complete, 0)["passed"])
        for bad in (SUMMARY, complete + SUMMARY, complete.replace("1 passed", "0 passed"),
                    complete.replace("0 ignored", "1 ignored"), complete.replace("0 failed", "1 failed"),
                    complete.replace("CE_CASE rebase.conflict\n", ""), complete + markers("rebase")):
            self.assertFalse(profiles.evidence("rebase", "ce", bad, 0)["passed"])
        self.assertFalse(profiles.evidence("rebase", "ce", complete, 1)["passed"])

    def test_conflict_progress_reports_only_fixed_stages_and_never_awards_a_pass(self):
        prefix = markers("rebase").split("CE_CASE rebase.conflict\n")[0]
        for marker in ("submit", "queued", "already-idle", "idle", "refs", "PRIVATE_TOKEN"):
            output = prefix + f"CE_CONFLICT {marker}\nCE_PROJECT_DELETE 202\n" + SUMMARY
            row = profiles.evidence("rebase", "ce", output, 0)
            self.assertFalse(row["passed"])
            self.assertEqual((row["confirmed"], row["failed_at"]), (3, "rebase.conflict"))
            self.assertEqual(row.get("conflict_step"), None if marker == "PRIVATE_TOKEN" else marker)
            self.assertNotIn("PRIVATE_TOKEN", json.dumps(row))

    def test_old_rebase_report_cannot_qualify_the_new_ci_case(self):
        old = ("CE_CASE rebase.clean-denied\nCE_CASE rebase.clean\nCE_PROJECT_DELETE 202\n"
               "CE_CASE rebase.conflict-denied\nCE_CASE rebase.conflict\nCE_PROJECT_DELETE 202\n")
        for side in ("ce", "forge"):
            for extra, failed_at in (("", "rebase.ci-denied"), ("CE_CASE rebase.ci-denied\n", "rebase.ci")):
                result = profiles.evidence("rebase", side, old + extra + SUMMARY, 0)
                self.assertFalse(result["passed"])
                self.assertEqual(result["expected"], 6)
                self.assertEqual(result["failed_at"], failed_at)

    def test_matrix_checks_each_paired_readme_marker_once(self):
        log = markers("dom").encode().splitlines()
        for name in ("compat.project_summary.browser", "ce.project_summary.browser"):
            self.assertEqual(matrix.inventory()[name]["expected"], len(log))
        self.assertEqual(matrix.readme_checks(log), len(log))
        for bad in (log[:-1], log + log[:1], log[:-1] + log[:1], log[::-1], [b"PASS fake"] * 7):
            self.assertNotEqual(matrix.readme_checks(bad), len(log))

    def test_browser_and_api_have_separate_denominators(self):
        for side in ("ce", "forge"):
            self.assertTrue(profiles.evidence("dom", side, markers("dom"), 0)["passed"])
            self.assertFalse(profiles.evidence("dom", side, markers("summary"), 0)["passed"])
            denied = profiles.evidence("dom", side, markers("dom").replace("dom.revoked", "PRIVATE_TOKEN"), 0)
            self.assertFalse(denied["passed"])
            self.assertEqual(denied["failed_at"], "dom.revoked")
            self.assertNotIn("PRIVATE_TOKEN", json.dumps(denied))
        api = markers("summary")
        self.assertTrue(profiles.evidence("summary", "ce", api, 0)["passed"])
        self.assertFalse(profiles.evidence("summary", "forge", api, 0)["passed"])
        self.assertTrue(profiles.evidence("summary", "forge", api + "CE_CASE summary.activity\n", 0)["passed"])

    def test_diff_readiness_is_timed_and_has_both_blob_controls(self):
        time = "REST merge request diff ready in 1169 ms\n"
        complete = time + markers("diff") + SUMMARY
        row = profiles.evidence("diff", "ce", complete, 0)
        self.assertTrue(row["passed"])
        self.assertEqual(row["ready_ms"], 1169)
        for log in (complete.replace(time, ""), complete.replace("1169", "45000"), time + complete,
                    complete.replace("CE_CASE diff.blobs", "")):
            self.assertFalse(profiles.evidence("diff", "ce", log, 0)["passed"])

    def test_project_cleanup_is_separate_from_blob_checks_and_never_retried(self):
        complete = "REST merge request diff ready in 745 ms\n" + markers("diff") + SUMMARY
        accepted = "CE_PROJECT_DELETE 202\n"
        for side in ("forge", "ce"):
            for result in ("timeout", "transport", "invalid", "403", "500", "204", "PRIVATE_TOKEN"):
                log = complete.replace(accepted, f"CE_PROJECT_DELETE {result}\n")
                row = profiles.evidence("diff", side, log, 0)
                self.assertEqual(row["confirmed"], 2)
                self.assertFalse(row["passed"])
                self.assertEqual(row["failed_at"], "project_delete")
                self.assertEqual(row["project_deletes"], ["invalid" if result == "PRIVATE_TOKEN" else result])
                self.assertNotIn("PRIVATE_TOKEN", json.dumps(row))
            for log in (complete.replace(accepted, ""), complete + accepted, complete + "CE_PROJECT_DELETE\n",
                        accepted + complete.replace(accepted, "")):
                self.assertFalse(profiles.evidence("diff", side, log, 0)["passed"])

    def test_each_rebase_project_must_be_deleted_before_the_next_fixture(self):
        accepted = "CE_PROJECT_DELETE 202\n"
        projects = markers("rebase").split(accepted)
        self.assertEqual(len(projects), 4)
        for side in ("forge", "ce"):
            for index in range(3):
                before = accepted.join(projects[:index + 1])
                after = accepted.join(projects[index + 1:]) + SUMMARY
                shifted = before.rstrip().rsplit("\n", 1)
                early = shifted[0] + "\n" + accepted + shifted[1] + "\n" + after
                for log in (before + after, before + accepted * 2 + after, early, before + "CE_PROJECT_DELETE timeout\n"):
                    result = profiles.evidence("rebase", side, log, 0)
                    self.assertFalse(result["passed"])
                    self.assertEqual(result["failed_at"], "project_delete")

    def test_graphql_short_or_unmeasured_suite_never_qualifies(self):
        counts = "Checked 66 page queries and 136 GraphQL requests\n"
        probes = "".join(f"GQL_PROBE {number}\n" for number in range(1, 137))
        complete = graphql_run()
        self.assertTrue(profiles.evidence("graphql", "forge", complete, 0)["passed"])
        for log in (complete.replace(counts, ""), complete.replace("66", "2"), complete.replace("136", "135"),
                    complete + counts, complete.replace("CE_CASE graphql.operations", ""),
                    complete.replace("GQL_PROBE 84", "GQL_PROBE 85"), complete.replace(probes, "")):
            self.assertFalse(profiles.evidence("graphql", "forge", log, 0)["passed"])
        aborted = profiles.evidence("graphql", "ce", "GQL_PROBE 1\nGQL_PROBE 2\nPRIVATE_TOKEN", 1)
        self.assertEqual(aborted["last_started"], {"index": 2, "operation": "mergeRequestSetSubscription",
                                                  "role": "reporter"})
        self.assertNotIn("PRIVATE_TOKEN", json.dumps(aborted))

    def test_graphql_after_requests_distinguishes_contract_write_and_schema_failures(self):
        complete = graphql_run()
        original = complete.replace("CE_CASE graphql.operations\n", "")
        for side in ("forge", "ce"):
            failed = original.replace("GQL_PROBE 6\n", "GQL_PROBE 6\nGQL_REJECT 6 wrong_visibility\n")
            for cut, reason in (("GQL_CAPTURE responses", "graphql.write"),
                                ("GQL_CAPTURE schema", "graphql.introspection"),
                                ("CE_PROJECT_DELETE", "graphql.responses")):
                row = profiles.evidence("graphql", side, failed.split(cut)[0], 1)
                self.assertFalse(row["passed"])
                self.assertEqual(row["failed_at"], reason)
                self.assertEqual((row["confirmed"], row["queries"], row["requests"]), (2, 66, 136))
                self.assertEqual(row["rejected"], [{"index": 6, "operation": "reviewDrawer",
                                                     "role": "revoked", "reason": "wrong_visibility"}])
            # Even a successful exit and case marker cannot override an invalid trace.
            for extra in ("GQL_REJECT 6 wrong_visibility\n", "GQL_REJECT 6 PRIVATE_TOKEN\n",
                          "GQL_REJECT 7 unexpected_graphql_errors\n", "GQL_CAPTURE responses\n",
                          "GQL_REJECT 6 wrong_visibility\n" * 2, "GQL_PROBE untrusted\n"):
                log = complete.replace("GQL_PROBE 7\n", extra + "GQL_PROBE 7\n")
                row = profiles.evidence("graphql", side, log, 0)
                self.assertFalse(row["passed"])
                self.assertNotIn("PRIVATE_TOKEN", json.dumps(row))
            for bad in (complete.replace("GQL_CAPTURE schema\n", ""), complete + "GQL_CAPTURE schema\n",
                        complete.replace("GQL_CAPTURE responses\n", "")):
                self.assertFalse(profiles.evidence("graphql", side, bad, 0)["passed"])

    def test_comparison_rejects_repeated_or_wrong_side_evidence(self):
        catalog = profiles.ROOT / "tests/fixtures/ce-19.6.2/ce-graphql-19.6.2.json"
        docs = json.loads(catalog.read_bytes())["browser"]["observed_operations"]
        rows = [{"name": "mergeRequestSetSubscription", "role": role, "status": "match"}
                for role in ("reporter", "reporter", "reporter", "revoked")]
        for doc in docs:
            expected = "known_ce_missing_field" if doc["name"] == "projectGenerateDescriptionPermissions" else "match"
            rows.extend({"name": doc["name"], "role": role, "status": expected} for role in ("owner", "revoked"))
        with tempfile.TemporaryDirectory() as work:
            bundle = Path(work) / "bundle"
            bundle.write_bytes(b"synthetic")
            env = {"FORGE_TEST_GRAPHQL_SHA": "e" * 40, "FORGE_TEST_GRAPHQL_RUN": "lab",
                   "FORGE_TEST_GRAPHQL_OPERATIONS": str(bundle)}
            report = {"upstream": profiles.UPSTREAM, "run": "lab", "candidate": "e" * 40,
                      "binary_sha256": "a" * 64, "bundle_sha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
                      "page_queries": 66, "mutations": 1, "requests_executed": {"ce": 136, "forge": 136},
                      "rows": rows, "differences": 0}
            valid = profiles.comparison(report, env, "a" * 64)
            legacy = env.copy()
            legacy["E8_FORGE_SHA"] = legacy.pop("FORGE_TEST_GRAPHQL_SHA")
            self.assertEqual(profiles.comparison(report, legacy, "a" * 64), valid)
            with self.assertRaises(ValueError):
                profiles.comparison(report, legacy | {"FORGE_TEST_GRAPHQL_SHA": "d" * 40}, "a" * 64)
            self.assertEqual(valid["matched"], 134)
            self.assertEqual(valid["known_ce_missing_field"], 2)
            self.assertEqual(len(valid["outcomes"]), 136)
            notes = next(r for r in rows if r["name"] == "workItemNotesByIid" and r["role"] == "owner")
            page = {"nodes": 3, "startCursor": False, "endCursor": False,
                    "hasPreviousPage": False, "hasNextPage": False}
            with patch.dict(notes, status="different", ce={"pagination": [page | {"nodes": 4}]},
                            forge={"pagination": [page], "error": None, "raw": "PRIVATE_TOKEN"}):
                result = profiles.comparison(report | {"differences": 1}, env, "a" * 64)
                self.assertEqual(result["differences"], 1)
                self.assertEqual(result["outcomes"][rows.index(notes)]["pages"],
                                 {"ce": page | {"nodes": 4}, "forge": page})
                self.assertNotIn("PRIVATE_TOKEN", json.dumps(result))
                for bad in ({"nodes": True}, {"nodes": -1}, {"nodes": 16}, {"raw": "PRIVATE_TOKEN"},
                            {"endCursor": "PRIVATE_TOKEN"}, {"hasNextPage": 0}):
                    with patch.dict(notes["forge"], pagination=[page | bad]):
                        result = profiles.comparison(report | {"differences": 1}, env, "a" * 64)
                        self.assertEqual(result["outcomes"][rows.index(notes)]["pages"]["forge"], "unconfirmed")
                        self.assertNotIn("PRIVATE_TOKEN", json.dumps(result))
            with patch.dict(rows[4], status="different", variables={"private": "PRIVATE_TOKEN"},
                            forge={"failure": "unexpected_graphql_errors", "raw": "PRIVATE_TOKEN"}):
                result = profiles.comparison(report | {"differences": 1}, env, "a" * 64)
                self.assertEqual(result["outcomes"][4], {"index": 5, "operation": docs[0]["name"], "role": "owner",
                                                         "status": "different", "forge": "unexpected_graphql_errors"})
                self.assertNotIn("PRIVATE_TOKEN", json.dumps(result))
            with patch.dict(rows[4], status="different", forge={"failure": "PRIVATE_TOKEN"}), self.assertRaises(ValueError):
                profiles.comparison(report | {"differences": 1}, env, "a" * 64)
            for change in ({"run": "other"}, {"candidate": "d" * 40}, {"rows": rows[:-1] + [rows[0]]},
                           {"requests_executed": {"ce": 135, "forge": 136}}, {"differences": 1},
                           {"bundle_sha256": "b" * 64}, {"upstream": "e" * 40}):
                with self.assertRaises(ValueError):
                    profiles.comparison(report | change, env, "a" * 64)

    def test_candidate_rejects_artifacts_from_another_checkout(self):
        with tempfile.TemporaryDirectory() as work, patch.object(profiles, "ROOT", Path(work) / "checkout"):
            root = profiles.ROOT
            binary = root / "target/debug/forge-server"
            test = binary.parent / "deps/server-cafe"
            test.parent.mkdir(parents=True)
            outside = Path(work) / "other"
            for file in (binary, test, outside):
                file.write_bytes(b"fixture")
                file.chmod(0o700)
            artifact = {"reason": "compiler-artifact", "manifest_path": str(root / "Cargo.toml"),
                        "target": {"name": "server", "kind": ["test"], "src_path": str(root / "tests/server.rs")},
                        "executable": str(test)}
            with patch.object(profiles, "run", return_value=json.dumps(artifact)):
                self.assertEqual(profiles.candidate(True), (binary, test))
            with patch.object(profiles, "run") as call:
                self.assertEqual(profiles.candidate(False), (binary, None))
                call.assert_not_called()
            for extra in ({"manifest_path": str(outside)}, {"executable": str(outside)},
                          {"target": artifact["target"] | {"src_path": str(outside)}}):
                with patch.object(profiles, "run", return_value=json.dumps(artifact | extra)), self.assertRaises(ValueError):
                    profiles.candidate(True)
            unit = "a5ef7882acb6a8d6"
            folder = binary.parent / "build/forge-server" / unit / "out"
            folder.mkdir(parents=True)
            selected = folder / f"server-{unit}"
            selected.write_bytes(b"fixture")
            selected.chmod(0o700)
            with patch.object(profiles, "run", return_value=json.dumps(artifact | {"executable": str(selected)})):
                self.assertEqual(profiles.candidate(True), (binary, selected))
            for wrong in (folder / "server-2222222222222222", folder / "unrelated", binary.parent / selected.name):
                wrong.write_bytes(b"fixture")
                wrong.chmod(0o700)
                with patch.object(profiles, "run", return_value=json.dumps(artifact | {"executable": str(wrong)})), self.assertRaises(ValueError):
                    profiles.candidate(True)
            selected.unlink()
            selected.symlink_to(outside)
            with patch.object(profiles, "run", return_value=json.dumps(artifact | {"executable": str(selected)})), self.assertRaises(ValueError):
                profiles.candidate(True)
            binary.unlink()
            binary.symlink_to(outside)
            with self.assertRaises(ValueError):
                profiles.candidate(False)

    def test_summary_requires_the_same_candidate_after_cleanup(self):
        revision = "a" * 40
        for change in ("unchanged", "bytes", "missing", "redirected", "revision"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as work, sandbox(), \
                    patch.object(profiles, "ROOT", Path(work)), \
                    patch.object(profiles, "check", return_value=True), patch("builtins.print") as emitted:
                binary = Path(work) / "target/debug/forge-server"
                binary.parent.mkdir(parents=True)
                binary.write_bytes(b"candidate")
                binary.chmod(0o700)
                os.environ.update(GITHUB_SHA=revision, GITHUB_REF="refs/heads/main",
                                  GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_WORKSPACE=work)

                @contextmanager
                def disposable(**_):
                    yield dict.fromkeys(("QA_USERNAME", "QA_TOKEN", "QA_PEER_USERNAME", "QA_PEER_TOKEN",
                                        "QA_PEER_PASSWORD", "FORGE_TEST_CE_URL"), "fixture")
                    if change == "bytes":
                        binary.write_bytes(b"different")
                    elif change == "missing":
                        binary.unlink()
                    elif change == "redirected":
                        moved = binary.rename(binary.with_name("other"))
                        binary.symlink_to(moved)

                head = "b" * 40 if change == "revision" else revision
                with patch.object(profiles, "run", side_effect=[revision, head]), \
                        patch.object(profiles, "disposable", disposable):
                    if change == "unchanged":
                        profiles.exercise("readme")
                        summary = json.loads(emitted.call_args.args[0])
                        self.assertEqual(summary["candidate"], revision)
                        self.assertEqual(summary["binary_sha256"], hashlib.sha256(b"candidate").hexdigest())
                        self.assertEqual(summary["completed_stages"], 4)
                    else:
                        with self.assertRaises(ValueError):
                            profiles.exercise("readme")
                        emitted.assert_not_called()

    def test_all_profiles_use_local_build_from_another_working_directory(self):
        with sandbox(), tempfile.TemporaryDirectory() as work:
            os.chdir(work)
            binary = Path(work) / "forge-server"
            binary.write_bytes(b"candidate")
            executable = Path(work) / "server-test"
            (Path(work) / "paired-graphql").mkdir()
            fake = {"QA_USERNAME": "owner", "QA_TOKEN": "fixture", "QA_PEER_USERNAME": "peer",
                    "QA_PEER_TOKEN": "peer", "QA_PEER_PASSWORD": "fake", "FORGE_BIN": "/outside",
                    "FORGE_TEST_CE_URL": "http://127.0.0.1:8080"}
            os.environ.update(GITHUB_SHA="a" * 40, GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch",
                              GITHUB_WORKSPACE=str(profiles.ROOT), RUNNER_TEMP=work)
            with patch.object(profiles, "run", return_value="a" * 40), \
                    patch.object(profiles, "candidate", return_value=(binary, executable)), \
                    patch.object(profiles, "graphql_control", return_value={"FORGE_TEST_GRAPHQL_RUN": "first"}), \
                    patch.object(profiles, "compare", return_value=True) as compare, \
                    patch.object(profiles, "schemas", return_value=True) as schemas, \
                    patch.object(profiles, "disposable") as lab_context, \
                    patch.object(profiles, "check", return_value=True) as calls:
                lab_context.return_value.__enter__.return_value = fake
                for name in ("readme", "rebase", "diff", "graphql"):
                    profiles.exercise(name)
                self.assertEqual(len(calls.call_args_list), 11)
                pair = calls.call_args_list[-3:]
                self.assertEqual([call.args[1] for call in pair], ["forge", "ce", "ce"])
                forge, cold, warm = (call.args[2] for call in pair)
                self.assertEqual(cold["FORGE_TEST_CE_URL"], warm["FORGE_TEST_CE_URL"])
                self.assertTrue(pair[-1].kwargs["repeat"])
                self.assertFalse(Path(warm["FORGE_TEST_GRAPHQL_SCHEMA"]).parent.exists())
                self.assertEqual(forge["FORGE_TEST_GRAPHQL_RUN"], cold["FORGE_TEST_GRAPHQL_RUN"])
                self.assertNotEqual(cold["FORGE_TEST_GRAPHQL_RUN"], warm["FORGE_TEST_GRAPHQL_RUN"])
                for key in ("FORGE_TEST_GRAPHQL_EVIDENCE", "FORGE_TEST_GRAPHQL_SCHEMA"):
                    self.assertEqual(len({env[key] for env in (forge, cold, warm)}), 3)
                for failed in range(3):
                    calls.side_effect = [i != failed for i in range(3)]
                    with self.assertRaises(ValueError):
                        profiles.exercise("graphql")
                self.assertEqual(compare.call_count, 4)
                self.assertEqual(schemas.call_count, 4)
                for call in pair:
                    _, side, env, _ = call.args
                    self.assertEqual(Path(env["FORGE_TEST_GRAPHQL_SCHEMA"]).name, side + "-schema.json")
                for call in calls.call_args_list:
                    name, side, env, suite = call.args
                    if side == "forge":
                        self.assertEqual(env["FORGE_BIN"], str(binary))
                    elif name == "summary":
                        self.assertEqual((env["QA_USERNAME"], env["QA_TOKEN"]), ("peer", "peer"))
                        self.assertFalse(any(key.startswith("QA_PEER_") for key in env))
                    elif name == "dom":
                        self.assertEqual((env["QA_USERNAME"], env["QA_PEER_USERNAME"]), ("owner", "peer"))
                    if name in profiles.RUST:
                        self.assertEqual(suite, executable)
                        self.assertEqual(env["FORGE_TEST_PAIRED_BINARY"], str(binary))
            self.assertEqual(Path.cwd(), profiles.ROOT)

    def test_graphql_schema_totals_bind_both_captures_and_hide_raw_fields(self):
        roots = json.loads((profiles.ROOT / "tests/fixtures/ce-19.6.2/ce-19.6.2-contract-ids.json").read_bytes())
        rows = {name: {"status": "missing", "ce": {"reason": "PRIVATE_TOKEN"}, "forge": None}
                for name in roots["graphql_roots"]}
        totals = {kind: {"ce": n, "forge": 0, "matched": 0}
                  for kind, n in (("query", 176), ("mutation", 733), ("subscription", 44))}
        names = [name for name, role in profiles.graphql_cases() if role == "owner"] + ["mergeRequestSetSubscription"]
        docs = [{"name": name, "ce": "known_ce_missing_field" if name == "projectGenerateDescriptionPermissions"
                 else "valid", "forge": "invalid", "error": "PRIVATE_TOKEN"} for name in names]
        report = {"upstream": profiles.UPSTREAM, "requests_executed": 0, "documents_validated": {"ce": 67, "forge": 67},
                  "operations": docs, "roots": {"rows": rows, "totals": totals}}
        unselected = [name for name in roots["graphql_operations"] if name not in names]
        report["unselected_operations"] = unselected
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for key, file in (("ce", "ce-schema.json"), ("forge", "forge-schema.json"), ("bundle", "operations.json")):
                (root / file).write_text(key)
                report[key + "_sha256"] = hashlib.sha256(key.encode()).hexdigest()
            summary = profiles.schema_evidence(report, root)
            self.assertFalse(summary["documents_valid"])
            self.assertFalse(summary["root_signatures_equal"])
            self.assertNotIn("PRIVATE_TOKEN", json.dumps(summary))
            self.assertEqual(summary["roots"]["subscription"]["missing"], 44)
            self.assertEqual(summary["documents_validated_per_side"], 67)
            self.assertEqual(summary["catalog_operations"], 991)
            self.assertEqual(summary["unselected_operation_count"], 924)
            self.assertNotIn(json.dumps(unselected[0]), json.dumps(summary))
            for invalid in (None, unselected[1:], unselected[::-1], [names[0], *unselected[1:]]):
                with self.assertRaises(ValueError):
                    profiles.schema_evidence(report | {"unselected_operations": invalid}, root)
            auto = next(i for i, op in enumerate(docs) if op["name"] == "workspaceAutocompleteUsersSearch")
            reason = "autocomplete_identity_nullability"
            with patch.dict(docs[auto], ce="invalid", forge="valid", ce_reason=reason):
                diagnosed = profiles.schema_evidence(report, root)
                self.assertEqual(diagnosed["outcomes"][auto]["ce_reason"], reason)
                self.assertFalse(diagnosed["documents_valid"])
                for bad in ({"ce_reason": "PRIVATE_TOKEN"}, {"ce": "valid"}, {"forge": "invalid"}):
                    with patch.dict(docs[auto], bad), self.assertRaises(ValueError):
                        profiles.schema_evidence(report, root)
            for change in ({"ce_sha256": "wrong"}, {"forge_sha256": "wrong"}, {"bundle_sha256": "wrong"},
                           {"operations": docs[:-1]}, {"operations": docs[1:] + docs[:1]}, {"requests_executed": 136}):
                with self.assertRaises(ValueError):
                    profiles.schema_evidence(report | change, root)
            with patch.dict(docs[-1], forge="PRIVATE_TOKEN"), self.assertRaises(ValueError):
                profiles.schema_evidence(report, root)
            rows.pop(next(iter(rows)))
            with self.assertRaises(ValueError):
                profiles.schema_evidence(report, root)

    def test_route_catalog_is_bound_to_four_cases_and_a_separate_negative_control(self):
        ce = {"version": "19.6.2", "edition": "CE", "registry_sha256": profiles.REGISTRY_SHA}
        forge = {"v4_source_dirty": False, "revision": "b" * 40}
        rows, cases = [], []
        for i, (method, path) in enumerate(profiles.ROUTE_CASES):
            case = {"method": method, "template": path}
            rows.append(case | {"behavior": "verified", "evidence": f"ce.route_observations.json#/cases/{i}"})
            result = {"unknown_slug": {"status": 404}} if i == 0 else {}
            if i == 2:
                result = {"headers": {"type": "application/octet-stream"}}
            probes = [{"name": name, "ce_failed": [], "forge_failed": [], "different": [], "passed": True}
                      for name in profiles.ROUTE_PROBES[i]]
            cases.append(case | {"ce": result, "forge": result, "probes": probes})
        rows.extend({"behavior": "untested"} for _ in range(1540))
        totals = {"ce_routes": 1544, "matching_signatures": 650,
                  "behavior": {"verified": 4, "divergent": 0, "unsupported": 0, "untested": 1540}}
        catalog = {"ce": ce, "forge": forge, "routes": rows, "totals": totals}
        report = {"ce_revision": profiles.UPSTREAM, "forge_revision": forge["revision"],
                  "forge_binary_sha256": "c" * 64, "cases": cases}
        paired = {"scenario": profiles.ROUTES, "forge_binary_sha256": "c" * 64,
                  "observations_sha256": hashlib.sha256(json.dumps(report).encode()).hexdigest()}
        catalog["paired"] = paired

        def verify(data, inventory):
            return profiles.route_evidence(json.dumps(data).encode(), inventory, forge["revision"], "c" * 64)

        self.assertTrue(verify(report, catalog)["passed"])
        for update in ({"ce_revision": "a" * 40}, {"forge_revision": "d" * 40}, {"forge_binary_sha256": "e" * 64},
                       {"cases": cases[:-1]}, {"cases": cases[:-1] + [cases[0]]},
                       {"cases": [cases[0] | {"ce": {}}] + cases[1:]}):
            with self.assertRaises(ValueError):
                verify(report | update, catalog)
        for update in ({"ce": ce | {"registry_sha256": "d" * 64}}, {"forge": forge | {"v4_source_dirty": True}},
                       {"paired": None}, {"paired": paired | {"scenario": "compat.route_observations"}},
                       {"paired": paired | {"forge_binary_sha256": "d" * 64}},
                       {"paired": paired | {"observations_sha256": "e" * 64}},
                       {"routes": rows[:-1]}, {"routes": [rows[0] | {"evidence": "unknown"}] + rows[1:]}):
            with self.assertRaises(ValueError):
                verify(report, catalog | update)
        rows[0]["behavior"] = "divergent"
        with self.assertRaises(ValueError):
            verify(report, catalog)
        totals["behavior"].update(verified=3, divergent=1)
        comparison = verify(report, catalog)
        self.assertFalse(comparison["passed"])
        self.assertEqual(comparison["behavior"]["divergent"], 1)

    def test_route_progress_counts_attempts_separately_and_does_not_forward_logs(self):
        def progress(log, exit_code=0):
            summary = {"name": profiles.ROUTES, "expected": 5}
            code, count = matrix.route_progress(log.splitlines(), exit_code, summary)
            summary.update(executed=count, status="failed" if code else "passed", exit=code)
            return profiles.route_summary(summary, code)

        log = (b"ROUTE_STEP ce claim\nPASS project\nPASS unknown_slug\nPASS group\n"
               b"PASS artifact\nPASS file_head\nROUTE_STEP both report\n")
        self.assertTrue(progress(log)["passed"])
        self.assertFalse(progress(log, 1)["passed"])
        self.assertFalse(progress(log.replace(b"PASS group", b"PASS artifact"))["passed"])
        mismatch = progress(log.replace(b"PASS artifact", b"FAIL artifact"))
        self.assertEqual((mismatch["observed"], mismatch["matched"], mismatch["passed"]), (5, 4, False))
        failure = progress(b"ROUTE_STEP ce upload\nROUTE_STEP ce PRIVATE_TOKEN\nprivate body\n", 124)
        self.assertEqual((failure["last_step"], failure["observed"], failure["passed"]), ("ce.upload", 0, False))
        self.assertNotIn("private", json.dumps(failure).lower())
        self.assertEqual(profiles.route_summary({"last_step": "ce.PRIVATE_TOKEN"}, 1)["last_step"], "unconfirmed")

    def test_route_probes_allowlist_failure_fields_and_header_names(self):
        cases = [{"probes": [{"name": name, "ce_failed": [], "forge_failed": [], "different": [], "passed": True}
                             for name in names]} for names in profiles.ROUTE_PROBES]
        cases[2].update(ce={"headers": {"type": "application/octet-stream"}},
                        forge={"headers": {"type": "application/octet-stream"}})
        artifact = cases[2]["probes"][0]
        artifact.update(ce_failed=["headers"], different=["headers"], different_headers=["etag"],
                        private="PRIVATE_TOKEN", passed=False)
        cases[3]["probes"][0].update(forge_failed=["headers"], different=["headers"],
                                    different_headers=["encoding", "execute-filemode"], passed=False)
        rows = profiles.route_probes(cases)
        self.assertEqual(len(rows), 5)
        self.assertFalse(rows[3]["passed"])
        self.assertEqual(rows[3]["different_headers"], ["etag"])
        self.assertEqual(rows[4]["different_headers"], ["encoding", "execute-filemode"])
        self.assertNotIn("PRIVATE_TOKEN", json.dumps(rows))
        for field in ("ce_failed", "forge_failed", "different", "different_headers"):
            with patch.dict(artifact, {field: ["PRIVATE_TOKEN"]}), self.assertRaises(ValueError):
                profiles.route_probes(cases)
        with patch.dict(artifact, passed=True), self.assertRaises(ValueError):
            profiles.route_probes(cases)

    def test_artifact_content_type_diagnostics_only_publish_known_categories(self):
        cases = [{"probes": [{"name": name, "ce_failed": [], "forge_failed": [], "different": [], "passed": True}
                             for name in names]} for names in profiles.ROUTE_PROBES]
        entry = cases[2]
        entry["forge"] = {"headers": {"type": "application/octet-stream"}}
        entry["ce"] = entry["forge"]
        matched = profiles.route_probes(cases)[3]
        self.assertEqual(matched["artifact_media"], {"ce": "binary", "forge": "binary"})
        self.assertTrue(matched["passed"])
        entry["probes"][0].update(ce_failed=["headers"], different=["headers"],
                                   different_headers=["type"], passed=False)
        for mime, category in (("text/plain", "plain_text"), ("absent", "absent"), ("PRIVATE_TOKEN", "other")):
            entry["ce"] = {"headers": {"type": mime, "secret": "PRIVATE_TOKEN"}}
            result = profiles.route_probes(cases)
            self.assertEqual(result[3]["artifact_media"], {"ce": category, "forge": "binary"})
            self.assertFalse(result[3]["passed"])
            self.assertNotIn("PRIVATE_TOKEN", json.dumps(result))
            self.assertNotIn("application/octet-stream", json.dumps(result))

    def test_route_fixture_rejects_dirty_checkout_and_missing_or_short_observations(self):
        with tempfile.TemporaryDirectory() as work:
            private = {"TMPDIR": work, "PATH": "/bin", "FORGE_TEST_CE_URL": "http://127.0.0.1:8001",
                       "QA_USERNAME": "owner", "QA_TOKEN": "private-token", "QA_PEER_PASSWORD": "private-password"}
            with patch.object(profiles, "run", return_value="dirty"), patch.object(profiles.subprocess, "run") as call:
                with self.assertRaises(ValueError):
                    profiles.paired_routes(private, Path("candidate"), "b" * 40, "c" * 64)
                call.assert_not_called()

            def invoke(cmd, **kwargs):
                self.assertEqual(cmd[2:6], ["scripts/compat.py", "run", "ce.route_observations", "--allow-external"])
                self.assertNotIn("QA_PEER_PASSWORD", kwargs["env"])
                out = Path(cmd[cmd.index("--output") + 1])
                self.assertFalse(out.is_relative_to(profiles.ROOT))
                out.mkdir()
                summary = {"name": profiles.ROUTES, "status": "passed", "exit": 0, "expected": 5, "executed": 4}
                (out / "summary.json").write_text(json.dumps([summary]))
                return subprocess.CompletedProcess(cmd, 0, json.dumps(summary).encode(), b"private-error")

            with patch.object(profiles, "run", return_value=""), patch.object(profiles.subprocess, "run", invoke), \
                    patch("builtins.print") as emitted:
                results = profiles.paired_routes(private, Path("candidate"), "b" * 40, "c" * 64)
                self.assertEqual(results, [False])
            self.assertNotIn("private-", repr(emitted.call_args_list))
            self.assertNotIn(work, repr(emitted.call_args_list))

    def test_candidate_receives_no_lab_credentials(self):
        private = {"PATH": "/bin", "DATABASE_URL": "secret", "QA_TOKEN": "secret", "FORGE_BIN": "secret",
                   "FORGE_TEST_CE_URL": "secret", "GITHUB_TOKEN": "secret"}
        self.assertEqual(profiles.environment(private, "forge"), {"PATH": "/bin"})
        with self.assertRaises(ValueError):
            profiles.environment(private, "other")

    def test_matrix_requires_one_success_per_side_and_matching_reports(self):
        def simulate(counts=(1, 1), code=0, missing=None, mismatch=False):
            calls = []

            def child(row, work, seed, timeout, output=None):
                name = ("ce", "forge")[len(calls)]
                calls.append((row["name"], work, seed))
                if name != missing:
                    report = {"checks": {"selected": seed},
                              "http_statuses": {"digest_mismatch": 400 if mismatch and name == "forge" else 422}}
                    (work / f"{name}-lfs.json").write_text(json.dumps(report))
                return (code if name == "forge" else 0), counts[len(calls) - 1]

            with patch.object(matrix, "dependencies", return_value=[]), patch.object(matrix, "run_child", child):
                result = matrix.execute(matrix.inventory()["ce.paired_lfs"], 300)
            if len(calls) == 2:
                self.assertEqual(calls[0][1:], calls[1][1:])
                self.assertEqual([call[0] for call in calls], ["ce.paired_lfs", "compat.paired_lfs"])
            self.assertFalse(calls[0][1].exists())
            return result

        good = simulate()
        self.assertEqual(good["exit"], 0)
        self.assertEqual(good["sides"], {"ce": 1, "forge": 1})
        for result in (simulate((0, 2)), simulate((2, 0)), simulate((1, 0)), simulate(missing="ce"),
                       simulate(missing="forge"), simulate(mismatch=True)):
            self.assertEqual(result["exit"], 1)
        self.assertEqual(simulate(code=9)["exit"], 9)

    def test_lfs_report_cannot_credit_skips_or_print_untrusted_data(self):
        good = {"name": "ce.paired_lfs", "expected": 2, "executed": 2, "sides": {"ce": 1, "forge": 1},
                "exit": 0, "status": "passed"}

        def parsed(row, status=0):
            return profiles.lfs_evidence(json.dumps(row).encode(), status)

        self.assertTrue(parsed(good)["passed"])
        self.assertFalse(parsed(good, 3)["passed"])
        for update in ({"expected": 0}, {"executed": 1}, {"status": "missing"}, {"name": "compat.paired_lfs"},
                       {"sides": {"ce": 2, "forge": 0}}, {"exit": 124}, {"sides": {}}, {"executed": "secret"},
                       {"status": "secret"}, {"sides": {"ce": True, "forge": 1, "secret": "secret"}}):
            row = parsed(good | update)
            self.assertFalse(row["passed"])
            self.assertNotIn("secret", json.dumps(row))
        for output in (b"", b"secret", json.dumps(good).encode() * 2):
            self.assertFalse(profiles.lfs_evidence(output, 0)["passed"])

    def test_matrix_receives_private_paths_and_no_plaintext_credentials(self):
        with tempfile.TemporaryDirectory() as work:
            private = {"TMPDIR": work, "PATH": "/bin", "FORGE_TEST_CE_URL": "http://127.0.0.1:8001",
                       "QA_USERNAME": "owner", "QA_TOKEN": "private-owner", "QA_PEER_USERNAME": "peer",
                       "QA_PEER_TOKEN": "private-peer", "QA_PEER_PASSWORD": "private-password"}
            paths = []

            def invoke(cmd, **kwargs):
                self.assertEqual(cmd[2:], ["scripts/compat.py", "run", "ce.paired_lfs",
                                           "--allow-external", "--timeout", "300"])
                env = kwargs["env"]
                self.assertEqual(env["CE_URL"], private["FORGE_TEST_CE_URL"])
                self.assertEqual(env["FORGE_BIN"], str(profiles.ROOT / "target/debug/forge-server"))
                for key in ("owner", "peer"):
                    path = Path(env["CE_LFS_" + key.upper()])
                    paths.append(path)
                    self.assertFalse(path.resolve().is_relative_to(profiles.ROOT))
                    self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(json.loads(path.read_bytes()), {"username": key, "token": "private-" + key})
                self.assertNotIn("private-", repr(env) + repr(cmd))
                raise subprocess.TimeoutExpired(cmd, 360, output=b"private-error")

            with patch.object(profiles.subprocess, "run", invoke), patch("builtins.print") as emitted:
                self.assertFalse(profiles.paired_lfs(private, profiles.ROOT / "target/debug/forge-server"))
            self.assertNotIn("private-", repr(emitted.call_args_list))
            self.assertNotIn(str(work), repr(emitted.call_args_list))
            self.assertEqual(len(paths), 2)
            for path in paths:
                self.assertFalse(path.exists())

    def test_git_lfs_client_must_be_present_and_consistent(self):
        client = "git-lfs/3.6.1 (GitHub; linux amd64; go 1.24.4)\n"
        with patch.object(profiles, "run", return_value=client):
            self.assertEqual(profiles.lfs_version(), "git-lfs/3.6.1")
        for versions in ((client, "git-lfs/3.5.0"), ("secret", "secret"), ("", "")):
            with patch.object(profiles, "run", side_effect=versions), self.assertRaises(ValueError):
                profiles.lfs_version()

    def test_main_manual_only(self):
        with patch.object(profiles, "run", return_value="a" * 40), patch.dict(os.environ, {
                "GITHUB_SHA": "a" * 40, "GITHUB_REF": "refs/heads/topic", "GITHUB_EVENT_NAME": "workflow_dispatch"}), \
                patch.object(profiles, "disposable") as lab_context, sandbox():
            with self.assertRaises(ValueError):
                profiles.exercise("readme")
            os.environ.update(GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="pull_request")
            with self.assertRaises(ValueError):
                profiles.exercise("readme")
            lab_context.assert_not_called()

    def test_existing_project_is_never_touched(self):
        with sandbox(), patch.object(lab, "empty", return_value=False), patch.object(lab, "run") as call:
            with self.assertRaises(ValueError), lab.disposable():
                self.fail("unexpected setup")
            call.assert_not_called()

    def test_setup_failure_cleans_only_new_project(self):
        config = {"services": {"gitlab": {"image": lab.PIN, "volumes": [{"type": "volume"}],
                                         "environment": {"GITLAB_OMNIBUS_CONFIG": ""}}}}
        with sandbox(), patch.object(lab, "empty", return_value=True) as empty, \
                patch.object(lab, "run", return_value=json.dumps(config)) as call, \
                patch.object(lab, "setup", side_effect=ValueError("private")):
            with self.assertRaises(ValueError), lab.disposable():
                self.fail("unexpected setup")
            project = empty.call_args_list[0].args[0]
            self.assertRegex(project, r"^rollback-[a-f0-9]{24}$")
            self.assertEqual(empty.call_args_list[-1].args, (project,))
            self.assertEqual([cmd.args[cmd.args.index("-p") + 1] for cmd in call.call_args_list],
                             [project] * 3)
            self.assertIn("up", call.call_args_list[1].args)
            self.assertEqual(call.call_args_list[2].args[-4:], ("down", "-v", "--timeout", "30"))


if __name__ == "__main__":
    unittest.main()
