from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import ledger
import rest_series as suite


class Series(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.args = SimpleNamespace(
            source_sha="a" * 40,
            binary_sha256="b" * 64,
            scope_receipt="d" * 64,
            out=self.root / "out",
            scope=self.root / "scope",
            ce_source=self.root / "ce",
            binary=self.root / "server",
        )
        self.driver = "c" * 40
        self.report = dict(
            stage="finished",
            paired=False,
            behavioral_passes=0,
            blocked_legs=list(ledger.LEGS),
            source_sha_declared=self.args.source_sha,
            binary_sha256=self.args.binary_sha256,
            driver_sha=self.driver,
            driver_dirty=False,
            ce_sha=ledger.CE,
        )

    def test_driver_set(self):
        self.assertEqual(set(suite.DRIVERS), set(suite.index.MODULES) - {"oci"})
        for name in suite.DRIVERS.values():
            self.assertTrue(Path(__file__).with_name(name + ".py").is_file())

    def test_no_remote_or_existing_output(self):
        with patch.dict("os.environ", {"BASE_URL": "https://example.invalid"}):
            with self.assertRaisesRegex(ValueError, "local fixtures"):
                suite.preflight(self.args)
        self.args.out.mkdir()
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "fresh private"):
                suite.preflight(self.args)

    def test_reject_binary_change(self):
        self.args.binary.write_bytes(b"fixture")
        self.args.binary.chmod(0o700)
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "wrong binary"):
                suite.preflight(self.args)

    def test_bad_receipts_cannot_be_indexed(self):
        self.args.out.mkdir()
        for change in (
            dict(driver_dirty=True),
            dict(behavioral_passes=1),
            dict(paired=True),
            dict(stage="starting"),
            dict(driver_sha="a" * 40),
            dict(binary_sha256="a" * 64),
            dict(source_sha_declared="b" * 40),
            dict(fault="ValueError"),
            dict(blocked_legs=[]),
        ):
            with self.subTest(change=change):
                (self.root / "report.json").write_bytes(
                    ledger.encode(self.report | change)
                )
                with self.assertRaises(ValueError):
                    suite.admit(
                        self.args, self.driver, "content", 0, self.root, self.args.out
                    )
                self.assertEqual(list(self.args.out.iterdir()), [])

    def test_difference_kept_but_no_pass(self):
        self.args.out.mkdir()
        raw = ledger.encode(self.report)
        (self.root / "report.json").write_bytes(raw)
        with patch.object(suite.index.adapters, "parse") as parse:
            digest = suite.admit(
                self.args, self.driver, "reviews", 1, self.root, self.args.out
            )
        parse.assert_called_once_with("reviews", self.report, None)
        self.assertEqual(digest, ledger.digest(raw))
        self.assertEqual((self.args.out / "reviews.json").read_bytes(), raw)

    def test_users_require_sidecar(self):
        self.args.out.mkdir()
        work = self.root / "users"
        work.mkdir()
        (work / "status.json").write_bytes(ledger.encode(self.report))
        with self.assertRaisesRegex(ValueError, "sidecar"):
            suite.admit(self.args, self.driver, "users", 0, self.root, self.args.out)
        (work / "review.jsonl").write_bytes(b"{}\n")
        with patch.object(suite.index.adapters, "parse") as parse:
            suite.admit(self.args, self.driver, "users", 0, self.root, self.args.out)
        parse.assert_called_once_with("users", self.report, [{}])
        self.assertEqual((self.args.out / "user-routes.jsonl").read_bytes(), b"{}\n")

    def test_fatal_exit_never_uses_saved_report(self):
        with self.assertRaisesRegex(ValueError, "driver error"):
            suite.admit(self.args, self.driver, "wiki", 2, self.root, self.args.out)

    def test_isolated_failures_continue_without_a_selector_receipt(self):
        with (
            patch.object(suite, "preflight", return_value=self.driver),
            patch.object(
                suite,
                "launch",
                side_effect=[OSError("private"), *([2] * (len(suite.DRIVERS) - 1))],
            ) as child,
            patch.object(suite.index, "run") as build,
            patch("builtins.print"),
        ):
            self.assertEqual(suite.run(self.args), 2)
        build.assert_not_called()
        self.assertEqual(child.call_count, len(suite.DRIVERS))
        raw = (self.args.out / "series.json").read_bytes()
        self.assertNotIn(b"private", raw)
        result = ledger.decode(raw)
        self.assertNotIn("selector_receipt", result)
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertEqual([r["module"] for r in result["modules"]], list(suite.DRIVERS))

    def test_selector_receipt_must_include_exact_reports(self):
        with (
            patch.object(suite, "preflight", return_value=self.driver),
            patch.object(suite, "launch", return_value=0),
            patch.object(suite, "admit", return_value="f" * 64),
            patch.object(suite.index, "run", return_value={"reports": []}),
            patch("builtins.print"),
            self.assertRaisesRegex(ValueError, "inconsistent index"),
        ):
            suite.run(self.args)
        self.assertFalse((self.args.out / "series.json").exists())


if __name__ == "__main__":
    unittest.main()
