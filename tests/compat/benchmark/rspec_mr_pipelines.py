"""Run 13 original QA cases for MR pipelines with controlled observations."""
import argparse
import os
from pathlib import Path
import subprocess
import tarfile

import ledger
import rspec
import rspec_inherited as native

SPEC = "./qa/specs/features/api/4_verify/prevent_duplicate_mr_pipelines_spec.rb"
BLOB = "e96190bef2dfc954c8e1a74bf902983d81ae6779"
HARNESS = Path(__file__).with_suffix(".rb").resolve()
MODES = ("expected", "completed", "reversed", "unsupported")
PUSH = "push"
MR = "merge_request_event"
WAIT = "ci_still_running"
BLOCKED = "ci_must_pass"
EXPECTATION = "RSpec::Expectations::ExpectationNotMetError"
GATING = "QA::Support::Repeater::WaitExceededError"
SETTING = "QA::Resource::Errors::ResourceUpdateFailedError"
# RSpec scoped ID, definition, inclusion, workflow, requested skip, push or gating expectation.
CASES = (
    ("1:1:1:1:1:1", 39, 62, "default", False, (PUSH,)),
    ("1:1:1:2:1:1", 24, 70, "default", True, (MR,)),
    ("1:1:1:2:2:1", 77, None, "default", True, WAIT),
    ("1:1:2:1:1:1", 10, 101, "both", False, (PUSH, MR)),
    ("1:1:2:2:1:1", 24, 109, "both", True, (MR,)),
    ("1:1:3:1:1:1", 24, 126, "mr", False, (MR,)),
    ("1:1:3:2:1:1", 24, 134, "mr", True, (MR,)),
    ("1:1:3:2:2:1", 141, None, "mr", True, WAIT),
    ("1:1:4:1:1:1", 39, 164, "branch", False, (PUSH,)),
    ("1:1:4:2:1", 172, None, "branch", True, ()),
    ("1:1:4:2:2:1", 188, None, "branch", True, BLOCKED),
    ("1:1:5:1:1:1", 10, 205, "invalid", False, (PUSH, MR)),
    ("1:1:5:2:1:1", 24, 213, "invalid", True, (MR,)),
)
MAPPING = {f"{SPEC}[{suffix}]": case for suffix, *case in CASES}


def config(profile):
    """Match the pinned QA inputs byte-for-byte. This runner never schedules a job."""
    if profile == "invalid":
        return "invalid: yaml: [content\n"
    job = 'test_job:\n  script: echo "hello"\n'
    if profile == "default":
        return job
    rules = {"branch": ["CI_COMMIT_BRANCH"], "mr": ["CI_MERGE_REQUEST_IID"],
             "both": ["CI_MERGE_REQUEST_IID", "CI_COMMIT_BRANCH"]}
    return "workflow:\n  rules:\n" + "".join("    - if: $" + name + "\n" for name in rules[profile]) + "\n" + job


def expected(mode):
    ledger.require(mode in MODES, "unexpected CI control")
    rows = []
    for key, (line, included, profile, skip, result) in sorted(MAPPING.items()):
        unsupported = mode == "unsupported" and skip
        bad = mode == "reversed"
        gating = isinstance(result, str)
        actions = ["config"] + (["graphql"] if skip else [])
        sources = status = failure = None
        if unsupported:
            failure = SETTING
        elif gating:
            actions.extend(["require_success", "mr", "prepare"])
            if bad:
                status = WAIT if result == BLOCKED else BLOCKED
                failure = EXPECTATION if result == BLOCKED else GATING
            else:
                status = "mergeable" if mode == "completed" and result == WAIT else result
        else:
            actions.extend(["mr", "update"])
            sources = list(result)
            if bad:
                sources = {0: [PUSH], 1: [PUSH, MR], 2: [PUSH, PUSH]}[len(result)]
                failure = EXPECTATION
        observed = dict(skip=skip and not unsupported, gate=gating and not unsupported, sources=sources,
                        status=status, actions=actions, yaml=ledger.digest(config(profile).encode()))
        rows.append(dict(id=key, line=line, inclusion=[included] if included else [], observed=observed,
                         state="failed" if failure else "passed", failure=failure))
    return rows


def check(mode, code, rows):
    want = expected(mode)
    ledger.require(type(code) is int and code == int(any(row["failure"] for row in want))
                   and isinstance(rows, list) and all(isinstance(row, dict) for row in rows)
                   and ledger.encode(sorted(rows, key=lambda row: row["id"])) == ledger.encode(want),
                   "missing, stale or incorrectly failing QA case")


def controls(qa, env, report):
    for mode in MODES:
        report["stage"] = mode
        out = qa.parent / (mode + ".json")
        command = ["bundle", "exec", "rspec", "--options", "/dev/null", "--seed", "20261",
                   "--require", str(HARNESS), "--format", "PipelineResults", "--out", str(out), SPEC]
        process = subprocess.run(command, cwd=qa, env=dict(env, BENCHMARK_REPLY=mode),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
        rows = ledger.decode(ledger.read_file(out.parent, out.name))
        check(mode, process.returncode, rows)
        report["controls"][mode] = sorted(rows, key=lambda row: row["id"])


def summary(scope):
    return dict(version=1, mode="upstream_ci_expectation_control", driver="qa", transport="in_memory",
                ce_sha=ledger.CE, gitcrab_sha=scope["gitcrab_sha"], scope_approved=scope["approved"],
                scope_sha256=ledger.digest(ledger.encode(scope)), plan_sha256=scope["plan_sha256"],
                source_blob=BLOB, helper_sha256=ledger.digest(HARNESS.read_bytes()),
                fixture_sha256=ledger.digest(native.HARNESS.read_bytes()), ruby=rspec.RUBY, bundler=rspec.BUNDLER,
                gems_sha256=rspec.GEMS, feature_flags=[], role="synthetic_project_creator",
                controls={}, product_attempts=0, behavioral_passes=0, pair_verified=False)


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
        report["stage"] = "inventory"
        ledger.require({key for key in plan if key.startswith(SPEC + "[")} == MAPPING.keys(), "wrong selection")
        native.execute(args.ce_source, plan, report, mapping=MAPPING, run_controls=controls, spec=SPEC, blob=BLOB)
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
