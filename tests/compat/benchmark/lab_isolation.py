"""Reconcile two completed lab captures and one interrupted before CE readiness, offline."""
import argparse
import os
from pathlib import Path
import re
import tempfile

import lab_driver as driver
import ledger

CONTROL = ("plan.json", "preflight.json", "journal.jsonl", "journal.jsonl.cid", "status.json")
REPORTS = ("results.json", "diff.json", "compat_report.md")
CAPACITY = {"available_memory": driver.MIN_MEMORY, "free_docker": driver.MIN_DISK,
            "free_scratch": driver.MIN_DISK}


def capture(source, interrupted, identities):
    directory, receipt = source
    root = Path(directory).absolute()
    ledger.hexadecimal(receipt)
    reports = () if interrupted else REPORTS
    raw = {}
    for folder, files in ((root, CONTROL), (root / "db_swap", reports)):
        ledger.require(folder.resolve(strict=True) == folder and folder.is_dir(), "indirect evidence")
        expected = set(files) | ({"db_swap"} if folder == root else set())
        ledger.require({p.name for p in folder.iterdir()} == expected, "incomplete or stale directory")
        for path in [folder, *(folder / f for f in files)]:
            stat = path.lstat()
            key = stat.st_dev, stat.st_ino
            ledger.require(stat.st_uid == os.getuid() and key not in identities, "unowned or shared evidence")
            identities.add(key)
            if path == folder:
                ledger.require(not stat.st_mode & 0o077, "non-private evidence")
            else:
                ledger.require(stat.st_nlink == 1, "linked file")
                raw[path.relative_to(root).as_posix()] = ledger.read_file(folder, path.name)
    manifest = "".join(f"{ledger.digest(data)}  {name}\n" for name, data in raw.items())
    ledger.require(ledger.digest(manifest.encode()) == receipt, "changed capture")
    return raw


def preflight(args, raw):
    ledger.require(ledger.encode(ledger.decode(raw["plan.json"])) == ledger.encode(driver.plan(args.samples)),
                   "unexpected plan")
    data = ledger.decode(raw["preflight.json"])
    ledger.fields(data, ("facts", "blockers"))
    ledger.require(data["blockers"] == [], "preflight failed")
    facts = data["facts"]
    for field, minimum in CAPACITY.items():
        value = facts.pop(field)
        ledger.require(type(value) is int and value >= minimum, "insufficient resources")
    clients = facts["clients"]
    ledger.fields(clients, ("python", "git", "docker", *driver.PG_TOOLS, "ruby", "json_schemer"))
    ledger.require(all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version) for version in clients.values())
                   and tuple(map(int, clients["python"].split(".")[:2])) >= (3, 12)
                   and clients["json_schemer"] == "2.4.0", "client versions")
    driver.verify_pg_clients(facts["pg_clients"], clients)
    driver.verify_git_clients(facts["git_clients"], clients["git"])
    ledger.hexadecimal(facts["migrations_tree"], 40)
    ledger.hexadecimal(facts["validator"], 40)
    ledger.require(type(facts["migrations"]) is int and facts["migrations"] > 0, "missing migrations")
    expected = dict(gitcrab=args.candidate, binary_sha256=args.binary_sha256, arch="x86_64", locale="C",
                    timezone="UTC", image_id=driver.lab.DIGEST, clients=clients, migrations=facts["migrations"],
                    git_clients=facts["git_clients"], pg_clients=facts["pg_clients"],
                    migrations_tree=facts["migrations_tree"], validator=facts["validator"],
                    sqlx_sha256=driver.sqlx_digest(args.candidate),
                    scratch_shortfall=0, memory_shortfall=0, docker_shortfall=0)
    if args.build_receipt is not None:
        ledger.hexadecimal(args.build_receipt)
        expected["build_receipt"] = args.build_receipt
    ledger.require(ledger.encode(facts) == ledger.encode(expected), "preflight mismatch")
    return facts


def completed(args, raw, owner, facts, clusters, repositories):
    results = ledger.decode(raw["db_swap/results.json"])
    ledger.require(results["origin_label"] == owner["label"], "unrelated workload")
    runtime = {}
    for origin in ("ce", "rust"):
        run = results["runs"][origin]
        ledger.require(run["started"] is True, "origin not started")
        runtime[origin] = run["runtime"]
    ledger.require(runtime["rust"]["postgres"]["migrations"] == facts["migrations"], "native history length mismatch")
    with tempfile.TemporaryDirectory(prefix="f03-") as directory:
        legs, passed = driver.review(args, Path(directory), results, ledger.decode(raw["db_swap/diff.json"]),
                                     ledger.digest(raw["db_swap/compat_report.md"]), facts["clients"])
    ledger.require(all(legs[k]["startup"] != "blocked" for k in ("B", "C")), "missing exchange leg")
    key = runtime["rust"].pop("repository_host_key_sha256")
    ledger.require(key not in repositories, "reused native repository host key")
    repositories.add(key)
    for item in runtime.values():
        cluster = item["postgres"].pop("cluster_sha256")
        ledger.require(cluster not in clusters, "reused origin database")
        clusters.add(cluster)
    # review() checked every age. Preserve the sample separately from the configuration.
    sample = runtime["rust"]["workers"]
    runtime["rust"]["workers"] = dict(enabled={q: age is not None for q, age in sample["heartbeats"].items()},
                                      workload=sample["workload"])
    status = dict(exit=int(not passed), legs=legs, blockers=[], container="stopped")
    return status, ledger.digest(ledger.encode(runtime)), ledger.digest(ledger.encode(sample))


def check(args):
    ledger.hexadecimal(args.candidate, 40)
    ledger.hexadecimal(args.binary_sha256)
    ledger.require(args.samples >= 4 and args.samples % 4 == 0, "invalid samples")
    identities, labels, cids, ports, metadata, runtimes = (set() for _ in range(6))
    runs, worker_digests, clusters, repositories = [], [], set(), set()
    for source, interrupted in ((args.first, False), (args.second, False), (args.interrupted, True)):
        raw = capture(source, interrupted, identities)
        facts = preflight(args, raw)
        metadata.add(ledger.digest(ledger.encode(facts)))
        cid = driver.lab.creator_id(raw["journal.jsonl.cid"])
        owner, stop, acknowledged = driver.ownership(raw["journal.jsonl"], cid)
        ledger.require(acknowledged is interrupted, "wrong interruption acknowledgement")
        labels.add(owner["label"])
        cids.add(owner["cid"])
        ports.update((owner["http"], owner["ssh"]))
        status = ledger.decode(raw["status.json"])
        if interrupted:
            code = status["exit"]
            ledger.require(type(code) is int and code in (130, 143), "expected a signal")
            interruption = dict(exit=code, container="stopped_before_ready")
            trigger = "SIGINT" if code == 130 else "SIGTERM"
            shutdown = dict(trigger=trigger, terminate_requested=True, child_exit=143)
            expected = dict(interruption, legs={}, shutdown=shutdown,
                            blockers=["container_stopped_before_ready", "incomplete_evidence", "interrupted"])
        else:
            expected, runtime, worker_digest = completed(args, raw, owner, facts, clusters, repositories)
            runtimes.add(runtime)
            worker_digests.append(worker_digest)
            runs.append(expected)
        ledger.require(stop == expected["container"] and ledger.encode(status) == ledger.encode(expected),
                       "inconsistent shutdown")
    ledger.require(len(labels) == len(cids) == 3 and len(ports) == 6, "reused CE identity")
    ledger.require(len(metadata) == len(runtimes) == 1, "different environments")
    return dict(kind="lab_isolation", candidate=args.candidate, samples=args.samples, behavioral_passes=0,
                completed=runs, interrupted=interruption,
                preflight_sha256=metadata.pop(), runtime_sha256=runtimes.pop(), worker_samples_sha256=worker_digests,
                receipts=[args.first[1], args.second[1], args.interrupted[1]])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("first", "second", "interrupted"):
        parser.add_argument("--"+name, nargs=2, metavar=("DIRECTORY", "SHA256"), required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--build-receipt", help="same build receipt checked in all three preflights")
    parser.add_argument("--samples", type=int, default=100)
    try:
        report = check(parser.parse_args(argv))
    except (*driver.ERRORS, RuntimeError):
        print('{"kind":"lab_isolation","error":"inconclusive_evidence"}')
        return 2
    print(ledger.encode(report).decode().rstrip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
