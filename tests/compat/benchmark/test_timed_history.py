"""Offline P02 controls with real local Git objects and no network."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import ledger
import timed_history as h
import workload_profiles as plans


C8, LARGE = plans.HISTORY
PINS = dict(source_sha="1"*40, binary_sha256="b"*64)


def example(name=C8):
    fixture, history = h.FROZEN[name]
    spec = plans.load(name)
    inventory = {key: value for key, value in spec["fixture"].items() if key != "visibility"}
    inventory.update(fixture_sha256=fixture, history_sha256=history)
    roles = dict(owner=1, reporter=2, project=11, access_level=20, private=True, jobs_enabled=False)
    stages = {}
    schedule = plans.workload(spec)
    tools = {name: dict(version="2.1.0", sha256="d"*64) for name in ("curl", "git")}
    record = dict(scope=h.scope(name), driver_sha="c"*40, driver_dirty=False, stage="finished", postgres=170012,
                  tools=tools, source_sha_declared=PINS["source_sha"], binary_sha256=PINS["binary_sha256"],
                  no_ci=True, source=inventory, before=deepcopy(inventory), after=deepcopy(inventory),
                  roles_before=roles, roles_after=deepcopy(roles), stages=stages)
    for stage, release in (("warmup", 100), ("timed", 2000)):
        lanes = []
        stages[stage] = dict(released_ns=release, lanes=lanes)
        for i, calls in enumerate(schedule[stage]):
            lane = dict(client=i, worker=300+i, ready_ns=release-1, attempts=[])
            lanes.append(lane)
            for item in calls:
                start = release + i + item["attempt"]*100
                scheduled = lane["attempts"][-1]["end_ns"] if lane["attempts"] else release
                lane["attempts"].append(dict(**item, scheduled_ns=scheduled,
                                             start_ns=start, sent_ns=start+1, end_ns=start+40,
                                             pid=1000+item["serial"], exit=0, status=200, received_bytes=12000,
                                             history_sha256=history))
    record["summary"] = h.summarize(name, stages)
    return record


class Trials(unittest.TestCase):
    def test_both_pinned_plans_and_sparse_tails(self):
        for name in plans.HISTORY:
            record = example(name)
            stats = h.verify(record, profile=name, **PINS)
            self.assertEqual(stats["timed"]["attempts"], 80)
            self.assertEqual(stats["warmup"]["attempts"], 8)
            self.assertEqual(stats["timed"]["insufficient"], ["p99"])
            self.assertEqual(stats["timed"]["latency_ns"]["p95"], 40)
            self.assertFalse(record["scope"]["capacity_verified"])
            self.assertFalse(record["scope"]["paired"])
            self.assertEqual(record["scope"]["blocked_legs"], list(ledger.LEGS))

    def test_rates_use_the_entire_barrier_window_for_each_phase(self):
        for name, clients in ((C8, 8), (LARGE, 1)):
            stats = h.verify(example(name), profile=name, **PINS)
            for phase, count in (("warmup", 8), ("timed", 80)):
                calls = count // clients
                window = 100*(calls-1) + 40 + clients-1
                result = stats[phase]
                self.assertEqual(result["window_ns"], window)
                self.assertEqual(result["successful_bytes"], count*12000)
                self.assertEqual(result["successes"], count)
                self.assertEqual(result["failures"], 0)
                self.assertEqual(result["timeouts"], 0)
                self.assertAlmostEqual(result["offered_rps"]*window/1e9, count)
                self.assertEqual(result["successful_rps"], result["offered_rps"])
                self.assertAlmostEqual(result["successful_bytes_per_s"]*window/1e9, count*12000)
                self.assertEqual(result["startup_ns"], {"p50": 1, "p95": 1, "p99": 1})
                self.assertEqual(result["collection_ns"], {"p50": 39, "p95": 39, "p99": 39})
                self.assertEqual(result["delay_ns"]["p95"], 60 if calls > 1 else 7)
                for i in range(clients):
                    self.assertEqual(result["clients"][i], dict(
                        client=i, attempts=calls, successful_bytes=calls*12000,
                        delay_ns=i+60*(calls-1), startup_ns=calls, collection_ns=39*calls,
                        idle_ns=clients-1-i))

    def test_positive_bytes_and_nonfirst_curl_start_reconcile_per_client(self):
        for field in ("received_bytes", "sent_ns"):
            for phase, index in (("warmup", 0), ("timed", 8)):
                record = example()
                lanes = record["stages"][phase]["lanes"]
                lanes[0]["attempts"][index][field] += 1
                if field == "received_bytes":
                    lanes[1]["attempts"][index][field] -= 1
                actual = h.summarize(C8, record["stages"])[phase]
                expected = record["summary"][phase]
                self.assertEqual(actual["latency_ns"], expected["latency_ns"])
                self.assertEqual(actual["window_ns"], expected["window_ns"])
                self.assertNotEqual(actual["clients"], expected["clients"])
                with self.subTest(field=field, phase=phase), self.assertRaises(ValueError):
                    h.verify(record, profile=C8, **PINS)

    def test_intended_start_is_release_then_previous_completion(self):
        for index in (0, 3):
            record = example()
            row = record["stages"]["timed"]["lanes"][5]["attempts"][index]
            row["scheduled_ns"] += 1
            self.assertLess(row["scheduled_ns"], row["start_ns"])
            with self.assertRaises(ValueError):
                h.summarize(C8, record["stages"])
        record = example()
        del record["scope"]["measurement"]
        with self.assertRaises(ValueError):
            h.verify(record, profile=C8, **PINS)

    def test_profiles_cannot_be_substituted(self):
        record = example()
        with self.assertRaises(ValueError):
            h.verify(record, profile=LARGE, **PINS)
        for name in ("issue-write-v1", "other"):
            with self.assertRaises(ValueError):
                h.scope(name)
        with patch.dict(plans.PINS, {C8: "0"*64}), self.assertRaises(ValueError):
            h.scope(C8)

    def test_wrong_role_fixture_or_access_is_rejected(self):
        for key, value in (("reporter", 1), ("owner", True), ("private", False), ("access_level", 30),
                           ("jobs_enabled", True)):
            record = example()
            for field in ("roles_before", "roles_after"):
                record[field][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                h.verify(record, profile=C8, **PINS)
        for key in ("source", "before", "after"):
            record = example()
            record[key]["branches"] -= 1
            with self.subTest(key=key), self.assertRaises(ValueError):
                h.verify(record, profile=C8, **PINS)

    def test_edited_or_unfinished_record(self):
        for key, value in (("stage", "blocked"), ("driver_dirty", True), ("no_ci", False),
                           ("postgres", 160000), ("source_sha_declared", "d"*40),
                           ("binary_sha256", "d"*64), ("tools", {})):
            record = dict(example(), **{key: value})
            with self.subTest(key=key), self.assertRaises(ValueError):
                h.verify(record, profile=C8, **PINS)
        record = example()
        record["summary"]["timed"]["latency_ns"]["p95"] += 1
        with self.assertRaises(ValueError):
            h.verify(record, profile=C8, **PINS)

    def test_an_extra_or_replaced_client_at_constant_attempt_count(self):
        for mutate in (lambda lanes: lanes.pop(), lambda lanes: lanes.append(lanes[0]),
                       lambda lanes: lanes[1].update(worker=lanes[0]["worker"]),
                       lambda lanes: lanes[1].update(client=0),
                       lambda lanes: lanes[1]["attempts"].__setitem__(1, lanes[0]["attempts"][1]),
                       lambda lanes: lanes[0]["attempts"].reverse()):
            record = example()
            mutate(record["stages"]["timed"]["lanes"])
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                h.summarize(C8, record["stages"])

    def test_dropped_warmup_and_wrong_answer_never_enter_statistics(self):
        for stage in ("warmup", "timed"):
            for key, value in (("attempt", False), ("serial", 0), ("status", 404), ("exit", 7),
                               ("received_bytes", 0), ("history_sha256", "0"*64), ("pid", 1002)):
                record = example()
                record["stages"][stage]["lanes"][0]["attempts"][0][key] = value
                with self.subTest(stage=stage, key=key), self.assertRaises(ValueError):
                    h.summarize(C8, record["stages"])

    def test_false_overlap_late_worker_and_backwards_clocks(self):
        for mutate in (
            lambda stage: stage.update(released_ns=200),
            lambda stage: stage["lanes"][0].update(ready_ns=2001),
            lambda stage: stage["lanes"][0]["attempts"][0].update(sent_ns=1999),
            lambda stage: stage["lanes"][0]["attempts"][0].update(end_ns=2008),
            lambda stage: stage["lanes"][0]["attempts"][0].update(end_ns=2101),
            lambda stage: stage["lanes"][0]["attempts"][-1].update(end_ns=301_000_000_000),
        ):
            record = example()
            mutate(record["stages"]["timed"])
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                h.summarize(C8, record["stages"])

    def test_same_size_reordered_or_duplicate_commits(self):
        ids = [f"{i:040x}" for i in range(20)]
        expected = ledger.digest(ledger.encode(ids))
        for order in (ids, ids[::-1], ids[:19], [ids[0]]*20):
            raw = ledger.encode([dict(id=value) for value in order])
            self.assertEqual(h.projection(raw) == expected, order == ids)
        for raw in (b"secret", b'{"a":1}', b'[{"id":true}]'):
            self.assertIsNone(h.projection(raw))

    def test_closed_loops_and_failed_attempt_survive(self):
        record = {}
        rendezvous = threading.Barrier(8)

        def fetch(row):
            row.update(sent_ns=time.monotonic_ns(), pid=100+row["serial"], status=200, received_bytes=15000,
                       history_sha256=h.FROZEN[C8][1], exit=7 if row["serial"] == 10 else 0)
            if row["attempt"] == 0:
                rendezvous.wait(timeout=5)

        h.collect(C8, record, fetch)
        attempts = [item for stage in record["stages"].values() for lane in stage["lanes"] for item in lane["attempts"]]
        for stage in record["stages"].values():
            for lane in stage["lanes"]:
                scheduled = stage["released_ns"]
                for row in lane["attempts"]:
                    self.assertEqual(row["scheduled_ns"], scheduled)
                    scheduled = row["end_ns"]
        self.assertEqual(sorted(row["serial"] for row in attempts), list(range(1, 89)))
        self.assertEqual([row["serial"] for row in attempts if row["exit"]], [10])
        with self.assertRaises(ValueError):
            h.summarize(C8, record["stages"])

    def test_fresh_curl_loopback_no_secret_in_arguments_or_rows(self):
        app = Mock()
        app.poll.return_value = None
        fetch = h.transport(app, 19876, 11, "private-value", Path("."))
        with patch.object(h.subprocess, "Popen") as spawn:
            child = spawn.return_value.__enter__.return_value
            child.communicate.return_value = (b"[]\n404", None)
            child.returncode = 0
            child.pid = 14
            row = {}
            fetch(row)
            command = spawn.call_args.args[0]
            self.assertEqual(command[-1], "http://127.0.0.1:19876/api/v4/projects/11/repository/commits?ref_name=main&per_page=20")
            self.assertNotIn("private-value", str(spawn.call_args))
            self.assertNotIn("private-value", str(row))
            self.assertEqual(child.communicate.call_args.args, (b"PRIVATE-TOKEN: private-value\n",))
            self.assertEqual(row["status"], 404)
            self.assertIsNone(row["history_sha256"])
            app.poll.return_value = 1
            with self.assertRaises(ValueError):
                fetch({})
            spawn.assert_called_once()
        for port, pid, token in ((22, 1, "token"), (65536, 1, "token"), (1234, True, "token"),
                                 (1234, 1, "bad\nheader")):
            with self.assertRaises(ValueError):
                h.transport(app, port, pid, token, Path("."))

    def test_active_role_and_project_checks_precede_requests(self):
        actor = dict(id=1, username=h.lab.OWNER)
        reader = dict(id=2, username=h.local.READER)
        member = dict(id=2, access_level=20)
        project = dict(id=11, visibility="private", path_with_namespace=h.lab.OWNER+"/history",
                       jobs_enabled=False, builds_access_level="disabled", default_branch="main", http_url_to_repo="local")
        for field, update in ((0, {"is_admin": True}), (1, {"id": 1}), (1, {"username": "other"}),
                              (2, {"access_level": 30}), (3, {"visibility": "public"}), (3, {"http_url_to_repo": "other"})):
            replies = deepcopy([actor, reader, member, project])
            replies[field].update(update)
            with self.subTest(field=field), patch.object(h.local, "api", side_effect=replies), self.assertRaises(ValueError):
                h.roles(None, 19876, "owner-token", "reader-token", 11, "local")

    def test_verifier_receipt_and_digest_preserve_a_failed_counterexample(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/"report.json"
            record = example()
            args = ["--profile", C8, "--source-sha", PINS["source_sha"], "--binary-sha256", PINS["binary_sha256"],
                    "--verify", str(path), "--sha256"]
            raw = ledger.encode(record)
            path.write_bytes(raw)
            with redirect_stdout(io.StringIO()) as out, patch.object(h.lab, "isolated", side_effect=AssertionError):
                self.assertEqual(h.main([*args, ledger.digest(raw)]), 0)
                self.assertFalse(ledger.decode(out.getvalue())["capacity_verified"])
            record["stages"]["timed"]["lanes"][7]["attempts"].pop()
            altered = ledger.encode(record)
            path.write_bytes(altered)
            with redirect_stderr(io.StringIO()):
                for receipt in (ledger.digest(raw), ledger.digest(altered)):
                    self.assertEqual(h.main([*args, receipt]), 2)

    def test_blocked_capture_retains_attempts_and_no_secrets(self):
        def interrupted(_args, record, _callback):
            record.update(stage="timed", stages=example()["stages"])
            raise RuntimeError("sensitive exception")

        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/"report.json"
            args = ["--profile", C8, "--source-sha", PINS["source_sha"], "--binary-sha256", PINS["binary_sha256"],
                    "--binary", "unused", "--out", str(path)]
            with patch.object(h.lab, "isolated", interrupted), patch.object(h, "tools", return_value={}), \
                    patch.dict(h.os.environ, {}, clear=True), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(h.main(args), 2)
                raw = path.read_bytes()
                self.assertEqual(h.main(args), 2)
                self.assertEqual(path.read_bytes(), raw)
            self.assertNotIn(b"sensitive", raw+err.getvalue().encode())
            self.assertFalse(path.stat().st_mode & 0o077)
            report = ledger.decode(raw)
            self.assertEqual(report["blocked_at"], "timed")
            self.assertEqual(report["stages"], example()["stages"])

    def test_real_git_branches_history_and_shape(self):
        with tempfile.TemporaryDirectory() as name:
            repo = Path(name)/"source"
            h.seed(C8, repo)
            info = h.inspect(C8, repo)
            self.assertEqual((info["commits"], info["files"], info["branches"]), (64, 64, 32))
            self.assertEqual((info["fixture_sha256"], info["history_sha256"]), h.FROZEN[C8])
            plans.schema.git(repo, "update-ref", "refs/heads/feature-03", "main")
            with self.assertRaises(ValueError):
                h.inspect(C8, repo)


if __name__ == "__main__":
    unittest.main()
