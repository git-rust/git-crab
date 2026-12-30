"""D05. Reconcile both E8 registry Git histories and rehearse the CE LFS import."""
import hashlib
from pathlib import Path
import re
import tarfile
from typing import NamedTuple
import zlib

import conversion_copies as copies
import conversion_grants as grants
import conversion_lfs_api
import conversion_packages
import fixtures_local as lab
import ledger
import snapshot

SIZE = copies.LFS_SIZE
PACK = r"objects/pack/pack-[a-f0-9]{40}\."
LOOSE = r"objects/[a-f0-9]{2}/[a-f0-9]{38}"
MAIN = "refs/heads/main"


class Source(NamedTuple):
    project: list
    repo: Path
    commit: str
    oid: str
    content: bytes


def repository(stream, digest, side, pid, name, uid, owner, namespace_id, oid):
    ce = side == "ce"
    ledger.require(type(pid) is int and 0 < pid < 2**63, "invalid registry ID")
    tables = ["projects", "namespaces"]
    if ce:
        tables += ["project_repositories", "lfs_objects", "lfs_objects_projects"]
    found = {}
    for table, row in conversion_packages.copy_rows(stream, digest, tables=["public."+t for t in tables]):
        kind = table.removeprefix("public.")
        if kind == "projects" and row["id" if ce else "api_id"] != str(pid) and row["name"] != name:
            continue
        if kind == "namespaces" and row["path" if ce else "full_path"] != owner:
            continue
        if kind == "project_repositories" and row["project_id"] != str(pid):
            continue
        ledger.require(kind not in found, "ambiguous registry ownership")
        found[kind] = row
    ledger.fields(found, tables)
    project, namespace = found["projects"], found["namespaces"]
    ledger.require(project["name"] == name and project["namespace_id"] == namespace["id"]
                   and type(namespace_id) is int and 0 < namespace_id < 2**63 and namespace["id"] == str(namespace_id)
                   and project["lfs_enabled"] in ("t", r"\N"), "different registry namespace or settings")
    if not ce:
        prefix = f"repos/{project['id']}.git"
        ledger.require(project["api_id"] == str(pid) and project["owner"] == namespace["personal_owner"] == owner
                       and project["ready"] == namespace["lfs_enabled"] == "t" and project["visibility"] == "private"
                       and re.fullmatch(copies.FORGE_REPO, prefix), "wrong reverse repository")
        return prefix + "/"
    obj, link = found["lfs_objects"], found["lfs_objects_projects"]
    ledger.require(project["id"] == link["project_id"] == str(pid) and project["path"] == name
                   and project["creator_id"] == namespace["owner_id"] == str(uid)
                   and project["visibility_level"] == "0" and namespace["lfs_enabled"] in ("t", r"\N")
                   and re.fullmatch(r"[1-9][0-9]{0,18}", obj["id"]) and int(obj["id"]) < 2**63
                   and obj["id"] == link["lfs_object_id"]
                   and link["repository_type"] in ("0", r"\N") and link["oid"] == obj["oid"] == oid
                   and obj["size"] == str(SIZE) and obj["file_store"] == "1" and obj["file"] == oid[4:],
                   "wrong CE LFS association")
    key = ledger.digest(str(pid).encode())
    path = f"@hashed/{key[:2]}/{key[2:4]}/{key}"
    repo = found["project_repositories"]
    ledger.require(repo["disk_path"] == path and repo["object_format"] == "0", "wrong project storage")
    return f"git-data/repositories/{path}.git/"


def members(stream, prefix, payload):
    """Select bounded object data only. Do not copy hooks, config, credentials or arbitrary refs."""
    files = {}
    seen = set()
    with tarfile.open(fileobj=stream, mode="r:") as archive:
        for entry in archive:
            path = entry.name
            if not (path == payload or path.startswith(prefix) or prefix.startswith(path + "/")):
                continue
            ledger.require(path not in seen and not {"", ".", ".."}.intersection(path.split("/")),
                           "ambiguous member")
            seen.add(path)
            if entry.isdir():
                continue
            relative = path.removeprefix(prefix)
            if path != payload:
                ledger.require(path.startswith(prefix) and relative not in
                               ("objects", "refs", "refs/heads", "shallow", "info/grafts"), "indirect Git path")
                if relative in ("objects/info/packs", "objects/info/commit-graph") or re.fullmatch(
                        PACK+"(bitmap|rev)", relative):
                    continue
                if relative not in ("HEAD", "packed-refs", MAIN):
                    if not relative.startswith(("objects/", "refs/", "reftable/")):
                        continue
                    ledger.require(re.fullmatch(LOOSE, relative) or re.fullmatch(PACK+"(pack|idx)", relative),
                                   "unsupported object or ref")
            ledger.require(len(files) < 8 and entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
                           and entry.sparse is None and 0 < entry.size <= (SIZE if path == payload else 16384),
                           "unexpected LFS or Git member")
            with archive.extractfile(entry) as data:
                files[relative] = data.read()
    return files.pop(payload.removeprefix(prefix), None), files


def git(env, repo, *args):
    return snapshot.invoke(env, "git", "--no-replace-objects", "-c", "protocol.allow=never", "-c",
                           "core.hooksPath=/dev/null", "--git-dir", repo, *args)


def verify_git(env, repo, commit, oid):
    git(env, repo, "fsck", "--full", "--strict", "--no-dangling")
    identity = b"Fixture Owner <owner@example.invalid> 1767225600 +0000\n"
    tree = git(env, repo, "rev-parse", "HEAD^{tree}")
    pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {SIZE}\n".encode()
    ledger.require(git(env, repo, "symbolic-ref", "HEAD") == b"refs/heads/main\n"
                   and git(env, repo, "rev-parse", "HEAD") == (commit+"\n").encode()
                   and git(env, repo, "cat-file", "commit", "HEAD") == (
                       b"tree " + tree + b"author " + identity + b"committer " + identity + b"\nAdd LFS payload\n")
                   and re.fullmatch(rb"100644 blob [a-f0-9]{40}\t\.gitattributes\n100644 blob [a-f0-9]{40}\tpayload.bin\n",
                                    git(env, repo, "ls-tree", "HEAD"))
                   and git(env, repo, "cat-file", "blob", "HEAD:.gitattributes")
                   == b"*.bin filter=lfs diff=lfs merge=lfs -text\n"
                   and git(env, repo, "cat-file", "blob", "HEAD:payload.bin") == pointer, "wrong registry Git history")


def inflate(data):
    reader = zlib.decompressobj()
    decoded = reader.decompress(data, 512)
    ledger.require(reader.eof and len(decoded) < 512, "unexpected Git object size")
    return decoded, reader.unused_data


def stage(env, repo, files, commit, oid):
    ledger.require(files.pop("HEAD") == b"ref: refs/heads/main\n", "wrong default branch")
    packed = [line for line in files.pop("packed-refs", b"").splitlines() if not line.startswith(b"#")]
    loose = files.pop(MAIN, b"")
    ledger.require((packed == [(commit+" "+MAIN).encode()] and not loose)
                   or (not packed and loose == (commit+"\n").encode()), "wrong LFS ref")
    repo.mkdir(mode=0o700)
    snapshot.invoke(env, "git", "init", "--bare", "--quiet", "--initial-branch=main", "--template=", repo)
    packs = [key for key in files if re.fullmatch(PACK+"pack", key)]
    if packs:
        path, = packs
        data = files.pop(path)
        # One initial push contains four tiny non-delta objects. Bound inflation
        # before asking Git to regenerate and check the captured index.
        ledger.require(data[:12] == b"PACK\0\0\0\2\0\0\0\4", "unexpected LFS pack")
        remaining = data[12:]
        for _ in range(4):
            ledger.require(len(remaining) > 20 and remaining[0] & 0x70 in (0x10, 0x20, 0x30)
                           and remaining[0] & 0x80 and remaining[1] < 32, "unsupported pack entry")
            decoded, tail = inflate(remaining[2:])
            ledger.require(len(decoded) == (remaining[0] & 15) + 16 * remaining[1], "wrong pack length")
            remaining = tail
        ledger.require(len(remaining) == 20 and path.endswith(remaining.hex()+".pack"), "wrong Git pack name")
        (repo/path).write_bytes(data)
        git(env, repo, "index-pack", "--strict", repo/path)
        index = path[:-4]+"idx"
        ledger.require(files.pop(index) == (repo/index).read_bytes() and not files, "different Git index")
    else:
        ledger.require(len(files) == 4, "incomplete loose object set")
        for path, data in files.items():
            decoded, tail = inflate(data)
            header, _, body = decoded.partition(b"\0")
            ledger.require(re.fullmatch(LOOSE, path) and not tail and re.fullmatch(rb"(blob|commit|tree) [1-9]\d{0,2}",
                           header) and int(header.split()[1]) == len(body), "unexpected loose object")
            (repo/path).parent.mkdir(exist_ok=True)
            (repo/path).write_bytes(data)
    git(env, repo, "update-ref", MAIN, commit)
    verify_git(env, repo, commit, oid)


def plan(home, root, raw, accounts):
    exchange = raw["exchange"]
    states = raw["rounds"]["A"]["state"]
    run = raw["run_id"]
    name = run + "-registry"
    (uid, owner), = ((uid, user) for label, uid, user in accounts["accounts"]
                     if label == run and user.endswith("owner"))
    oid = copies.lfs_receipt(raw)
    commit = states["ce"]["supplemental"]["lfs"]["commit"]
    env = lab.local.environment(home)
    content = {}
    for side, direction in (("ce", "ce_to_forge"), ("forge", "forge_to_ce")):
        projects = states[side]["projects"]
        ledger.fields(projects, ("ci", "git", "registry", "ui"))
        ledger.require(all(type(key) is int and 0 < key < 2**63 for key in projects.values())
                       and len(set(projects.values())) == 4, "ambiguous registry ID")
        pid = projects["registry"]
        namespace = states[side]["namespace_ids"]["owner"]
        settings = states[side]["supplemental"]["lfs_settings"]
        ledger.require(settings["passed"] is settings["lfs_enabled"] is True
                       and ledger.encode(settings["statuses"]) == ledger.encode([200]), "unverified LFS settings")
        row = states[side]["supplemental"]["lfs"]
        ledger.require(row["commit"] == commit and ledger.encode(row["statuses"]) == ledger.encode([200, 200]),
                       "unverified LFS receipt")
        with copies.directory(root) as folder, copies.directory("direct", folder) as direct:
            with copies.regular(direct, side+".sql", True) as sql:
                digest = exchange[direction]["direct"]["source_sha256"]
                prefix = repository(sql, digest, side, pid, name, uid, owner, namespace, oid)
            with copies.regular(folder, side+".tar", True) as archive:
                pinned = exchange["checkpoint"]["sha256"]["./"+side+".tar"]
                ledger.require(hashlib.file_digest(archive, "sha256").hexdigest() == pinned, "changed LFS tar")
                archive.seek(0)
                path = (f"{copies.LFS_ROOT}/{oid[:2]}/{oid[2:4]}/{oid[4:]}" if side == "ce"
                        else f"{prefix}forge-lfs/{oid[:2]}/{oid[2:]}")
                try:
                    data, files = members(archive, prefix, path)
                    ledger.require(data is not None and len(data) == SIZE and ledger.digest(data) == oid,
                                   "foreign LFS payload")
                    stage(env, home/(side+".git"), files, commit, oid)
                except (tarfile.TarError, zlib.error, KeyError) as error:
                    raise ValueError("invalid LFS archive") from error
                content[side] = data
    ledger.require(content["ce"] == content["forge"], "different LFS bytes")
    pid = states["ce"]["projects"]["registry"]
    return Source([pid, run, pid, owner, name], home/"ce.git", commit, oid, content["ce"])


def refusal(result, reason, oid):
    ledger.require(result.returncode == 1 and not result.stdout
                   and (reason + oid).encode() in result.stderr, "unconfirmed LFS refusal")


def exercise(home, env, binary, folder, raw, accounts, mapping, item, *, api=False):
    env = dict(env, FORGE_REPOS=str(home/"repos"))
    lab.local.verify_database(home, env)
    pid, _, _, owner, name = item.project
    expected = grants.expected(folder, raw, accounts, mapping)
    project = dict(projects=[item.project], counts=[1, 1, 2, 2],
                   grants=[g for g in expected["grants"] if g[0] == pid],
                   receipts=[r for r in expected["receipts"] if r[0] == pid])
    users = home/"mapped-users.tsv"
    users.write_bytes(mapping)
    cmd = grants.repository(binary, folder, item.project)
    digest = ledger.decode(snapshot.invoke(env, *cmd, "--source", item.repo, "--dry-run"))["snapshot_sha256"]
    ledger.hexadecimal(digest)
    snapshot.invoke(env, *cmd, "--source", item.repo, "--expect-snapshot", digest)
    scope = ["--owner", owner, "--name", name]
    for _ in range(2):
        snapshot.invoke(env, str(binary), "import-project-members", *scope, "--source-project", str(pid),
                        "--source", folder/"members", "--users", users)
        grants.reconcile(ledger.decode(lab.local.pg(env, grants.READBACK)), project)

    def target():
        lab.local.verify_database(home, env)
        uuid = lab.local.pg(env, "SELECT id FROM projects WHERE ready AND forge_lfs_enabled(id)").decode()
        path = f"repos/{uuid}.git"
        ledger.require(re.fullmatch(copies.FORGE_REPO, path) and (home/path).resolve(strict=True) == home/path,
                       "different LFS target")
        return home/path

    repo = target()
    verify_git(env, repo, item.commit, item.oid)
    source = home/"lfs-objects"
    oid = item.oid
    payload = source/oid[:2]/oid[2:4]/oid[4:]
    payload.parent.mkdir(parents=True)
    file = repo/"forge-lfs"/oid[:2]/oid[2:]
    manifest = folder/"lfs"
    ledger.require(manifest.read_bytes() == f"{oid}\t{SIZE}\n".encode(), "changed LFS manifest")
    audit = [str(binary), "check-lfs", *scope]
    command = [str(binary), "import-lfs", *scope, "--layout", "gitlab", "--source", source, "--manifest"]

    def reject(args, reason):
        result = snapshot.invoke(env, *args, success=False)
        refusal(result, reason, oid)

    def readback():
        snapshot.invoke(env, *cmd, "--verify-target", "--expect-snapshot", digest)
        grants.reconcile(ledger.decode(lab.local.pg(env, grants.READBACK)), project)
        ledger.require(target() == repo and file.resolve(strict=True) == file and file.stat().st_nlink == 1
                       and file.read_bytes() == item.content, "different stored LFS object")
        expected_audit = f"LFS OK: {owner}/{name}, 1 stored objects, {SIZE} bytes, 1 reachable pointer blobs\n"
        ledger.require(snapshot.invoke(env, *audit) == expected_audit.encode(), "wrong pointer or stored count")
        return lab.identity(file)

    reject(audit, "missing LFS object ")
    altered = bytes([item.content[0] ^ 1]) + item.content[1:]
    wrong = home/"unrelated.tsv"
    wrong.write_bytes(f"{ledger.digest(altered)}\t{SIZE}\n".encode())
    payload.write_bytes(item.content)
    reject([*command, wrong], "project manifest does not authorize ")
    ledger.require(not file.exists(), "unauthorized payload published")
    payload.write_bytes(altered)
    reject([*command, manifest], "LFS size or SHA-256 mismatch for ")
    ledger.require(not file.exists(), "rejected payload published")
    payload.write_bytes(item.content)
    prior = None
    for copied in (1, 0):
        line = f"LFS import {owner}/{name}: {copied} copied, {1-copied} already verified, 1 reachable pointer blobs\n"
        ledger.require(snapshot.invoke(env, *command, manifest) == line.encode(), "wrong LFS import result")
        stored = readback()
        ledger.require(prior is None or prior == stored, "retry replaced the stored object")
        prior = stored
    file.write_bytes(altered)
    reject(audit, "LFS checksum mismatch for ")
    reject([*command, manifest], "LFS size or SHA-256 mismatch for ")
    ledger.require(file.read_bytes() == altered and payload.read_bytes() == item.content, "unexpected retry write")
    file.write_bytes(item.content)
    ledger.require(readback() == prior, "wrong restored object")
    verify_git(env, repo, item.commit, oid)
    result = dict(source_histories=2, project_grants=3, reachable_pointers=1, bytes=SIZE, stable_retry=True,
                  missing_refused=True, manifest_refused=True, source_corruption_refused=True,
                  destination_corruption_refused=True)
    if api:
        result["api"] = conversion_lfs_api.rehearse(home, env, binary, item, accounts, mapping)
        ledger.require(readback() == prior, "changed LFS target after restart")
        verify_git(env, repo, item.commit, oid)
    return result
