"""D05. Check a private round A copy against independent E8 pins before conversion."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

import conversion_stages as stages
import ledger

# tools/e8/exchange.sh e8_export, e8_access_snapshot and e8_snapshot
EXPORTS = {"traces.sha256", "keys", "members", "grants", "accounts", "repositories",
           "lfs", "pipelines", "issues"}
ARCHIVES = {"ce.tar", "ce-registry.tar", "forge.tar"}
FENCE = {"fence/queues", "fence/watermark"}
LIMIT = 16384


@contextmanager
def directory(name, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def read(parent, name, *, small=False, required=False):
    # Only fixed names or validated basenames are opened relative to a held directory.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        ledger.require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "not a private file")
        ledger.require(not required or before.st_size > 0, "empty input")
        if small:
            value = stream.read(LIMIT + 1)
            ledger.require(len(value) <= LIMIT, "oversized index")
        else:
            value = hashlib.file_digest(stream, "sha256").hexdigest()
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        ledger.require(os.path.samestat(before, current) and before.st_ctime_ns == current.st_ctime_ns
                       and before.st_size == current.st_size, "input changed")
    return value


def manifest(parent, expected):
    data = read(parent, "SHA256SUMS", small=True)
    entries = []
    for line in data.decode("ascii").split("\n")[:-1]:
        digest, name = line.split("  ", 1)
        ledger.hexadecimal(digest)
        entries.append((name, digest))
    ledger.require(data.endswith(b"\n") and ledger.unique(entries) == expected, "wrong manifest")


def project_exports(data):
    rows = data.decode("ascii").splitlines()
    projects = {}
    for row in rows:
        identifier, path = row.split(" ")
        ledger.require(re.fullmatch("[1-9][0-9]{0,18}", identifier) and path and identifier not in projects,
                       "invalid project identifier")
        projects[identifier] = path
    ledger.require(len(set(projects.values())) == len(projects) == 4, "wrong project set")
    return {"branches-" + key for key in projects}


def storage(root, pins):
    with directory("ce", root) as ce, directory("fence", root) as fence:
        data = read(ce, "repositories", small=True)
        ledger.require(ledger.digest(data) == pins["ce/repositories"], "wrong repository index")
        files = EXPORTS | project_exports(data)
        if "ce/artifact-locks.json" in pins:
            files.add("artifact-locks.json")
        ledger.fields(pins, FENCE | {"./" + name for name in ARCHIVES} | {"ce/" + name for name in files})
        manifest(root, pins)
        ledger.require(set(os.listdir(ce)) == files, "unexpected export")
        ledger.require({p for p in os.listdir(root) if p.endswith(".tar")} == ARCHIVES, "unexpected tar")
        for name in files - {"repositories"}:
            ledger.require(read(ce, name) == pins["ce/" + name], "wrong export")
        for name in FENCE:
            ledger.require(read(fence, name.split("/")[1], required=True) == pins[name], "wrong fence")
        for name in ARCHIVES:
            ledger.require(read(root, name, required=True) == pins["./" + name], "wrong archive")


def verify(checkpoint, e8, source, binary, driver, attempt):
    raw, copies, _ = stages.read_e8(source, binary, e8)
    exchange = raw["exchange"]
    ledger.require(raw["environment"]["driver_revision"] == driver and exchange["checkpoint"]["attempt"] == attempt,
                   "wrong attempt or driver")
    ledger.require(raw["error"] == "" and raw["rounds"]["B"] is None and "resume" not in exchange
                   and exchange["round_b"] == "blocked before writes", "expected round A only")
    pins = exchange["checkpoint"]["sha256"]
    ledger.require(all(exchange[key]["converted"]["passed"] is False for key in copies), "unexpected conversion")
    sql = {"ce.sql": copies["ce_to_forge"], "forge.sql": copies["forge_to_ce"]}
    root = checkpoint.absolute()
    ledger.require(".." not in root.parts and root.resolve(strict=True) == root
                   and not root.is_relative_to(ledger.ROOT), "private directory required")
    with directory(root) as folder, directory("direct", folder) as direct:
        manifest(direct, sql)
        ledger.require({p for p in os.listdir(direct) if p.endswith(".sql")} == sql.keys(), "extra SQL")
        for name, expected in sql.items():
            ledger.require(read(direct, name, required=True) == expected, "wrong dump")
        storage(folder, pins)
    return dict(version=1, e8_receipt=e8[1], storage_files=len(pins), sql_files=len(sql), inputs_match=True,
                conversion_verified=False, behavioral_passes=0, release=False)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("source", "binary", "driver", "attempt"):
        cli.add_argument("--" + name, required=True)
    cli.add_argument("--e8", nargs=2, metavar=("FILE", "SHA256"), required=True)
    cli.add_argument("--checkpoint", type=Path, required=True)
    args = cli.parse_args(argv)
    try:
        result = verify(args.checkpoint, stages.read(args.e8), args.source, args.binary, args.driver, args.attempt)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError):
        print(json.dumps(dict(invalid=True, release=False)))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
