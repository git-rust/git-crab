"""D05. Native account and key replay on inputs from a checked clone."""
from contextlib import nullcontext, redirect_stdout
import copy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import conversion_keys as probe
import ledger
import test_conversion_copies as inputs


class AccountReplay(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(tmp).resolve()
        self.source = self.home/"capture"
        self.source.mkdir()
        self.pins, self.raw = inputs.fixture(self.source)
        self.binary = self.home/"candidate"
        self.binary.write_bytes(b"development build")
        digest = ledger.digest(self.binary.read_bytes())
        self.raw["environment"]["forge"]["sha256"] = self.pins["binary"] = digest
        self.e8 = ledger.encode(self.raw)
        self.plan = probe.expected(self.source/"ce", self.raw)
        self.observed = dict(self.plan, ids=["a", "b", "c"])
        key = self.plan["keys"][0]
        self.revoked = dict(self.plan, counts=[5, 4, 2, 3], keys=self.plan["keys"][1:],
                            removed=[[key[0], key[1], key[2], key[6]]], ids=[None, "b", "c"])
        self.cluster = self.enterContext(patch.object(probe.lab, "cluster", return_value=nullcontext((self.home, {}))))
        self.enterContext(patch.object(probe.lab_driver, "sqlx_digest", return_value="1"*64))
        self.enterContext(patch.object(probe.lab.local, "create", return_value="private"))
        self.verify = self.enterContext(patch.object(probe.lab.local, "verify_database"))
        self.run_cli = self.enterContext(patch.object(probe.snapshot, "invoke"))
        self.pg = self.enterContext(patch.object(probe.lab.local, "pg"))
        self.history = dict(sqlx_sha256="1"*64, successful=True)

    def exercise(self, first=None, second=None, *, count=b"1", deleted=None, retried=None):
        baseline = [self.history, first or self.observed, second or self.observed]
        self.pg.side_effect = [*map(ledger.encode, baseline), count, ledger.encode(deleted or self.revoked),
                               ledger.encode(retried or self.revoked)]
        return probe.exercise(self.source, self.binary, (self.e8, ledger.digest(self.e8)), **self.pins)

    def test_verified_imports_consume_only_disposable_copies(self):
        paths = []

        def inspect(env, executable, action, _, run, option, path):
            self.assertEqual(Path(executable).read_bytes(), self.binary.read_bytes())
            self.assertFalse(Path(executable).samefile(self.binary))
            self.assertEqual((run, option), (self.raw["run_id"], "--source"))
            original = self.source/"ce"/path.name
            self.assertFalse(original.samefile(path))
            self.assertEqual(path.read_bytes(), original.read_bytes())
            paths.append(path)

        self.run_cli.side_effect = inspect
        result = self.exercise()
        self.assertEqual([p.name for p in paths], ["accounts", "keys", "keys", "keys"])
        self.assertTrue(all(not p.exists() for p in paths))
        self.assertEqual(result["key_imports"], 3)
        self.assertTrue(result["removal_preserved"])
        self.assertEqual(result["removed_keys"], 1)
        self.assertTrue(result["stable_ids"])
        self.assertFalse(result["release"] or result["conversion_verified"] or result["paired"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertNotIn("private", str(result))
        self.assertNotIn("SHA256:", str(result))

    def test_wrong_cluster_blocks_removal(self):
        self.verify.side_effect = [None, ValueError("different lab")]
        with self.assertRaisesRegex(ValueError, "different lab"):
            self.exercise()
        self.assertEqual(self.pg.call_count, 3)
        self.assertEqual(self.run_cli.call_count, 3)

    def test_remove_exactly_one_live_key(self):
        for count in (b"0", b"2", b"1.0"):
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "removal"):
                self.exercise(count=count)

    def test_removal_observed_before_replay(self):
        with self.assertRaises(ValueError):
            self.exercise(deleted=self.observed)
        self.assertEqual(self.run_cli.call_count, 3)

    def test_retry_must_not_resurrect_removed_key(self):
        with self.assertRaises(ValueError):
            self.exercise(retried=self.observed)
        self.assertEqual(self.run_cli.call_count, 4)

    def test_retry_requires_exact_source_and_fingerprint_of_removed_key(self):
        for i in range(4):
            bad = copy.deepcopy(self.revoked)
            bad["removed"][0][i] = "private"
            with self.subTest(index=i), self.assertRaises(ValueError) as error:
                self.exercise(retried=bad)
            self.assertNotIn("private", str(error.exception))

    def test_retry_preserves_the_other_keys_and_ids(self):
        for change in (dict(ids=[None, "c", "b"]), dict(ids=["a", None, "c"]),
                       dict(ids=[None, None, "c"]), dict(keys=self.plan["keys"][:2]),
                       dict(removed=[]), dict(counts=[5, 4, 2.0, 3])):
            with self.assertRaises(ValueError):
                self.exercise(retried=self.revoked | change)

    def test_changed_export_blocks_retry_after_removal(self):
        def alter(env, binary, action, flag, run, option, path):
            if self.run_cli.call_count == 3:
                path.chmod(0o600)
                path.write_bytes(b"changed")

        self.run_cli.side_effect = alter
        with self.assertRaises(ValueError):
            self.exercise()
        self.assertEqual(self.run_cli.call_count, 3)

    def test_wrong_executable_before_initialization(self):
        self.binary.write_bytes(b"changed")
        with self.assertRaises(probe.snapshot.CheckpointError):
            self.exercise()
        self.cluster.assert_not_called()

    def test_never_execute_a_captured_file(self):
        self.binary = self.source/"unrelated"
        self.binary.write_bytes(b"development build")
        with self.assertRaisesRegex(ValueError, "executable"):
            self.exercise()
        self.cluster.assert_not_called()

    def test_damaged_export_before_initialization(self):
        (self.source/"ce/keys").write_bytes(b"unexpected")
        with self.assertRaises(ValueError):
            self.exercise()
        self.cluster.assert_not_called()

    def test_wrong_or_failed_native_history_before_import(self):
        for entry in (dict(sqlx_sha256="2"*64), dict(successful=1), dict(successful=False)):
            self.history = dict(sqlx_sha256="1"*64, successful=True) | entry
            with self.assertRaisesRegex(ValueError, "SQLx"):
                self.exercise()
        self.run_cli.assert_not_called()

    def test_every_source_mapping_and_public_field_is_required(self):
        for store in ("accounts", "keys"):
            for i in range(len(self.plan[store][0])):
                observed = copy.deepcopy(self.observed)
                observed[store][0][i] = observed[store][1][i] if i else "another"
                with self.subTest(store=store, index=i), self.assertRaises(ValueError):
                    self.exercise(first=observed)

    def test_replay_cannot_change_or_replace_native_ids(self):
        for ids in (None, [], ["a", "a", "b"], ["a", "c", "b"], ["a", "b", "d"], ["a", "b", False]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.exercise(second=dict(self.observed, ids=ids))

    def test_extra_rows_or_disappearing_material_on_second_read(self):
        for change in (dict(counts=[5, 4, 4, 3]), dict(keys=self.observed["keys"][:-1]),
                       dict(accounts=None), dict(counts=[5, 4, 3, 3.0])):
            with self.assertRaises(ValueError):
                self.exercise(second=self.observed | change)

    def test_changed_clone_and_original_fail_final_verification(self):
        for original in (False, True):
            def alter(env, binary, command, flag, run, option, path):
                if command == "import-ssh-keys":
                    target = self.source/"ce/keys" if original else path
                    target.chmod(0o600)
                    target.write_bytes(b"changed")
            self.run_cli.side_effect = alter
            with self.assertRaises(ValueError):
                self.exercise()

    def test_cli_does_not_disclose_diagnostics(self):
        path = self.home/"receipt"
        path.write_bytes(self.e8)
        args = ["--e8", str(path), ledger.digest(self.e8), "--checkpoint", str(self.source),
                "--executable", str(self.binary)]
        for key, value in self.pins.items():
            args.extend(["--" + key, value])
        out = io.StringIO()
        with patch.object(probe, "exercise", side_effect=ValueError("private material")), redirect_stdout(out):
            self.assertEqual(probe.main(args), 2)
        self.assertEqual(ledger.decode(out.getvalue()), dict(invalid=True, behavioral_passes=0, release=False))


if __name__ == "__main__":
    unittest.main()
