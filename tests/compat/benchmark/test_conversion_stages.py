"""Direct startup, E8 migration and conversion diagnostics have separate receipts."""
import contextlib
from copy import deepcopy
import io
from pathlib import Path
import tempfile
import unittest

import conversion
import conversion_stages as stages
import ledger
import test_direct_b_objects
import test_direct_c_objects


def fixtures():
    swap = test_direct_b_objects.fixture()
    other = test_direct_c_objects.ObjectEvidence()
    other.setUp()
    swap["runs"].update(other.archive["runs"])
    pin = dict(source=swap["gitcrab"], binary=swap["binary_sha256"])
    driver = "5" * 40
    env = dict(forge=dict(revision=pin["source"], sha256=pin["binary"]), driver_revision=driver,
               ce=dict(version="19.6.2", revision=ledger.CE, image=stages.E8.IMAGE))
    exchange = dict(checkpoint=dict(attempt="3" * 32),
                    resume=dict(attempt="3" * 32, forge_revision=pin["source"], forge_sha256=pin["binary"],
                                driver_revision=driver), round_b="completed")
    control, replay = {}, {}
    run_id = "e701234567"
    for side, receiver in (("ce", "forge"), ("forge", "ce")):
        origin = run_id + "-" + side
        digest = side[0] * 64
        control[side] = dict(origin=origin, events=44, work_item=1, marker=dict(iid=2, deleted=3))
        offset = 100 if receiver == "forge" else 200
        ids = dict(projects=dict(git=offset+1, ci=offset+2, registry=offset+3, ui=offset+4),
                   marker=dict(id=offset+5, iid=2, project_id=offset+4),
                   namespace_ids=dict(owner=offset+6, pending_group=offset+7))
        replay[receiver] = dict(origin=origin, work_item=1, **deepcopy(ids))
        replay[receiver]["marker"].update(deleted=3, retried=True, outsider=404)
        exchange[side + "_to_" + receiver] = dict(
            direct=dict(passed=False, restore="passed", projects=4, origins=[origin], source_sha256=digest,
                        startup="blocked before Rails boot", error="canary@example.invalid"),
            converted=dict(version=1, passed=True, source_sha256=digest, origin=origin, complete=True,
                           single_checkpoint=True, checks=dict.fromkeys(stages.STORES, True)),
            proof=dict(expected=origin, observed=origin, restarted=True, original_isolated=True, **ids,
                       manifest_equal=True, client_verified=True, reads=dict.fromkeys(stages.READS, True)))
    raw = dict(environment=env, exchange=exchange, run_id=run_id, error="",
               rounds=dict(A=dict(state=control), B=dict(state=replay)))
    return pin, swap, raw


class StageResults(unittest.TestCase):
    def setUp(self):
        self.pins, self.swap, self.raw = fixtures()
        self.exchange = self.raw["exchange"]

    def review(self):
        values = {}
        for name, report in (("swap", self.swap), ("e8", self.raw)):
            data = ledger.encode(report)
            values[name] = (data, ledger.digest(data))
        result = stages.review(**self.pins, **values)
        self.assertEqual(list(result["stages"]), list(conversion.PHASES))
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertFalse(result["release"])
        self.assertFalse(result["conversion_verified"])
        self.assertNotIn(b"canary", ledger.encode(result))
        return result["stages"]

    def test_native_success_has_no_bearing_on_converted_replay(self):
        rows = self.review()
        self.assertTrue(rows["direct_b"]["started"])
        self.assertTrue(rows["direct_c"]["started"])
        self.assertEqual(rows["migration_only"]["ce_to_forge"], "refused")
        self.assertEqual(rows["converted_round_b"]["status"], "origins_observed")

    def test_native_refusals_do_not_decide_conversion(self):
        before = self.review()
        for leg in ("B", "C"):
            self.swap["runs"][leg].update(started=False, http=503, cases={}, errors=["canary@example.invalid"])
        after = self.review()
        for leg in ("direct_b", "direct_c"):
            self.assertFalse(after[leg]["started"])
            self.assertFalse(after[leg]["supported_subset"])
        for key in conversion.PHASES[2:]:
            self.assertEqual(before[key], after[key])

    def test_round_a_subset_does_not_count_as_conversion(self):
        self.raw["rounds"]["B"] = None
        del self.exchange["resume"], self.exchange["round_b"]
        for key in stages.E8.DIRECTIONS:
            entry = self.exchange[key]
            entry["converted"] = dict(passed=False, subset={"passed": True})
            del entry["proof"]
        rows = self.review()
        self.assertEqual(rows["converted_forward"]["status"], "not_confirmed")
        self.assertEqual(rows["converted_reverse"]["status"], "not_confirmed")
        self.assertEqual(rows["converted_round_b"]["status"], "not_run")

    def test_wrong_store_or_missing_inherited_read_blocks_only_its_direction(self):
        item = self.exchange["ce_to_forge"]
        for part in (item["converted"]["checks"], item["proof"]["reads"]):
            for key in part:
                part[key] = False
                rows = self.review()
                self.assertEqual(rows["converted_forward"]["status"], "incomplete")
                self.assertEqual(rows["converted_reverse"]["status"], "records_present")
                self.assertEqual(rows["converted_round_b"]["status"], "blocked")
                part[key] = True

    def test_supplemental_copy_is_incomplete(self):
        self.exchange["forge_to_ce"]["converted"]["single_checkpoint"] = False
        self.assertEqual(self.review()["converted_reverse"]["status"], "incomplete")

    def test_wrong_origin_in_round_b_is_a_replay_failure(self):
        self.raw["rounds"]["B"]["state"]["ce"]["origin"] = "old"
        rows = self.review()
        self.assertEqual(rows["converted_round_b"]["status"], "wrong_origin")
        self.assertEqual(rows["converted_reverse"]["status"], "records_present")

    def test_remapped_projects_and_global_marker_ids_are_valid_on_the_same_target(self):
        for row in self.raw["rounds"]["A"]["state"].values():
            row["projects"] = dict(git=1, ci=2, registry=3, ui=4)
            row["marker"].update(id=42, project_id=4)
            row["namespace_ids"] = dict(owner=1, pending_group=2)
        self.assertEqual(self.review()["converted_round_b"]["status"], "origins_observed")

    def test_both_targets_require_the_ids_seen_before_inherited_writes(self):
        for source, dest in (("ce", "forge"), ("forge", "ce")):
            proof = self.exchange[source + "_to_" + dest]["proof"]
            target = self.raw["rounds"]["B"]["state"][dest]
            for key in ("projects", "marker", "namespace_ids"):
                for field in proof[key]:
                    with self.subTest(source=source, key=key, field=field):
                        target[key][field] += 1000
                        rows = self.review()
                        self.assertEqual(rows["converted_round_b"]["status"], "unconfirmed_target")
                        for stage in ("converted_forward", "converted_reverse"):
                            self.assertEqual(rows[stage]["status"], "records_present")
                        target[key][field] -= 1000

    def test_partial_target_identity_does_not_substitute_for_either_read(self):
        for key in ("projects", "marker", "namespace_ids"):
            for record in (self.exchange["ce_to_forge"]["proof"], self.raw["rounds"]["B"]["state"]["forge"]):
                original = record.pop(key)
                self.assertEqual(self.review()["converted_round_b"]["status"], "unconfirmed_target")
                for missing in (None, {}, "unavailable"):
                    record[key] = missing
                    self.assertEqual(self.review()["converted_round_b"]["status"], "unconfirmed_target")
                record[key] = original

    def test_consistent_but_invalid_bindings_do_not_authorize_replay(self):
        for key, field, value in (("projects", "git", 102), ("namespace_ids", "owner", 107),
                                  ("projects", "ci", True), ("namespace_ids", "owner", 2**63),
                                  ("marker", "id", 0), ("marker", "id", 105.0),
                                  ("marker", "project_id", 101), ("marker", "iid", 7)):
            with self.subTest(key=key, field=field, value=value):
                proof = self.exchange["ce_to_forge"]["proof"]
                target = self.raw["rounds"]["B"]["state"]["forge"]
                original = proof[key][field]
                proof[key][field] = target[key][field] = value
                self.assertEqual(self.review()["converted_round_b"]["status"], "unconfirmed_target")
                proof[key][field] = target[key][field] = original

    def test_work_item_and_reserved_iid_cannot_be_substituted_by_a_matching_title(self):
        target = self.raw["rounds"]["B"]["state"]["ce"]
        for obj, key, value in ((target, "work_item", True), (target, "work_item", 4),
                                (target["marker"], "deleted", 4), (target["marker"], "deleted", 3.0)):
            original = obj[key]
            obj[key] = value
            self.assertEqual(self.review()["converted_round_b"]["status"], "unconfirmed_target")
            obj[key] = original

    def test_refuse_substituted_binary_or_checkpoint(self):
        resume = self.exchange["resume"]
        for key in ("attempt", "forge_revision", "driver_revision", "forge_sha256"):
            previous = resume[key]
            resume[key] = "9" * len(previous)
            with self.assertRaises(ValueError):
                self.review()
            resume[key] = previous

    def test_wrong_copy_or_swapped_receipt_fails_closed(self):
        item = self.exchange["ce_to_forge"]["converted"]
        for key in ("origin", "source_sha256"):
            previous = item[key]
            item[key] = self.exchange["forge_to_ce"]["converted"][key]
            with self.assertRaises(ValueError):
                self.review()
            item[key] = previous

    def test_ambiguous_e8_transfer_is_not_a_direct_or_converted_result(self):
        self.exchange["ce_to_forge"]["direct"].update(passed=True, error="", startup="started")
        with self.assertRaises(ValueError):
            self.review()

    def test_positive_direct_migration_is_not_a_rails_or_conversion_gate(self):
        item = self.exchange["forge_to_ce"]
        item["direct"].update(passed=True, error="", startup="started")
        item["converted"] = dict(passed=False)
        self.swap["runs"]["C"]["started"] = False
        rows = self.review()
        self.assertEqual(rows["migration_only"]["forge_to_ce"], "reported_success")
        self.assertFalse(rows["direct_c"]["started"])
        self.assertEqual(rows["converted_round_b"]["status"], "blocked")

    def test_wrong_ce_image_or_driver_error(self):
        self.raw["error"] = "interrupted"
        self.assertEqual(self.review()["converted_round_b"]["status"], "blocked")
        self.raw["environment"]["ce"]["image"] = "unreviewed"
        with self.assertRaises(ValueError):
            self.review()

    def test_synthetic_dump_cannot_prove_both_legs(self):
        item = self.exchange["ce_to_forge"]
        for stage in ("direct", "converted"):
            item[stage]["source_sha256"] = self.exchange["forge_to_ce"]["direct"]["source_sha256"]
        with self.assertRaises(ValueError):
            self.review()

    def test_reject_renamed_run_and_missing_direction(self):
        original = self.raw["run_id"]
        self.raw["run_id"] = "e701234568"
        with self.assertRaises(ValueError):
            self.review()
        self.raw["run_id"] = original
        del self.exchange["ce_to_forge"]
        with self.assertRaises((KeyError, ValueError)):
            self.review()

    def test_boolean_only_counts_and_truthy_identity_are_invalid(self):
        item = self.exchange["ce_to_forge"]["converted"]
        item["version"] = True
        with self.assertRaises(ValueError):
            self.review()
        item["version"] = 1
        self.exchange["ce_to_forge"]["proof"]["client_verified"] = 1
        self.assertEqual(self.review()["converted_forward"]["status"], "incomplete")

    def test_source_pins_and_counts_are_consistent_with_e8(self):
        source = (ledger.ROOT / "examples/e8.rs").read_text()
        for name, keys in (("STORES", stages.STORES), ("READS", stages.READS)):
            block = source.split(f"const {name}: [&str; {len(keys)}] = [", 1)[1].split("];", 1)[0]
            self.assertEqual([x.strip().strip('"') for x in block.split(",") if x.strip()], list(keys))

    def test_wrong_ledger_receipt_is_not_an_e8_failure(self):
        with self.assertRaises(ValueError):
            stages.review(**self.pins, swap=(ledger.encode(self.swap), "0"*64),
                          e8=(ledger.encode(self.raw), ledger.digest(ledger.encode(self.raw))))

    def test_cli_requires_exact_hashes_and_a_fresh_file(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        out = home / "results"
        args = ["--source", self.pins["source"], "--binary", self.pins["binary"]]
        for name, value in (("e8", self.raw), ("swap", self.swap)):
            raw = ledger.encode(value)
            path = home / name
            path.write_bytes(raw)
            args.extend(["--" + name, str(path), ledger.digest(raw)])
        with contextlib.redirect_stdout(io.StringIO()):
            code = stages.main([*args, "--out", str(out)])
            reused = stages.main([*args, "--out", str(out)])
            (home / "e8").write_bytes(b"{}")
            changed = stages.main([*args, "--out", str(home / "new")])
        self.assertEqual((code, reused, changed), (0, 2, 2))
        self.assertFalse((home / "new").exists())
        self.assertNotIn(b"canary", out.read_bytes())


if __name__ == "__main__":
    unittest.main()
