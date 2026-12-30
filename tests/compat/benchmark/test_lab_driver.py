"""Offline, deterministic checks. No sockets, Docker daemon or lab processes."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import lab_driver as driver
import compare
import lab
import ledger
import samples
import test_samples
from test_compare import copy_witness
from test_runtime_probe import receipt, worker_receipt


CID = "b" * 64
REV = "a" * 40
ENGINE = dict(os="linux", arch="x86_64", version="27.3.1", memory_bytes=driver.MIN_MEMORY)


def engine_reply(root="/private-storage", **changes):
    return json.dumps(dict(root=root, engine=ENGINE | changes))


def git_tools():
    return {"git": dict(version="2.40", sha256="1"*64),
            "ssh": dict(version="9.2p1", sha256="2"*64),
            "ssh-keygen": dict(version="9.2p1", sha256="3"*64)}


def pg_tools():
    return {tool: dict(version="17.3", sha256=str(i)*64) for i, tool in enumerate(driver.PG_TOOLS, 1)}


class Laboratory(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory).resolve()
        self.out = self.root / "one"
        self.ce = self.root / "ce"
        self.enterContext(patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True))
        self.docker = self.enterContext(patch.object(lab, "docker", side_effect=self.engine))
        self.enterContext(patch.object(lab, "free_port", side_effect=[12001, 12002, 12003, 12004]))
        self.enterContext(patch.object(lab.Lab, "wait"))
        self.enterContext(patch.object(lab.secrets, "token_hex", side_effect=["2" * 24, "3" * 24]))
        self.popen = self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError))
        self.lab = lab.Lab()
        self.interrupt = False
        self.foreign = False
        self.args = ["--candidate", REV, "--binary", str(self.root / "binary"), "--binary-sha256",
                     CID, "--ce-source", str(self.ce)]
        self.enterContext(patch.object(driver, "check_capacity", return_value=None))
        self.pg = self.enterContext(patch.object(driver, "pg_clients", side_effect=lambda env: pg_tools()))
        self.tools = self.enterContext(patch.object(driver, "git_clients", side_effect=lambda env: git_tools()))
        self.enterContext(patch.object(driver, "check_runtime", side_effect=lambda env, facts: facts.update(
            clients=dict(git="2.40", postgres="17.3", initdb="17.3", pg_dump="17.3", pg_isready="17.3", psql="17.3"))))
        self.enterContext(patch.object(driver, "check_engine",
                                       side_effect=lambda env, facts: facts.update(docker_engine=ENGINE)))
        self.info = self.enterContext(patch.object(driver, "engine_info", return_value=("/private-storage", ENGINE)))
        self.enterContext(patch.object(driver, "sqlx_digest", return_value="e"*64))
        self.sources = self.enterContext(patch.object(driver, "check_sources",
                                         side_effect=lambda args, env, facts: facts.update(sqlx_sha256="e"*64)))

    def engine(self, command, *args, **kwargs):
        if command == "run":
            if "--cidfile" in args:
                Path(args[args.index("--cidfile") + 1]).write_text(CID)
            if self.interrupt:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return CID.encode()
        if command == "inspect":
            self.assertEqual(args, (CID,))
            ports = {"8080/tcp": [dict(HostIp="127.0.0.1", HostPort=str(self.lab.port))],
                     "22/tcp": [dict(HostIp="127.0.0.1", HostPort=str(self.lab.ssh))]}
            labels = {"org.gitcrab.swap": "other" if self.foreign else self.lab.label}
            return json.dumps([dict(Id=CID, Image=lab.DIGEST, Config=dict(Labels=labels),
                                    HostConfig=dict(AutoRemove=True, PortBindings=ports))]).encode()
        self.assertEqual((command, args), ("stop", ("--timeout", "45", CID)))
        return CID.encode()

    def cli(self, mode="run", *, out=None):
        output = io.StringIO()
        with redirect_stdout(output):
            command = [mode]
            if mode != "plan":
                command.extend([*self.args, "--out", str(out or self.out)])
            if mode == "run":
                command.append("--disposable")
            code = driver.main(command)
        return code, json.loads(output.getvalue())

    def child(self, command, env, timeout):
        self.assertEqual(command[2], str(driver.SWAP / "bench.py"))
        self.assertEqual(timeout, 3600)
        self.assertEqual(env["HOME"], env["TMPDIR"])
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertNotIn("PGPASSWORD", env)
        self.assertEqual(env["DOCKER_HOST"], driver.LOCAL)
        self.assertEqual(env["SWAP_SQLX_SHA256"], "e"*64)
        self.assertEqual(env["SWAP_POSTGRES_VERSION_NUM"], "170003")
        evidence = Path(command[command.index("--out") + 1])
        evidence.mkdir(mode=0o700)
        with patch.dict(os.environ, env, clear=True), self.lab.clean():
            cases = driver.plan(100)["cases"]
            runs = {}
            for phase, labels in compare.PAIRS.items():
                response = dict(kind="rest", status=200, ok=True, body={}, headers={},
                                upstream_schema="public_api/v4/branch.json")
                for name in labels:
                    runs[name] = dict(started=True, phase=phase, cases=dict.fromkeys(cases[phase], response),
                                      metrics=dict(samples=100, failures=0))
                    if phase == "seed":
                        runs[name]["runtime"] = dict(receipt(name), workers=worker_receipt(name))
                        if name == "rust":
                            runs[name]["runtime"]["repository_host_key_sha256"] = "5"*64
                    if phase == "replay":
                        runs[name]["witness"] = copy_witness(name)
                    runs[name].update(target=name, performance=test_samples.Series().trial(n=100, target=name),
                                      latency_ms=[1.0]*100)
                    runs[name]["cases"]["perf.success"] = dict(kind="check", ok=True)
                    runs[name]["metrics"].update(rps=1000.0, p50_ms=1.0, p95_ms=1.0, p99_ms=1.0,
                                                 scope=samples.PSS_SCOPE, mean_mib=64, peak_mib=114)
            runs["C"]["probes"] = dict(read=["transaction completed"], write=["transaction completed"])
            raw = dict(gitcrab=REV, binary_sha256=self.args[self.args.index("--binary-sha256")+1],
                       origin_label=self.lab.label, ce=lab.PIN, image=lab.IMAGE, version="19.6.2",
                       expected=cases, source_dirty=False, schemas="CE 19.6.2 + projections", runs=runs)
            driver.save(evidence / "results.json", raw)
            result = compare.report(raw, evidence)
        return driver.Supervision(int(not result["passed"]))


class Focus(Laboratory):
    def select(self, *names, code=0):
        output = io.StringIO()
        with (redirect_stdout(output), patch.object(driver.socket, "socket", side_effect=AssertionError),
              patch.object(driver, "preflight", side_effect=AssertionError)):
            args = [arg for name in names for arg in ("--focus", name)]
            self.assertEqual(driver.main(["plan", "--samples", "4", *args]), code)
        self.assertFalse(self.out.exists())
        self.popen.assert_not_called()
        self.docker.assert_not_called()
        return json.loads(output.getvalue())

    def test_issue_focus_keeps_both_seeds_and_only_required_replay_blocks(self):
        full = driver.plan(4)
        result = self.select("issues.note.preserved", "auth.reader")
        self.assertEqual(result, self.select("auth.reader", "issues.note.preserved"))
        self.assertEqual(result["requested"], ["auth.reader", "issues.note.preserved"])
        self.assertEqual(result["full_plan_sha256"], ledger.digest(ledger.encode(full)))
        self.assertEqual(result["cases_sha256"], full["cases_sha256"])
        self.assertEqual(result["seed"], full["cases"]["seed"])
        self.assertEqual(result["stages"], full["stages"])
        self.assertEqual([(b["name"], b["requires"]) for b in result["replay"]],
                         [("fixture", []), ("accounts", ["fixture"]), ("project", ["accounts"]),
                          ("issues", ["project"])])
        self.assertEqual(result["omitted"], [k for k in full["cases"]["replay"]
                                             if k.startswith(("git.", "mr.", "perf."))])
        self.assertEqual(result["schemas"]["issues.note.list"], "notes")
        self.assertNotIn("mr.read", result["schemas"])

    def test_every_replay_case_has_one_owner_and_a_complete_prerequisite_chain(self):
        replay = driver.plan(4)["cases"]["replay"]
        for case in replay:
            with self.subTest(case=case):
                result = driver.focus_plan(4, [case])
                seen = set()
                retained = []
                for block in result["replay"]:
                    self.assertSetEqual(set(block["requires"]) - seen, set())
                    seen.add(block["name"])
                    retained.extend(block["cases"])
                self.assertIn(case, retained)
                self.assertEqual(sorted(retained + result["omitted"]), replay)
                self.assertEqual(set(result["schemas"]), set(driver.upstream.SCHEMAS).intersection(retained))
                self.assertIs(result["executed"], False)
                self.assertIs(result["release"], False)
                self.assertEqual(result["behavioral_passes"], 0)

    def test_mr_focus_keeps_git_and_combines_with_issues_without_repeating_project(self):
        result = self.select("mr.branches")
        self.assertEqual([b["name"] for b in result["replay"]], ["fixture", "accounts", "project", "git", "mr"])
        self.assertEqual(result["replay"][-1]["requires"], ["git"])
        combined = self.select("mr.branches", "issues.note.new")
        self.assertEqual(combined["omitted"], ["perf.success"])
        self.assertEqual([b["name"] for b in combined["replay"]],
                         ["fixture", "accounts", "project", "git", "issues", "mr"])

    def test_duplicate_unknown_seed_only_or_mixed_selection_never_falls_back_to_full(self):
        for name in ("", "git.*", "mr.read", "private-unknown", "issues.create", "B:mr.read"):
            with self.subTest(name=name):
                self.assertEqual(self.select("mr.read", name, code=2), {"blockers": ["invalid_focus_or_manifest"]})

    def test_replay_manifest_must_be_unambiguous_and_completely_classified(self):
        for change, case in (("add", "mr.read"), ("add", "unknown.read"),
                             ("remove", "fixture.ids"), ("remove", "issues.note.list")):
            full = driver.plan(4)
            replay = full["cases"]["replay"]
            if change == "add":
                replay.append(case)
                replay.sort()
            else:
                replay.remove(case)
            with self.subTest(case=case), patch.object(driver, "plan", return_value=full):
                self.assertEqual(self.select("auth.owner", code=2), {"blockers": ["invalid_focus_or_manifest"]})

    def test_focus_cannot_start_a_lab_or_request_a_pin(self):
        self.args.extend(["--focus", "issues.read"])
        for mode in ("run", "preflight"):
            if mode == "preflight":
                self.args.append("--pin")
            with (redirect_stderr(io.StringIO()), patch.object(driver, "execute", side_effect=AssertionError),
                  self.assertRaises(SystemExit) as error):
                self.cli(mode)
            self.assertEqual(error.exception.code, 2)
            self.assertFalse(self.out.exists())


class Fixture(Laboratory):
    def test_plan_and_preflight_never_start_a_lab(self):
        with patch.object(driver.socket, "socket", side_effect=AssertionError) as create_socket:
            self.assertEqual(self.cli("plan"), self.cli("plan"))
            self.assertEqual(self.cli("preflight")[0], 0)
            create_socket.assert_not_called()
        self.assertFalse(self.out.exists())
        self.popen.assert_not_called()
        self.docker.assert_not_called()

    def test_preflight_blockers_are_preserved_without_raw_output(self):
        self.sources.side_effect = ValueError("private-local-config")
        driver.check_runtime.side_effect = None
        driver.check_runtime.return_value = "missing_postgres"
        code, result = self.cli()
        self.assertEqual(code, 2)
        self.assertEqual(result["blockers"], ["missing_postgres", "sources_probe"])
        self.assertEqual(result, json.loads((self.out / "status.json").read_text()))
        self.assertNotIn("private-local-config", (self.out / "preflight.json").read_text())
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o700)
        self.popen.assert_not_called()
        self.docker.assert_not_called()

    def test_refuse_external_targets_before_probes(self):
        for key in ("BASE_URL", "DATABASE_URL", "DOCKER_CONTEXT", "DOCKER_HOST",
                    "FORGE_REPOS", "SWAP_LAB_JOURNAL"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "private"}):
                self.assertEqual(self.cli()[0], 2)
                self.assertFalse(self.out.exists())
        self.sources.assert_not_called()

    def test_never_reuse_existing_paths_or_links(self):
        self.out.mkdir()
        link = self.root / "link"
        link.symlink_to(self.root)
        for out in (self.out, link / "two", driver.ROOT / "new", self.root / "ce" / "new"):
            self.assertEqual(self.cli(out=out)[0], 2)
        self.assertFalse(list(self.out.iterdir()))
        self.sources.assert_not_called()

    def test_missing_database_fingerprint_stops_before_launch(self):
        self.pg.side_effect = OSError("private path")
        code, status = self.cli()
        self.assertEqual((code, status["blockers"]), (2, ["pg_clients_probe"]))
        self.popen.assert_not_called()
        self.docker.assert_not_called()
        self.assertNotIn("private path", (self.out / "preflight.json").read_text())

    def test_inconsistent_postgres_version_before_launch(self):
        different = pg_tools()
        different["pg_dump"]["version"] = "17.4"
        self.pg.side_effect = [different]
        code, status = self.cli()
        self.assertEqual((code, status["blockers"]), (2, ["pg_clients_probe"]))
        self.docker.assert_not_called()

    def test_changed_database_tool_with_same_version_after_stop_blocks_success(self):
        changed = pg_tools()
        changed["pg_dump"]["sha256"] = "9"*64
        self.pg.side_effect = [pg_tools(), changed]
        with patch.object(driver, "supervise", side_effect=self.child):
            code, status = self.cli()
        self.assertEqual((code, status["blockers"]), (2, ["pg_clients_changed"]))
        self.assertEqual(status["container"], "stopped")
        self.assertEqual(set(status["legs"]), {"ce", "rust", "B", "C"})

    def test_lost_database_tool_after_stop_is_inconclusive(self):
        self.pg.side_effect = [pg_tools(), OSError("private path")]
        with patch.object(driver, "supervise", side_effect=self.child):
            code, status = self.cli()
        self.assertEqual((code, status["blockers"]), (2, ["pg_clients_unverified"]))
        self.assertNotIn("private path", (self.out/"status.json").read_text())

    def test_missing_git_fingerprint_stops_before_launch(self):
        self.tools.side_effect = ValueError("private executable")
        code, status = self.cli()
        self.assertEqual((code, status["blockers"]), (2, ["git_clients_probe"]))
        self.docker.assert_not_called()
        self.popen.assert_not_called()
        self.assertNotIn("private executable", (self.out/"preflight.json").read_text())

    def test_changed_engine_or_unavailable_probe_after_stop_blocks_success(self):
        self.info.side_effect = [("/private-storage", dict(ENGINE, version="27.3.2")), OSError("private")]
        with patch.object(driver, "supervise", side_effect=self.child):
            trials = (("docker_engine_changed", self.lab), ("docker_engine_unverified", lab.Lab()))
            for reason, origin in trials:
                self.lab = origin
                code, status = self.cli(out=self.root / reason)
                self.assertEqual((code, status["blockers"]), (2, [reason]))
                self.assertEqual(status["container"], "stopped")
                self.assertNotIn("private", str(status))

    def test_replaced_client_blocks_a_success_after_scoped_stop(self):
        after = git_tools()
        after["ssh-keygen"]["sha256"] = "9"*64
        self.tools.side_effect = [git_tools(), after]
        with patch.object(driver, "supervise", side_effect=self.child):
            code, status = self.cli()
        self.assertEqual((code, status["blockers"]), (2, ["git_clients_changed"]))
        self.assertEqual(status["container"], "stopped")
        self.assertEqual(set(status["legs"]), {"ce", "rust", "B", "C"})

    def test_missing_client_after_launch_is_inconclusive(self):
        self.tools.side_effect = [git_tools(), OSError("private path")]
        with patch.object(driver, "supervise", side_effect=self.child):
            code, status = self.cli()
        self.assertEqual((code, status["blockers"]), (2, ["git_clients_unverified"]))
        self.assertNotIn("private path", (self.out/"status.json").read_text())

    def test_two_runs_keep_distinct_identity_and_artifacts(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "private", "PGPASSWORD": "private"}), \
                patch.object(driver, "supervise", side_effect=self.child):
            code, status = self.cli()
            self.assertEqual(code, 0, status)
            self.assertEqual(status["container"], "stopped")
            self.assertEqual(set(status["legs"]), {"ce", "rust", "B", "C"})
            first = (self.out / "journal.jsonl").read_text()
            self.lab = lab.Lab()
            other = self.root / "other"
            self.assertEqual(self.cli(out=other)[0], 0)
            self.assertEqual(first, (self.out / "journal.jsonl").read_text())
            self.assertNotEqual(first, (other / "journal.jsonl").read_text())
            self.assertEqual((self.out / "plan.json").read_bytes(), (other / "plan.json").read_bytes())
            self.assertEqual(self.cli()[0], 2)
        self.assertEqual([call.args[0] for call in self.docker.call_args_list],
                         ["run", "inspect", "inspect", "stop"] * 2)
        self.assertIn("never", self.docker.call_args_list[0].args)

    def test_failed_b_preserves_independent_c(self):
        def blocked(*args):
            self.child(*args)
            out = self.out / "db_swap"
            raw = json.loads((out / "results.json").read_text())
            raw["runs"]["B"] = dict(phase="replay", started=False, errors=["startup failed"])
            (out / "results.json").write_text(json.dumps(raw))
            self.assertFalse(compare.report(raw, out)["passed"])
            return driver.Supervision(1)

        with patch.object(driver, "supervise", side_effect=blocked):
            code, status = self.cli()
        self.assertEqual(code, 1)
        self.assertEqual(status["legs"]["B"]["startup"], "startup failed")
        self.assertEqual(status["legs"]["C"]["startup"], "started")

    def test_mismatched_cid_is_inconclusive_even_on_exit_zero(self):
        def stale(*args):
            self.child(*args)
            (self.out / "journal.jsonl.cid").write_text("f" * 64)
            return driver.Supervision(0)

        with patch.object(driver, "supervise", side_effect=stale):
            code, status = self.cli()
        self.assertEqual(code, 2)
        self.assertIn("container_unverified", status["blockers"])

    def test_never_credit_changed_candidate_or_diff(self):
        for file in ("results.json", "diff.json", "compat_report.md"):
            def altered(*args):
                self.child(*args)
                target = self.out / "db_swap" / file
                target.write_text("changed" if file.endswith(".md") else target.read_text().replace(REV, "f" * 40))
                return driver.Supervision(0)

            with self.subTest(file=file), patch.object(driver, "supervise", side_effect=altered):
                self.out = self.root / file
                code, status = self.cli()
                self.assertEqual(code, 2)
                self.assertIn("incomplete_evidence", status["blockers"])

    def test_ambiguous_stop_record_does_not_confirm_cleanup(self):
        def edited(*args):
            self.child(*args)
            path = self.out / "journal.jsonl"
            lines = path.read_text().splitlines()
            lines[-1] = '{"event": "ready",' + lines[-1][1:]
            path.write_text("\n".join(lines) + "\n")
            return driver.Supervision(0)

        with patch.object(driver, "supervise", side_effect=edited):
            code, status = self.cli()
        self.assertEqual(code, 2)
        self.assertIn("container_unverified", status["blockers"])

    def test_reject_ambiguous_or_retyped_reports(self):
        for edit in ("verdict", "counter", "duplicate", "formatting"):
            def edited(*args):
                self.child(*args)
                path = self.out / "db_swap" / "diff.json"
                report = json.loads(path.read_bytes())
                if edit == "verdict":
                    report["passed"] = 1
                if edit == "counter":
                    report["totals"]["failed"] = False
                text = json.dumps(report, sort_keys=True)
                if edit == "duplicate":
                    text = '{"passed": false,' + text[1:]
                path.write_text(text)
                return driver.Supervision(0)

            with self.subTest(edit=edit), patch.object(driver, "supervise", side_effect=edited):
                self.out = self.root / edit
                code, status = self.cli()
                if edit == "formatting":
                    self.assertEqual(code, 0, status)
                else:
                    self.assertEqual(code, 2)
                    self.assertIn("incomplete_evidence", status["blockers"])

    def test_passing_report_requires_both_origin_probes(self):
        for mutation in ("omit", "swap", "worker", "history", "cluster", "server", "stale", "empty", "repository"):
            def edited(*args):
                self.child(*args)
                path = self.out / "db_swap" / "results.json"
                raw = json.loads(path.read_bytes())
                runs = raw["runs"]
                if mutation == "omit":
                    del runs["rust"]["runtime"]
                elif mutation == "cluster":
                    runs["rust"]["runtime"]["postgres"]["cluster_sha256"] = "1"*64
                elif mutation == "repository":
                    del runs["rust"]["runtime"]["repository_host_key_sha256"]
                elif mutation == "server":
                    runs["rust"]["runtime"]["postgres"]["server_version_num"] = 170004
                elif mutation == "stale":
                    runs["rust"]["runtime"]["workers"]["heartbeats"]["mail"] = 61
                elif mutation == "empty":
                    del runs["ce"]["runtime"]["workers"]
                elif mutation == "history":
                    runs["rust"]["runtime"]["postgres"]["sqlx_sha256"] = "1"*64
                elif mutation == "swap":
                    runs["rust"]["runtime"] = runs["ce"]["runtime"]
                else:
                    runs["ce"]["runtime"]["services"]["sidekiq"] = False
                path.write_text(json.dumps(raw))
                return driver.Supervision(0)

            with self.subTest(mutation=mutation), patch.object(driver, "supervise", side_effect=edited):
                self.out = self.root / mutation
                code, status = self.cli()
                self.assertEqual(code, 2)
                self.assertIn("incomplete_evidence", status["blockers"])

    def test_require_exact_sample_and_failure_counts_on_success(self):
        for edit in ("float_samples", "boolean_failures", "missing_failures", "duplicate"):
            def edited(*args):
                self.child(*args)
                out = self.out / "db_swap"
                path = out / "results.json"
                raw = json.loads(path.read_bytes())
                metrics = raw["runs"]["B"]["metrics"]
                if edit == "float_samples":
                    metrics["samples"] = 100.0
                elif edit == "boolean_failures":
                    metrics["failures"] = False
                elif edit == "missing_failures":
                    del metrics["failures"]
                text = json.dumps(raw)
                if edit == "duplicate":
                    text = text.replace('"samples": 100', '"samples": 0, "samples": 100', 1)
                path.write_text(text)
                compare.report(raw, out)
                return driver.Supervision(0)

            with self.subTest(edit=edit), patch.object(driver, "supervise", side_effect=edited):
                self.out = self.root / edit
                code, status = self.cli()
                self.assertEqual(code, 2)
                self.assertIn("incomplete_evidence", status["blockers"])

    def test_regenerated_report_cannot_hide_missing_or_failed_measurements(self):
        for change in ("absent", "swapped", "short", "semantic", "rate_despite_failed_b"):
            def edit(*args):
                self.child(*args)
                out = self.out / "db_swap"
                path = out / "results.json"
                raw = json.loads(path.read_bytes())
                leg = raw["runs"]["C"]
                trial = leg["performance"]
                if change == "absent":
                    del leg["performance"]
                elif change == "swapped":
                    leg["performance"] = raw["runs"]["B"]["performance"]
                elif change == "short":
                    trial["raw"]["requests"].pop()
                elif change == "semantic":
                    trial["raw"]["requests"][-1]["semantic_ok"] = False
                    trial["summary"] = samples.summarize(trial["raw"], target="C", count=100)
                else:
                    raw["runs"]["B"] = dict(phase="replay", started=False, errors=["startup failed"])
                    leg["metrics"]["rps"] *= 7
                path.write_text(json.dumps(raw))
                return driver.Supervision(int(not compare.report(raw, out)["passed"]))

            with self.subTest(change=change), patch.object(driver, "supervise", side_effect=edit):
                self.out = self.root / change
                code, status = self.cli()
                self.assertEqual(code, 2)
                self.assertIn("incomplete_evidence", status["blockers"])

    def test_missing_evidence_and_forced_shutdown(self):
        with patch.object(driver, "supervise", return_value=driver.Supervision(-9, "deadline", True, True)):
            code, status = self.cli()
        self.assertEqual(code, 124)
        self.assertEqual(status["blockers"], ["child_cleanup_unverified", "container_unverified",
                                              "incomplete_evidence", "deadline"])

    def test_recheck_identity_before_teardown(self):
        os.environ.update(DOCKER_HOST=driver.LOCAL, SWAP_LAB_JOURNAL=str(self.root / "journal.jsonl"))
        with self.assertRaisesRegex(RuntimeError, "foreign container"), self.lab.clean():
            self.foreign = True
        self.assertEqual([call.args[0] for call in self.docker.call_args_list], ["run", "inspect", "inspect"])
        self.assertEqual(driver.journal_status(self.root), ("unverified", False))

    def test_interrupt_during_docker_run_rechecks_and_stops_before_readiness(self):
        os.environ.update(DOCKER_HOST=driver.LOCAL, SWAP_LAB_JOURNAL=str(self.root / "journal.jsonl"))
        previous = signal.getsignal(signal.SIGTERM)
        self.interrupt = True
        with self.assertRaises(KeyboardInterrupt), self.lab.clean():
            self.fail("unexpected readiness")
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        self.assertEqual(driver.journal_status(self.root), ("stopped_before_ready", True))
        self.assertEqual([call.args[0] for call in self.docker.call_args_list],
                         ["run", "inspect", "inspect", "stop"])

    def test_changed_creator_file_prevents_stop_before_any_teardown(self):
        journal = self.root / "journal.jsonl"
        os.environ.update(DOCKER_HOST=driver.LOCAL, SWAP_LAB_JOURNAL=str(journal))
        with self.assertRaisesRegex(RuntimeError, "creator"), self.lab.clean():
            (self.root / "journal.jsonl.cid").write_text("f"*64)
        self.assertNotIn("stop", [call.args[0] for call in self.docker.call_args_list])
        self.assertEqual(driver.journal_status(self.root), ("unverified", False))

    def test_foreign_allocation_cannot_reach_readiness_or_stop(self):
        def changed(command, *args, **kwargs):
            result = self.engine(command, *args, **kwargs)
            if command == "run":
                self.lab.label = "f"*24
            return result
        os.environ.update(DOCKER_HOST=driver.LOCAL, SWAP_LAB_JOURNAL=str(self.root / "journal.jsonl"))
        self.docker.side_effect = changed
        with self.assertRaisesRegex(RuntimeError, "allocation"), self.lab.clean():
            self.fail("unexpected readiness")
        lab.Lab.wait.assert_not_called()
        self.assertNotIn("stop", [call.args[0] for call in self.docker.call_args_list])

    def test_no_stop_after_failed_inspection_without_journal(self):
        os.environ["DOCKER_HOST"] = driver.LOCAL
        self.foreign = True
        with self.assertRaisesRegex(RuntimeError, "foreign container"), self.lab.clean():
            self.fail("unexpected readiness")
        self.assertNotIn("stop", [call.args[0] for call in self.docker.call_args_list])

    def test_wrong_stop_response_cannot_confirm_cleanup(self):
        def wrong(command, *args, **kwargs):
            result = self.engine(command, *args, **kwargs)
            return b"f"*64 if command == "stop" else result
        os.environ.update(DOCKER_HOST=driver.LOCAL, SWAP_LAB_JOURNAL=str(self.root / "journal.jsonl"))
        self.docker.side_effect = wrong
        with self.assertRaisesRegex(RuntimeError, "stop response"), self.lab.clean():
            pass
        self.assertEqual(driver.journal_status(self.root), ("unverified", False))

    def test_symlink_to_matching_creator_file_cannot_authorize_stop(self):
        os.environ.update(DOCKER_HOST=driver.LOCAL, SWAP_LAB_JOURNAL=str(self.root / "journal.jsonl"))
        with self.assertRaises(OSError), self.lab.clean():
            original = self.root / "journal.jsonl.cid"
            moved = original.rename(self.root / "unrelated")
            original.symlink_to(moved)
        self.assertNotIn("stop", [call.args[0] for call in self.docker.call_args_list])

    def test_changed_label_and_matching_inspect_cannot_retarget_cleanup(self):
        os.environ.update(DOCKER_HOST=driver.LOCAL, SWAP_LAB_JOURNAL=str(self.root / "journal.jsonl"))
        with self.assertRaisesRegex(RuntimeError, "allocation"), self.lab.clean():
            self.lab.label = "f"*24
        self.assertNotIn("stop", [call.args[0] for call in self.docker.call_args_list])

    def test_malformed_binding_or_ambiguous_inspect_never_confirms_ownership(self):
        self.lab.cid = CID
        for change in ("extra_binding", "retyped", "multiple"):
            objects = json.loads(self.engine("inspect", CID))
            host = objects[0]["HostConfig"]
            if change == "extra_binding":
                host["PortBindings"]["9000/tcp"] = host["PortBindings"]["8080/tcp"]
            elif change == "retyped":
                host["AutoRemove"] = 1
            else:
                objects *= 2
            with self.subTest(change=change), patch.object(lab, "docker", return_value=json.dumps(objects)):
                with self.assertRaises(RuntimeError):
                    self.lab.verify()

    def test_changed_allocation_cannot_confirm_cleanup(self):
        os.environ.update(DOCKER_HOST=driver.LOCAL, SWAP_LAB_JOURNAL=str(self.root / "journal.jsonl"))
        with self.lab.clean():
            pass
        path = self.root / "journal.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        for change in (dict(http=True), dict(ssh=0), dict(ssh=65536), dict(http=self.lab.ssh),
                       dict(http=12345), dict(label="8"*24), dict(unexpected=True)):
            with self.subTest(change=change):
                edited = [dict(rows[0], **change), *rows[1:]]
                path.write_text("".join(json.dumps(value)+"\n" for value in edited))
                self.assertEqual(driver.journal_status(self.root), ("unverified", False))

    def test_original_entry_point_without_journal(self):
        os.environ["DOCKER_HOST"] = driver.LOCAL
        with self.lab.clean():
            pass
        self.assertEqual([call.args[0] for call in self.docker.call_args_list], ["run", "inspect", "stop"])
        self.assertNotIn("--cidfile", self.docker.call_args_list[0].args)
        self.assertNotIn("--pull", self.docker.call_args_list[0].args)
        self.assertFalse(list(self.root.iterdir()))

    def test_signal_forwarded_only_to_child(self):
        def interrupted(timeout):
            if timeout < 1:
                signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                raise subprocess.TimeoutExpired("owned", timeout)
            return -15

        self.popen.side_effect = None
        self.popen.return_value.wait.side_effect = interrupted
        saved = signal.getsignal(signal.SIGINT)
        with patch.object(os, "killpg", side_effect=AssertionError):
            self.assertEqual(driver.supervise(["mock"], {}, 5), driver.Supervision(-15, "SIGINT", True))
        self.assertIs(signal.getsignal(signal.SIGINT), saved)
        self.assertTrue(self.popen.call_args.kwargs["start_new_session"])
        self.popen.return_value.terminate.assert_called_once_with()

    def test_late_signal_does_not_authorize_an_interruption_receipt(self):
        def finished(timeout):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return 143

        self.popen.side_effect = None
        self.popen.return_value.wait.side_effect = finished
        code, status = self.cli()
        self.assertEqual(code, 143)
        self.assertEqual(status["shutdown"], dict(trigger="SIGTERM", terminate_requested=False, child_exit=143))
        self.assertIn("interruption_unverified", status["blockers"])
        self.popen.return_value.terminate.assert_not_called()

    def test_reserved_child_exits_are_neither_deadlines_nor_interruptions(self):
        for code in (124, 130, 143):
            with self.subTest(code=code), patch.object(driver, "supervise", return_value=driver.Supervision(code)):
                actual, status = self.cli(out=self.root/str(code))
                self.assertEqual(actual, 2)
                self.assertNotIn("shutdown", status)
                self.assertEqual(status["blockers"], ["container_unverified", "incomplete_evidence", "child_error"])

    def test_deadline_kills_only_unreaped_session(self):
        self.popen.side_effect = None
        proc = self.popen.return_value
        proc.pid = 1234567
        proc.wait.side_effect = [subprocess.TimeoutExpired("owned", 1600), -9]
        with patch.object(os, "killpg") as kill:
            self.assertEqual(driver.supervise(["mock"], {}, 0), driver.Supervision(-9, "deadline", True, True))
        kill.assert_called_once_with(proc.pid, signal.SIGKILL)
        proc.terminate.assert_called_once_with()


class MemoryCapacity(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cgroup = self.home / "sys/fs/cgroup"
        self.cgroup.mkdir(parents=True)
        (self.cgroup / "cgroup.controllers").write_text("memory cpu")
        self.worker = self.cgroup / "batch/worker"
        self.worker.mkdir(parents=True)
        self.membership = self.home / "proc/self/cgroup"
        self.membership.parent.mkdir(parents=True)
        self.membership.write_text("0::/batch/worker\n")
        (self.home / "proc/meminfo").write_text(f"MemAvailable: {16 * driver.GIB // 1024} kB\n")
        self.enterContext(patch.object(driver, "Path", side_effect=lambda name: self.home / name.lstrip("/")))
        self.enterContext(patch.object(driver.shutil, "disk_usage", return_value=SimpleNamespace(free=driver.MIN_DISK)))
        self.socket = self.enterContext(patch.object(driver.socket, "socket"))
        self.env = {"TMPDIR": str(self.home)}

    def budget(self, expected):
        facts = {}
        result = driver.check_capacity(self.env, facts)
        self.assertEqual(facts["available_memory"], expected)
        self.assertEqual(facts["memory_shortfall"], max(0, driver.MIN_MEMORY - expected))
        self.assertEqual(result, "memory" if expected < driver.MIN_MEMORY else None)
        self.assertEqual(self.socket.call_count, 0 if result else 4)
        self.assertNotIn("worker", str(facts))

    def test_unlimited_worker_cannot_borrow_its_parents_used_memory(self):
        (self.worker / "memory.max").write_text("max")
        (self.worker.parent / "memory.max").write_text(str(10 * driver.GIB))
        (self.worker.parent / "memory.current").write_text(str(4 * driver.GIB))
        self.budget(6 * driver.GIB)

    def test_worker_limit_takes_precedence_over_larger_ancestor_headroom(self):
        for group, used in ((self.cgroup, 6), (self.worker.parent, 8), (self.worker, 12)):
            (group / "memory.max").write_text(str(16 * driver.GIB))
            (group / "memory.current").write_text(str(used * driver.GIB))
        self.budget(4 * driver.GIB)

    def test_namespace_root_at_minimum_with_colons_in_membership(self):
        self.membership.write_text("0::/batch/worker:2\n")
        (self.worker.parent / "worker:2").mkdir()
        (self.cgroup / "memory.max").write_text(str(driver.MIN_MEMORY + 123))
        (self.cgroup / "memory.current").write_text("123")
        self.budget(driver.MIN_MEMORY)

    def test_unlimited_namespace_retains_host_shortfall(self):
        self.membership.write_text("0::/\n")
        (self.home / "proc/meminfo").write_text("MemAvailable: 1 kB\n")
        (self.cgroup / "memory.max").write_text("max")
        self.budget(1024)

    def test_move_during_capacity_probe_is_inconclusive(self):
        original = Path.read_text

        def move(path):
            result = original(path)
            if path == self.membership:
                self.membership.write_text("0::/batch\n")
            return result

        with patch.object(Path, "read_text", move), self.assertRaisesRegex(ValueError, "changed"):
            driver.check_capacity(self.env, {})
        self.socket.assert_not_called()

    def test_legacy_memory_controller_in_a_hybrid_membership(self):
        self.membership.write_text("6:memory:/job\n0::/batch/worker\n")
        group = self.cgroup / "memory/job"
        group.mkdir(parents=True)
        for directory in (group.parent, group):
            (directory / "memory.limit_in_bytes").write_text(str(driver.MIN_MEMORY))
            (directory / "memory.usage_in_bytes").write_text("1")
        self.budget(driver.MIN_MEMORY - 1)

    def test_missing_ambiguous_or_indirect_membership_is_inconclusive(self):
        (self.cgroup / "other").symlink_to(self.worker)
        for membership in ("0::/other", "0::/missing", "0::/../outside", "0::relative",
                           "0::/\n0::/batch/worker", "invalid", "0::/batch/worker (deleted)"):
            with self.subTest(membership=membership), self.assertRaises((ValueError, OSError)):
                self.membership.write_text(membership)
                driver.check_capacity(self.env, {})
        self.socket.assert_not_called()

    def test_missing_or_malformed_usage_cannot_inflate_memory(self):
        (self.worker / "memory.max").write_text(str(driver.MIN_MEMORY))
        for value in (None, "-1", "unknown", "1_2"):
            with self.subTest(value=value), self.assertRaises((ValueError, OSError)):
                if value is not None:
                    (self.worker / "memory.current").write_text(value)
                driver.check_capacity(self.env, {})
        self.socket.assert_not_called()

    def test_incomplete_controller_blocks_preflight_without_disclosing_paths(self):
        (self.worker / "memory.current").write_text("123")
        args = SimpleNamespace(candidate=REV, binary_sha256=CID, build_receipt=None)
        env = dict(self.env, LC_ALL="C", TZ="UTC")
        for probe in ("check_runtime", "check_pg_clients", "check_git_clients", "check_sources", "check_engine"):
            self.enterContext(patch.object(driver, probe, return_value=None))
        result = driver.preflight(args, env)
        self.assertEqual(result["blockers"], ["capacity_probe"])
        self.assertNotIn("worker", str(result))
        self.assertNotIn("available_memory", result["facts"])
        self.socket.assert_not_called()

    def test_usage_above_current_limit_leaves_no_headroom(self):
        (self.worker / "memory.max").write_text("100")
        (self.worker / "memory.current").write_text("101")
        self.budget(0)


class Preflight(unittest.TestCase):
    def setUp(self):
        self.probe = self.enterContext(patch.object(driver, "probe"))

    def test_database_launchers_come_from_the_child_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = dict(PATH=str(root))
            for name in driver.PG_TOOLS:
                path = root / name
                path.write_bytes(name.encode())
                path.chmod(0o700)
            with patch.object(driver, "pg_client", return_value="17.3"):
                baseline = driver.pg_clients(env)
                for tool in driver.PG_TOOLS:
                    self.assertEqual(baseline[tool], dict(version="17.3", sha256=driver.digest(root/tool)))
                (root/"psql").write_bytes(b"changed")
                self.assertNotEqual(driver.pg_clients(env), baseline)
                (root/"pg_dump").chmod(0o600)
                with self.assertRaises(ValueError):
                    driver.pg_clients(env)

    def test_database_launcher_replaced_while_reading_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "postgres"
            path.write_bytes(b"before")
            path.chmod(0o700)

            def replace(env, name):
                path.write_bytes(b"after")
                return "17.3"

            with patch.object(driver, "pg_client", side_effect=replace), self.assertRaisesRegex(ValueError, "changed"):
                driver.pg_clients(dict(PATH=str(path.parent)))

    def test_transport_versions_and_binary_digests_are_independent(self):
        tools = git_tools()
        with patch.object(driver.transport, "installed", side_effect=tools.get):
            self.assertEqual(driver.git_clients(os.environ), tools)
        for tool in tools:
            for fault in (None, dict(version=None), dict(version="2.40", sha256="x"*64),
                          dict(tools[tool], path="private")):
                with self.subTest(tool=tool), patch.object(driver.transport, "installed",
                                                          side_effect=(tools | {tool: fault}).get):
                    with self.assertRaises(ValueError):
                        driver.git_clients(os.environ)

    def test_transport_requires_the_launch_search_path(self):
        with patch.object(driver.transport, "installed") as installed:
            with self.assertRaises(ValueError):
                driver.git_clients({"PATH": "/elsewhere"})
            installed.assert_not_called()

    def test_mixed_or_unparseable_client_versions(self):
        for name, version in (("ssh-keygen", "9.2p2"), ("ssh", "9.2"), ("git", "2.40 build info"),
                              ("git", 2.4), ("ssh-keygen", None)):
            tools = git_tools()
            tools[name]["version"] = version
            with self.subTest(tool=name), self.assertRaises(ValueError):
                driver.verify_git_clients(tools, "2.40")

    def test_engine_platform_version_and_total_memory_are_distinct_from_local_client(self):
        for arch in ("amd64", "x86_64"):
            facts = {}
            self.probe.side_effect = [lab.DIGEST, engine_reply(arch=arch, version="27.3.1-0ubuntu1~22.04.1")]
            with patch.object(Path, "is_socket", return_value=True), patch.object(
                    driver.shutil, "disk_usage", return_value=SimpleNamespace(free=driver.MIN_DISK)) as disk:
                self.assertIsNone(driver.check_engine({}, facts))
            self.assertEqual(facts["docker_engine"], dict(ENGINE, arch=arch, version="27.3.1-0ubuntu1~22.04.1"))
            self.assertEqual(self.probe.call_args.args[:4], ({}, "docker", "info", "--format"))
            query = self.probe.call_args.args[-1]
            for field in ("DockerRootDir", "OSType", "Architecture", "ServerVersion", "MemTotal"):
                self.assertIn("{{json ." + field + "}}", query)
            disk.assert_called_once_with("/private-storage")
            self.assertNotIn("private-storage", str(facts))

    def test_daemon_with_too_little_memory_blocks_even_on_a_large_worker(self):
        facts = dict(available_memory=driver.MIN_MEMORY * 2)
        self.probe.side_effect = [lab.DIGEST, engine_reply(memory_bytes=driver.MIN_MEMORY - 1)]
        with patch.object(Path, "is_socket", return_value=True), patch.object(
                driver.shutil, "disk_usage", side_effect=AssertionError):
            self.assertEqual(driver.check_engine({}, facts), "docker_memory")
        self.assertEqual(facts["docker_engine"]["memory_bytes"], driver.MIN_MEMORY - 1)
        self.assertNotIn("free_docker", facts)

    def test_unusable_engine_metadata_never_attests_capacity(self):
        bad = [engine_reply(**changes) for changes in (
            dict(arch="arm64"), dict(os="windows"), dict(version="server 27.3.1"),
            dict(memory_bytes=True), dict(memory_bytes=float(driver.MIN_MEMORY)),
            dict(memory_bytes=str(driver.MIN_MEMORY)), dict(unexpected="private"))]
        bad.extend(["not JSON", '{"root":"/private-storage"}', '{"root":"a","root":"b","engine":{}}'])
        for reply in bad:
            self.probe.side_effect = [lab.DIGEST, reply]
            facts = {}
            with self.subTest(reply=reply), patch.object(Path, "is_socket", return_value=True), patch.object(
                    driver.shutil, "disk_usage", side_effect=AssertionError):
                self.assertEqual(driver.check_engine({}, facts), "docker_info_probe")
            self.assertEqual(facts, dict(image_id=lab.DIGEST))

    def test_private_docker_root_does_not_hide_verified_image(self):
        facts = {}
        self.probe.side_effect = [lab.DIGEST, engine_reply()]
        with patch.object(Path, "is_socket", return_value=True), patch.object(
                driver.shutil, "disk_usage", side_effect=PermissionError("private-storage")):
            self.assertEqual(driver.check_engine({}, facts), "docker_storage_permission")
        self.assertEqual(facts["image_id"], lab.DIGEST)
        self.assertNotIn("free_docker", facts)
        self.assertNotIn("private-storage", str(facts))

    def test_missing_storage_and_engine_failure_never_attest_space(self):
        with patch.object(Path, "is_socket", return_value=True):
            self.probe.side_effect = [lab.DIGEST, engine_reply("/missing")]
            with patch.object(driver.shutil, "disk_usage", side_effect=FileNotFoundError):
                self.assertEqual(driver.check_engine({}, {}), "docker_storage_unavailable")
            facts = {}
            self.probe.side_effect = subprocess.CalledProcessError(1, ["docker"])
            self.assertEqual(driver.check_engine({}, facts), "docker_image_probe")
            self.assertNotIn("image_id", facts)

    def check_inspect_failure(self, error, blocker):
        self.probe.reset_mock()
        self.probe.side_effect = error
        facts = {}
        with patch.object(Path, "is_socket", return_value=True):
            self.assertEqual(driver.check_engine({}, facts), blocker)
        self.probe.assert_called_once_with({}, "docker", "image", "inspect", "--format", "{{.Id}}", lab.IMAGE)
        self.assertEqual(facts, {})

    def test_local_inspect_distinguishes_a_missing_pinned_image(self):
        message = f"Error response from daemon: No such image: {lab.IMAGE}"
        for newline in ("", "\n"):
            error = subprocess.CalledProcessError(1, ["docker"], output=newline, stderr=message + newline)
            self.check_inspect_failure(error, "docker_image_missing")

    def test_inspect_timeout_never_attests_an_image(self):
        error = subprocess.TimeoutExpired(["docker"], 30, output=b"private", stderr=b"private")
        self.check_inspect_failure(error, "docker_image_timeout")

    def test_ambiguous_inspect_failure_does_not_report_a_missing_image(self):
        message = f"Error response from daemon: No such image: {lab.IMAGE}\n"
        for code, output, stderr in ((2, "", message), (1, lab.DIGEST, message),
                                     (1, "", message.replace(lab.IMAGE, "other")),
                                     (1, "", message + "private diagnostic"), (1, "", "permission denied")):
            with self.subTest(code=code, output=output, stderr=stderr):
                error = subprocess.CalledProcessError(code, ["docker"], output=output, stderr=stderr)
                self.check_inspect_failure(error, "docker_image_probe")

    def test_patch_versions_and_compatible_dump(self):
        clients = dict(postgres="17.12", pg_dump="18.1", initdb="17.2", psql="16.4", pg_isready="17.9")
        self.assertEqual(driver.postgres_version(clients), 170012)
        self.assertEqual(driver.postgres_version(dict(clients, postgres="17.0")), 170000)

    def test_incompatible_or_ambiguous_versions(self):
        clients = dict(postgres="17.12", initdb="17.12", pg_dump="17.12", pg_isready="17.12", psql="17.12")
        for change in (dict(pg_dump="16.12"), dict(initdb="16.12"), dict(initdb="18.0"),
                       dict(postgres="17.12.1"), dict(postgres="17.012"), dict(pg_dump="17.12beta"),
                       dict(psql="17."), dict(pg_isready="17")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                driver.postgres_version(dict(clients, **change))

    def test_wrong_binary_or_unreleased_build(self):
        for changed in ("psql (PostgreSQL) 17.1", "postgres (PostgreSQL) 17.1rc1", "wrapper 1.0"):
            self.probe.return_value = changed
            with self.assertRaises(ValueError):
                driver.pg_client({}, "postgres")
        self.probe.return_value = "postgres (PostgreSQL) 17.12 (Debian 17.12-1.pgdg13+1)"
        self.assertEqual(driver.pg_client({}, "postgres"), "17.12")

    def test_gem_probe_failure_does_not_leak_client_output(self):
        self.probe.side_effect = ["client 1.2"] * 3 + [
            f"{tool} (PostgreSQL) 17.12" for tool in driver.PG_TOOLS] + [
            subprocess.CalledProcessError(1, ["ruby"], stderr=b"private-client-path")]
        facts = {}
        with patch.object(driver.shutil, "which", return_value="/tool"), patch.object(
                driver.platform, "machine", return_value="x86_64"), patch.object(
                os, "geteuid", return_value=1000), patch.object(driver.sys, "platform", "linux"), patch.object(
                driver.sys, "version_info", (3, 12)):
            self.assertEqual(driver.check_runtime({"PATH": "/bin"}, facts), "ruby_json_schemer_probe")
        self.assertNotIn("json_schemer", facts["clients"])
        self.assertNotIn("private-client-path", str(facts))

    def test_separate_shortfalls_are_visible_without_opening_ports(self):
        facts = {}
        with patch.object(driver, "memory_headroom", return_value=1024), patch.object(driver.shutil, "disk_usage",
                return_value=SimpleNamespace(free=12)), patch.object(
                driver.socket, "socket", side_effect=AssertionError):
            self.assertEqual(driver.check_capacity({"TMPDIR": "/tmp"}, facts), "memory")
        self.assertEqual(facts["memory_shortfall"], driver.MIN_MEMORY - 1024)
        self.assertEqual(facts["scratch_shortfall"], driver.MIN_DISK - 12)

    def test_digest_mismatch_and_low_docker_space(self):
        with patch.object(Path, "is_socket", return_value=True):
            self.probe.return_value = "sha256:" + CID
            self.assertEqual(driver.check_engine({}, {}), "ce_image")
            self.probe.side_effect = [lab.DIGEST, engine_reply("/isolated-storage")]
            with patch.object(driver.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
                self.assertEqual(driver.check_engine({}, {}), "docker_space")
        for call in self.probe.call_args_list:
            self.assertIn(call.args[2], ("image", "info"))

    def test_clean_pin_and_binary_required_before_schema_access(self):
        args = SimpleNamespace(candidate=REV, binary_sha256=CID, binary=Path("/fixture"))
        with patch.object(os, "access", return_value=True), patch.object(driver, "digest", return_value="0" * 64):
            self.probe.side_effect = [REV, "local edits", "f" * 40, REV, ""]
            self.assertEqual(driver.check_sources(args, {}, {}), "candidate_revision")
            self.assertEqual(driver.check_sources(args, {}, {}), "candidate_revision")
            self.assertEqual(driver.check_sources(args, {}, {}), "candidate_binary")

    def test_ce_submodule_pin_and_missing_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = SimpleNamespace(candidate=REV, binary_sha256=CID, binary=root / "binary", ce_source=root / "ce")
            migration = root / "migrations/example.sql"
            validator = root / "tools/ce/api/schemas.rb"
            schema_dir = args.ce_source / "spec/fixtures/api/schemas/public_api/v4"
            for file in (migration, validator):
                file.parent.mkdir(parents=True)
                file.touch()
            with (patch.object(driver, "ROOT", root), patch.object(os, "access", return_value=True),
                  patch.object(driver, "digest", return_value=CID),
                  patch.object(driver, "sqlx_digest", return_value="e"*64)):
                sequence = [REV, "", "blob\tmigrations/example.sql", REV, lab.PIN, ""]
                self.probe.side_effect = sequence
                self.assertEqual(driver.check_sources(args, {}, {}), "ce_revision_or_schemas")
                schema_dir.mkdir(parents=True)
                for name in driver.upstream.SCHEMAS.values():
                    (schema_dir / (name + ".json")).touch()
                self.probe.side_effect = sequence + [REV, "f" * 40]
                self.assertEqual(driver.check_sources(args, {}, {}), "ce_validator_revision")
                self.probe.side_effect = sequence + [REV, REV, ""]
                facts = {}
                self.assertIsNone(driver.check_sources(args, {}, facts))
                self.assertEqual(facts["migrations"], 1)


if __name__ == "__main__":
    unittest.main()
