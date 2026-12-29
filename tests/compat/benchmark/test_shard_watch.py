"""Bounded private handoff from a frozen schedule to real shard files."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ingest
import ledger
import publication
import shard_watch as watch
import shards
import test_shards


class DeliveryWatch(unittest.TestCase):
    def setUp(self):
        self.args, _, original = test_shards.fixture()
        self.assertEqual(self.args[2].pop()["case_id"], "perf")
        self.args[3].pop("perf")
        self.args[0]["profile_sha256"] = shards.digest(self.args[2])
        self.plan = shards.schedule(*self.args)
        self.trusted = shards.digest(self.plan)
        self.batches = {}
        for item in original:
            key = item["case_id"]
            if key != "perf":
                item["batch"]["run_sha256"] = self.plan["run_sha256"]
                self.batches[key] = shards.envelope(self.plan, key, item["batch"])
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.root / "capture"
        self.clock = 0
        self.enterContext(patch.object(watch, "now", side_effect=lambda: self.clock))

    def path(self, key):
        return self.out / "incoming" / (publication.alias(key) + ".json")

    def submit(self, key):
        self.path(key).write_bytes(ledger.encode(self.batches[key]))

    def healthy(self, poll):
        self.clock += 100_000_000
        tickets = sorted(self.out.glob("wave-*.json"))
        order = ledger.decode(tickets[-1].read_bytes())
        self.assertEqual(order["schedule_sha256"], self.trusted)
        self.assertEqual(order["jobs"], self.plan["waves"][len(tickets)-1])
        for job in reversed(order["jobs"]):
            self.submit(job["case_id"])

    def run_watch(self, worker=None):
        with patch.object(watch.time, "sleep", side_effect=worker or self.healthy):
            return watch.collect(self.out, *self.args, parallel=3, trusted=self.trusted)

    def status(self):
        return ledger.decode((self.out / "status.json").read_bytes())

    def verify(self, status=None):
        expected = status or ledger.digest((self.out / "status.json").read_bytes())
        return watch.verify(self.out, *self.args, parallel=3, trusted=self.trusted, status_sha256=expected)

    def test_reopen_collected_without_starting_workers(self):
        expected = self.run_watch()
        with patch.object(watch, "receive") as receive, patch.object(watch, "publish") as publish:
            self.assertEqual(self.verify(), expected)
        publish.assert_not_called()
        receive.assert_not_called()

    def test_reopening_rechecks_status_tickets_and_deliveries_after_ledger(self):
        status = self.run_watch()
        pin = shards.digest(status)
        verify = ledger.verify
        for path in (self.out / "status.json", self.out / "wave-1.json", self.path("prepare")):
            contents = path.read_bytes()

            def change(*args):
                result = verify(*args)
                path.write_bytes(contents + b" ")
                return result

            with self.subTest(path=path.name), patch.object(ledger, "verify", side_effect=change):
                with self.assertRaises(ValueError):
                    self.verify(pin)
            self.assertEqual(path.read_bytes(), contents + b" ")
            path.write_bytes(contents)
        self.assertEqual(self.verify(pin), status)

    def test_unexpected_spool_file_while_reopening(self):
        self.run_watch()
        verify = ledger.verify

        def append(*args):
            result = verify(*args)
            (self.out / "extra").write_bytes(b"extra")
            return result

        with patch.object(ledger, "verify", side_effect=append), self.assertRaises(ValueError):
            self.verify()
        self.assertEqual((self.out / "extra").read_bytes(), b"extra")

    def test_changed_ticket_blocks_original_collection(self):
        def overwrite(poll):
            self.healthy(poll)
            if self.path("readback").exists():
                (self.out / "wave-1.json").write_bytes(b"{}")
        with self.assertRaises(ValueError):
            self.run_watch(overwrite)
        self.assertFalse((self.out / "ledger").exists())

    def test_tickets_swapped_after_sealing(self):
        self.run_watch()
        (self.out / "wave-1.json").write_bytes((self.out / "wave-2.json").read_bytes())
        with self.assertRaises(ValueError):
            self.verify()

    def test_extra_file_in_completed_directory(self):
        self.run_watch()
        (self.out / "wave-4.json").touch()
        with self.assertRaises(ValueError):
            self.verify()

    def test_missing_delivery_with_complete_ledger(self):
        self.run_watch()
        self.path("prepare").unlink()
        with self.assertRaises(ValueError):
            self.verify()

    def test_repinning_a_changed_delivery_cannot_override_the_sealed_observation(self):
        status = self.run_watch()
        self.batches["rest"]["batch"]["records"][0]["observation"]["status"] = 404
        self.submit("rest")
        path = self.path("rest")
        status["deliveries"][path.name] = ledger.digest(path.read_bytes())
        (self.out / "status.json").write_bytes(ledger.encode(status))
        with self.assertRaisesRegex(ValueError, "different observation"):
            self.verify()

    def test_missing_or_changed_primary_artifact(self):
        self.run_watch()
        next((self.out / "ledger/artifacts").iterdir()).write_bytes(b"{}")
        with self.assertRaises(ValueError):
            self.verify()

    def test_status_pin_is_independent_of_recomputed_success(self):
        self.run_watch()
        with self.assertRaises(ValueError):
            self.verify("0"*64)
        for change in (dict(release=True), dict(release=0), dict(behavioral_passes=1), dict(pending=["extra"]),
                       dict(wave=2), dict(state="timeout"), dict(extra=1), dict(schedule_sha256="4"*64)):
            status = self.status()
            (self.out / "status.json").write_bytes(ledger.encode(status | change))
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.verify()
            (self.out / "status.json").write_bytes(ledger.encode(status))

    def test_indirect_ticket_or_spool(self):
        self.run_watch()
        path = self.out / "wave-1.json"
        saved = path.rename(self.root / "saved")
        path.symlink_to(saved)
        with self.assertRaises(ValueError):
            self.verify()
        saved.replace(path)
        self.out = self.root / "alternate"
        self.out.symlink_to(self.root / "capture")
        with self.assertRaises(ValueError):
            self.verify()

    def test_previous_schedule_for_same_workload(self):
        self.run_watch()
        self.args[3]["git"]["timeout_s"] = 40
        self.trusted = shards.digest(shards.schedule(*self.args))
        with self.assertRaises(ValueError):
            self.verify()

    def test_three_waves_and_receipt(self):
        result = self.run_watch()
        self.assertEqual(result, self.status())
        self.assertFalse(result["release"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual(result["state"], "collected")
        self.assertEqual(len(result["deliveries"]), 4)
        run, _, _, rows = ledger.verify(self.out / "ledger", result["receipt"])
        self.assertEqual(run, self.args[0])
        self.assertEqual(len(rows), 64)
        with self.assertRaises(FileExistsError):
            self.run_watch()
        self.assertEqual(self.status(), result)

    def test_focused_or_changed_pin_cannot_open_spool(self):
        self.trusted = shards.digest(shards.schedule(*self.args, selectors=["git"]))
        with self.assertRaises(ValueError):
            self.run_watch()
        self.assertFalse(self.out.exists())

    def test_no_capacity_dispatch(self):
        args, plan, _ = test_shards.fixture()
        with self.assertRaisesRegex(ValueError, "capacity"):
            watch.collect(self.out, *args, parallel=3, trusted=shards.digest(plan))
        self.assertFalse(self.out.exists())

    def test_early_or_unexpected_delivery(self):
        with self.assertRaises(ValueError):
            self.run_watch(lambda _: self.submit("readback"))
        self.assertEqual(self.status()["state"], "invalid")
        self.assertFalse((self.out / "wave-2.json").exists())

    def check_barrier(self, change):
        def worker(poll):
            self.healthy(poll)
            if self.path("rest").exists() and not self.path("readback").exists():
                change()

        with self.assertRaises((ValueError, FileNotFoundError)):
            self.run_watch(worker)
        self.assertEqual(self.status()["state"], "invalid")
        self.assertEqual(self.status()["wave"], 2)
        self.assertFalse((self.out / "wave-3.json").exists())
        self.assertFalse((self.out / "ledger").exists())

    def test_changed_predecessor_does_not_dispatch_next_wave(self):
        def change():
            path = self.path("prepare")
            path.write_bytes(path.read_bytes() + b" ")

        self.check_barrier(change)

    def test_same_length_replacement_between_waves(self):
        def change():
            path = self.path("prepare")
            replacement = self.root/"replacement"
            replacement.write_bytes(b"x" * path.stat().st_size)
            replacement.replace(path)

        self.check_barrier(change)

    def test_same_bytes_via_symlink_are_not_accepted(self):
        def change():
            original = self.root/"moved"
            path = self.path("prepare")
            path.rename(original)
            path.symlink_to(original)

        self.check_barrier(change)

    def test_changed_earlier_ticket_stops_dispatch(self):
        self.check_barrier(lambda: (self.out/"wave-1.json").write_bytes(b"{}"))

    def test_missing_current_ticket_stops_dispatch(self):
        self.check_barrier(lambda: (self.out/"wave-2.json").unlink())

    def test_extra_ticket_stops_dispatch(self):
        self.check_barrier(lambda: (self.out/"wave-90.json").write_bytes(b"{}"))

    def test_barrier_cannot_borrow_time_from_a_new_schedule(self):
        original = watch.barrier

        def delayed(*args):
            original(*args)
            self.clock += self.plan["deadline_s"] * watch.SECOND

        with patch.object(watch, "barrier", side_effect=delayed), self.assertRaises(TimeoutError):
            self.run_watch()
        self.assertEqual(self.status()["state"], "timeout")
        self.assertEqual(self.status()["wave"], 1)
        self.assertFalse((self.out/"wave-2.json").exists())

    def final_barrier(self, offset):
        original = watch.barrier

        def delayed(folder, issued, accepted, checked):
            original(folder, issued, accepted, checked)
            if len(issued) == len(self.plan["waves"]):
                self.clock = self.plan["deadline_s"] * watch.SECOND + offset

        with patch.object(watch, "barrier", side_effect=delayed):
            return self.run_watch()

    def test_final_barrier_at_deadline_retains_deliveries_without_a_receipt(self):
        with self.assertRaises(TimeoutError):
            self.final_barrier(0)
        status = self.status()
        self.assertEqual(status["state"], "timeout")
        self.assertEqual(status["wave"], len(self.plan["waves"]))
        self.assertEqual(status["pending"], [])
        self.assertEqual(status["unaccepted"], [])
        self.assertEqual(len(status["deliveries"]), len(self.batches))
        self.assertNotIn("receipt", status)
        self.assertFalse((self.out / "ledger").exists())

    def test_final_barrier_overrun_stops_before_reconciliation(self):
        with patch.object(watch, "deliveries", wraps=watch.deliveries) as read:
            with self.assertRaises(TimeoutError):
                self.final_barrier(1)
            read.assert_not_called()
        self.assertFalse(self.status()["release"])

    def test_completed_barrier_leaves_final_sealing_outside_delivery_budget(self):
        read = watch.deliveries

        def delayed(*args):
            self.clock += watch.SECOND
            return read(*args)

        with patch.object(watch, "deliveries", side_effect=delayed):
            result = self.final_barrier(-1)
        self.assertEqual(result["state"], "collected")
        self.assertEqual(self.verify(), result)

    def test_digest_finishing_at_job_deadline_does_not_accept_the_file(self):
        digest = ledger.digest
        raw = ledger.encode(self.batches["prepare"])

        def delayed(payload):
            value = digest(payload)
            if payload == raw:
                self.clock = self.args[3]["prepare"]["timeout_s"] * watch.SECOND
            return value

        with patch.object(ledger, "digest", side_effect=delayed), self.assertRaises(TimeoutError):
            self.run_watch()
        status = self.status()
        self.assertEqual(status["state"], "timeout")
        self.assertEqual(status["pending"], [publication.alias("prepare")])
        self.assertEqual(status["deliveries"], {})
        self.assertTrue(self.path("prepare").is_file())
        self.assertFalse((self.out / "wave-2.json").exists())

    def test_identical_republication_and_final_uncached_read(self):
        def worker(poll):
            self.healthy(poll)
            if self.path("rest").exists() and not self.path("readback").exists():
                replacement = self.root/"replacement"
                replacement.write_bytes(self.path("prepare").read_bytes())
                replacement.replace(self.path("prepare"))

        with patch.object(ledger, "read_file", wraps=ledger.read_file) as read:
            self.run_watch(worker)
        # Acceptance, first barrier, changed inode and independent reads before and after sealing.
        self.assertEqual(sum(call.args[1] == self.path("prepare").name for call in read.call_args_list), 5)
        self.assertEqual(self.verify(), self.status())

    def failed_seal(self, change, error=ValueError):
        seal = ledger.seal

        def write(directory, run, scope, profile, observations):
            def save(rows, source=run):
                return seal(directory, source, scope, profile, rows)
            return change(directory, run, list(observations), save)

        with patch.object(ledger, "seal", side_effect=write), self.assertRaises(error):
            self.run_watch()
        status = self.status()
        self.assertEqual(status["state"], "interrupted" if error is KeyboardInterrupt else "invalid")
        self.assertEqual(status["pending"], [])
        self.assertEqual(status["unaccepted"], [])
        self.assertEqual(status["deliveries"], {self.path(key).name: shards.digest(item)
                                               for key, item in self.batches.items()})
        self.assertNotIn("receipt", status)
        self.assertFalse((self.out / "ledger").exists())
        self.assertTrue(all(self.path(key).exists() for key in self.batches))

    def test_delivery_changed_during_sealing_retains_the_original_accepted_hash(self):
        def replace(directory, run, rows, save):
            receipt = save(rows)
            path = self.path("prepare")
            path.write_bytes(path.read_bytes() + b" ")
            return receipt
        self.failed_seal(replace)

    def test_replaced_ticket_during_sealing_blocks_publication(self):
        def replace(directory, run, rows, save):
            receipt = save(rows)
            (self.out / "wave-1.json").write_bytes((self.out / "wave-2.json").read_bytes())
            return receipt
        self.failed_seal(replace)

    def test_edited_primary_before_publication(self):
        def replace(directory, run, rows, save):
            receipt = save(rows)
            path = next((directory / "artifacts").iterdir())
            path.write_bytes(path.read_bytes() + b" ")
            return receipt
        self.failed_seal(replace)

    def test_unreferenced_artifact_in_otherwise_valid_seal(self):
        def append(directory, run, rows, save):
            receipt = save(rows)
            (directory / "artifacts" / ("a"*64)).write_bytes(b"extra")
            return receipt
        self.failed_seal(append)

    def test_new_spool_member_during_sealing(self):
        def append(directory, run, rows, save):
            receipt = save(rows)
            (self.out / "extra").write_bytes(b"extra")
            return receipt
        self.failed_seal(append)

    def test_valid_receipt_from_a_different_runtime(self):
        self.failed_seal(lambda directory, run, rows, save: save(rows, dict(run, runtime="other-runtime")))

    def test_valid_receipt_with_reordered_attempts(self):
        self.failed_seal(lambda directory, run, rows, save: save(rows[::-1]))

    def test_interruption_during_final_readback_keeps_every_delivery(self):
        with patch.object(ledger, "verify", side_effect=KeyboardInterrupt):
            self.failed_seal(lambda directory, run, rows, save: save(rows), KeyboardInterrupt)
        self.assertEqual({p.name for p in self.out.iterdir()},
                         {"wave-1.json", "wave-2.json", "wave-3.json", "incoming", "status.json"})

    def test_changed_delivery_cannot_be_sealed(self):
        def worker(poll):
            self.healthy(poll)
            if self.path("rest").exists():
                path = self.path("prepare")
                path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            self.run_watch(worker)
        self.assertFalse((self.out / "ledger/receipt.json").exists())

    def test_missing_record_stops_before_dependent_wave(self):
        self.batches["rest"]["batch"]["records"].pop()
        with self.assertRaises(ValueError):
            self.run_watch()
        self.assertFalse((self.out / "wave-3.json").exists())
        self.assertTrue(self.path("rest").is_file())

    def typed_inputs(self, driver="e8_direct", kind="transfer"):
        run, _, profile, bindings = self.args
        cases = {case["case_id"]: case for case in profile}
        cases["prepare"].update(driver=driver, legs=["B", "C"], steps=[dict(id="copy", kind=kind)])
        cases["rest"].update(legs=["A"], steps=[dict(id="sample", kind="measurement")])
        run["profile_sha256"] = shards.digest(profile)
        self.plan = shards.schedule(*self.args)
        self.trusted = shards.digest(self.plan)
        for item in self.batches.values():
            item["schedule_sha256"] = self.trusted
            item["batch"]["run_sha256"] = self.plan["run_sha256"]
        for case in (cases["prepare"], cases["rest"]):
            records = []
            for key, leg, step in ledger.plan_steps([case]):
                for attempt in range(1, bindings[key]["attempts"] + 1):
                    for side in ledger.SIDES:
                        event = dict(run_id=run["run_id"], case_id=key, leg=leg, attempt=attempt, step=step,
                                     side=side, state="observed")
                        if step == "copy":
                            body = dict(origin="ce" if leg == "B" else "gitcrab", stage=step, confirmed=True,
                                        checkpoint_sha256="7"*64, copy_sha256="8"*64)
                        else:
                            body = dict(operation="read", start_ns=1, duration_ns=5, completed=True, warmup=False)
                        records.append((event, body))
            key = case["case_id"]
            self.batches[key] = shards.envelope(self.plan, key, ingest.shard(run, case["driver"], records))

    def test_typed_predecessors_keep_the_independent_ledger_receipt(self):
        self.typed_inputs()
        result = self.run_watch()
        expected = shards.finalize(self.root / "other", *self.args, self.batches.values(),
                                   parallel=3, trusted_plan=self.trusted)
        self.assertEqual(self.verify(), result)
        self.assertEqual(result["receipt"], expected)

    def test_blocked_transfer_is_retained_without_claiming_an_observation(self):
        self.typed_inputs()
        for row in self.batches["prepare"]["batch"]["records"]:
            row["event"]["state"] = "blocked"
            row["observation"] = {"stage": "boot"}
        result = self.run_watch()
        rows = ledger.verify(self.out / "ledger", result["receipt"])[3]
        self.assertEqual([e["state"] for e, _ in rows if e["case_id"] == "prepare"], ["blocked"] * 8)
        self.assertEqual(result["behavioral_passes"], 0)

    def rejected_predecessor(self, key, dependent, wave):
        with self.assertRaises(ValueError):
            self.run_watch()
        status = self.status()
        self.assertEqual(status["state"], "invalid")
        self.assertEqual(status["wave"], wave)
        self.assertTrue(self.path(key).is_file())
        self.assertNotIn(self.path(key).name, status["deliveries"])
        self.assertIn(publication.alias(key), status["pending"])
        rows = {r["case"]: r for r in status["unaccepted"]}
        self.assertEqual(rows[publication.alias(dependent)]["missing_prerequisites"], [publication.alias(key)])
        self.assertFalse((self.out / f"wave-{wave + 1}.json").exists())
        self.assertFalse((self.out / "ledger").exists())

    def test_wrong_transfer_origin_on_last_attempt_stops_wave_one(self):
        self.typed_inputs()
        self.batches["prepare"]["batch"]["records"][-1]["observation"]["origin"] = "ce"
        self.rejected_predecessor("prepare", "rest", 1)

    def test_conversion_driver_cannot_unlock_direct_dependents(self):
        self.typed_inputs(driver="e8_converted")
        self.rejected_predecessor("prepare", "rest", 1)

    def test_diagnostic_read_is_not_a_direct_transfer(self):
        self.typed_inputs(kind="read")
        self.rejected_predecessor("prepare", "rest", 1)

    def test_boolean_duration_stops_readback_without_discarding_accepted_transfer(self):
        self.typed_inputs()
        self.batches["rest"]["batch"]["records"][-1]["observation"]["duration_ns"] = True
        self.rejected_predecessor("rest", "readback", 2)
        self.assertIn(self.path("prepare").name, self.status()["deliveries"])

    def test_interruption_during_payload_validation_retains_unaccepted_evidence(self):
        self.typed_inputs()
        interrupt = patch.object(ledger, "validate_payloads", side_effect=KeyboardInterrupt)
        with interrupt, self.assertRaises(KeyboardInterrupt):
            self.run_watch()
        self.assertEqual(self.status()["state"], "interrupted")
        self.assertEqual(self.status()["deliveries"], {})
        self.assertEqual(len(self.status()["unaccepted"]), 4)
        self.assertTrue(self.path("prepare").is_file())
        self.assertFalse((self.out / "wave-2.json").exists())
        self.assertFalse((self.out / "ledger").exists())

    def test_payload_validation_must_fit_the_job_deadline(self):
        self.typed_inputs()
        validate = ledger.validate_payloads

        def delayed(profile, rows):
            validate(profile, rows)
            self.clock = self.args[3]["prepare"]["timeout_s"] * watch.SECOND

        with patch.object(ledger, "validate_payloads", side_effect=delayed), self.assertRaises(TimeoutError):
            self.run_watch()
        self.assertEqual(self.status()["state"], "timeout")
        self.assertEqual(self.status()["deliveries"], {})
        self.assertFalse((self.out / "wave-2.json").exists())

    def test_timeout_partial_delivery_and_no_retry(self):
        def worker(poll):
            if not self.path("prepare").exists():
                self.submit("prepare")
            elif not self.path("rest").exists():
                self.submit("rest")
            else:
                self.clock += 60_000_000_000
        with self.assertRaises(TimeoutError):
            self.run_watch(worker)
        result = self.status()
        self.assertEqual(result["state"], "timeout")
        self.assertEqual(result["pending"], [publication.alias("git")])
        self.assertEqual(len(result["deliveries"]), 2)
        self.assertFalse((self.out / "wave-3.json").exists())

    def test_shorter_job_cannot_borrow_its_neighbors_budget(self):
        self.args[3]["git"]["timeout_s"] = 1
        self.plan = shards.schedule(*self.args)
        self.trusted = shards.digest(self.plan)
        for item in self.batches.values():
            item["schedule_sha256"] = self.trusted

        def delayed(poll):
            if self.path("prepare").exists():
                self.clock += 1_000_000_000
            self.healthy(poll)

        with self.assertRaises(TimeoutError):
            self.run_watch(delayed)
        self.assertEqual(self.status()["wave"], 2)
        self.assertNotIn(self.path("git").name, self.status()["deliveries"])

    def test_reject_previous_schedule_even_for_correct_run(self):
        self.batches["git"]["schedule_sha256"] = "9"*64
        with self.assertRaises(ValueError):
            self.run_watch()
        self.assertEqual(self.status()["wave"], 2)
        self.assertFalse((self.out / "ledger").exists())

    def test_late_delivery_not_accepted(self):
        def late(poll):
            self.clock += 60_000_000_000
            self.submit("prepare")
        with self.assertRaises(TimeoutError):
            self.run_watch(late)
        self.assertEqual(self.status()["deliveries"], {})

    def test_interrupted_keeps_received_envelopes(self):
        def worker(poll):
            if self.path("prepare").exists():
                raise KeyboardInterrupt
            self.submit("prepare")
        with self.assertRaises(KeyboardInterrupt):
            self.run_watch(worker)
        self.assertEqual(self.status()["state"], "interrupted")
        self.assertEqual(len(self.status()["deliveries"]), 1)
        self.assertTrue(self.path("prepare").is_file())
        self.assertFalse((self.out / "ledger").exists())

    def test_no_indirect_delivery(self):
        other = self.root / "other"
        other.write_bytes(ledger.encode(self.batches["prepare"]))
        with self.assertRaises(ValueError):
            self.run_watch(lambda _: self.path("prepare").symlink_to(other))
        self.assertTrue(other.is_file())

    def test_timeout_diagnostics_distinguish_late_files_and_unscheduled_dependencies(self):
        def late(poll):
            self.clock += 60_000_000_000
            self.submit("prepare")

        with self.assertRaises(TimeoutError):
            self.run_watch(late)
        result = self.status()
        self.assertEqual(result["pending"], [publication.alias("prepare")])
        self.assertEqual(
            result["unaccepted"],
            [dict(wave=i, case=publication.alias(key), expected_observations=len(self.batches[key]["batch"]["records"]),
                  missing_prerequisites=[publication.alias(p) for p in self.args[3][key]["needs"]])
             for i, key in [(1, "prepare"), (2, "git"), (2, "rest"), (3, "readback")]],
        )

    def test_interrupted_diagnostics_do_not_count_previously_accepted_jobs(self):
        def cancel(poll):
            if self.path("prepare").exists():
                raise KeyboardInterrupt
            self.submit("prepare")

        with self.assertRaises(KeyboardInterrupt):
            self.run_watch(cancel)
        rows = self.status()["unaccepted"]
        self.assertEqual([r["case"] for r in rows], list(map(publication.alias, ("git", "rest", "readback"))))
        self.assertEqual([r["missing_prerequisites"] for r in rows], [[], [], [publication.alias("rest")]])
        self.assertNotIn("readback", ledger.encode(rows).decode())
