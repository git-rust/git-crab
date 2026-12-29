"""R02 diagnostic schedules derived from two pinned Git commits."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

import ingest
import ledger
import shards


def git(repo, *args):
    env = dict(PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="", LC_ALL="C")
    command = ["git", "--no-replace-objects", "-C", str(repo), *args]
    return subprocess.run(command, env=env, timeout=45, check=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout


def changed(repo, base, head):
    for revision in (base, head):
        ledger.hexadecimal(revision, 40)
        ledger.require(git(repo, "cat-file", "-t", revision) == b"commit\n", "expected a commit")
    git(repo, "merge-base", "--is-ancestor", base, head)
    # A rename must invalidate consumers of the old name as well as the new one.
    raw = git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames",
              "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", base, head, "--")
    ledger.require(not raw or raw.endswith(b"\0"), "incomplete changed paths")
    return sorted(set(raw.split(b"\0")[:-1]))


def focus(repo, base, head, schedule_sha256, run, scope, profile, bindings, parallel):
    ledger.hexadecimal(schedule_sha256)
    full = shards.schedule(run, scope, profile, bindings, parallel=parallel)
    ledger.require(head == run["gitcrab_sha"] and shards.digest(full) == schedule_sha256,
                   "different candidate or schedule")
    paths = changed(repo, base, head)
    try:
        names = [shards.path(p.decode("utf-8")) for p in paths]
    except ValueError:
        names = []
    plan = shards.schedule(run, scope, profile, bindings, parallel=parallel, changed=names)
    return dict(version=1, base=base, head=head, full_sha256=schedule_sha256,
                changed_count=len(paths), paths_sha256=ledger.digest(b"\0".join(paths)),
                schedule=plan, schedule_sha256=shards.digest(plan), release=False,
                behavioral_passes=0, executed=False)


def run_plan(args):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope)), "private output required")
    profile = ingest.read(args.profile)
    scope = ledger.check_inventory(args.scope, profile)
    result = focus(ledger.ROOT, args.base, args.head, args.schedule_sha256, ingest.read(args.run),
                   scope, profile, ingest.read(args.bindings), args.parallel)
    data = ledger.encode(result)
    if args.mode == "write":
        with args.out.open("xb") as stream:
            stream.write(data)
    else:
        ledger.require(ledger.read_file(args.out.parent, args.out.name) == data, "changed focus")
    plan = result["schedule"]
    return dict(sha256=ledger.digest(data), full=plan["full"], changed=result["changed_count"],
                selected=sum(map(len, plan["waves"])), omitted=len(plan["omitted"]), release=False)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("base", "head", "schedule-sha256"):
        cli.add_argument("--" + name, required=True)
    for name in ("run", "scope", "profile", "bindings", "out"):
        cli.add_argument("--" + name, required=True, type=Path)
    cli.add_argument("--parallel", type=int, required=True)
    args = cli.parse_args(argv)
    try:
        result = run_plan(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        print("Blocked Git selection. Check the commits, full schedule and private inputs.", file=sys.stderr)
        return 2
    print(ledger.encode(result).decode().strip())
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
