"""Negative controls for the pinned upstream QA CLI examples."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ledger
import rspec
import rspec_inherited as inherited
import rspec_push as push


class Push(unittest.TestCase):
    def test_pinned_ids_partition_the_source_file(self):
        names = {name for name in rspec.pinned() if name.startswith(inherited.SPEC + "[")}
        self.assertEqual(len(names), 6)
        self.assertEqual(push.MAPPING.keys() | inherited.MAPPING.keys(), names)
        self.assertEqual(list(push.MAPPING.values()), [(30, "parent"), (97, "subgroup")])

    def test_expected_inverse_and_message_are_distinct(self):
        for mode, decisions, failures in (
            ("expected", ["accepted", "denied"], []),
            ("reversed", ["denied", "accepted"], [30, 97]),
            ("message", ["accepted", "wrong_text"], [97]),
        ):
            with self.subTest(mode=mode):
                rows = push.expected(mode)
                self.assertEqual([r["operation"]["decision"] for r in rows], decisions)
                self.assertEqual([r["line"] for r in rows if r["state"] == "failed"], failures)
                push.check(mode, int(bool(failures)), rows[::-1])

    def test_missing_duplicate_unexpected_or_filtered_cannot_pass(self):
        rows = push.expected("expected")
        for bad in ([], rows[:1], rows[:1] * 2, rows * 2, [*rows, {"id": "extra"}],
                    [rows[0], rows[1] | dict(state="pending")]):
            with self.assertRaises(ValueError):
                push.check("expected", 0, bad)

    def test_must_fail_at_the_upstream_expectation(self):
        rows = push.expected("message")
        for changed in (dict(failure="RuntimeError"), dict(state="passed"), dict(line=97.0),
                        dict(operation=rows[1]["operation"] | dict(decision="denied")),
                        dict(operation=rows[1]["operation"] | dict(git_state_checked=1))):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                push.check("message", 1, [rows[0], rows[1] | changed])
        for code in (True, 0, 2):
            with self.assertRaises(ValueError):
                push.check("message", code, rows)
        with self.assertRaises(ValueError):
            push.check("reversed", 1, rows)

    def test_protocol_and_selected_examples_are_pinned(self):
        with tempfile.TemporaryDirectory() as work, patch.object(rspec, "command", return_value=b"git version 2"):
            root = Path(work)
            state = {"controls": {}}
            for mode in push.MODES:
                (root / (mode + ".json")).write_bytes(ledger.encode(push.expected(mode)))
            with patch("rspec_push.subprocess.run") as start:
                start.side_effect = [type("Process", (), {"returncode": code}) for code in (0, 1, 1)]
                push.controls(root / "qa", {}, state)
            self.assertEqual(list(state["controls"]), list(push.MODES))
            self.assertEqual(start.call_count, 3)
            for call, mode in zip(start.call_args_list, push.MODES, strict=True):
                env = call.kwargs["env"]
                self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")
                self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
                self.assertEqual(env["BENCHMARK_REPLY"], mode)
                self.assertEqual(call.args[0][-1], inherited.SPEC + "[1:1:1:1,1:1:2:1]")

    def test_missing_git_does_not_credit_a_control(self):
        state = {"controls": {}}
        with patch.object(rspec, "command", side_effect=FileNotFoundError), self.assertRaises(FileNotFoundError):
            push.controls(Path("qa"), {}, state)
        self.assertEqual(state, {"stage": "git", "controls": {}})

    def test_real_git_and_synthetic_receiver_do_not_grant_product_credit(self):
        summary = push.summary(dict(gitcrab_sha="1" * 40, plan_sha256="b" * 64, approved=True))
        self.assertEqual(summary["transport"], "local_file_git")
        self.assertEqual(summary["git_server"], "synthetic_bare_receiver")
        self.assertEqual(summary["product_attempts"], 0)
        self.assertEqual(summary["behavioral_passes"], 0)
        self.assertIs(summary["pair_verified"], False)


if __name__ == "__main__":
    unittest.main()
