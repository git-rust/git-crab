"""Run native CE QA expectations for inherited writes with an in-memory transport."""
import argparse
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile

import ledger
import rspec

SPEC = "./qa/specs/features/api/9_tenant_scale/user_inherited_access_spec.rb"
BLOB = "b1729484be56edbba468ec85281a331cfc660e13"
MAPPING = {
    SPEC + "[1:1:1:2]": (45, "parent", "file"),
    SPEC + "[1:1:1:3]": (61, "parent", "commit"),
    SPEC + "[1:1:2:2]": (112, "subgroup", "file"),
    SPEC + "[1:1:2:3]": (123, "subgroup", "commit"),
}
HARNESS = Path(__file__).with_suffix(".rb").resolve()


def expected(mode):
    ledger.require(mode in ("expected", "reversed"), "unknown control")
    normal = mode == "expected"
    return [
        dict(id=name, line=line, state="passed" if normal else "failed",
             operation=dict(operation=kind, membership=membership,
                            status=201 if (membership == "parent") == normal else 403),
             failure=None if normal else "RSpec::Expectations::ExpectationNotMetError")
        for name, (line, membership, kind) in MAPPING.items()
    ]


def check(mode, code, rows):
    want = expected(mode)
    ledger.require(type(code) is int and code == (0 if mode == "expected" else 1)
                   and isinstance(rows, list) and all(isinstance(row, dict) for row in rows)
                   and ledger.encode(sorted(rows, key=lambda row: row["id"])) == ledger.encode(want),
                   "inconsistent control")


def controls(qa, env, report):
    entry = SPEC + "[" + ",".join(key.split("[")[1][:-1] for key in MAPPING) + "]"
    for mode in ("expected", "reversed"):
        report["stage"] = mode
        out = qa.parent / (mode + ".json")
        command = ["bundle", "exec", "rspec", "--options", "/dev/null", "--seed", "20261",
                   "--require", str(HARNESS), "--format", "InheritedResults", "--out", str(out), entry]
        process = subprocess.run(command, cwd=qa, env=dict(env, BENCHMARK_REPLY=mode),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
        check(mode, process.returncode, ledger.decode(ledger.read_file(out.parent, out.name)))


def execute(source, plan, report, *, mapping=MAPPING, run_controls=controls, spec=SPEC, blob=BLOB):
    def git(*args):
        return rspec.command(["git", "--no-lazy-fetch", "--no-replace-objects", *args], source, None, "git")

    report["stage"] = "source"
    ledger.require(git("rev-parse", "HEAD").decode().strip() == ledger.CE
                   and git("rev-parse", ledger.CE + ":qa/" + spec[2:]).decode().strip() == blob
                   and all(plan[name]["ce_blob"] == blob for name in mapping), "source drift")
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        data = git("archive", "--format=tar", ledger.CE, *rspec.INPUTS)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            archive.extractall(root, filter="data")
        qa = root / "qa"
        env = {key: os.environ[key] for key in ("PATH", "GEM_HOME", "GEM_PATH", "BUNDLE_PATH",
                                                  "RUBYLIB", "LD_LIBRARY_PATH") if key in os.environ}
        env.update(HOME=str(root), TMPDIR=str(root), LANG="C.UTF-8", LC_ALL="C.UTF-8", TZ="UTC",
                   BUNDLE_FROZEN="true", BUNDLE_WITHOUT="development:ci", BUNDLE_AUTO_INSTALL="false",
                   BUNDLE_DISABLE_VERSION_CHECK="true")
        report["stage"] = "toolchain"
        ledger.require(ledger.digest((qa / "Gemfile.lock").read_bytes()) == rspec.GEMS
                       and rspec.command(["ruby", "-e", "print RUBY_VERSION"], qa, env, "ruby").decode() == rspec.RUBY
                       and rspec.command(["bundle", "--version"], qa, env, "bundle").decode().strip()
                       .removeprefix("Bundler version ") == rspec.BUNDLER, "dependency drift")
        report["stage"] = "locked_gems"
        rspec.command(["bundle", "check"], qa, env, "locked gems")
        run_controls(qa, env, report)


def summary(scope):
    return dict(version=1, mode="upstream_expectation_control", ce_sha=ledger.CE, gitcrab_sha=scope["gitcrab_sha"],
                scope_approved=scope["approved"], scope_sha256=ledger.digest(ledger.encode(scope)),
                plan_sha256=scope["plan_sha256"], source_blob=BLOB, helper_sha256=ledger.digest(HARNESS.read_bytes()),
                transport="in_memory", role="developer", access_level=30, feature_flags=[],
                requires_admin=True, ruby=rspec.RUBY, bundler=rspec.BUNDLER, gems_sha256=rspec.GEMS,
                driver="qa", product_attempts=0, behavioral_passes=0, pair_verified=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ce-source", type=Path, required=True)
    parser.add_argument("--scope", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    ledger.require(not args.out.resolve().is_relative_to(ledger.ROOT), "keep evidence outside checkout")
    scope, plan = rspec.read_plan(args.scope)
    report = summary(scope)
    try:
        execute(args.ce_source, plan, report)
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError):
        report.update(status="blocked")
    else:
        report.update(status="controls_verified", stage="done",
                      controls={name: expected(name) for name in ("expected", "reversed")})
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(ledger.encode({key: value for key, value in report.items() if key != "controls"}).decode().strip())
    return int(report["status"] != "controls_verified")


if __name__ == "__main__":
    raise SystemExit(main())
