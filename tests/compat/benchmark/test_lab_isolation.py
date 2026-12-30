"""Simulate two F03 runs and an interruption with a private, in-memory Docker double."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from unittest.mock import patch
import unittest

import lab_driver as driver
import lab_isolation as isolation
import ledger
import test_lab_driver as fixture
import compare
import lab


def receipt(root, interrupted=False):
    names = ["plan.json", "preflight.json", "journal.jsonl", "journal.jsonl.cid", "status.json"]
    if not interrupted:
        names.extend(["db_swap/results.json", "db_swap/diff.json", "db_swap/compat_report.md"])
    manifest = "".join(f"{driver.digest(root / name)}  {name}\n" for name in names)
    return ledger.digest(manifest.encode())


class Prepared(fixture.Laboratory):
    def setUp(self):
        super().setUp()
        lab.free_port.side_effect = [12003, 12004, 12005, 12006]
        lab.secrets.token_hex.side_effect = ["3"*24, "4"*24]
        clients = dict(python="3.12.0", git="2.40", docker="27.0", postgres="17.3", initdb="17.3", pg_isready="17.3",
                       pg_dump="17.1", psql="17.1", ruby="3.3", json_schemer="2.4.0")
        pg = fixture.pg_tools()
        for tool in pg:
            pg[tool]["version"] = clients[tool]
        self.pg_tools = pg
        self.pg.side_effect = lambda env: self.pg_tools
        self.git = fixture.git_tools()
        self.tools.side_effect = lambda env: self.git
        self.enterContext(patch.object(driver.platform, "machine", return_value="x86_64"))
        driver.check_runtime.side_effect = lambda env, facts: facts.update(clients=clients)
        self.sources_data = dict(migrations=3, sqlx_sha256="e"*64, migrations_tree="c"*40, validator="d"*40)
        self.sources.side_effect = lambda args, env, facts: facts.update(self.sources_data)
        self.capacity = dict(available_memory=driver.MIN_MEMORY, free_scratch=driver.MIN_DISK,
                             memory_shortfall=0, scratch_shortfall=0)
        self.engine_data = dict(free_docker=driver.MIN_DISK, docker_shortfall=0, image_id=lab.DIGEST,
                                docker_engine=fixture.ENGINE.copy())
        driver.check_capacity.side_effect = lambda env, facts: facts.update(self.capacity)
        driver.check_engine.side_effect = lambda env, facts: facts.update(self.engine_data)

    def pin(self):
        self.args.append("--pin")
        code, report = self.cli("preflight")
        self.args.pop()
        self.assertEqual(code, 0)
        self.assertFalse(self.out.exists())
        self.docker.assert_not_called()
        self.popen.assert_not_called()
        self.assertEqual(report["launch"]["timeout"], 3600)
        digest = report["launch"]["sha256"]
        facts = report["facts"]
        for key in ("free_scratch", "free_docker", "available_memory"):
            del facts[key]
        expected = dict(kind="lab_launch", version=1, plan=driver.plan(100), facts=facts, timeout=3600)
        self.assertEqual(digest, ledger.digest(ledger.encode(expected)))
        return digest


class LaunchTests(Prepared):
    def blocked(self, label, directory):
        with patch.object(driver, "supervise", side_effect=AssertionError):
            code, status = self.cli(out=directory)
        self.assertEqual(code, 2)
        self.assertEqual(status["container"], "not_requested")
        self.assertEqual(status["blockers"], [label])
        self.assertEqual({f.name for f in directory.iterdir()}, {"plan.json", "preflight.json", "status.json"})
        report = ledger.decode((directory / "preflight.json").read_bytes())
        self.assertNotIn("launch", report)
        self.assertEqual(report["blockers"], status["blockers"])
        self.assertEqual(ledger.decode((directory / "status.json").read_bytes()), status)
        self.docker.assert_not_called()
        self.popen.assert_not_called()

    def test_setup_failure_produces_no_pin_or_output(self):
        self.args.append("--pin")
        with (patch.object(driver, "check_capacity", return_value="scratch_space"),
              patch.object(driver, "check_engine", return_value="docker_image_probe")):
            code, result = self.cli("preflight")
        self.assertEqual(code, 2)
        self.assertEqual(result["blockers"], ["scratch_space", "docker_image_probe"])
        self.assertNotIn("launch", result)
        self.assertFalse(self.out.exists())
        self.docker.assert_not_called()

    def test_pin_never_overrides_new_capacity_or_engine_failures(self):
        self.args.extend(["--expect-launch", self.pin()])
        for failure in ("scratch_space", "docker_space", "memory", "docker_image_probe",
                        "docker_image_missing", "docker_image_timeout"):
            probe = "check_engine" if failure.startswith("docker") else "check_capacity"
            with patch.object(driver, probe, return_value=failure):
                self.blocked(failure, self.root / failure)

    def test_missing_or_unusable_measurements_cannot_be_normalized_away(self):
        self.args.extend(["--expect-launch", self.pin()])
        for key in ("free_scratch", "free_docker", "available_memory"):
            measurements = self.engine_data if key == "free_docker" else self.capacity
            prior = measurements.pop(key)
            self.blocked("launch_unverified", self.root / (key + "-absent"))
            measurements[key] = prior - 1
            self.blocked("launch_unverified", self.root / key)
            measurements[key] = prior

    def test_plan_and_timeout_are_bound_before_provisioning(self):
        self.args.extend(["--expect-launch", self.pin()])
        for field in ("--timeout", "--samples"):
            self.args.extend([field, "4"])
            self.blocked("launch_changed", self.root / field)
            del self.args[-2:]
        plan = driver.plan(100)
        plan["stages"].reverse()
        with patch.object(driver, "plan", return_value=plan):
            self.blocked("launch_changed", self.root / "stages")

    def test_replaced_clients_and_validator_cannot_use_an_old_pin(self):
        self.args.extend(["--expect-launch", self.pin()])
        with patch.dict(self.git["ssh"], sha256="d"*64):
            self.blocked("launch_changed", self.root / "git_clients")
        with patch.dict(self.pg_tools["psql"], sha256="d"*64):
            self.blocked("launch_changed", self.root / "pg_clients")
        self.sources_data["validator"] = "e"*40
        self.blocked("launch_changed", self.root / "validator")

    def test_changed_candidate_or_binary_cannot_reuse_the_same_pin(self):
        self.args.extend(["--expect-launch", self.pin()])
        for field in ("--candidate", "--binary-sha256"):
            index = self.args.index(field) + 1
            previous = self.args[index]
            self.args[index] = "3"*len(previous)
            self.blocked("launch_changed", self.root / field)
            self.args[index] = previous

    def test_same_client_and_image_do_not_cover_a_different_engine(self):
        self.args.extend(["--expect-launch", self.pin()])
        engine = self.engine_data["docker_engine"]
        for key, value in (("version", "27.3.2"), ("memory_bytes", driver.MIN_MEMORY + 1)):
            with patch.dict(engine, {key: value}):
                self.blocked("launch_changed", self.root / key)
        with patch.dict(engine, memory_bytes=driver.MIN_MEMORY - 1):
            self.blocked("launch_unverified", self.root / "insufficient")

    def test_dropping_the_build_receipt_changes_the_launch(self):
        self.args.extend(["--build-receipt", "9"*64])
        self.args[self.args.index("--binary")+1] = str(self.root / "forge-server")
        with patch.object(driver.lab_build, "verify", return_value=fixture.CID):
            digest = self.pin()
        del self.args[-2:]
        self.args.extend(["--expect-launch", digest])
        self.blocked("launch_changed", self.out)

    def test_invalid_expected_digest_rejected_before_probes(self):
        self.args.extend(["--expect-launch", "XYZ"])
        with patch.object(driver, "preflight", side_effect=AssertionError):
            self.assertEqual(self.cli(), (2, {"blockers": ["invalid_inputs_or_io"]}))
        self.assertFalse(self.out.exists())


class Captures(Prepared):
    pinned = False

    def setUp(self):
        super().setUp()
        self.roots = [self.out, self.root / "other", self.root / "interrupted"]
        self.args_cli = ["--candidate", fixture.REV, "--binary-sha256", fixture.CID]
        if self.pinned:
            self.digest = self.pin()
            self.args.extend(["--expect-launch", self.digest])
            self.args_cli.extend(["--expect-launch", self.digest])
        self.hashes = []
        for i, (role, directory) in enumerate(zip(("first", "second", "interrupted"), self.roots)):
            if i:
                self.lab = lab.Lab()
            self.interrupt = role == "interrupted"
            self.capacity["free_scratch"] += i
            self.capacity["available_memory"] += 2*i
            self.engine_data["free_docker"] += 3*i
            with (patch.object(fixture, "CID", "bcd"[i]*64),
                  patch.object(driver, "supervise", side_effect=self.provision)):
                code, status = self.cli(out=directory)
            self.assertEqual(code, (0, 1, 143)[i], status)
            self.args_cli.extend(["--"+role, str(directory), receipt(directory, self.interrupt)])
            self.hashes.append(len(self.args_cli)-1)

    def provision(self, command, env, timeout):
        try:
            outcome = self.child(command, env, timeout)
        except lab.Terminated:
            self.assertTrue(self.interrupt)
            return driver.Supervision(143, "SIGTERM", True)
        root = Path(env["SWAP_LAB_JOURNAL"]).parent
        if root == self.out:
            return outcome
        out = root / "db_swap"
        raw = json.loads((out / "results.json").read_text())
        for origin, marker in (("ce", "3"), ("rust", "4")):
            raw["runs"][origin]["runtime"]["postgres"]["cluster_sha256"] = marker*64
        raw["runs"]["rust"]["runtime"]["repository_host_key_sha256"] = "6"*64
        raw["runs"]["B"] = dict(phase="replay", started=False, errors=["startup failed"])
        (out / "results.json").write_bytes(ledger.encode(raw))
        self.assertFalse(compare.report(raw, out)["passed"])
        return driver.Supervision(1)

    def audit(self, code=2):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(isolation.main(self.args_cli), code)
        result = json.loads(output.getvalue())
        if code:
            self.assertEqual(result, dict(kind="lab_isolation", error="inconclusive_evidence"))
        return result

    def alter(self, index, name, mutate):
        root = self.roots[index]
        path = root / name
        raw = path.read_bytes()
        original = self.args_cli[self.hashes[index]]
        try:
            if name.endswith(".jsonl"):
                rows = [ledger.decode(row) for row in raw.splitlines()]
                mutate(rows)
                path.write_bytes(b"".join(map(ledger.encode, rows)))
            else:
                value = ledger.decode(raw)
                mutate(value)
                path.write_bytes(ledger.encode(value))
            self.args_cli[self.hashes[index]] = receipt(root, index == 2)
            self.audit()
        finally:
            path.write_bytes(raw)
            self.args_cli[self.hashes[index]] = original


class PinnedIsolation(Captures):
    pinned = True

    def test_one_preflight_covers_two_fresh_runs_and_interruption(self):
        report = self.audit(0)
        self.assertEqual(report["launch_sha256"], self.digest)
        self.assertEqual(report["behavioral_passes"], 0)
        self.assertEqual([run["exit"] for run in report["completed"]], [0, 1])
        self.assertEqual(report["interrupted"]["exit"], 143)
        index = self.args_cli.index("--expect-launch")
        self.args_cli[index+1] = "2"*64
        self.audit()
        del self.args_cli[index:index+2]
        self.audit()

    def test_timeout_and_launch_are_checked_in_each_capture(self):
        for i in range(3):
            self.alter(i, "preflight.json", lambda row: row.pop("launch"))
            self.alter(i, "preflight.json", lambda row: row["launch"].update(timeout=12))
            self.alter(i, "preflight.json", lambda row: row["launch"].update(sha256="9"*64))

    def test_same_client_substitution_in_every_capture_cannot_bypass_initial_pin(self):
        for i, root in enumerate(self.roots):
            path = root / "preflight.json"
            record = ledger.decode(path.read_bytes())
            record["facts"]["git_clients"]["ssh"]["sha256"] = "f"*64
            path.write_bytes(ledger.encode(record))
            self.args_cli[self.hashes[i]] = receipt(root, i == 2)
        self.audit()


class Isolation(Captures):
    def test_engine_evidence_required_for_each_completed_and_interrupted_run(self):
        for i in range(3):
            self.alter(i, "preflight.json", lambda r: r["facts"].pop("docker_engine"))
            self.alter(i, "preflight.json", lambda r: r["facts"]["docker_engine"].update(version="27.3.2"))
            self.alter(i, "preflight.json", lambda r: r["facts"]["docker_engine"].update(os="windows"))

    def test_focused_plan_cannot_replace_full_even_when_no_cases_are_omitted(self):
        focused = driver.focus_plan(100, ["perf.success"])
        self.assertEqual(focused["omitted"], [])

        def replace(plan):
            plan.clear()
            plan.update(focused)

        self.alter(0, "plan.json", replace)

    def test_receipts_survive_subsequent_runs_and_preserve_b_and_c(self):
        before = list(self.docker.call_args_list)
        result = self.audit(0)
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(result["interrupted"], dict(exit=143, container="stopped_before_ready"))
        self.assertEqual([r["exit"] for r in result["completed"]], [0, 1])
        self.assertEqual(result["completed"][1]["legs"]["B"]["startup"], "startup failed")
        self.assertEqual(result["completed"][1]["legs"]["C"]["startup"], "started")
        self.assertEqual(before, self.docker.call_args_list)
        self.assertEqual([c.args[-1] for c in before if c.args[0] == "stop"], [c*64 for c in "bcd"])
        self.assertNotIn("b"*64, json.dumps(result))
        self.popen.assert_not_called()

    def test_healthy_worker_ages_vary_without_changing_the_runtime_configuration(self):
        before = self.audit(0)
        root = self.roots[1]
        path = root / "db_swap/results.json"
        raw = ledger.decode(path.read_bytes())
        workers = raw["runs"]["rust"]["runtime"]["workers"]
        workers.update(sample_age=5, lease_age=30)
        workers["heartbeats"]["mail"] = 60
        path.write_bytes(ledger.encode(raw))
        self.audit()
        self.args_cli[self.hashes[1]] = receipt(root)
        result = self.audit(0)
        self.assertEqual(result["runtime_sha256"], before["runtime_sha256"])
        self.assertEqual(result["worker_samples_sha256"],
                         [before["worker_samples_sha256"][0], ledger.digest(ledger.encode(workers))])
        self.assertNotEqual(result["worker_samples_sha256"], before["worker_samples_sha256"])
        self.assertEqual(result["interrupted"], before["interrupted"])

    def test_each_worker_sample_and_enabled_queues_still_matter(self):
        for index in (0, 1):
            for edit in (dict(sample_age=6), dict(lease_age=31), dict(sample_age=False)):
                self.alter(index, "db_swap/results.json",
                           lambda raw: raw["runs"]["rust"]["runtime"]["workers"].update(edit))
            for edit in (dict(mail=61), dict(mail=True), dict(mail=None), dict(registry_cleanup=None)):
                self.alter(index, "db_swap/results.json",
                           lambda raw: raw["runs"]["rust"]["runtime"]["workers"]["heartbeats"].update(edit))
            self.alter(index, "db_swap/results.json",
                       lambda raw: raw["runs"]["ce"]["runtime"]["workers"].update(concurrency=5))

    def test_rehashed_workload_must_still_be_idle_with_matching_transfer_capacity(self):
        for index in (0, 1):
            for edit in (dict(depth=1), dict(active_transfers=1), dict(transfer_limit=7)):
                self.alter(index, "db_swap/results.json",
                           lambda raw: raw["runs"]["rust"]["runtime"]["workers"]["workload"].update(edit))

    def test_rehashed_sidekiq_assignment_change_at_equal_totals_fails_review(self):
        self.audit(0)
        for queues in (["default", "private-other"], ["mailers", "default"]):
            process = dict(hostname="different-host", pid=42, concurrency=4, busy=0, queues=queues)
            changed = driver.runtime_probe.sidekiq(dict(processes=[process]))
            self.alter(1, "db_swap/results.json", lambda raw: raw["runs"]["ce"]["runtime"].update(workers=changed))

    def test_both_runs_missing_queue_assignments_cannot_confirm_repeatability(self):
        for i, directory in enumerate(self.roots[:2]):
            path = directory / "db_swap/results.json"
            record = ledger.decode(path.read_bytes())
            record["runs"]["ce"]["runtime"]["workers"] = dict(processes=1, concurrency=4, queues=2)
            path.write_bytes(ledger.encode(record))
            self.args_cli[self.hashes[i]] = receipt(directory)
        self.audit()

    def test_optional_build_pin_binds_all_three_preflights(self):
        self.args_cli.extend(["--build-receipt", "8"*64])
        self.audit()
        for index, root in enumerate(self.roots):
            path = root/"preflight.json"
            metadata = ledger.decode(path.read_bytes())
            metadata["facts"]["build_receipt"] = "8"*64
            path.write_bytes(ledger.encode(metadata))
            self.args_cli[self.hashes[index]] = receipt(root, index == 2)
        self.audit(0)
        for index in range(3):
            self.alter(index, "preflight.json", lambda row: row["facts"].update(build_receipt="9"*64))
        del self.args_cli[-2:]
        self.audit()

    def test_cluster_or_repository_reuse_cannot_hide_behind_new_container_ids(self):
        for origin in ("ce", "rust"):
            for previous in ("1", "2"):
                def reuse(raw):
                    raw["runs"][origin]["runtime"]["postgres"]["cluster_sha256"] = previous*64
                self.alter(1, "db_swap/results.json", reuse)
        for digest in ("5"*64, "0"*64, "A"*64, True, None):
            self.alter(1, "db_swap/results.json",
                       lambda raw: raw["runs"]["rust"]["runtime"].update(repository_host_key_sha256=digest))

    def test_rehashed_identical_missing_extension_is_still_inconclusive(self):
        for i, directory in enumerate(self.roots[:2]):
            path = directory / "db_swap/results.json"
            record = ledger.decode(path.read_bytes())
            del record["runs"]["ce"]["runtime"]["postgres"]["extensions"]["pg_trgm"]
            path.write_bytes(ledger.encode(record))
            self.args_cli[self.hashes[i]] = receipt(directory)
        self.audit()

    def test_three_distinct_outputs_required(self):
        self.args_cli[self.hashes[1]-1:self.hashes[1]+1] = self.args_cli[self.hashes[0]-1:self.hashes[0]+1]
        self.audit()

    def test_unrelated_label_port_or_creator_cannot_be_reused(self):
        root = self.roots[2]
        for field, value in (("label", "2"*24), ("ssh", 12001), ("cid", "b"*64)):
            def rewrite(rows):
                for row in rows:
                    if field in row:
                        row[field] = value
            if field == "cid":
                (root / "journal.jsonl.cid").write_text(value)
            with self.subTest(field=field):
                self.alter(2, "journal.jsonl", rewrite)

    def test_changed_files_require_the_original_receipt(self):
        (self.out / "plan.json").write_bytes((self.out / "plan.json").read_bytes()+b" ")
        self.audit()

    def change_during_review(self, change):
        preflight = isolation.preflight

        def intervene(args, raw):
            facts = preflight(args, raw)
            if "db_swap/results.json" not in raw:
                change()
            return facts

        with patch.object(isolation, "preflight", side_effect=intervene):
            self.audit()

    def test_first_workload_must_still_match_its_receipt_after_review(self):
        path = self.out / "db_swap/results.json"
        original = path.read_bytes()
        self.change_during_review(lambda: path.write_bytes(original + b" "))
        self.assertNotEqual(receipt(self.out), self.args_cli[self.hashes[0]])
        path.write_bytes(original)
        self.audit(0)

    def test_replacing_second_creator_during_review_invalidates_identical_bytes(self):
        path = self.roots[1] / "journal.jsonl.cid"
        replacement = self.root / "replacement"
        replacement.write_bytes(path.read_bytes())
        self.change_during_review(lambda: replacement.replace(path))
        self.assertEqual(receipt(self.roots[1]), self.args_cli[self.hashes[1]])
        self.assertFalse(replacement.exists())

    def test_interrupted_workload_directory_must_stay_empty_through_review(self):
        unexpected = self.roots[2] / "db_swap/results.json"
        self.change_during_review(lambda: unexpected.write_text("{}"))
        self.assertTrue(unexpected.is_file())

    def test_unrelated_reports_or_mixed_revisions_cannot_be_rehashed_into_the_set(self):
        self.alter(1, "db_swap/results.json", lambda row: row.update(origin_label="2"*24))
        self.alter(0, "plan.json", lambda row: row.update(samples=4))
        for change in (dict(gitcrab="e"*40), dict(migrations_tree="e"*40), dict(validator="e"*40),
                       dict(binary_sha256="1"*64), dict(image_id="sha256:"+"e"*64)):
            self.alter(2, "preflight.json", lambda row: row["facts"].update(change))

    def test_matching_client_edits_cannot_substitute_for_the_runtime(self):
        for i, directory in enumerate(self.roots):
            path = directory / "preflight.json"
            record = ledger.decode(path.read_bytes())
            record["facts"]["clients"]["postgres"] = "17.4"
            path.write_bytes(ledger.encode(record))
            self.args_cli[self.hashes[i]] = receipt(directory, i == 2)
        self.audit()

    def test_each_launch_requires_the_same_database_tools(self):
        for i in range(3):
            self.alter(i, "preflight.json", lambda r: r["facts"].pop("pg_clients"))
            self.alter(i, "preflight.json", lambda r: r["facts"]["pg_clients"].pop("psql"))
            self.alter(i, "preflight.json", lambda r: r["facts"]["pg_clients"]["initdb"].update(sha256="8"*64))

    def test_identically_rehashed_database_tools_must_match_runtime_versions(self):
        for i, directory in enumerate(self.roots):
            path = directory / "preflight.json"
            record = ledger.decode(path.read_bytes())
            record["facts"]["pg_clients"]["pg_dump"]["version"] = "17.2"
            path.write_bytes(ledger.encode(record))
            self.args_cli[self.hashes[i]] = receipt(directory, i == 2)
        self.audit()

    def test_git_clients_are_required_in_every_launch(self):
        for i in range(3):
            self.alter(i, "preflight.json", lambda r: r["facts"].pop("git_clients"))
            self.alter(i, "preflight.json", lambda r: r["facts"]["git_clients"]["ssh"].update(sha256="8"*64))

    def test_identically_altered_transport_must_agree_with_runtime_git_version(self):
        for i, directory in enumerate(self.roots):
            path = directory / "preflight.json"
            record = ledger.decode(path.read_bytes())
            record["facts"]["git_clients"]["git"]["version"] = "2.41"
            path.write_bytes(ledger.encode(record))
            self.args_cli[self.hashes[i]] = receipt(directory, i == 2)
        self.audit()

    def test_missing_or_incompatible_dump_and_initdb_receipts(self):
        for change in (dict(pg_dump="16.5"), dict(initdb="18.1"), dict(pg_isready="17")):
            with self.subTest(change=change):
                self.alter(0, "preflight.json", lambda r: r["facts"]["clients"].update(change))

    def test_two_matching_native_histories_must_still_agree_with_sources(self):
        for i in (0, 1):
            root = self.roots[i]
            path = root / "db_swap/results.json"
            raw = ledger.decode(path.read_bytes())
            raw["runs"]["rust"]["runtime"]["postgres"]["migrations"] = 2
            path.write_bytes(ledger.encode(raw))
            compare.report(raw, path.parent)
            self.args_cli[self.hashes[i]] = receipt(root)
        self.audit()

    def test_reissued_matching_receipts_cannot_substitute_a_different_sqlx_history(self):
        for i, root in enumerate(self.roots):
            preflight = root / "preflight.json"
            metadata = ledger.decode(preflight.read_bytes())
            metadata["facts"]["sqlx_sha256"] = "0"*64
            preflight.write_bytes(ledger.encode(metadata))
            if i != 2:
                path = root / "db_swap/results.json"
                raw = ledger.decode(path.read_bytes())
                raw["runs"]["rust"]["runtime"]["postgres"]["sqlx_sha256"] = "0"*64
                path.write_bytes(ledger.encode(raw))
                compare.report(raw, path.parent)
            self.args_cli[self.hashes[i]] = receipt(root, i == 2)
        self.audit()

    def test_every_run_must_independently_meet_capacity_with_no_blockers(self):
        for name, threshold in (("free_scratch", driver.MIN_DISK), ("free_docker", driver.MIN_DISK),
                                ("available_memory", driver.MIN_MEMORY)):
            self.alter(2, "preflight.json", lambda row: row["facts"].update({name: threshold-1}))
        self.alter(1, "preflight.json", lambda row: row.update(blockers=["private-engine-error"]))

    def test_reissued_receipt_cannot_turn_an_ordinary_stop_into_an_interruption(self):
        self.alter(2, "status.json", lambda row: row.update(exit=130))
        self.alter(2, "journal.jsonl", lambda rows: rows.pop(2))
        self.alter(2, "status.json", lambda row: row.pop("shutdown"))
        event = dict(event="interrupted", cid="b"*64, signal="SIGTERM")
        self.alter(0, "journal.jsonl", lambda rows: rows.insert(-1, event))
        for change in (dict(trigger="SIGINT"), dict(terminate_requested=False),
                       dict(terminate_requested=1), dict(child_exit=-15), dict(child_exit=0)):
            self.alter(2, "status.json", lambda row: row["shutdown"].update(change))
        for change in (dict(cid="b"*64), dict(signal="SIGINT"), dict(event="ready")):
            self.alter(2, "journal.jsonl", lambda rows: rows[2].update(change))

    def test_fake_interruption_or_forced_cleanup_is_inconclusive(self):
        for change in (dict(exit=124), dict(container="stopped"), dict(blockers=["interrupted"]),
                       dict(blockers=["child_cleanup_unverified", "container_stopped_before_ready",
                                      "incomplete_evidence", "interrupted"])):
            self.alter(2, "status.json", lambda row: row.update(change))
        (self.roots[2] / "db_swap/results.json").write_text("{}")
        self.audit()

    def test_forged_complete_status_never_replaces_observations(self):
        self.alter(1, "status.json", lambda row: row.update(exit=0))
        self.alter(0, "status.json", lambda row: row.update(exit=False))
        self.alter(1, "db_swap/diff.json", lambda row: row.update(passed=True))

    def test_indirect_capture_is_rejected_without_path_output(self):
        link = self.root / "private-link"
        link.symlink_to(link)
        self.args_cli[self.hashes[0]-1] = str(link)
        self.audit()

    def test_identical_contents_cannot_hide_shared_storage(self):
        target = self.roots[1] / "plan.json"
        target.rename(target.with_suffix(".backup"))
        target.hardlink_to(self.out / "plan.json")
        self.audit()


if __name__ == "__main__":
    unittest.main()
