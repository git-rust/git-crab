"""Orchestration and safety checks. No Docker daemon or network required."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import bench
import client
import compare
import exchange
import lab
import upstream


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
    def test_incomplete_or_slower_cannot_pass(self):
        import copy
        import regression

        complete = dict(ce=lab.PIN, image=lab.IMAGE, schemas="full", gitcrab="revision", version="19.6.2",
                        passed=True, differences=[],
                        pairs={k: {"ready": True, "cases": {"a": {"result": "passed"}}} for k in compare.PAIRS},
                        runs={target: {"metrics": dict(samples=100, failures=0, scope="PSS",
                                                      **dict.fromkeys(regression.MEASURES, 5))}
                              for target in compare.TARGETS})
        self.assertTrue(regression.compare_runs(complete, complete)["verified"])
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


class Readiness(unittest.TestCase):
    def test_lab_timeout_chains_the_last_network_error(self):
        opener = Mock()
        opener.open.side_effect = ConnectionRefusedError()
        with patch("lab.build_opener", return_value=opener), patch("lab.time.sleep"):
            with self.assertRaises(TimeoutError) as exc:
                lab.Lab().wait()
        self.assertIsInstance(exc.exception.__cause__, ConnectionRefusedError)

    def test_readiness_does_not_reuse_stale_gateway_status(self):
        get = Mock(side_effect=[(502, {}, None), ConnectionRefusedError()])
        with patch("exchange.time.monotonic", side_effect=[0, 1, 2, 125]), patch("exchange.time.sleep"):
            self.assertEqual(exchange.restart_ce(Mock(), get), 0)
