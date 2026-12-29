"""Exercise the inherited Developer CLI examples on disposable local Git receivers."""
import argparse
import os
from pathlib import Path
import subprocess
import tarfile

import ledger
import rspec
import rspec_inherited as inherited

MAPPING = {
    inherited.SPEC + "[1:1:1:1]": (30, "parent"),
    inherited.SPEC + "[1:1:2:1]": (97, "subgroup"),
}
HARNESS = Path(__file__).with_suffix(".rb").resolve()
MODES = ("expected", "reversed", "message")


def expected(mode):
    ledger.require(mode in MODES, "unknown control")
    rows = []
    for name, (line, membership) in MAPPING.items():
        accepted = (membership == "parent") != (mode == "reversed")
        decision = "accepted" if accepted else "wrong_text" if mode == "message" else "denied"
        failure = mode == "reversed" or decision == "wrong_text"
        rows.append(dict(id=name, line=line, state="failed" if failure else "passed",
                         operation=dict(operation="push", membership=membership, decision=decision,
                                        git_state_checked=True),
                         failure="RSpec::Expectations::ExpectationNotMetError" if failure else None))
    return rows


def check(mode, code, rows):
    want = expected(mode)
    ledger.require(type(code) is int and code == (0 if mode == "expected" else 1)
                   and isinstance(rows, list) and all(isinstance(row, dict) for row in rows)
                   and ledger.encode(sorted(rows, key=lambda row: row["id"])) == ledger.encode(want),
                   "inconsistent CLI control")


def controls(qa, env, report):
    env = dict(env, GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0", GIT_DEFAULT_HASH="sha1")
    report["stage"] = "git"
    report["git"] = rspec.command(["git", "--version"], qa, env, "git").decode().strip()
    entry = inherited.SPEC + "[" + ",".join(key.split("[")[1][:-1] for key in MAPPING) + "]"
    for mode in MODES:
        report["stage"] = mode
        out = qa.parent / (mode + ".json")
        command = ["bundle", "exec", "rspec", "--options", "/dev/null", "--seed", "20261",
                   "--require", str(HARNESS), "--format", "InheritedResults", "--out", str(out), entry]
        process = subprocess.run(command, cwd=qa, env=dict(env, BENCHMARK_REPLY=mode),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
        rows = ledger.decode(ledger.read_file(out.parent, out.name))
        check(mode, process.returncode, rows)
        report["controls"][mode] = sorted(rows, key=lambda row: row["id"])


def summary(scope):
    header = inherited.summary(scope)
    header.update(transport="local_file_git", controls={}, push_helper_sha256=ledger.digest(HARNESS.read_bytes()),
                  mode="upstream_cli_expectation_control", git_server="synthetic_bare_receiver")
    return header


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "scope", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists() or args.out.is_symlink() or any(
            args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.scope, args.ce_source)):
        parser.error("keep new evidence outside source trees")
    os.umask(0o077)
    scope, plan = rspec.read_plan(args.scope)
    report = summary(scope)
    try:
        inherited.execute(args.ce_source, plan, report, mapping=MAPPING, run_controls=controls)
        ledger.require(tuple(report["controls"]) == MODES, "missing controls")
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError):
        report.update(status="blocked")
    else:
        report.update(status="controls_verified", stage="done")
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(ledger.encode({key: value for key, value in report.items() if key != "controls"}).decode().strip())
    return int(report["status"] != "controls_verified")


if __name__ == "__main__":
    raise SystemExit(main())
