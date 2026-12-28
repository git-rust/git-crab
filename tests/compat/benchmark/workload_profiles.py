"""P02. Expand new workload plans and check a CE/GitCrab pair offline. No execution."""
import argparse
from pathlib import Path
import re
import subprocess

import capacity_profile
import graphql_reads
import ledger
import schema

SPECS = Path(__file__).resolve().with_name("workloads")
PINS = {
    "cold-app-v1": "dbae04b9e5c694f493dc5ea4ddd35a49d9d1d799ba26269c730140c8cdc223d1",
    "graphql-metadata-v1": "f1b5d6604455f49f0679a50c307857b101152db897bc8128df42cdb1ce592f97",
    "history-c8-v1": "2e4872908503856ab7ec11e1476a83efb2d1036722e759252b2db086963314a1",
    "issue-write-v1": "40fef5bff247fd1bd17e5034daa29924083ff7d05f0de2abcd84deadd22068fa",
    "large-history-v1": "3ec424f343ba4ed4ed7e6b069d4f6872081392ffbef9b4bd7243d6c2a2a2d1d3",
    "lfs-fetch-v1": "a8661ba8362e88fc2e4692e3aa7a34cc64abb784ef73f52794af45ef85426da5",
    "wiki-search-v1": "f61c8b6e6aa66858b3d655583f13df8fea795def614d354bb1fad18217426238",
}
HISTORY = ("history-c8-v1", "large-history-v1")
SHARED = ("machine_sha256", "fixture_sha256", "clients", "limits")
E8 = capacity_profile.capacity


def load(name):
    ledger.require(name in PINS and E8.PROFILE_SHA == capacity_profile.PROFILE_SHA, "unknown workload")
    raw = ledger.read_file(SPECS, name+".json")
    ledger.require(ledger.digest(raw) == PINS[name], "profile changed")
    spec = ledger.decode(raw)
    ledger.require(spec["profile"] == name, "wrong profile")
    return spec


def object_store(repo):
    directory = (repo/".git" if (repo/".git").is_dir() else repo)/"objects"
    ledger.require(directory.resolve() == directory and not (directory/"info/alternates").exists(),
                   "indirect object storage")
    return directory


def history_fixture(name, repository):
    """Fingerprint frozen local Git objects without checking out files or contacting a remote."""
    ledger.require(name in HISTORY, "expected a history profile")
    repo = Path(repository).resolve()
    ledger.require(not repo.is_relative_to(ledger.ROOT) and repo.is_dir(), "use a private fixture")
    gitdir = schema.git(repo, "rev-parse", "--absolute-git-dir").decode().strip()
    ledger.require(Path(gitdir)/"objects" == object_store(repo)
                   and schema.git(repo, "rev-parse", "--is-shallow-repository") == b"false\n",
                   "use a complete independent repository")
    spec = load(name)["fixture"]
    main = "refs/heads/main"

    def heads():
        return schema.git(repo, "for-each-ref", "--sort=refname", "--format=%(refname) %(objectname)", "refs/heads/")

    refs = heads()
    chain = schema.git(repo, "rev-list", "--parents", "--max-count="+str(spec["commits"]+1), main).splitlines()
    commits = [line.split()[0].decode() for line in chain]
    ledger.require(len(commits) == spec["commits"] and len(set(commits)) == len(commits)
                   and all(line.decode() == " ".join(commits[i:i+2]) for i, line in enumerate(chain)),
                   "expected a linear history of the prescribed length")
    width = len(str(spec["branches"]-1))
    expected = {f"refs/heads/feature-{i:0{width}}": commits[i] for i in range(1, spec["branches"])}
    expected[main] = commits[0]
    ledger.require(refs == "".join(f"{key} {expected[key]}\n" for key in sorted(expected)).encode(),
                   "wrong branch tips")
    tree = schema.git(repo, "ls-tree", "-rlz", "--full-tree", commits[0])
    rows = tree.removesuffix(b"\0").split(b"\0")
    ledger.require(len(rows) == spec["files"], "wrong number of files")
    width = len(str(spec["files"]-1))
    blobs = set()
    for i, row in enumerate(rows):
        mode, kind, oid, size, path = row.split(maxsplit=4)
        ledger.hexadecimal(oid.decode(), 40)
        ledger.require(mode == b"100644" and kind == b"blob" and size == str(spec["file_bytes"]).encode()
                       and path == f"file-{i:0{width}}.bin".encode() and oid not in blobs, "unexpected file")
        blobs.add(oid)
    ledger.require(heads() == refs, "refs changed during preflight")
    inventory = dict(refs_sha256=ledger.digest(refs), tree_sha256=ledger.digest(tree),
                     history_sha256=ledger.digest(ledger.encode(commits[:20])))
    return dict(commits=len(commits), branches=len(expected), files=len(blobs), file_bytes=spec["file_bytes"],
                fixture_sha256=ledger.digest(ledger.encode(inventory)))


def check_repositories(name, pair, repositories):
    if name not in HISTORY:
        ledger.require(repositories is None, "unexpected repositories")
        return False
    ledger.require(repositories, "two fixtures required")
    left, right = (object_store(path.resolve()) for path in repositories)
    ledger.require(not left.samefile(right), "shared fixture")
    for side, repo in zip(E8.SIDES, repositories):
        observed = history_fixture(name, repo)
        ledger.require(observed["fixture_sha256"] == pair[side]["fixture_sha256"], "fixture changed")
    return True


def request(spec, serial):
    fixture = spec["fixture"]
    match spec["operation"]:
        case "issue.create":
            body = ledger.encode(dict(title=f"P02-{serial:04d}"))
            return dict(iid=fixture["next_iid"] + serial - 1, body_sha256=ledger.digest(body), body_bytes=len(body))
        case "graphql.metadata":
            query = "query T03_Query_metadata { metadata { version revision enterprise plan } }"
            body = graphql_reads.payload(dict(name=fixture["operation"], query=query))
            return dict(body_sha256=ledger.digest(body), body_bytes=len(body),
                        expected=graphql_reads.expected(fixture["operation"], "metadata", spec["role"]))
        case "lfs.fetch":
            data = (fixture["seed"].encode() + b"\0" + fixture["path"].encode() + b"\r\n") * fixture["repeats"]
            return dict(oid=ledger.digest(data), size=len(data), empty_local_store=True)
        case "api.history.c1" | "api.history.c8" | "wiki.search" | "startup.first_user":
            return dict(body_bytes=0)
        case _:
            raise ValueError("unplanned operation")


def workload(spec):
    result = {key: spec[key] for key in ("operation", "role", "request", "expect", "fixture", "cache", "clients")}
    width = spec["clients"]
    serial = 0
    for stage in ("warmup", "timed"):
        ledger.require(spec[stage] % width == 0, "uneven lanes")
        lanes = result[stage] = [[] for _ in range(width)]
        for attempt in range(spec[stage] // width):
            for client, lane in enumerate(lanes):
                serial += 1
                lane.append(dict(client=client, attempt=attempt, serial=serial, **request(spec, serial)))
    return result


def template(name, side, candidate, binary):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(binary)
    ledger.require(side in E8.SIDES and candidate != ledger.CE and "sha256:"+binary != E8.IMAGE,
                   "distinct builds required")
    spec = load(name)
    paths = [*spec["sources"], "tests/compat/benchmark/workload_profiles.py", "tools/e8/capacity.py"]
    sources = {path: ledger.digest(ledger.read_file(ledger.ROOT, path)) for path in paths}
    build = (dict(mode="release", revision=ledger.CE, artifact=E8.IMAGE, version="19.6.2") if side == "ce"
             else dict(mode="release", revision=candidate, artifact="sha256:"+binary, require_ce_assets=True))
    collection = dict(clock="host_monotonic_ns", interval_ns=1_000_000_000, idle_s=30,
                      warmup_s=60 if spec["warmup"] else 0, timed_s=300,
                      client_barrier=True, retries=0, stop="after planned calls or deadline")
    return dict(schema="p02-plan-v1", side=side, build=build, services=sorted(E8.SERVICES[side]),
                profile=name, profile_sha256=PINS[name], sources=sources, missing_adapter=spec["missing_adapter"],
                topology="single Linux host, isolated stacks, sequential runs, loopback HTTPS",
                workload=workload(spec), collection=collection, start_ns=None,
                clients=dict.fromkeys(spec["tools"]), machine_sha256=None, fixture_sha256=None,
                limits=dict.fromkeys(("cpu_max", "memory_max", "cpus", "shared")))


def prerequisites(row, expected):
    ledger.fields(row, expected)
    for field in ("machine_sha256", "fixture_sha256"):
        ledger.hexadecimal(row[field])
    limits = row["limits"]
    ledger.fields(limits, expected["limits"])
    ledger.require(limits["shared"] is True and E8.valid_cpuset(limits["cpus"])
                   and re.fullmatch(r"(?:[1-9][0-9]*|max) [1-9][0-9]*", limits["cpu_max"])
                   and re.fullmatch(r"[1-9][0-9]*|max", limits["memory_max"]), "invalid host limits")
    ledger.fields(row["clients"], expected["clients"])
    for version in row["clients"].values():
        ledger.require(isinstance(version, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", version),
                       "use exact numeric tool versions")
    start = row["start_ns"]
    window = expected["collection"]
    length = sum(window[k] for k in ("idle_s", "warmup_s", "timed_s")) * 1_000_000_000
    ledger.require(type(start) is int and 0 < start < 2**63 - length, "invalid clock range")
    return start, start+length


def compare(name, pair, candidate, binary):
    ledger.fields(pair, E8.SIDES)
    differences, reservations = [], []
    for side in E8.SIDES:
        row = pair[side]
        expected = template(name, side, candidate, binary)
        reservations.append(prerequisites(row, expected))
        for key in expected:
            if key not in (*SHARED, "start_ns") and ledger.encode(row[key]) != ledger.encode(expected[key]):
                differences.append(f"{side}.{key}")
    for key in SHARED:
        if ledger.encode(pair["ce"][key]) != ledger.encode(pair["forge"][key]):
            differences.append(key)
    first, second = sorted(reservations)
    if first[1] > second[0]:
        differences.append("overlap")
    spec = load(name)
    return dict(profile=name, profile_sha256=PINS[name], matched=not differences,
                differences=differences, missing_adapter=spec["missing_adapter"],
                planned_per_side={k: spec[k] for k in ("operation", "clients", "warmup", "timed")},
                runnable=False, executed=0, performance_approved=False)


def read_plan(path, digest):
    ledger.hexadecimal(digest)
    path = Path(path)
    ledger.require(not path.resolve().is_relative_to(ledger.ROOT), "use a private plan")
    raw = ledger.read_file(path.parent, path.name)
    ledger.require(ledger.digest(raw) == digest, "stale plan receipt")
    return ledger.decode(raw)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = cli.add_subparsers(dest="mode", required=True)
    history = modes.add_parser("history", allow_abbrev=False)
    history.add_argument("--profile", choices=HISTORY, required=True)
    history.add_argument("--repo", type=Path, required=True)
    for name in ("template", "check"):
        parser = modes.add_parser(name, allow_abbrev=False)
        parser.add_argument("--profile", choices=PINS, required=True)
        parser.add_argument("--candidate", required=True)
        parser.add_argument("--binary-sha256", required=True)
        if name == "template":
            parser.add_argument("--side", choices=E8.SIDES, required=True)
        else:
            parser.add_argument("--repositories", nargs=2, type=Path, metavar=("CE_REPO", "FORGE_REPO"))
            for side in E8.SIDES:
                parser.add_argument("--"+side, nargs=2, required=True, metavar=("FILE", "SHA256"))
    args = cli.parse_args(argv)
    try:
        if args.mode == "history":
            result = history_fixture(args.profile, args.repo)
        elif args.mode == "template":
            result = template(args.profile, args.side, args.candidate, args.binary_sha256)
        else:
            plans = {side: read_plan(*getattr(args, side)) for side in E8.SIDES}
            result = compare(args.profile, plans, args.candidate, args.binary_sha256)
            result["git_fixtures_checked"] = check_repositories(args.profile, plans, args.repositories)
            result["plan_sha256"] = {side: getattr(args, side)[1] for side in E8.SIDES}
    except (OSError, KeyError, IndexError, TypeError, ValueError, RecursionError, AttributeError,
            subprocess.SubprocessError):
        print('{"error":"unavailable_or_invalid_plan","runnable":false}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return 1 if args.mode == "check" else 0


if __name__ == "__main__":
    raise SystemExit(main())
