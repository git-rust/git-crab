"""D05. Reconcile round A generic package COPY rows, CE storage and E7 receipts offline."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile

import conversion_copies as copies
import ledger

PROFILE = copies.stages.E8.PROFILE
SIZE = PROFILE["fixture"]["generic_package_bytes"]
COUNTS = PROFILE["environment"]["warmups"]["other"], PROFILE["environment"]["repetitions"]["registry"]
TAGS = [f"{phase}.0.{i}" for phase, count in enumerate(COUNTS) for i in range(1, count + 1)]
PACKAGES = "public.packages_packages"
FILES = "public.packages_package_files"


def copy_rows(stream, digest, *, tables=(PACKAGES, FILES)):
    """Read selected plain pg_dump COPY sections. Other tables can have large binary fields."""
    wanted = {name.encode() for name in tables}
    seen = set()
    table = None
    checksum = hashlib.sha256()
    while line := stream.readline(65536):
        checksum.update(line)
        if not line.endswith(b"\n"):
            ledger.require(not table, "oversized COPY row")
            while line and not line.endswith(b"\n"):
                line = stream.readline(65536)
                checksum.update(line)
            continue
        if table is None:
            if line.startswith(b"COPY ") and line.endswith(b" FROM stdin;\n"):
                name = line.split(b" ", 2)[1]
                if name not in wanted:
                    table = ""
                    continue
                table = name.decode()
                prefix = f"COPY {table} (".encode()
                ledger.require(table not in seen and line.startswith(prefix) and line.endswith(b") FROM stdin;\n"),
                               "ambiguous COPY section")
                seen.add(table)
                columns = line[len(prefix):-len(b") FROM stdin;\n")].decode().split(", ")
        elif line == b"\\.\n":
            table = None
        elif table:
            yield table, ledger.unique(zip(columns, line[:-1].decode().split("\t"), strict=True))
    ledger.require(table is None and seen == set(tables) and checksum.hexdigest() == digest,
                   "incomplete or changed CE dump")


def bytea(digest):
    # forward-registry.sh converts the bytea to UTF-8. pg_dump hex encodes it and COPY escapes the slash.
    return r"\\x" + digest.encode().hex()


def inventory(stream, digest, project, developer):
    versions, files = {}, {}
    seen = {PACKAGES: set(), FILES: set()}
    for table, row in copy_rows(stream, digest):
        if row["project_id"] != str(project):
            continue
        key = row["id"]
        ledger.require(re.fullmatch(r"[1-9][0-9]{0,18}", key) and row["status"] == "0"
                       and len(seen[table]) < len(TAGS), "unexpected package or file")
        copies.register_id(seen[table], int(key))
        if table == PACKAGES:
            ledger.require(row["name"] == "demo" and row["package_type"] == "7"
                           and row["creator_id"] == str(developer), "wrong package or creator")
            versions[key] = row["version"]
        else:
            ledger.require(row["file_store"] == "1" and row["file_name"] == row["file"] == "payload.bin"
                           and row["size"] == str(SIZE) and row["file_md5"] == r"\N"
                           and row["package_id"] not in files, "unexpected file metadata")
            files[row["package_id"]] = row
    ledger.require(versions.keys() == files.keys() and set(versions.values()) == set(TAGS),
                   "incomplete generic package graph")
    project_hash = ledger.digest(str(project).encode())
    prefix = f"gitlab-rails/shared/packages/{project_hash[:2]}/{project_hash[2:4]}/{project_hash}/packages"
    members, hashes = {}, {}
    for key, tag in versions.items():
        row = files[key]
        body = hashlib.shake_256(f"forge-e7-{tag}\n".encode()).digest(SIZE)
        sha = ledger.digest(body)
        ledger.require(row["file_sha256"] == bytea(sha) and row["file_sha1"] in (
            r"\N", bytea(hashlib.sha1(body, usedforsecurity=False).hexdigest())), "different E7 payload")
        members[f"{prefix}/{key}/files/{row['id']}/payload.bin"] = sha
        hashes[tag] = sha
    return prefix, members, hashes


def storage(stream, prefix, members):
    remaining = dict(members)
    seen = set()
    with tarfile.open(fileobj=stream, mode="r:") as archive:
        for item in archive:
            path = item.name
            ancestor = prefix.startswith(path + "/") or path == prefix
            if not ancestor and not path.startswith(prefix + "/"):
                continue
            ledger.require(path not in seen, "duplicate package member")
            seen.add(path)
            if item.isdir():
                continue
            ledger.require(path in remaining and item.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
                           and item.sparse is None and item.size == SIZE, "wrong package member")
            with archive.extractfile(item) as payload:
                ledger.require(hashlib.file_digest(payload, "sha256").hexdigest() == remaining.pop(path),
                               "package content changed")
    ledger.require(not remaining, "missing package file")


def receipts(states, latest):
    expected = ["registry", TAGS[-1], "sha256:" + latest, True, 403, 404]
    for side in ("ce", "forge"):
        record = states[side]["registry"]
        observed = [record["op"], record["tag"], record["file"], record["first_release_verified"],
                    record["reporter_publish"]["generic"], record["outsider_read"]["generic"]]
        ledger.require(ledger.encode(observed) == ledger.encode(expected), "different E7 generic receipt")


def verify(checkpoint, e8, source, binary, driver, attempt):
    result = copies.verify(checkpoint, e8, source, binary, driver, attempt)
    raw, dumps, _ = copies.stages.read_e8(source, binary, e8)
    states = raw["rounds"]["A"]["state"]
    pins = raw["exchange"]["checkpoint"]["sha256"]
    with copies.directory(checkpoint) as root, copies.directory("ce", root) as ce:
        accounts = copies.read(ce, "accounts", small=True, required=True)
        ledger.require(ledger.digest(accounts) == pins["ce/accounts"], "changed CE accounts")
        developer, = (row["id"] for row in map(ledger.decode, accounts.splitlines())
                      if row["username"].endswith("developer"))
        with copies.directory("direct", root) as direct, copies.regular(direct, "ce.sql", True) as sql:
            project = states["ce"]["projects"]["registry"]
            prefix, members, hashes = inventory(sql, dumps["ce_to_forge"], project, developer)
        with copies.regular(root, "ce.tar", True) as archive:
            ledger.require(hashlib.file_digest(archive, "sha256").hexdigest() == pins["./ce.tar"], "changed CE tar")
            archive.seek(0)
            storage(archive, prefix, members)
    receipts(states, hashes[TAGS[-1]])
    listing = "".join(f"{tag}\t{hashes[tag]}\n" for tag in sorted(hashes))
    return dict(result, ce_generic_packages=len(hashes), ce_generic_files=len(members),
                ce_generic_bytes=SIZE*len(members), forward_files_sha256=ledger.digest(listing.encode()))


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("source", "binary", "driver", "attempt"):
        cli.add_argument("--" + name, required=True)
    cli.add_argument("--e8", nargs=2, metavar=("FILE", "SHA256"), required=True)
    cli.add_argument("--checkpoint", type=Path, required=True)
    args = cli.parse_args(argv)
    try:
        result = verify(args.checkpoint, copies.stages.read(args.e8), args.source, args.binary, args.driver, args.attempt)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError, tarfile.TarError, OverflowError):
        print(json.dumps(dict(invalid=True, release=False, behavioral_passes=0)))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
