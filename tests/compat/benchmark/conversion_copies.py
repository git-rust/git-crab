"""D05. Check a private round A copy against independent E8 pins before conversion."""
import argparse
import base64
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tarfile
import tempfile

import conversion_ci
import conversion_issues
import conversion_registry
import conversion_stages as stages
import ledger

# tools/e8/exchange.sh e8_export, e8_access_snapshot and e8_snapshot
EXPORTS = {"traces.sha256", "keys", "members", "grants", "accounts", "repositories",
           "lfs", "pipelines", "issues"}
ARCHIVES = {"ce.tar", "ce-registry.tar", "forge.tar"}
FENCE = {"fence/queues", "fence/watermark"}
LIMIT = 16384
PIPELINE_LIMIT = 512 * 1024
ISSUE_LIMIT = 65536  # The two to_jsonb rows include 44 full resource_state_events.
LFS_SIZE = stages.E8.PROFILE["fixture"]["lfs_new_bytes_per_round"]
MAX_TAIL = tarfile.RECORDSIZE + tarfile.BLOCKSIZE
LFS_ROOT = "gitlab-rails/shared/lfs-objects"
FORGE_REPO = r"repos/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.git"


@contextmanager
def directory(name, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def regular(parent, name, required=False):
    # Only fixed names or validated basenames are opened relative to a held directory.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        ledger.require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "not a private file")
        ledger.require(not required or before.st_size > 0, "empty input")
        yield stream
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        ledger.require(os.path.samestat(before, current) and before.st_ctime_ns == current.st_ctime_ns
                       and before.st_size == current.st_size, "input changed")


def read(parent, name, *, small=False, required=False):
    with regular(parent, name, required) as stream:
        if not small:
            return hashlib.file_digest(stream, "sha256").hexdigest()
        limit = {"issues": ISSUE_LIMIT, "pipelines": PIPELINE_LIMIT}.get(name, LIMIT)
        value = stream.read(limit + 1)
        ledger.require(len(value) <= limit, "oversized index")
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
        digest = ledger.digest(identifier.encode())
        ledger.require(int(identifier) < 2**63 and path == f"@hashed/{digest[:2]}/{digest[2:4]}/{digest}",
                       "wrong project repository path")
        projects[identifier] = path
    ledger.require(len(set(projects.values())) == len(projects) == 4, "wrong project set")
    return {"branches-" + key for key in projects}


def register_id(seen, value):
    ledger.require(type(value) is int and 0 < value < 2**63 and value not in seen, "wrong or repeated ID")
    seen.add(value)


def protected_branches(ce, files, pins):
    rules = set()
    levels = {"push_access_levels": set(), "merge_access_levels": set()}
    profiles = {}
    for name in sorted(files):
        data = read(ce, name, small=True)
        ledger.require(ledger.digest(data) == pins["ce/" + name] and (not data or data.endswith(b"\n")),
                       "wrong protected branch export")
        project = int(name.removeprefix("branches-"))
        branches = set()
        for raw in data.splitlines():
            item = ledger.decode(raw)
            ledger.fields(item, "project_id id name created_at updated_at code_owner_approval_required allow_force_push "
                          "push_access_levels merge_access_levels unprotect_access_levels".split())
            register_id(rules, item["id"])
            ledger.require(type(item["project_id"]) is int and item["project_id"] == project
                           and item["name"] in ("main", "feature-02") and item["name"] not in branches
                           and item["allow_force_push"] is item["code_owner_approval_required"] is False
                           and item["unprotect_access_levels"] == []
                           and all(item[k] is None or isinstance(item[k], str) for k in ("created_at", "updated_at")),
                           "unexpected branch policy")
            branches.add(item["name"])
            for action, seen in levels.items():
                rows = item[action]
                ledger.require(isinstance(rows, list) and len(rows) == 1, "expected one access level")
                level = rows[0]
                ledger.fields(level, "id protected_branch_id access_level user_id group_id deploy_key_id".split())
                register_id(seen, level["id"])
                ledger.require(type(level["protected_branch_id"]) is int and level["protected_branch_id"] == item["id"]
                               and type(level["access_level"]) is int and level["access_level"] == 40
                               and all(level[k] is None for k in ("user_id", "group_id", "deploy_key_id")),
                               "unexpected branch access")
        profiles[project] = sorted(branches)
    ledger.require(sorted(profiles.values()) == [[], ["feature-02", "main"], ["main"], ["main"]],
                   "wrong round A branch coverage")
    return len(rules), profiles


def public_keys(data, users, run_id):
    """Check the three round A keys made by tools/e7/git.sh before copying."""
    expected = {users[role]["id"]: run_id + "-git-" + role for role in ("developer", "reporter", "outsider")}
    ids = set()
    fingerprints = set()
    for line in data[:-1].split(b"\n"):
        row = ledger.decode(line)
        ledger.fields(row, ("id user_id title key fingerprint_sha256 usage_type type created_at expires_at "
                            "last_used_at state user_type external isolated_organization").split())
        register_id(ids, row["id"])
        uid = row["user_id"]
        ledger.require(type(uid) is int and uid in expected and row["title"] == expected[uid], "wrong key owner")
        title = expected.pop(uid)
        ledger.require(row["state"] == "active" and row["type"] in (None, "Key") and row["expires_at"] is None
                       and row["external"] is row["isolated_organization"] is False
                       and all(type(row[k]) is int and row[k] == 0 for k in ("user_type", "usage_type")),
                       "ineligible round A key")
        for field in ("created_at", "last_used_at"):
            stamp = row[field]
            if stamp is None and field == "last_used_at":
                continue
            ledger.require(isinstance(stamp, str) and datetime.fromisoformat(stamp).tzinfo is not None,
                           "invalid key timestamp")
        # One SSH string for the algorithm and one for the 32-byte public key.
        # The Rust importer independently parses the public material on import.
        key = row["key"]
        match = isinstance(key, str) and re.fullmatch(r"ssh-ed25519 ([A-Za-z0-9+/]{68}) " + re.escape(title), key)
        ledger.require(match, "wrong public key profile")
        blob = base64.b64decode(match[1], validate=True)
        ledger.require(blob.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"), "wrong wire format")
        fingerprint = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii")
        ledger.require(fingerprint == row["fingerprint_sha256"] and fingerprint not in fingerprints,
                       "wrong or duplicate fingerprint")
        fingerprints.add(fingerprint)
    ledger.require(not expected, "missing round A key")
    return len(ids)


def project_history(ce, pins, profiles, run_id, state):
    """Reconcile E7 projects, roles and history before cloning."""
    def contents(name):
        data = read(ce, name, required=True, small=True)
        ledger.require(ledger.digest(data) == pins["ce/" + name] and data.endswith(b"\n"), "invalid CE export")
        return data

    users = {}
    ids = set()
    for line in contents("accounts")[:-1].split(b"\n"):
        user = ledger.decode(line)
        ledger.fields(user, "id username name state user_type external verified_primary_email profile".split())
        register_id(ids, user["id"])
        match = re.fullmatch(r"[A-Za-z0-9_]*(owner|developer|reporter|outsider)", user["username"])
        ledger.require(match and match[1] not in users and user["state"] == "active"
                       and type(user["user_type"]) is int and user["user_type"] == 0 and user["external"] is False
                       and user["verified_primary_email"] is None, "invalid round A account")
        users[match[1]] = user
    ledger.require(len(users) == 4, "missing fixture account")

    direct = {}
    seen = set()
    for line in contents("members")[:-1].split(b"\n"):
        row = ledger.decode(line)
        ledger.fields(row, ("id source_id source_type user_id access_level state expires_at created_at "
                      "forge_import_restricted").split())
        register_id(seen, row["id"])
        key = row["source_id"], row["user_id"]
        ledger.require(all(type(row[name]) is int for name in ("source_id", "user_id", "access_level", "state"))
                       and key not in direct and row["source_type"] == "Project" and row["expires_at"] is None
                       and row["state"] == 0 and row["forge_import_restricted"] is False, "invalid direct membership")
        direct[key] = row["access_level"]

    expected = {}
    grants = []
    projects = state["projects"]
    ledger.fields(projects, ("git", "ci", "registry", "ui"))
    ledger.require(all(type(pid) is int for pid in projects.values()) and set(projects.values()) == profiles.keys()
                   and profiles[projects["ui"]] == [] and profiles[projects["git"]] == ["feature-02", "main"],
                   "wrong round A projects")
    for name, pid in projects.items():
        roles = {"owner": 50}
        if name in ("git", "registry"):
            roles.update(developer=30, reporter=20)
        for role, level in roles.items():
            user = users[role]
            expected[pid, user["id"]] = level
            grants.append((pid, user["username"], level))
    ledger.require(len(expected) == 8 and direct == expected, "unexpected project grant matrix")
    exported = "".join(f"{pid}\t{user}\t{level}\n" for pid, user, level in sorted(grants))
    ledger.require(contents("grants") == exported.encode("ascii"), "stale effective access")
    owner = users["owner"]["id"]
    history = conversion_issues.check(contents("issues"), state, owner, run_id)
    ci = conversion_ci.History(contents("pipelines"), contents("traces.sha256"), state, owner)
    registries = {name: conversion_registry.Registry(users["owner"]["username"], run_id, stages.E8.PROFILE)
                  for name in ("ce-registry.tar", "forge.tar")}
    return dict(accounts=len(users), direct_memberships=len(direct), effective_grants=len(grants),
                account_ssh_keys=public_keys(contents("keys"), users, run_id), **history), ci, registries


def lfs_receipt(raw):
    first = raw["rounds"]["A"]
    stages.E8.check_lfs(first, raw["run_id"], "A")
    for side in ("ce", "forge"):
        ledger.hexadecimal(first["state"][side]["supplemental"]["lfs"]["commit"], 40)
    return first["state"]["ce"]["supplemental"]["lfs"]["content_sha256"]


def storage_members(stream, archive, oid, ci, registry):
    """Read the selected round A payloads without filesystem extraction."""
    ce = archive == "ce.tar"
    expected = (f"{LFS_ROOT}/{oid[:2]}/{oid[2:4]}/{oid[4:]}" if ce
                else f"{FORGE_REPO}/forge-lfs/{oid[:2]}/{oid[2:]}")
    found = False
    seen = set()
    with tarfile.open(fileobj=stream, mode="r:") as items:
        for item in items:
            path = item.name
            parts = path.split("/")
            ledger.require(not {"", ".", ".."}.intersection(parts), "ambiguous archive path")
            if archive == "ce-registry.tar" or (not ce and parts[0] == "registry" and path != "registry/issuer.key"):
                registry.observe(items, item)
                continue
            if ce:
                ci.observe(items, item)
                ancestor = LFS_ROOT.startswith(path + "/")
                relevant = path == LFS_ROOT or path.startswith(LFS_ROOT + "/")
            else:
                ancestor = path == "repos" or re.fullmatch(FORGE_REPO, path)
                relevant = "forge-lfs" in parts
            if ancestor or relevant:
                ledger.require(path not in seen, "duplicate LFS member")
                seen.add(path)
            if ancestor or (relevant and item.isdir()):
                ledger.require(item.isdir(), "indirect LFS directory")
            elif relevant:
                ledger.require(not found and re.fullmatch(expected, path)
                               and item.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and item.sparse is None
                               and item.size == LFS_SIZE, "wrong or ambiguous LFS entry")
                with items.extractfile(item) as source:
                    ledger.require(hashlib.file_digest(source, "sha256").hexdigest() == oid, "LFS digest changed")
                found = True
        end = items.offset
    stream.seek(end)
    trailer = stream.read(MAX_TAIL + 1)
    ledger.require(archive == "ce-registry.tar" or found, "missing LFS member")
    ledger.require(1024 <= len(trailer) <= MAX_TAIL and len(trailer) % 512 == 0
                   and not any(trailer), "unexpected archive tail")


def storage(root, pins, oid, raw):
    with directory("ce", root) as ce, directory("fence", root) as fence:
        data = read(ce, "repositories", small=True)
        ledger.require(ledger.digest(data) == pins["ce/repositories"], "wrong repository index")
        branches = project_exports(data)
        files = EXPORTS | branches
        if "ce/artifact-locks.json" in pins:
            files.add("artifact-locks.json")
        ledger.fields(pins, FENCE | {"./" + name for name in ARCHIVES} | {"ce/" + name for name in files})
        manifest(root, pins)
        ledger.require(set(os.listdir(ce)) == files, "unexpected export")
        ledger.require({p for p in os.listdir(root) if p.endswith(".tar")} == ARCHIVES, "unexpected tar")
        exported = read(ce, "lfs", small=True, required=True)
        ledger.require(ledger.digest(exported) == pins["ce/lfs"]
                       and exported == f"{oid}\t{LFS_SIZE}\n".encode(), "different LFS export")
        count, profiles = protected_branches(ce, branches, pins)
        states = raw["rounds"]["A"]["state"]
        access, ci, registries = project_history(ce, pins, profiles, raw["run_id"], states["ce"])
        if "artifact-locks.json" in files:
            ledger.require(read(ce, "artifact-locks.json") == pins["ce/artifact-locks.json"], "wrong export")
        for name in FENCE:
            ledger.require(read(fence, name.split("/")[1], required=True) == pins[name], "wrong fence")
        for name in ARCHIVES:
            with regular(root, name, required=True) as stream:
                ledger.require(hashlib.file_digest(stream, "sha256").hexdigest() == pins["./" + name], "wrong archive")
                stream.seek(0)
                try:
                    storage_members(stream, name, oid, ci, registries.get(name))
                except (tarfile.TarError, OverflowError, RecursionError) as error:
                    raise ValueError("invalid checkpoint archive") from error
        images = registries["ce-registry.tar"].summary(states, registries["forge.tar"])
        return count, access | ci.summary() | images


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
        branches, access = storage(folder, pins, lfs_receipt(raw), raw)
    return dict(version=1, e8_receipt=e8[1], storage_files=len(pins), sql_files=len(sql), inputs_match=True,
                lfs_bytes_per_origin=LFS_SIZE, lfs_origins_verified=2, protected_branches=branches, **access,
                conversion_verified=False, behavioral_passes=0, release=False)


def copy_group(folder, target, names):
    for name in sorted(names):
        with regular(folder, name) as src, (target / name).open("xb") as dst:
            shutil.copyfileobj(src, dst)
            os.fchmod(dst.fileno(), 0o400)


def clone(checkpoint, destination, e8, source, binary, driver, attempt):
    """Publish only the verified input set. Never stage a whole lab directory."""
    pins = (e8, source, binary, driver, attempt)
    result = verify(checkpoint, *pins)
    root = checkpoint.absolute()
    out = destination.absolute()
    parent = out.parent
    ledger.require(".." not in out.parts and parent.resolve(strict=True) == parent
                   and not out.is_relative_to(root) and not out.is_relative_to(ledger.ROOT)
                   and not out.exists() and not out.is_symlink(), "invalid copy destination")
    info = parent.stat()
    ledger.require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700, "private parent required")
    with tempfile.TemporaryDirectory(dir=parent) as work:
        stage = Path(work) / "inputs"
        stage.mkdir(mode=0o700)
        for subdir in ("direct", "fence", "ce"):
            (stage / subdir).mkdir(mode=0o700)
        with directory(root) as folder, directory("direct", folder) as direct, \
                directory("fence", folder) as fence, directory("ce", folder) as ce:
            copy_group(folder, stage, ARCHIVES | {"SHA256SUMS"})
            copy_group(direct, stage / "direct", {"SHA256SUMS", "ce.sql", "forge.sql"})
            copy_group(fence, stage / "fence", {"queues", "watermark"})
            exports = EXPORTS | project_exports(read(ce, "repositories", small=True))
            if "artifact-locks.json" in os.listdir(ce):
                exports.add("artifact-locks.json")
            copy_group(ce, stage / "ce", exports)
        ledger.require(verify(stage, *pins) == result and verify(root, *pins) == result, "copy mismatch")
        out.mkdir(mode=0o700)
        stage.rename(out / "inputs")
    return dict(result, clone_verified=True)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("source", "binary", "driver", "attempt"):
        cli.add_argument("--" + name, required=True)
    cli.add_argument("--e8", nargs=2, metavar=("FILE", "SHA256"), required=True)
    cli.add_argument("--checkpoint", type=Path, required=True)
    cli.add_argument("--clone-into", type=Path, help="new private directory for a verified inputs copy")
    args = cli.parse_args(argv)
    try:
        pins = (stages.read(args.e8), args.source, args.binary, args.driver, args.attempt)
        if args.clone_into:
            result = clone(args.checkpoint, args.clone_into, *pins)
        else:
            result = verify(args.checkpoint, *pins)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError):
        print(json.dumps(dict(invalid=True, release=False)))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
