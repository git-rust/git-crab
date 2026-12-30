"""Private F03 supervisor and bench processes, simulated Docker, no network."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import lab_driver as driver
import test_lab_driver as fixture
import test_lab_isolation as captures
import lab


# Captures disables subprocesses when simulating the completed runs.
START = subprocess.Popen
HERE = Path(__file__).resolve()


def worker(mode, output):
    import bench

    def wait():
        if mode == "exit":
            raise SystemExit(143)
        if mode == "self":
            signal.raise_signal(signal.SIGTERM)
        if mode == "replaced":
            creator = Path(output).parent / "journal.jsonl.cid"
            replacement = Path(output) / "new"
            replacement.write_bytes(creator.read_bytes())
            replacement.replace(creator)
            (Path(output) / "replaced").touch()
        time.sleep(10)
        raise TimeoutError("test supervisor did not cancel")

    def evidence(out):
        out.mkdir(mode=0o700)
        return dict(gitcrab=fixture.REV, ce=lab.PIN, version="19.6.2", runs={"ce": bench.record("seed")})

    fake = fixture.Laboratory()
    fake.foreign = fake.interrupt = False
    with patch.object(lab, "free_port", side_effect=[12007, 12008]):
        fake.lab = lab.Lab()
    with (patch.object(fixture, "CID", "e"*64),
          patch.object(lab, "docker", side_effect=fake.engine),
          patch.object(lab, "Lab", return_value=fake.lab),
          patch.object(fake.lab, "wait", side_effect=wait),
          patch.object(bench.upstream, "root", return_value=None),
          patch.object(bench.smoke, "BINARY", sys.executable),
          patch.object(bench, "evidence", side_effect=evidence),
          patch.object(sys, "argv", ["bench.py", "--out", output])):
        return bench.main()


def supervisor(mode, metadata, output):
    checks = json.loads(Path(metadata).read_bytes())
    supervise = driver.supervise

    def launch(command, env, timeout):
        out = command[command.index("--out")+1]
        target = [sys.executable, "-B", str(HERE), "worker", mode, out]
        return supervise(target, env, timeout)

    with (patch.object(driver, "preflight", return_value=checks),
          patch.object(driver, "engine_info", return_value=("/private-storage", checks["facts"]["docker_engine"])),
          patch.object(driver, "pg_clients", return_value=checks["facts"]["pg_clients"]),
          patch.object(driver, "git_clients", return_value=checks["facts"]["git_clients"]),
          patch.object(driver, "supervise", side_effect=launch)):
        return driver.main(["run", "--disposable", "--out", output, "--candidate", fixture.REV,
                            "--binary", sys.executable, "--binary-sha256", fixture.CID,
                            "--ce-source", str(Path(output).parent / "ce"), "--timeout", "20"])


class Interruption(captures.Captures):
    def launch(self, mode):
        output = self.root / mode
        metadata = self.roots[2] / "preflight.json"
        command = [sys.executable, "-B", str(HERE), "supervisor", mode, str(metadata), str(output)]
        env = dict(PATH=os.devnull, HOME=str(self.root), TMPDIR=str(self.root))
        with START(command, env=env, cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                   stderr=subprocess.PIPE, start_new_session=True) as proc:
            if mode in ("SIGINT", "SIGTERM", "replaced"):
                journal = output / "journal.jsonl"
                deadline = time.monotonic() + 15
                while proc.poll() is None and time.monotonic() < deadline:
                    if mode == "replaced":
                        marker = output / "db_swap" / "replaced"
                        if marker.exists():
                            marker.unlink()
                            proc.send_signal(signal.SIGTERM)
                            break
                    elif journal.exists() and b'"owned"' in journal.read_bytes():
                        proc.send_signal(signal.Signals[mode])
                        break
                    time.sleep(0.02)
            raw, error = proc.communicate(timeout=30)
        self.assertEqual(error, b"")
        status = json.loads(raw)
        self.assertEqual(status["exit"], proc.returncode)
        self.assertEqual(json.loads((output / "status.json").read_bytes()), status)
        self.assertNotIn(str(self.root), raw.decode())
        events = [json.loads(row)["event"] for row in (output/"journal.jsonl").read_bytes().splitlines()]
        expected = ["allocation", "owned"]
        if mode != "exit":
            expected.append("interrupted")
        if mode != "replaced":
            expected.append("stopped")
        self.assertEqual(events, expected)
        index = self.hashes[2]
        self.args_cli[index-1:index+1] = [str(output), captures.receipt(output, interrupted=True)]
        return status

    def test_scoped_supervisor_signals_leave_the_two_completed_receipts_intact(self):
        for mode, code in (("SIGINT", 130), ("SIGTERM", 143)):
            with self.subTest(mode=mode):
                status = self.launch(mode)
                self.assertEqual(status["exit"], code)
                self.assertEqual(status["shutdown"], dict(trigger=mode, terminate_requested=True, child_exit=143))
                result = self.audit(0)
                self.assertEqual(result["interrupted"]["exit"], code)
                self.assertEqual(result["behavioral_passes"], 0)
                self.assertEqual(result["completed"][1]["legs"]["B"]["startup"], "startup failed")
                self.assertEqual(result["completed"][1]["legs"]["C"]["startup"], "started")

    def test_exit_143_without_a_signal_cannot_satisfy_isolation(self):
        status = self.launch("exit")
        self.audit()
        self.assertEqual(status["exit"], 2)
        self.assertIn("child_error", status["blockers"])

    def test_sigterm_after_creator_replacement_cannot_confirm_scoped_cleanup(self):
        status = self.launch("replaced")
        self.assertEqual(status["exit"], 143)
        self.assertEqual(status["shutdown"], dict(trigger="SIGTERM", terminate_requested=True, child_exit=2))
        self.assertEqual(status["container"], "unverified")
        self.assertIn("container_unverified", status["blockers"])
        self.assertIn("interruption_unverified", status["blockers"])
        self.audit()

    def test_child_sigterm_alone_is_not_a_supervised_interruption(self):
        status = self.launch("self")
        self.assertEqual(status["exit"], 2)
        self.assertIn("child_error", status["blockers"])
        self.assertNotIn("interrupted", status["blockers"])
        self.audit()


if __name__ == "__main__":
    if sys.argv[1:2] == ["worker"]:
        raise SystemExit(worker(*sys.argv[2:]))
    if sys.argv[1:2] == ["supervisor"]:
        raise SystemExit(supervisor(*sys.argv[2:]))
    unittest.main()
