"""Run exact, paired contracts in a new private CE lab. No endpoint or credentials are accepted."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from ce_lab import VERSION, disposable, require, run

ROOT = Path(__file__).resolve().parents[1]
REBASE = "merge_request_versions::rebase::paired_rebase_replays_the_topic_or_reports_conflict_without_moving_refs"
CASES = {
    "summary": ("summary.empty", "summary.stars-topics", "summary.plain", "summary.markdown", "summary.fallback"),
    "dom": ("dom.empty", "dom.markdown-anonymous", "dom.markdown-reporter",
            "dom.plain-anonymous", "dom.plain-reporter", "dom.private", "dom.revoked"),
    "rebase": ("rebase.clean-denied", "rebase.clean", "rebase.conflict-denied", "rebase.conflict"),
}
RUST = {"rebase": REBASE}
PROFILES = {"readme": ("summary", "dom"), "rebase": ("rebase",)}


def stage(name, side, expected):
    print(json.dumps({"stage": name, "side": side, "expected": expected}), flush=True)


def evidence(name, side, output, code):
    expected = CASES[name]
    if name == "summary" and side == "forge":
        expected += ("summary.activity",)
    seen = re.findall(r"^CE_CASE ([^\r\n]+)$", output, re.M)
    valid = tuple(seen) == expected
    if name in RUST:
        summaries = re.findall(r"^test result: .*", output, re.M)
        valid = valid and len(summaries) == 1 and summaries[0].startswith(
            "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; ")
    confirmed = 0
    for actual, wanted in zip(seen, expected):
        if actual != wanted:
            break
        confirmed += 1
    # Never include arbitrary text from a command, assertion, HTTP response or environment.
    row = {"stage": name, "side": side, "expected": len(expected), "observed": len(seen),
           "confirmed": confirmed, "passed": code == 0 and valid}
    if not row["passed"]:
        row["failed_at"] = expected[confirmed] if confirmed < len(expected) else "completion"
    return row


def server_test():
    artifacts = run("cargo", "test", "--offline", "--locked", "--test", "server", "--no-run",
                    "--message-format=json", timeout=600)
    executable, = [Path(row["executable"]) for row in map(json.loads, artifacts.splitlines())
                   if row.get("reason") == "compiler-artifact" and row["target"]["name"] == "server"
                   and row["target"]["kind"] == ["test"] and row.get("executable")]
    require(executable.is_file() and executable.resolve().is_relative_to(ROOT / "target/debug"))
    return executable


def environment(private, side):
    # The candidate gets neither the relay address nor any CE fixture secrets.
    env = {key: value for key, value in private.items() if key in {
        "PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "NO_PROXY", "no_proxy", "PLAYWRIGHT_BROWSERS_PATH"}}
    if side == "ce":
        env.update({key: private[key] for key in ("QA_TOKEN", "QA_USERNAME", "QA_PEER_TOKEN",
                                                "QA_PEER_USERNAME", "QA_PEER_PASSWORD", "FORGE_TEST_CE_URL")})
    elif side != "forge":
        raise ValueError("unknown side")
    return env


def check(name, side, env, executable):
    if name in RUST:
        command = [executable, "--ignored", "--exact", RUST[name], "--nocapture"]
    else:
        command = [sys.executable, "-B", "tests/compat/project_summary.py"]
        if side == "ce":
            command += ["--base", env["FORGE_TEST_CE_URL"]]
        if name == "dom":
            command.append("--browser")
    stage(name, side, len(CASES[name]) + int(name == "summary" and side == "forge"))
    try:
        proc = subprocess.run(command, env=env, capture_output=True, timeout=600)
        output, code = proc.stdout, proc.returncode
    except subprocess.TimeoutExpired as failure:
        output, code = failure.stdout or b"", 124
    result = evidence(name, side, output.decode(errors="replace"), code)
    print(json.dumps(result), flush=True)
    return result["passed"]


def exercise(profile):
    os.chdir(ROOT)
    revision = run("git", "rev-parse", "HEAD").strip()
    require(re.fullmatch(r"[a-f0-9]{40}", revision))
    require(revision == os.environ.get("GITHUB_SHA") and os.environ.get("GITHUB_REF") == "refs/heads/main")
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch")
    executable = server_test() if profile != "readme" else None
    with open(ROOT / "target/debug/forge-server", "rb") as binary:
        digest = hashlib.file_digest(binary, "sha256").hexdigest()
    results = []
    with disposable(peer=True) as private:
        for name in PROFILES[profile]:
            for side in ("forge", "ce"):
                results.append(check(name, side, environment(private, side), executable))
    expected = len(PROFILES[profile]) * 2
    print(json.dumps({"profile": profile, "candidate": revision, "binary_sha256": digest,
                      "ce": VERSION[0], "revision": VERSION[1], "completed_stages": sum(results),
                      "expected_stages": expected, "skipped": expected - len(results)}))
    require(len(results) == expected and all(results))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=PROFILES)
    try:
        exercise(parser.parse_args().profile)
    except Exception:
        sys.exit("Isolated CE profile failed. Missing evidence or unverified cleanup blocks completion.")
