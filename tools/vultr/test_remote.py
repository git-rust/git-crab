import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SSH = r"""#!/bin/bash
printf '%s\n' "$@" >> ssh-args
echo mock-private-output >&2
case ${!#} in
    true|*cloud-init*) ;;
    *systemd-run*)
        printf 'cgroup\nclients\n' > progress
        if [[ $MODE == performance ]]; then exit 130; fi
        printf 'smoke\ncompleted\n' >> progress ;;
    */gc-run/stages*) cat progress ;;
    */gc-run/paired*|*report.json*) echo attempted > collect; exit 1 ;;
    *bash*|*tar*) cat >/dev/null ;;
    *) exit 99 ;;
esac
"""


class Remote(unittest.TestCase):
    def exercise(self, mode, status, *, missing=None):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "tools").symlink_to(Path(__file__).resolve().parents[1])
            # Use a closed PATH so a missing stub can never fall back to a real SSH client.
            for name in ("bash", "python3", "grep", "cat", "cut", "sha256sum", "tar"):
                (root / name).symlink_to(shutil.which(name))
            for name, script in [("ssh", SSH), ("git", '#!/bin/bash\necho "$GITHUB_SHA"\n')]:
                (root / name).write_text(script)
                (root / name).chmod(0o700)
            base = root / "vultr"
            base.mkdir()
            host = "192.0.2.1 ssh-ed25519 mock\n"
            for name, data in {"ip": "192.0.2.1\n", "known_hosts": host, "client": "mock-key"}.items():
                if name != missing:
                    (base / name).write_text(data)
            if mode == "performance":
                release = root / "target/release"
                (release / "examples").mkdir(parents=True)
                for name in ("forge-server", "examples/e7", "examples/e8", "examples/e8_ci"):
                    (release / name).write_bytes(b"fixture")
                digest = hashlib.sha256(b"fixture").hexdigest()
                (root / "candidate.sha256").write_text(f"{digest}  target/release/forge-server\n")
            summary = root / "summary"
            env = dict(PATH=work, RUNNER_TEMP=work, MODE=mode, GITHUB_STEP_SUMMARY=str(summary),
                       GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch",
                       GITHUB_SHA="a" * 40, CANDIDATE_SHA=("a" if mode == "smoke" else "b") * 40)
            run = subprocess.run(["bash", "tools/vultr/remote.sh"], cwd=root, env=env,
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(run.returncode, status, run.stderr)
            if missing:
                self.assertFalse((root / "ssh-args").exists())
                self.assertFalse((root / "benchmark.json").exists())
                return None
            args = (root / "ssh-args").read_text().splitlines()
            for value in (str(base / "client"), "StrictHostKeyChecking=yes", "GlobalKnownHostsFile=/dev/null",
                          f"UserKnownHostsFile={base}/known_hosts", "HostKeyAlgorithms=ssh-ed25519", "root@192.0.2.1"):
                self.assertIn(value, args)
            self.assertEqual((base / "known_hosts").read_text(), host)
            self.assertTrue(any("/bin/bash tools/vultr/run.sh" in arg for arg in args))
            self.assertFalse((root / "collect").exists())
            report = (root / "benchmark.json").read_text()
            self.assertIn("mock-private-output", (base / "ssh.log").read_text())
            self.assertNotIn("mock-private-output", run.stdout + run.stderr + report + summary.read_text())
            return json.loads(report)

    def test_missing_provisioning_files_stop_before_ssh(self):
        for name in ("ip", "known_hosts", "client"):
            with self.subTest(name):
                self.exercise("smoke", 1, missing=name)

    def test_smoke(self):
        report = self.exercise("smoke", 0)
        self.assertTrue(report["workload_passed"])
        self.assertEqual(report["last_stage"], "completed")

    def test_interrupted_clients_skip_result_collection(self):
        report = self.exercise("performance", 130)
        self.assertFalse(report["workload_passed"])
        self.assertEqual(report["last_stage"], "clients")
        self.assertEqual(report["checks"]["clients"], "failed")
        self.assertEqual(report["checks"]["paired"], "skipped")
        self.assertNotIn("e8", report)


if __name__ == "__main__":
    unittest.main()
