"""Offline checks for exchange clock continuity across processes."""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
import unittest


BOOT = Path("/proc/sys/kernel/random/boot_id")
ATTEMPT = "a" * 32
MS = 1_000_000


@unittest.skipUnless(
    hasattr(time, "CLOCK_BOOTTIME") and BOOT.is_file(),
    "Linux CLOCK_BOOTTIME and boot_id required",
)
class ExchangeClock(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.directory = Path(private.name)
        self.source = self.directory / "input.json"
        self.journal = self.directory / "clock.jsonl"

    def invoke(self, *args, attempt=ATTEMPT):
        return subprocess.run(
            ["bash", "-c", 'source tools/e8/exchange.sh && e8_clock_ms "$@"', "exchange-clock", *args],
            cwd=Path(__file__).resolve().parents[2], umask=0,
            env={"PATH": os.defpath, "LC_ALL": "C", "E8_A": str(self.source), "E8_PAIR_ID": attempt},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        )

    def sample(self, *args):
        clock = time.CLOCK_BOOTTIME
        prefix = self.journal.read_bytes() if self.journal.exists() else b""
        before = time.clock_gettime_ns(clock)
        result = self.invoke(*args)
        after = time.clock_gettime_ns(clock)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"^[0-9]+\n\Z")
        self.assertTrue(self.journal.is_file(), "clock.jsonl missing after successful sample")
        self.assertEqual(stat.S_IMODE(self.journal.stat().st_mode) & 0o077, 0)
        data = self.journal.read_bytes()
        self.assertTrue(data.startswith(prefix), "earlier readings changed")
        self.assertTrue(data.endswith(b"\n"))
        self.assertEqual(data.count(b"\n"), prefix.count(b"\n") + 1)
        row = json.loads(data[len(prefix):])
        self.assertEqual(row["event"], "start" if args else "sample")
        self.assertEqual(row["attempt"], ATTEMPT)
        self.assertEqual(row["boot_id"], BOOT.read_text().strip())
        self.assertEqual(row["clock"], "CLOCK_BOOTTIME")
        self.assertIs(type(row["resolution_ns"]), int)
        self.assertEqual(row["resolution_ns"], round(time.clock_getres(clock) * 1_000_000_000))
        self.assertTrue(0 < row["resolution_ns"] <= MS)
        self.assertIs(type(row["ns"]), int)
        self.assertTrue(before <= row["ns"] <= after)
        self.assertEqual(int(result.stdout), row["ns"] // MS)
        return row

    def reject(self, *args, attempt=ATTEMPT):
        previous = self.journal.read_bytes() if self.journal.exists() else None
        result = self.invoke(*args, attempt=attempt)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.journal.read_bytes() if self.journal.exists() else None, previous)

    def test_restart_keeps_start_and_includes_process_gap(self):
        start = self.sample("start")
        self.assertEqual(list(self.directory.iterdir()), [self.journal])
        self.reject("start")
        self.source.write_text(json.dumps({"exchange": {"checkpoint": {
            "attempt": ATTEMPT, "fence_start_ms": start["ns"] // MS,
        }}}))
        self.reject("start")
        self.reject(attempt="b" * 32)
        time.sleep(0.010)
        first = self.sample()
        self.assertGreaterEqual(first["ns"] - start["ns"], 10 * MS)
        self.assertGreater(self.sample()["ns"], first["ns"])

    def test_missing_or_inconsistent_start_never_resets_the_window(self):
        self.reject()
        start = self.sample("start")
        later = self.sample()
        self.journal.unlink()
        self.reject()
        self.journal.touch(mode=0o600)
        for reason, rows in (
            ("missing start", [later]),
            ("reboot", [dict(start, boot_id="00000000-0000-0000-0000-000000000000")]),
            ("changed clock", [dict(start, clock="CLOCK_MONOTONIC")]),
            ("coarse clock", [dict(start, resolution_ns=MS + 1)]),
            ("backward sample", [start, dict(later, ns=start["ns"] - 1)]),
            ("clock regressed", [start, dict(later, ns=later["ns"] + 3_600_000 * MS)]),
        ):
            with self.subTest(reason=reason):
                self.journal.write_text("".join(json.dumps(row) + "\n" for row in rows))
                self.reject()


if __name__ == "__main__":
    unittest.main()
