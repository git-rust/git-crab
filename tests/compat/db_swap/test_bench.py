"""Orchestration and safety checks. No Docker daemon or network required."""
import base64
import copy
from email.message import Message
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import bench
import client
import compare
import exchange
import lab
import regression
import scope
import upstream
from test_compare import copy_witness


class ContractScope(unittest.TestCase):
    def setUp(self):
        plan = scope.read(scope.HERE / "cases.json")
        self.runs = {name: {"phase": phase, "started": phase == "seed", "cases": {}}
                     for phase, targets in compare.PAIRS.items() for name in targets}
        for label in compare.PAIRS["replay"]:
            self.runs[label]["witness"] = copy_witness(label)
        self.runs["C"]["probes"] = {"read": ["transaction completed"], "write": ["transaction completed"]}
        self.data = {"ce": lab.PIN, "image": lab.IMAGE, "version": "19.6.2", "source_dirty": False, "schemas": "offline",
                     "gitcrab": "a" * 40, "binary_sha256": "b" * 64, "expected": plan, "runs": self.runs}

    @staticmethod
    def response(status=200):
        return {"kind": "rest", "ok": True, "status": status, "headers": {},
                "body": {"description": "private-fixture-body"}}

    def test_reviewed_case_map_and_inventory(self):
        # Even a blocked replay needs its original route assignments. Review changes alongside the workload.
        mapping = scope.read(scope.HERE / "rest-cases.json")
        canonical = json.dumps(mapping, sort_keys=True).encode()
        self.assertEqual(hashlib.sha256(canonical).hexdigest(),
                         "8d665755cf5d90e1cfa6b23a4b51c37214d100d98d27d00ff1cd820e8f480ea6")
        self.assertEqual({name: len(set(cases) & mapping.keys()) for name, cases in self.data["expected"].items()},
                         {"seed": 58, "replay": 50})
        self.assertEqual({kind: len(keys) for kind, keys in scope.catalog().items()},
                         {"rest": 1544, "graphql_operations": 991, "graphql_roots": 953,
                          "qa": 368, "page_entry": 358, "web_state": 145})

    def test_inventory_and_multiple_roles(self):
        for name in ("ce", "rust"):
            self.runs[name]["cases"].update({"auth.owner": self.response(), "auth.reader": self.response()})
        self.runs["rust"]["cases"]["auth.reader"]["status"] = 403
        self.data["passed"] = True
        index = scope.assess(self.data)
        self.assertEqual(index["inventory"]["rest"], 1544)
        self.assertNotIn("private-fixture-body", json.dumps(index))
        seed = index["phases"]["seed"]
        self.assertEqual(seed["observed_routes"], 1)
        self.assertEqual(seed["routes_with_failures"], 1)
        self.assertEqual(seed["rest_cases"]["passed"], 1)
        self.assertEqual(seed["rest_cases"]["failed"], 1)
        self.assertNotIn("GET /user", seed["without_paired_response"])
        self.assertEqual(len(seed["without_paired_response"]), 1543)
        replay = index["phases"]["replay"]
        self.assertEqual(replay["observed_routes"], 0)
        self.assertGreater(replay["rest_cases"]["blocked"], 0)

    def test_incomplete_pairs_do_not_count(self):
        for name in ("ce", "rust"):
            self.runs[name]["cases"].update({"auth.owner": self.response(), "auth.reader": self.response(),
                                             "auth.invalid": self.response(), "auth.guest": self.response()})
        self.runs["ce"]["cases"]["auth.reader"] = {"kind": "skip"}
        del self.runs["ce"]["cases"]["auth.guest"]
        self.runs["rust"]["cases"]["auth.owner"]["status"] = 0
        self.runs["rust"]["cases"]["auth.invalid"] = {"kind": "check", "ok": True}
        seed = scope.assess(self.data)["phases"]["seed"]
        self.assertEqual(seed["observed_routes"], 0)
        self.assertEqual(seed["rest_cases"]["incomplete"], 2)
        self.assertEqual(seed["rest_cases"]["skipped"], 1)
        self.assertGreater(seed["rest_cases"]["missing"], 0)

    def test_matching_substitutes_for_a_replay_response_cannot_pass(self):
        mapping = scope.read(scope.HERE / "rest-cases.json")
        for run in self.runs.values():
            run.update(started=True, errors=[])
            run["cases"] = {case: self.response() if case in mapping else {"kind": "check", "ok": True}
                            for case in self.data["expected"][run["phase"]]}
        for name in ("B", "C"):
            self.runs[name]["cases"]["issues.next"] = self.response(201)
        incomplete = self.response(201)
        del incomplete["headers"]
        with tempfile.TemporaryDirectory() as work:
            self.assertTrue(bench.save(self.data, Path(work))["passed"])
            for substitute in ({"kind": "check", "ok": True}, {"kind": "git", "ok": True},
                               incomplete, incomplete | {"headers": []}):
                with self.subTest(substitute=substitute):
                    for name in ("B", "C"):
                        self.runs[name]["cases"]["issues.next"] = substitute
                    result = bench.save(self.data, Path(work))
                    self.assertFalse(result["passed"])
                    stored = scope.read(Path(work) / "results.json")
                    self.assertEqual(stored, self.data)
                    index = scope.assess(stored)
                    self.assertEqual(index["workload_counts"]["replay"]["failed"], 1)
                    self.assertEqual(index["phases"]["replay"]["rest_cases"]["incomplete"], 1)

    def test_replay_does_not_imply_seed_coverage(self):
        mapping = scope.read(scope.HERE / "rest-cases.json")
        case = next(name for name in self.data["expected"]["replay"] if name in mapping)
        for name in ("B", "C"):
            self.runs[name].update(started=True, cases={case: self.response()})
        index = scope.assess(self.data)["phases"]
        self.assertEqual(index["replay"]["observed_routes"], 1)
        self.assertEqual(index["seed"]["observed_routes"], 0)

    def test_failed_project_lookup_preserves_the_planned_index(self):
        credentials = dict(owner="one", reader="two", temporary="three")
        with tempfile.TemporaryDirectory() as work, patch("client.request", return_value=(404, {}, {})), \
                patch("upstream.root", return_value=None):
            for run in self.runs.values():
                run.update(started=True, errors=[])
                bench.exercise(run, "http://127.0.0.1:1", credentials, 22, Path(work), 4, None)
            self.assertFalse(bench.save(self.data, Path(work))["passed"])
            data = scope.read(Path(work) / "results.json")
        self.assertIn("replay.write", data["runs"]["B"]["cases"])
        index = scope.assess(data)
        for phase, count in (("seed", 58), ("replay", 50)):
            self.assertEqual(sum(index["workload_counts"][phase].values()), len(data["expected"][phase]))
            self.assertEqual(sum(index["phases"][phase]["rest_cases"].values()), count)
        writes = index["phases"]["replay"]["cases_by_route"]["POST /projects/:/issues"]
        self.assertEqual(writes, [{"case": "issues.next", "outcome": "missing"}])
        diagnostics = data["runs"]["B"]["cases"]
        diagnostics["replay.write"].update(status=0, ok=False, body=None)
        diagnostics["git.ssh"] = diagnostics["git"]
        self.assertEqual(scope.assess(data), index)
        diagnostics["issues.next"] = self.response()
        with self.assertRaises(ValueError):
            scope.assess(data)

    def test_mismatched_pin_plan_and_unsupported_cases(self):
        for key, value in (("image", "other"), ("source_dirty", True), ("expected", {}), ("ce", "x"),
                           ("version", "19.6.1"), ("gitcrab", "main"), ("binary_sha256", "")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                scope.assess({**self.data, key: value})
        for case in ("unmapped", "git.ssh", "replay.existing"):
            self.runs["ce"]["cases"] = {case: self.response()}
            with self.subTest(case=case), self.assertRaises(ValueError):
                scope.assess(self.data)

    def test_duplicate_keys_are_rejected(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "run.json"
            path.write_text('{"ce": {"status": 201, "status": 200}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                scope.read(path)


class Orchestration(unittest.TestCase):
    def test_probe_needs_explicit_confirmation_after_rollback(self):
        instance = Mock()
        instance.cmd.return_value = b"PROBE read completed\nPROBE write RuntimeError rollback not completed\n"
        self.assertEqual(exchange.active_record(instance),
                         {"read": ["transaction completed"], "write": ["probe error"]})
        instance.cmd.return_value = b"PROBE read completed\nPROBE write completed\n"
        self.assertEqual(exchange.active_record(instance)["write"], ["transaction completed"])

    def test_probe_rejects_ambiguous_or_missing_diagnostics(self):
        for output in (
            b"PROBE read completed\nPROBE write RuntimeError failed\nPROBE write completed\n",
            b"PROBE read completed\nPROBE write completed\nPROBE read completed\n",
            b"PROBE read completed\n",
            b"PROBE read completed\nPROBE \n",
        ):
            instance = Mock()
            instance.cmd.return_value = output
            with self.subTest(output=output), self.assertRaises(RuntimeError):
                exchange.active_record(instance)

    def test_log_classification_does_not_copy_values(self):
        log = r'''PG::UndefinedTable: ERROR: relation \"application_settings\" does not exist
        ActiveRecord::StatementInvalid: PG::UndefinedColumn: column projects.path does not exist
        SQLSTATE 42703
        while executing migration 1: error returned from database: relation "projects" already exists
        relation "projects" already exists
        unknown attribute 'iid' for SwapIssue.
        secret=never-return-this
        invalid input syntax for type uuid: 'never-return-this'
        '''
        self.assertEqual(exchange.signatures(log), sorted([
            "PG::UndefinedTable", "ActiveRecord::StatementInvalid", "PG::UndefinedColumn",
            'relation "application_settings" does not exist', "column projects.path does not exist",
            "SQLSTATE 42703", "invalid input syntax for type uuid", "unknown attribute 'iid' for SwapIssue",
            'while executing migration 1: error returned from database: relation "projects" already exists',
        ]))

    def test_missing_column_is_not_a_missing_table(self):
        missing = 'column "author_id" of relation "issues" does not exist'
        table = 'relation "issues" does not exist'
        self.assertEqual(exchange.signatures("ERROR: "+missing), [missing])
        self.assertEqual(exchange.signatures(missing+"\nERROR: "+table), [missing, table])

    def test_constraint_errors_omit_data_and_sql(self):
        log = rb"""ERROR: null value in column \"title\" of relation \"issues\" violates not-null constraint
        DETAIL: Failing row contains (1, never-return-this, null).
        ERROR: duplicate key value violates unique constraint "issues_pkey"
        DETAIL: Key (id)=(never-return-this) already exists.
        STATEMENT: INSERT INTO issues VALUES (1, 'never-return-this', NULL);
        """
        self.assertEqual(exchange.signatures(log), [
            'duplicate key value violates unique constraint "issues_pkey"',
            'null value in column "title" of relation "issues" violates not-null constraint',
        ])

    def test_reject_unsafe_or_oversized_postgres_identifiers(self):
        for name in ("unsafe value", "x"*64):
            with self.subTest(name=name):
                self.assertEqual(exchange.signatures(
                    f'column "{name}" of relation "issues" does not exist\n'
                    f'null value in column "title" of relation "{name}" violates not-null constraint\n'
                    f'duplicate key value violates unique constraint "{name}"'), [])

    def test_refuse_foreign_container_and_nonlocal_connections(self):
        instance = lab.Lab()
        instance.cid = "a"*64
        inspect = [dict(Id=instance.cid, Image=lab.DIGEST, Config=dict(Labels={"org.gitcrab.swap": "other"}))]
        with patch.object(lab, "docker", return_value=json.dumps(inspect)):
            with self.assertRaisesRegex(RuntimeError, "foreign container"):
                instance.verify()
        with patch("client.http.client.HTTPConnection") as connector:
            for origin in ("https://example.com", "http://127.0.0.1:8080@host", "http://127.0.0.1:1/path"):
                with self.assertRaises(ValueError):
                    client.request(origin, "", "GET", "/projects")
            connector.assert_not_called()

    def test_status_and_schema_are_independent(self):
        target = bench.record("seed")
        session = client.Client("http://127.0.0.1:1", dict(owner="one", reader="two", temporary="three"), 22, target)
        with patch("client.request", return_value=(200, {}, {"message": "401 Unauthorized"})):
            session.api("auth.guest", "GET", "/user", actor="guest", expect=(401,))
            session.api("auth.owner", "GET", "/user")
        self.assertFalse(target["cases"]["auth.guest"]["ok"])
        self.assertIn("$.username missing", target["cases"]["auth.owner"]["schema_errors"])

    def test_storage_manifest_compares_relative_paths_and_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"HEAD").write_text("ref: refs/heads/main\n")
            remote = Mock()
            remote.cmd.return_value = exchange.subprocess.check_output(
                ["bash", "-c", exchange.MANIFEST, "swap", root])
            self.assertTrue(exchange.check_storage(remote, root)["git_contents_equal"])
            (root/"HEAD").write_text("ref: refs/heads/changed\n")
            with self.assertRaisesRegex(RuntimeError, "mismatch"):
                exchange.check_storage(remote, root)

    def test_percentile_and_scope(self):
        self.assertEqual(client.percentile(range(1, 101), 99), 99)
        self.assertEqual(bench.pss(b"Rss: 4096 kB\nPss: 2048 kB\n"), 2.0)
        target = bench.record("seed")
        session = client.Client("http://127.0.0.1:1", dict(owner="one", reader="two", temporary="three"), 22, target)
        with patch("client.request", side_effect=[(200, {}, {})]*7 + [(500, {}, {})]) as fetch:
            session.measure(4, lambda: 25.0)
        self.assertEqual(fetch.call_count, 8)
        self.assertEqual(target["metrics"]["failures"], 1)
        self.assertEqual(target["metrics"]["peak_mib"], 25)
        self.assertFalse(target["cases"]["perf.success"]["ok"])

    def test_manifest_includes_all_upstream_cases(self):
        cases = json.loads(Path(__file__).with_name("cases.json").read_text())
        self.assertEqual(set(cases), set(compare.PAIRS))
        for phase in cases.values():
            self.assertEqual(len(set(phase)), len(phase))
        self.assertTrue(set(upstream.SCHEMAS).issubset(cases["replay"]))
        self.assertIn("git.ssh.push", cases["seed"])
        self.assertIn("issues.sequence", cases["replay"])

    def test_conflicting_docker_context_fails_before_container_creation(self):
        with patch.dict("os.environ", DOCKER_HOST="unix:///var/run/docker.sock", DOCKER_CONTEXT="other"):
            with patch.object(lab, "docker") as call, self.assertRaises(ValueError):
                with lab.Lab().clean():
                    self.fail("unexpected container")
            call.assert_not_called()

    def test_startup_error_writes_blocked_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/"evidence"
            with patch("sys.argv", ["bench.py", "--out", str(out)]), \
                 patch.object(bench.smoke, "BINARY", bench.sys.executable), \
                 patch.dict("os.environ", BASE_URL="", SWAP_CE_SOURCE=""), \
                 patch("bench.os.umask"), patch("bench.signal.signal"), \
                 patch.object(lab.Lab, "clean", side_effect=TimeoutError("fixture")):
                self.assertEqual(bench.main(), 2)
            result = json.loads((out/"diff.json").read_text())
            self.assertFalse(result["passed"])
            self.assertEqual(result["totals"]["startup_failed"], 1)
            self.assertEqual(result["totals"]["startup_blocked"], 3)
            self.assertTrue((out/"compat_report.md").is_file())


class Regression(unittest.TestCase):
    def summary(self, mismatch=False):
        runs = {target: dict(started=True, cases={"a": {"kind": "check", "ok": True}},
                             metrics=dict(samples=100, failures=0, scope="PSS",
                                          **dict.fromkeys(regression.MEASURES, 5)))
                for target in compare.TARGETS}
        for target in compare.PAIRS["replay"]:
            runs[target]["witness"] = copy_witness(target)
        runs["C"]["probes"] = {"read": ["transaction completed"], "write": ["transaction completed"]}
        if mismatch:
            runs["rust"]["cases"]["a"]["body"] = "changed"
        data = dict(ce=lab.PIN, image=lab.IMAGE, schemas="full", version="19.6.2", runs=runs,
                    gitcrab="a"*40, binary_sha256="b"*64, source_dirty=False)
        with tempfile.TemporaryDirectory() as tmp:
            return compare.report(data, tmp)

    def test_failed_candidate_is_comparable_but_not_verified(self):
        complete = self.summary()
        after = copy.deepcopy(complete)
        after["pairs"]["seed"]["cases"]["a"]["result"] = "failed"
        report = regression.compare_runs(complete, after)
        self.assertTrue(report["phases"]["seed"]["comparable"])
        self.assertEqual(report["phases"]["seed"]["changes"], {"a": ["passed", "failed"]})
        self.assertFalse(report["verified"])

    def test_inconsistent_candidate_evidence_cannot_pass(self):
        complete = self.summary()
        for path, value in (
            ("passed", "false"), ("passed", 1), ("passed", None),
            ("differences", None), ("differences", [{"phase": "seed", "case": "a", "path": "/body"}]),
            ("totals", None), ("totals.failed", 1), ("totals.passed", 1), ("totals.startup_failed", False),
            ("pairs.seed.passed", 1), ("pairs.seed.ready", "false"), ("pairs.seed.counts.passed", True),
            ("pairs.seed.counts.missing", None), ("pairs.seed.cases.a.ce.result", "failed"),
            ("pairs.seed.cases.a.differences", 1), ("pairs.replay.cases.a.C", None),
            ("pairs.replay.cases.a.B.schema_errors", ["synthetic"]),
            ("runs.B.errors", ["synthetic"]), ("runs.C.errors", None), ("runs.B.startup", "startup failed"),
            ("runs.rust.counts.failed", 1), ("runs.ce.counts.passed", 1.0),
        ):
            with self.subTest(path=path, value=value):
                after = copy.deepcopy(complete)
                *keys, field = path.split(".")
                row = after
                for key in keys:
                    row = row[key]
                if value is None:
                    del row[field]
                else:
                    row[field] = value
                self.assertFalse(regression.compare_runs(complete, after)["verified"])

    def test_saved_copy_evidence_is_required_on_both_sides(self):
        complete = self.summary()
        for target, peer in (("B", "C"), ("C", "B")):
            for mode in ("missing", "null", "failed", "incomplete", "null run", "wrong direction"):
                damaged = copy.deepcopy(complete)
                run = damaged["runs"][target]
                if mode == "missing":
                    del run["witness"]
                elif mode == "null":
                    run["witness"] = None
                elif mode == "failed":
                    run["witness"]["git_contents_equal"] = False
                elif mode == "incomplete":
                    run["witness"]["project_id_type"] = None
                elif mode == "null run":
                    damaged["runs"][target] = None
                else:
                    run["witness"] = copy_witness(peer)
                for before, after in ((damaged, complete), (complete, damaged)):
                    with self.subTest(target=target, mode=mode, baseline=before is damaged):
                        report = regression.compare_runs(before, after)
                        self.assertFalse(report["verified"])
                        self.assertFalse(report["phases"]["replay"]["comparable"])
                        self.assertIsNone(report["metrics"][target])
                        self.assertIsNotNone(report["metrics"][peer])
                        self.assertTrue(report["phases"]["seed"]["comparable"])

    def test_require_clean_source_on_both_sides(self):
        complete = self.summary()
        for value in (True, "false", 0, None):
            with self.subTest(source_dirty=value):
                other = {**complete, "source_dirty": value}
                self.assertFalse(regression.compare_runs(complete, other)["verified"])
                self.assertFalse(regression.compare_runs(other, complete)["verified"])

    def test_cli_accepts_a_fixed_baseline_and_rejects_a_stale_pass(self):
        fixed, failed = self.summary(), self.summary(mismatch=True)
        self.assertFalse(failed["passed"])
        with tempfile.TemporaryDirectory() as tmp:
            before, after = Path(tmp)/"before", Path(tmp)/"after"
            before.mkdir()
            after.mkdir()
            for old, new, code in ((failed, fixed, 0), (fixed, {**failed, "passed": True}, 1)):
                (before/"diff.json").write_text(json.dumps(old))
                (after/"diff.json").write_text(json.dumps(new))
                result = subprocess.run([sys.executable, "-B", regression.__file__, before, after],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, code, result.stderr)
                report = json.loads(result.stdout)
                self.assertIs(report["verified"], code == 0)
                paths = "removed" if code == 0 else "added"
                self.assertEqual(report["phases"]["seed"][paths], [["a", "/body"]])

    def test_incomplete_or_slower_cannot_pass(self):
        complete = self.summary()
        self.assertTrue(regression.compare_runs(complete, complete)["verified"])
        # Older summaries could set passed despite an incomplete or failed Phase C diagnostic.
        for probes in (None, {"read": ["transaction completed"], "write": ["probe error"]},
                       {"read": ["SQLSTATE 42703"], "write": ["transaction completed"]}):
            legacy = copy.deepcopy(complete)
            if probes is None:
                del legacy["runs"]["C"]["probes"]
            else:
                legacy["runs"]["C"]["probes"] = probes
            for before, after in ((legacy, complete), (complete, legacy), (legacy, legacy)):
                with self.subTest(probes=probes, baseline=before is legacy, candidate=after is legacy):
                    report = regression.compare_runs(before, after)
                    self.assertFalse(report["verified"])
                    self.assertFalse(report["phases"]["replay"]["comparable"])
                    self.assertIsNone(report["metrics"]["C"])
                    self.assertTrue(report["phases"]["seed"]["comparable"])
                    self.assertIsNotNone(report["metrics"]["rust"])
        for field, value in (("samples", -4), ("samples", 6), ("samples", True), ("samples", 4.0),
                             ("failures", False), ("scope", " "), ("rps", -1), ("rps", "5"), ("p95_ms", True),
                             ("p99_ms", float("nan")), ("rps", float("inf")), ("rps", 10**400), ("mean_mib", 6),
                             ("p50_ms", 6), ("p99_ms", 4)):
            # Two matching invalid summaries must not look like a stable measurement.
            with self.subTest(field=field, value=value):
                invalid = copy.deepcopy(complete)
                invalid["runs"]["C"]["metrics"][field] = value
                for pair in ((invalid, invalid), (complete, invalid), (invalid, complete)):
                    report = regression.compare_runs(*pair)
                    self.assertFalse(report["verified"])
                    self.assertIsNone(report["metrics"]["C"])
        for old, new in ((1e-320, 5), (5, 1e308)):
            with self.subTest(old=old, new=new):
                before, after = copy.deepcopy(complete), copy.deepcopy(complete)
                before["runs"]["C"]["metrics"]["rps"] = old
                after["runs"]["C"]["metrics"]["rps"] = new
                report = regression.compare_runs(before, after)
                self.assertFalse(report["verified"])
                self.assertIsNone(report["metrics"]["C"])
                json.dumps(report, allow_nan=False)
        absent = copy.deepcopy(complete)
        del absent["runs"]["C"]["metrics"]
        self.assertIsNone(regression.compare_runs(complete, absent)["metrics"]["C"])
        for kind in ("missing", "blocked", "skipped"):
            after = copy.deepcopy(complete)
            after["pairs"]["seed"]["cases"]["a"]["result"] = kind
            self.assertFalse(regression.compare_runs(complete, after)["verified"])
        for cases in ({}, {"b": {"result": "passed"}}):
            after = copy.deepcopy(complete)
            after["pairs"]["seed"]["cases"] = cases
            report = regression.compare_runs(complete, after)
            self.assertFalse(report["verified"])
            self.assertEqual(report["phases"]["seed"]["changes"]["a"], ["passed", "missing"])
        for field in regression.MEASURES:
            after = copy.deepcopy(complete)
            after["runs"]["rust"]["metrics"][field] = 4 if field == "rps" else 6
            self.assertFalse(regression.compare_runs(complete, after)["verified"])
        for missing in ("samples", "p99_ms", "scope"):
            after = copy.deepcopy(complete)
            del after["runs"]["C"]["metrics"][missing]
            self.assertFalse(regression.compare_runs(complete, after)["verified"])
        after["ce"] = "unrelated"
        with self.assertRaises(ValueError):
            regression.compare_runs(complete, after)

    def test_preparing_mr_is_classified_separately(self):
        cases = {"mr.read": {"body": {"detailed_merge_status": "preparing", "changes_count": None}},
                 "mr.repeat": {"body": {"detailed_merge_status": "mergeable", "changes_count": "1",
                                        "user_notes_count": 1}}}
        self.assertEqual(compare._preparation({"cases": cases}), ["changes_count", "detailed_merge_status"])


class NativeCancellation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, SWAP_LAB_JOURNAL=str(self.root / "journal")))
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, bench.interrupt))
        self.spawn = subprocess.Popen
        self.children = []

    def child(self, argv, **kwargs):
        child = self.spawn([sys.executable, "-B", "-c", "import time; time.sleep(30)"], **kwargs)
        self.addCleanup(self.reap, child)
        self.children.append((argv[0], child))
        return child

    def launch(self, argv, **kwargs):
        child = self.child(argv, **kwargs)
        signal.raise_signal(signal.SIGTERM)
        return child

    @staticmethod
    def reap(child):
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)

    def check_reaped(self, executable):
        self.assertEqual([name for name, _ in self.children], [executable])
        self.assertIsNotNone(self.children[0][1].returncode)
        self.assertIs(signal.getsignal(signal.SIGTERM), bench.interrupt)

    def test_cancellation_between_starting_postgres_and_receiving_its_handle(self):
        with (patch.object(bench.smoke, "run"), patch.object(subprocess, "Popen", side_effect=self.launch),
              patch.object(bench.smoke, "wait_for") as ready, self.assertRaises(lab.Terminated)):
            bench.run(None, self.root, None, 4, dict(runs={}))
        ready.assert_not_called()
        self.check_reaped("postgres")

    def test_cancellation_between_starting_gitcrab_and_receiving_its_handle(self):
        target = bench.record("seed")
        with (patch.object(subprocess, "Popen", side_effect=self.launch),
              patch.object(bench.smoke, "wait_for") as ready, self.assertRaises(lab.Terminated)):
            bench.rust_run(target, self.root, {}, self.root, 4, admin="seed")
        ready.assert_not_called()
        self.assertIs(target["started"], False)
        self.check_reaped(bench.smoke.BINARY)

    def test_cancellation_during_readiness_and_again_during_stop(self):
        def cancel(_, child, log):
            send = child.send_signal

            def again(sig):
                signal.raise_signal(signal.SIGTERM)
                send(sig)

            self.addCleanup(setattr, child, "send_signal", send)
            child.send_signal = again
            self.assertIs(signal.getsignal(signal.SIGTERM), bench.interrupt)
            signal.raise_signal(signal.SIGTERM)

        with (patch.object(subprocess, "Popen", side_effect=self.child),
              patch.object(bench.smoke, "wait_for", side_effect=cancel), self.assertRaises(lab.Terminated)):
            bench.rust_run(bench.record("replay"), self.root, {}, self.root, 4, credentials={})
        self.check_reaped(bench.smoke.BINARY)


class NativeRepositories(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repos = self.root / "repos"
        self.key = self.repos / ".forge-ssh-host-key"
        self.blob = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(range(32))
        fingerprint = base64.b64encode(hashlib.sha256(self.blob).digest()).decode().rstrip("=")
        self.line = f"SSH listening on 127.0.0.1:23456 (SHA256:{fingerprint})\n"
        self.app = self.enterContext(patch.object(bench.smoke, "application"))
        self.app.return_value.__enter__.side_effect = self.start
        self.keygen = self.enterContext(patch.object(bench.subprocess, "run"))
        self.keygen.return_value.stdout = b"ssh-ed25519 " + base64.b64encode(self.blob) + b"\n"
        self.enterContext(patch.object(bench.runtime_probe, "native", return_value={}))
        self.enterContext(patch.object(bench.runtime_probe, "workers", return_value={}))
        self.tokens = self.enterContext(patch.object(client, "token_set"))
        self.exercise = self.enterContext(patch.object(bench, "exercise"))
        self.target = bench.record("seed")

    def start(self):
        (self.root / "app.log").write_text(self.line)
        self.key.touch(mode=0o600)
        return "http://127.0.0.1:23457", Mock()

    def seed(self):
        bench.rust_run(self.target, self.root, {}, self.root, 4, admin="synthetic")

    def test_seed_records_only_the_verified_public_digest(self):
        self.seed()
        self.assertEqual(self.target["runtime"]["repository_host_key_sha256"], hashlib.sha256(self.blob).hexdigest())
        self.assertNotIn("ssh-ed25519", json.dumps(self.target))
        self.tokens.assert_called_once()
        self.exercise.assert_called_once()

    def test_existing_repository_blocks_seed_before_launch_but_allows_exchange_replay(self):
        self.repos.mkdir()
        with self.assertRaises(FileExistsError):
            self.seed()
        self.app.assert_not_called()
        self.tokens.assert_not_called()
        bench.rust_run(bench.record("replay"), self.root, {}, self.root, 4, credentials={})
        self.exercise.assert_called_once()
        self.keygen.assert_not_called()

    def test_mismatched_host_key_blocks_credentials(self):
        self.keygen.return_value.stdout = b"ssh-ed25519 " + base64.b64encode(self.blob[:-1]+b"x")
        with self.assertRaises(ValueError):
            self.seed()
        self.tokens.assert_not_called()
        self.exercise.assert_not_called()

    def test_shared_key_is_rejected_before_public_key_derivation(self):
        def link():
            instance = self.start()
            (self.root / "other-key").hardlink_to(self.key)
            return instance
        self.app.return_value.__enter__.side_effect = link
        with self.assertRaises(ValueError):
            self.seed()
        self.keygen.assert_not_called()
        self.tokens.assert_not_called()

    def test_replacing_storage_during_the_workload_invalidates_its_proof(self):
        def replace(*args):
            previous = self.repos.rename(self.root / "previous")
            self.repos.mkdir()
            (previous / self.key.name).rename(self.key)
        self.exercise.side_effect = replace
        with self.assertRaises(ValueError):
            self.seed()
        self.assertNotIn("repository_host_key_sha256", self.target["runtime"])


class ApplicationReadiness(unittest.TestCase):
    base = "http://127.0.0.1:24444"

    def setUp(self):
        self.connect = self.enterContext(patch.object(lab.http.client, "HTTPConnection"))
        self.conn = self.connect.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.headers = Message()
        self.response.headers["Content-Type"] = "application/json; charset=utf-8"

    def test_complete_response_has_one_deadline_for_headers_and_body(self):
        for origin, target, payload in (
            ("ce", self.conn.getresponse, b"[]"),
            ("rust", self.response.read, b'{"database":true,"storage":true}'),
        ):
            previous = signal.getsignal(signal.SIGALRM)

            def expire(*_):
                self.assertTrue(callable(signal.getsignal(signal.SIGALRM)))
                self.assertTrue(0 < signal.getitimer(signal.ITIMER_REAL)[0] <= 5)
                signal.raise_signal(signal.SIGALRM)

            with self.subTest(origin=origin):
                self.conn.reset_mock()
                target.side_effect = expire
                with self.assertRaises(TimeoutError):
                    lab.check_application(self.base, origin)
                self.conn.close.assert_called_once()
                self.assertEqual(signal.getsignal(signal.SIGALRM), previous)
                self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0, 0))
                target.side_effect = None
                self.response.read.return_value = payload
                self.assertTrue(all(lab.check_application(self.base, origin).values()))

    def test_late_valid_response_cannot_start_the_workload(self):
        self.response.read.return_value = b"[]"
        with patch("lab.time.monotonic", side_effect=[100, 105]), self.assertRaises(TimeoutError):
            lab.check_application(self.base, "ce")
        self.conn.close.assert_called_once()

    def test_external_timer_blocks_before_bootstrap_without_retrying(self):
        with patch.object(signal, "getitimer", return_value=(2, 0)), patch.object(signal, "setitimer") as arm, \
                patch("lab.time.sleep") as pause, self.assertRaises(ValueError):
            lab.Lab.wait(Mock(url=self.base))
        arm.assert_not_called()
        pause.assert_not_called()
        self.connect.assert_not_called()

    def test_interrupted_response_disarms_timer_and_restores_handler(self):
        self.response.read.side_effect = KeyboardInterrupt
        previous = signal.getsignal(signal.SIGALRM)
        with self.assertRaises(KeyboardInterrupt):
            lab.check_application(self.base, "rust")
        self.conn.close.assert_called_once()
        self.assertEqual(signal.getsignal(signal.SIGALRM), previous)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0, 0))

    def test_only_local_origins_and_fixed_paths(self):
        for base in ("https://127.0.0.1:24444", "http://localhost:24444", self.base + "/",
                     "http://127.0.0.1:80", "http://127.0.0.1:65536"):
            with self.subTest(base=base), self.assertRaises(ValueError):
                lab.check_application(base, "ce")
        with self.assertRaises(ValueError):
            lab.check_application(self.base, "other")
        self.connect.assert_not_called()

    def test_native_requires_both_real_booleans(self):
        self.response.read.return_value = b'{"database":true,"storage":true}'
        self.assertEqual(lab.check_application(self.base, "rust"), {"database": True, "storage": True})
        self.connect.assert_called_once_with("127.0.0.1", 24444, timeout=5)
        self.conn.request.assert_called_once_with("GET", "/health/ready", headers={"Accept": "application/json"})
        self.response.read.assert_called_once_with(4097)
        for raw in (b'{"database":true}', b'{"database":true,"storage":1}', b'{"database":false,"storage":true}',
                    b'{"database":true,"storage":false}', b'{"database":true,"storage":false,"storage":true}',
                    b'[]', b'{}', b'not json', b'{"database":true,"storage":true}' + b' ' * 4096):
            self.response.read.return_value = raw
            with self.subTest(raw=raw[:64]), self.assertRaises(ValueError):
                lab.check_application(self.base, "rust")

    def test_worker_credentials_only_go_to_fixed_loopback_endpoints(self):
        for base in ("http://example.invalid:24444", self.base+"/redirect", "http://localhost:24444"):
            with self.assertRaises(ValueError):
                lab.fetch_status(base, "ce", admin="synthetic")
        for token in ("", "test\nheader", True):
            with self.assertRaises(ValueError):
                lab.fetch_status(self.base, "rust", admin=token)
        self.connect.assert_not_called()
        self.response.read.return_value = b"{}"
        for origin, path in (("ce", "/api/v4/sidekiq/process_metrics"), ("rust", "/api/v4/admin/worker_status")):
            self.assertEqual(lab.fetch_status(self.base, origin, admin="synthetic"), {})
            self.conn.request.assert_called_with("GET", path, headers={"Accept": "application/json",
                                                                      "PRIVATE-TOKEN": "synthetic"})

    def test_worker_credentials_never_follow_redirects(self):
        self.response.status = 302
        self.response.headers["Location"] = "http://example.invalid/"
        with self.assertRaises(ValueError):
            lab.fetch_status(self.base, "ce", admin="synthetic")
        self.conn.request.assert_called_once()
        self.conn.close.assert_called_once()

    def test_ce_projects_are_checked_then_discarded(self):
        self.response.read.return_value = b'[{"name":"private"}]'
        self.assertEqual(lab.check_application(self.base, "ce"), {"projects": True})
        self.conn.request.assert_called_once_with("GET", "/api/v4/projects", headers={"Accept": "application/json"})
        self.response.read.assert_called_once_with(65537)
        self.response.read.return_value = b'{"database":true,"storage":true}'
        with self.assertRaises(ValueError):
            lab.check_application(self.base, "ce")

    def test_valid_json_in_truncated_or_ambiguous_response_is_rejected(self):
        self.response.read.return_value = b"[]"
        for sizes, chunked in ((["5"], False), (["2", "2"], False), (["2"], True), (["-1"], False)):
            del self.response.headers["Content-Length"]
            for size in sizes:
                self.response.headers["Content-Length"] = size
            self.response.chunked = chunked
            with self.subTest(sizes=sizes, chunked=chunked), self.assertRaises(ValueError):
                lab.check_application(self.base, "ce")

    def test_no_redirect_or_stale_http_error(self):
        for status in (301, 302, 307, 401, 500, 503):
            self.response.status = status
            with self.subTest(status=status), self.assertRaises(ValueError):
                lab.check_application(self.base, "ce")
        self.response.read.assert_not_called()
        self.assertEqual(self.conn.request.call_count, 6)
        self.assertEqual(self.conn.close.call_count, 6)

    def test_reject_html_duplicate_header_and_broken_transport(self):
        for media in ([], ["text/html"], ["application/json"] * 2):
            self.response.headers = Message()
            for value in media:
                self.response.headers["Content-Type"] = value
            with self.subTest(media=media), self.assertRaises(ValueError):
                lab.check_application(self.base, "rust")
        self.conn.getresponse.side_effect = lab.http.client.BadStatusLine("private")
        with self.assertRaises(ValueError) as caught:
            lab.check_application(self.base, "rust")
        self.assertNotIn("private", str(caught.exception))
        self.assertEqual(self.conn.close.call_count, 4)


class Readiness(unittest.TestCase):
    def test_lab_timeout_chains_the_last_network_error(self):
        with patch("lab.check_application", side_effect=ConnectionRefusedError), patch("lab.time.sleep"):
            with self.assertRaises(TimeoutError) as exc:
                lab.Lab().wait()
        self.assertIsInstance(exc.exception.__cause__, ConnectionRefusedError)

    def test_readiness_does_not_reuse_stale_gateway_status(self):
        get = Mock(side_effect=[(502, {}, None), ConnectionRefusedError()])
        clock = Mock(return_value=0)

        def resume(seconds):
            self.assertEqual(seconds, 3 if get.call_count == 1 else 1)
            clock.return_value = 119 if get.call_count == 1 else 120

        with patch("exchange.time.monotonic", clock), patch("exchange.time.sleep", side_effect=resume):
            self.assertEqual(exchange.restart_ce(Mock(), get), 0)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.kwargs["timeout"], 1)

    def test_restart_retries_a_stalled_probe_with_a_new_timer(self):
        def read(*args, timeout):
            self.assertTrue(0 < signal.getitimer(signal.ITIMER_REAL)[0] <= timeout)
            if get.call_count == 1:
                signal.raise_signal(signal.SIGALRM)
            return 200, {}, []

        get = Mock(side_effect=read)
        with patch("exchange.time.sleep") as pause:
            self.assertEqual(exchange.restart_ce(Mock(), get), 200)
        self.assertEqual(get.call_count, 2)
        pause.assert_called_once_with(3)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0, 0))

    def test_restart_does_not_accept_http_200_after_its_total_budget(self):
        clock = Mock(return_value=0)

        def late(*args, **kwargs):
            clock.return_value = 121
            return 200, {}, []

        with patch("exchange.time.monotonic", clock), patch("exchange.time.sleep"):
            self.assertEqual(exchange.restart_ce(Mock(), late), 0)
