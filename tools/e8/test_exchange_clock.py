"""Offline checks for exchange clock continuity across processes."""
import json
import os
from pathlib import Path
import signal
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

    def invoke(self, *args, attempt=ATTEMPT, interrupt=False):
        env = {"PATH": os.defpath, "LC_ALL": "C", "E8_A": str(self.source)}
        if attempt is not None:
            env["E8_PAIR_ID"] = attempt
        script = 'source tools/e8/exchange.sh && e8_clock_ms "$@"'
        if interrupt:
            script += ' && kill -TERM "$$"'
        return subprocess.run(
            ["bash", "-c", script, "exchange-clock", *args],
            cwd=Path(__file__).resolve().parents[2], umask=0,
            env=env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        )

    def sample(self, *args, attempt=ATTEMPT, interrupt=False):
        clock = time.CLOCK_BOOTTIME
        prefix = self.journal.read_bytes() if self.journal.exists() else b""
        before = time.clock_gettime_ns(clock)
        result = self.invoke(*args, attempt=attempt, interrupt=interrupt)
        after = time.clock_gettime_ns(clock)
        self.assertEqual(result.returncode, -signal.SIGTERM if interrupt else 0, result.stderr)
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

    def test_resume_from_checkpoint_without_pair_id(self):
        start = self.sample("start")
        fence = start["ns"] // MS
        checkpoint = {"attempt": ATTEMPT, "fence_start_ms": fence}
        self.source.write_text(json.dumps({"exchange": {"checkpoint": checkpoint}}))
        resumed = self.sample(attempt=None)
        self.assertGreater(resumed["ns"], start["ns"])
        for change in ({"attempt": "b" * 32}, {"fence_start_ms": fence + 1}):
            with self.subTest(change=change):
                self.source.write_text(json.dumps({"exchange": {"checkpoint": checkpoint | change}}))
                self.reject(attempt=None)

    def test_interrupted_measurement_resumes_from_saved_start(self):
        start = self.sample("start", interrupt=True)
        self.source.write_text(json.dumps({"exchange": {"checkpoint": {
            "attempt": ATTEMPT, "fence_start_ms": start["ns"] // MS,
        }}}))
        self.reject("start", attempt=None)
        time.sleep(0.010)
        resumed = self.sample(attempt=None)
        self.assertGreaterEqual(resumed["ns"] - start["ns"], 10 * MS)

        _, _, samples = self.journal.read_bytes().partition(b"\n")
        self.journal.write_bytes(samples)
        self.reject(attempt=None)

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


class ResumeExit(unittest.TestCase):
    def test_clock_failure_preserves_interrupted_report(self):
        script = """
            source tools/e8/exchange.sh || exit 1
            monitors=()
            active=()
            running=0
            e8_bridge_stop() { return 0; }
            e8_collect() { echo '{}'; }
            E8_EXE=/bin/true
            e8_results=$1
            step=$2
            reads_verified=$3
            writes_verified=$4
            false
            e8_resume_exit
        """
        for step, reads, writes, expected_reads in (
            ("inherited reads", "", "null", None),
            ("inherited edits", "4100", "", 4100),
        ):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                checkpoint = {"attempt": ATTEMPT, "fence_start_ms": 3100}
                source = {"rounds": {"B": None}, "exchange": {"checkpoint": checkpoint, "resume": {}}}
                (root / "input.json").write_text(json.dumps(source))
                result = subprocess.run(
                    ["bash", "-c", script, "resume-exit", work, step, reads, writes],
                    cwd=Path(__file__).resolve().parents[2],
                    env={"PATH": os.environ["PATH"], "LC_ALL": "C", "E8_PAIR_ID": ATTEMPT},
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
                )
                self.assertNotEqual(result.returncode, 0)
                raw = (root / "final.json").read_text()
                self.assertTrue(raw.strip(), result.stderr)
                report = json.loads(raw)
                self.assertEqual(report["error"], step)
                exchange = report["exchange"]
                self.assertEqual(exchange["round_b"], "interrupted")
                self.assertEqual(exchange["checkpoint"], checkpoint)
                self.assertEqual(exchange["resume"]["attempt"], ATTEMPT)
                self.assertEqual(exchange["resume"]["reads_verified_ms"], expected_reads)
                self.assertIsNone(exchange["resume"]["writes_verified_ms"])


if __name__ == "__main__":
    unittest.main()
