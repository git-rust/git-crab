"""F04 local seed repeats with independent cluster identities and post-provision reads."""
import argparse
import hashlib
import os
from pathlib import Path
import signal
import sys

import admin_local
import fixtures
import fixtures_local as local
import ledger

SEEDS = (35, 35, 36)


def summarize(graph, order, repository):
    ledger.require(isinstance(order, list) and all(type(i) is int for i in order)
                   and sorted(order) == list(range(len(graph["issues"]))), "incomplete issues")
    return dict(issue_order=order, issues_sha256=fixtures.checksum([graph["issues"][i] for i in order]),
                git_sha256=fixtures.checksum(repository))


def expected(graph, order):
    git = graph["git"]
    repository = dict(titles=git["titles"], tips=git["tips"], original=git["original"]["sha256"],
                      files={path: row["sha256"] for path, row in git["files"].items()})
    return summarize(graph, order, repository)


def review(rows, profile, shard, binary):
    ledger.hexadecimal(binary)
    ledger.require(isinstance(rows, list) and len(rows) == len(SEEDS), "incomplete series")
    seen, differences = set(), []
    for index, (row, seed) in enumerate(zip(rows, SEEDS, strict=True)):
        graph = fixtures.plan(seed, profile, shard)
        ledger.fields(row, ("seed", "plan_sha256", "databases", "readbacks", "access"))
        ledger.require(type(row["seed"]) is int and row["seed"] == seed
                       and row["plan_sha256"] == fixtures.checksum(graph), "wrong repeat plan")
        ledger.fields(row["databases"], fixtures.SIDES)
        ledger.fields(row["readbacks"], fixtures.SIDES)
        for side in fixtures.SIDES:
            identity = row["databases"][side]
            ledger.hexadecimal(identity)
            ledger.require(identity not in seen, "reused database")
            seen.add(identity)
            reading = row["readbacks"][side]
            ledger.fields(reading, ("issue_order", "issues_sha256", "git_sha256"))
            ledger.require(reading == expected(graph, reading["issue_order"]), "wrong issue or Git digest")
        ledger.require(row["readbacks"]["reference"] == row["readbacks"]["candidate"], "different origins")
        differences.extend(dict(r, attempt=index) for r in fixtures.access_differences(graph, row["access"]))
    same = all(rows[0][k] == rows[1][k] for k in ("readbacks", "access"))
    for key in ("issues_sha256", "git_sha256"):
        ledger.require(rows[0]["readbacks"]["reference"][key] != rows[2]["readbacks"]["reference"][key],
                       "unchanged seed content")
    return dict(format_version=1, engine="gitcrab", binary_sha256=binary, paired=False, behavioral_passes=0,
                profile=profile, shard=shard, attempts=rows, differences=differences, reproducible=same,
                outcome="local_match" if same and not differences else "difference")


def database(origin):
    ledger.require(origin.verify() == origin.lease, "changed lease")
    value = admin_local.pg(origin.env, "SELECT system_identifier FROM pg_control_system()")
    ledger.require(value.isdigit() and int(value) > 0, "missing database identity")
    return ledger.digest(value)


def attempt(binary, graph, seen):
    reads = {}

    def readback(tenants):
        for tenant in tenants:
            observed = tenant.readback()
            reads[tenant.side] = summarize(graph, observed["issue_order"], observed["git"])

    with local.installation(binary) as left, local.installation(binary) as right:
        origins = dict(zip(fixtures.SIDES, (left, right), strict=True))
        ids = {side: database(origin) for side, origin in origins.items()}
        ledger.require(len(set(ids.values())) == 2 and not seen.intersection(ids.values()), "reused installation")
        seen.update(ids.values())
        try:
            result = fixtures.provision(left, right, profile=graph["profile"], shard=graph["shard"],
                                        seed=graph["seed"], after_access=readback)
            access = result["access"]
        except fixtures.AccessMismatch as error:
            access = error.access
        ledger.require(ids == {side: database(origin) for side, origin in origins.items()}, "database changed")
    return dict(seed=graph["seed"], plan_sha256=fixtures.checksum(graph), databases=ids, readbacks=reads, access=access)


def run(args):
    ledger.hexadecimal(args.binary_sha256)
    if args.verify:
        raw = ledger.read_file(args.verify.parent, args.verify.name)
        ledger.require(ledger.digest(raw) == args.sha256, "wrong receipt")
        result = review(ledger.decode(raw)["attempts"], args.profile, args.shard, args.binary_sha256)
        ledger.require(ledger.encode(result) == raw, "changed repeat decision")
        return result
    binary = args.binary.resolve(strict=True)
    rows, seen = [], set()
    for seed in SEEDS:
        with binary.open("rb") as stream:
            ledger.require(hashlib.file_digest(stream, "sha256").hexdigest() == args.binary_sha256, "wrong build")
        rows.append(attempt(binary, fixtures.plan(seed, args.profile, args.shard), seen))
    return review(rows, args.profile, args.shard, args.binary_sha256)


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--binary", type=Path)
    mode.add_argument("--verify", type=Path)
    cli.add_argument("--sha256")
    cli.add_argument("--binary-sha256", required=True)
    cli.add_argument("--profile", required=True, choices=tuple(fixtures.PROFILES))
    cli.add_argument("--shard", type=int, default=0)
    args = cli.parse_args()
    if bool(args.verify) != (args.sha256 is not None):
        cli.error("supply --sha256 only with --verify")
    signal.signal(signal.SIGTERM, admin_local.interrupt)
    try:
        report = run(args)
        if args.verify:
            print("F04", report["outcome"], "reproducible", report["reproducible"],
                  "access differences", len(report["differences"]))
        else:
            sys.stdout.buffer.write(ledger.encode(report))
        return 1 if report["outcome"] == "difference" else 0
    except (Exception, KeyboardInterrupt) as error:
        print("F04 repeat blocked", type(error).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
