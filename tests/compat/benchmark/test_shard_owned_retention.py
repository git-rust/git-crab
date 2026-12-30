"""R02. Keep the original worker handoff bound to each retained offline HTTP attempt."""

from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import fixtures
import ingest
import ledger
import shard_owned
import shard_retention
import shards
import test_shard_retention


class OwnedRetention(unittest.TestCase):
    def setUp(self):
        self.tool = test_shard_retention.ShardRetention()
        self.addCleanup(self.tool.doCleanups)
        self.execute = self.tool.execute

    def rehearse(self, *, leased=False):
        args = self.tool.prepare()
        profile = ingest.read(args["profile"])
        inputs = ingest.read(args["run"]), ledger.check_inventory(args["scope"], profile), profile, ingest.read(args["bindings"])
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))/"attempt"
        options = {}
        if leased:
            def origin(name, port):
                lease = fixtures.Lease(f"http://127.0.0.1:{port}", 1, name, name+"-db", name+"-store")
                return fixtures.Origin(lease, lambda: lease, "private-canary-"+name)

            origins = origin("left", 20105), origin("right", 20106)
            args["lease_sha256"] = shard_owned.lease_digest(args["schedule_sha256"], origins)
            options.update(origins=origins, lease_sha256=args["lease_sha256"])
        record = shard_owned.exercise(self.root, *inputs, parallel=args["parallel"],
                                      trusted=args["schedule_sha256"], **options)
        self.worker = next((self.root/"workers").iterdir())
        return dict(args, incoming=self.root/"collection"/"incoming", collector_status_sha256=record["status_sha256"],
                    collector_ledger_sha256=record["ledger_sha256"], owner_receipt=shards.digest(record))

    def test_collector_only_pins_cannot_confirm_a_detached_worker(self):
        args = self.rehearse()
        self.worker.unlink()
        del args["owner_receipt"]
        self.execute(args, 2)
        self.assertIs(args["out"].exists(), False)

    def test_issuance_replay_and_local_archive_share_one_blocked_attempt(self):
        args = self.rehearse()
        with patch.object(shard_owned, "launch", side_effect=AssertionError):
            issued = self.execute(args, 1)
            index = ingest.read(args["out"]/"index.json")
            self.assertEqual(index["version"], 3)
            self.assertEqual(index["owner_receipt"], args["owner_receipt"])
            self.assertIsNone(index["lease_sha256"])
            self.assertEqual(self.execute(args, 1, receipt=issued["index_sha256"]), issued)
            stored = self.execute(self.tool.store(args), 1, receipt=issued["index_sha256"], stored=True)
        for result in (issued, stored):
            self.assertIs(result["current"], True)
            self.assertIs(result["collector_verified"], True)
            self.assertIs(result["owner_verified"], True)
            self.assertIs(result["compatible"], False)
            self.assertIs(result["paired"], False)
            self.assertEqual(result["behavioral_passes"], 0)
        owner = ingest.read(self.root/"owner.json")
        for path in (args["out"]/"report").iterdir():
            for private in (args["owner_receipt"], owner["owner_sha256"], str(self.root), self.worker.name):
                self.assertNotIn(private.encode(), path.read_bytes())

    def test_lost_original_invalidates_replay_and_archive_despite_unchanged_incoming(self):
        args = self.rehearse()
        index = self.execute(args, 1)["index_sha256"]
        store = self.tool.store(args)
        self.worker.rename(self.root.parent/"detached")
        for trial in (args, store):
            failed = self.execute(trial, 2, receipt=index)
            self.assertIs(failed["current"], False)
            self.assertNotIn("owner_verified", failed)
        self.assertIs((args["incoming"]/self.worker.name).is_file(), True)

    def test_replacing_both_links_with_identical_bytes_fails(self):
        args = self.rehearse()
        index = self.execute(args, 1)["index_sha256"]
        incoming = args["incoming"]/self.worker.name
        clone = self.root.parent/"copy"
        shutil.copyfile(incoming, clone)
        clone.replace(self.worker)
        incoming.unlink()
        os.link(self.worker, incoming)
        self.assertEqual(incoming.stat().st_nlink, 2)
        self.execute(args, 2, receipt=index)

    def test_stale_owner_from_the_same_schedule_cannot_authorize_another_run(self):
        first = self.rehearse()
        second = self.rehearse()
        self.assertEqual(first["schedule_sha256"], second["schedule_sha256"])
        self.assertNotEqual(first["owner_receipt"], second["owner_receipt"])
        for field in ("owner_receipt", "collector_status_sha256", "collector_ledger_sha256"):
            with self.subTest(field=field):
                self.execute(second | {field: first[field]}, 2)
        self.assertIs(second["out"].exists(), False)

    def test_standalone_copies_or_rehashed_old_index_cannot_drop_ownership(self):
        args = self.rehearse()
        self.execute(args, 1)
        path = args["out"]/"index.json"
        old = ingest.read(path)
        del old["owner_receipt"], old["lease_sha256"]
        old["version"] = 2
        path.write_bytes(ledger.encode(old))
        self.execute(args, 2, receipt=shards.digest(old))
        plain = {k: v for k, v in args.items() if not k.startswith("collector_") and k != "owner_receipt"}
        copied = shutil.copytree(args["incoming"], self.root.parent/"copied")
        self.execute(dict(plain, incoming=copied, out=self.root.parent/"other"), 2)

    def test_independent_lease_pin_required_only_for_supervised_attempt(self):
        args = self.rehearse(leased=True)
        pin = args.pop("lease_sha256")
        self.execute(args, 2)
        self.execute(dict(args, lease_sha256="e"*64), 2)
        args.update(lease_sha256=pin)
        result = self.execute(args, 1)
        self.assertEqual(ingest.read(args["out"]/"index.json")["lease_sha256"], pin)
        self.assertEqual(self.execute(args, 1, receipt=result["index_sha256"]), result)

    def test_partial_pin_sets_do_not_fall_back_to_unowned_delivery(self):
        args = self.rehearse(leased=True)
        for names in (("owner_receipt",), ("collector_status_sha256", "collector_ledger_sha256")):
            with self.subTest(omit=names), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failure:
                self.execute({k: v for k, v in args.items() if k not in names})
            self.assertEqual(failure.exception.code, 2)
        self.assertIs(args["out"].exists(), False)

    def test_missing_delivery_still_returns_wave_diagnostics_without_ownership(self):
        args = self.rehearse()
        (args["incoming"]/self.worker.name).unlink()
        result = self.execute(args, 1)
        self.assertIs(result["current"], False)
        self.assertEqual([row["case"] for row in result["missing"]], [self.worker.stem])
        self.assertNotIn("owner_verified", result)

    def test_changed_owner_during_reconstruction_cannot_publish_a_bundle(self):
        args = self.rehearse()
        retain = shard_retention.retain

        def remove(*params):
            result = retain(*params)
            (self.root/"owner.json").unlink()
            return result

        with patch.object(shard_retention, "retain", side_effect=remove):
            self.execute(args, 2)
        self.assertIs(args["out"].exists(), False)

    def test_final_metadata_read_rechecks_the_worker_handoff(self):
        args = self.rehearse()
        with patch.object(self.tool, "collect", return_value=args):
            store, index, reads = self.tool.fresh("blocked", watched=True)
        failed = self.tool.change_during_refresh(store, index, reads, self.worker.unlink)
        self.assertNotIn("owner_verified", failed)

    def test_output_directory_cannot_change_the_owned_tree(self):
        args = self.rehearse()
        self.execute(dict(args, out=self.root/"extra"), 2)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"owner.json", "workers", "collection"})
