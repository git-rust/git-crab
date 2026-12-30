"""R00. Retain one Git remote while a new project claims the original URL."""

import os
from urllib.parse import quote

import ledger
import rename_data as data
import rest_client as client
import rest_local as local
from rest_requests import DENIED

PRE = ("before", "moved", "initial.verify", "restart.verify")
POST = ("reclaimed.initial", "reclaimed.restart")
CONTROL = "reclaimed.restart.reclaim.fetch"
LFS_PATHS = {"source": data.FINAL, "fork": data.FORK, "replacement": data.OLD}
LFS_CONTROL = "reclaimed.restart.reclaim.lfs.replacement"


def endpoint(transport):
    port = client.endpoint(transport.origin)
    ledger.require(transport.base == f"http://127.0.0.1:{port}", "wrong handoff server")


def fetch(journey, path):
    transport = journey.client
    endpoint(transport)
    ledger.require(journey.prefix in PRE+POST and path in (data.OLD, data.MOVED), "unbound Git fetch")
    git = local.git_ops
    root = transport.root/"retained"
    env = git._environment(root)
    origin = git._remote(transport.base, data.OLD)
    git_dir = root/".git"
    if journey.prefix == "before":
        root.mkdir()
        git._local(root, env, "init", "--template=", "-b", "main")
        git._local(root, env, "remote", "add", "origin", origin)
        journey.tracked["retained"] = git_dir.stat()
    ledger.require(git_dir.resolve(strict=True) == git_dir and os.path.samestat(git_dir.stat(), journey.tracked["retained"])
                   and git._local(root, env, "remote", "get-url", "--all", "origin") == (origin+"\n").encode(),
                   "changed retained Git remote")
    # Use a new local ref for each observation. A prior fetch or a stale
    # remote-tracking branch cannot satisfy a read on a later process.
    ref = "refs/handoff/" + journey.prefix
    ledger.require(not git._local(root, env, "for-each-ref", ref), "repeated retained fetch")
    remote = "origin" if path == data.OLD else git._remote(transport.base, path)
    env_auth = env | git._auth(local.OWNER, transport.tokens["owner"]) | dict(GIT_ALLOW_PROTOCOL="http")
    endpoint(transport)
    result = git._git(root, env_auth, "fetch", "--no-tags", "--no-recurse-submodules", "--refmap=",
                      remote, f"refs/heads/main:{ref}")
    endpoint(transport)
    if result.returncode:
        return dict(head=None, git_exit=result.returncode, sha256=None)
    tip = git._local(root, env, "rev-parse", "--verify", ref+"^{commit}").decode().strip()
    ledger.hexadecimal(tip, 40)
    proof = git._local(root, env, "cat-file", "blob", ref+":proof.txt")
    return dict(head=tip, git_exit=0, sha256=ledger.digest(proof))


def retained(journey, fault=False):
    expected = journey.tracked["replacement_tip"] if journey.prefix in POST else journey.head
    path = data.MOVED if fault and journey.prefix == POST[-1] else data.OLD
    result = fetch(journey, path)
    journey.record("reclaim.fetch", "W03", "observed")
    journey.rows[-1].update(result, repository=path)
    journey.check(fetch=result["git_exit"] == 0, bytes=result["sha256"] == ledger.digest(data.PROOF),
                  commit=result["head"] == expected)


def push(transport, *, with_lfs=False):
    endpoint(transport)
    git = local.git_ops
    root = transport.root/"replacement"
    root.mkdir()
    env = git._environment(root)
    git._local(root, env, "init", "--template=", "-b", "main")
    (root/"proof.txt").write_bytes(data.PROOF)
    git._local(root, env, "add", "proof.txt")
    if with_lfs:
        (root/"proof.bin").write_bytes(data.pointer(data.REPLACEMENT_BLOB))
        (root/".gitattributes").write_bytes(data.FILES[".gitattributes"])
        git._local(root, env, "add", "proof.bin", ".gitattributes")
    git._local(root, env, "commit", "-m", "New private project [skip ci]")
    tip = git._local(root, env, "rev-parse", "HEAD").decode().strip()
    ledger.hexadecimal(tip, 40)
    local.remote(transport.origin, transport.tokens["owner"], root, "push",
                 git._remote(transport.base, data.OLD), "main")
    return tip


def matches(journey, project, replacement):
    path = data.OLD if replacement else data.FINAL
    pid = journey.tracked["replacement"] if replacement else journey.pid
    group = journey.tracked[data.SOURCE if replacement else data.TARGET]
    return (data.matches(project, dict(id=pid, path_with_namespace=path, visibility="private",
                                       http_url_to_repo=journey.client.base+"/"+path+".git"))
            and data.matches(project.get("namespace"), dict(id=group)))


def create(journey, *, with_lfs=False):
    ledger.require(journey.prefix == "restart.verify" and "replacement" not in journey.tracked
                   and all(data.positive(k) for k in (journey.pid, journey.copy))
                   and journey.pid != journey.copy, "invalid or repeated path claim")
    settings = dict(name="origin", path="origin", namespace_id=journey.tracked[data.SOURCE],
                    visibility="private", initialize_with_readme=False, auto_devops_enabled=False,
                    default_branch="main")
    if with_lfs:
        ledger.require(journey.with_lfs and len(data.REPLACEMENT_BLOB) == len(data.BLOB)
                       and data.REPLACEMENT_BLOB != data.BLOB, "invalid replacement payload")
        settings["lfs_enabled"] = True
    journey.prefix = "handoff"
    journey.tracked["replacement"] = None
    project = journey.api("reclaim.create", "W02", "project", expected=201, data=settings)
    pid = project.get("id") if isinstance(project, dict) else None
    journey.tracked["replacement"] = pid
    ledger.require(journey.rows[-1]["status"] == 201 and data.positive(pid) and pid not in (journey.pid, journey.copy)
                   and matches(journey, project, True), "unconfirmed replacement project")
    if with_lfs:
        journey.lfs(data.OLD, "upload", blob=data.REPLACEMENT_BLOB)
        ledger.require(all(r["status"] == 200 and not r["differences"] for r in journey.rows[-2:]),
                       "unconfirmed replacement upload")
    head = push(journey.client, with_lfs=with_lfs)
    ledger.require(head != journey.head, "replacement must have a different commit")
    journey.tracked["replacement_tip"] = head
    journey.record("reclaim.push", "W03", "observed")
    journey.rows[-1].update(head=head, source_head=journey.head)


def paths():
    for index, path in enumerate(data.PATHS):
        for role in ("owner", "reporter", "maintainer", "outsider"):
            allowed = role in ("owner", "reporter" if path == data.OLD else "maintainer")
            status = (301 if path == data.MOVED else 200) if allowed else 404
            yield f"reclaim.path.{index}.{role}", path, role, status


def payload(path):
    return data.REPLACEMENT_BLOB if path == data.OLD else data.BLOB


def lfs_checks(row, path, head):
    result = row["lfs"]
    if result is not None:
        ledger.fields(result, ("repository", "fetch", "fsck", "size", "sha256"))
    return dict(
        repository=row["repository"] == path and data.matches(result, dict(repository=path)),
        commit=row["head"] == head,
        proof=row["content_sha256"] == ledger.digest(data.PROOF),
        pointer=row["pointer"] is True,
        fetch=data.matches(result, dict(fetch=0)),
        fsck=data.matches(result, dict(fsck=0)),
        bytes=data.matches(result, dict(size=len(payload(path)), sha256=ledger.digest(payload(path)))),
    )


def observe_lfs(journey, fault):
    for name, path in LFS_PATHS.items():
        label = "reclaim.lfs." + name
        switched = fault and journey.prefix + "." + label == LFS_CONTROL
        target = data.FINAL if switched else path
        expected = journey.tracked["replacement_tip"] if path == data.OLD else journey.head
        head = journey.head if switched else expected
        clone = journey.client.clone(target, lfs_head=head, lfs_blob=payload(target))
        result = clone.get("lfs")
        journey.record(label, "W03", "observed" if result is not None else "blocked", expected="observed")
        row = journey.rows[-1]
        row.update(repository=target, head=clone.get("head"), content_sha256=clone.get("content_sha256"),
                   pointer=clone.get("pointer"), lfs=result)
        journey.check(**lfs_checks(row, path, expected))


def observe(journey, stage, fault, *, with_lfs=False, wrong_lfs=False):
    ledger.require(stage in POST, "wrong path verification phase")
    journey.prefix = stage
    for label, path, actor, status in paths():
        url = "/api/v4/projects/" + quote(path, safe="") + "?license=true"
        reply = journey.client.request("GET", url, actor, None, None)
        journey.record(label, "W02", reply["status"], data.ROUTES["read"], status, actor)
        journey.rows[-1]["repository"] = path
        if status == 301:
            journey.check(**data.redirect(journey.client.base, journey.pid, reply))
        else:
            journey.check(direct=reply["location"] is None)
            if status == 200:
                journey.check(project=matches(journey, reply["body"], path == data.OLD))
            else:
                journey.check(hidden=reply["body"] == DENIED)
    for label, pid, head in (("replacement", journey.tracked["replacement"], journey.tracked["replacement_tip"]),
                             ("source", journey.pid, journey.head)):
        project = journey.api(f"reclaim.{label}.id", "W02", "read", pid)
        journey.check(project=matches(journey, project, label == "replacement"))
        file = journey.api(f"reclaim.{label}.file", "W03", "file", pid, "proof.txt", query="?ref=main")
        journey.check(bytes=data.content(file), commit=data.matches(file, dict(commit_id=head)))
    fork = journey.api("reclaim.fork", "W03", "read", journey.copy)
    journey.check(fork=data.matches(fork, dict(id=journey.copy, path_with_namespace=data.FORK, visibility="private"))
                  and data.matches(fork.get("forked_from_project"), dict(id=journey.pid, path_with_namespace=data.FINAL)))
    retained(journey, fault)
    if with_lfs:
        observe_lfs(journey, wrong_lfs)


def schedule(with_lfs=False):
    for stage in PRE:
        yield stage+".reclaim.fetch", "W03", None, "owner", "observed", data.OLD
    yield "handoff.reclaim.create", "W02", "project", "owner", 201, None
    if with_lfs:
        for operation in ("batch", "upload"):
            yield "handoff.lfs." + operation, "W03", None, "owner", 200, None
    yield "handoff.reclaim.push", "W03", None, "owner", "observed", None
    for stage in POST:
        for label, path, actor, status in paths():
            yield stage+"."+label, "W02", "read", actor, status, path
        for label in ("replacement", "source"):
            yield f"{stage}.reclaim.{label}.id", "W02", "read", "owner", 200, None
            yield f"{stage}.reclaim.{label}.file", "W03", "file", "owner", 200, None
        yield stage+".reclaim.fork", "W03", "read", "owner", 200, None
        yield stage+".reclaim.fetch", "W03", None, "owner", "observed", data.OLD
        if with_lfs:
            for name, path in LFS_PATHS.items():
                yield stage+".reclaim.lfs."+name, "W03", None, "owner", "observed", path


def check(rows, fault, *, with_lfs=False, wrong_lfs=False):
    ledger.require(not wrong_lfs or (with_lfs and not fault), "unbound LFS control")
    probes = [row for row in rows if ".reclaim." in row["selector"] or row["selector"].startswith("handoff.lfs.")]
    push_row, = (row for row in probes if row["selector"] == "handoff.reclaim.push")
    original, replacement = push_row["source_head"], push_row["head"]
    ledger.hexadecimal(original, 40)
    ledger.hexadecimal(replacement, 40)
    ledger.require(original != replacement, "identical handoff histories")
    history = {}
    drift = []
    for row, (selector, domain, route, actor, status, path) in zip(probes, schedule(with_lfs), strict=True):
        changed = fault and selector == CONTROL
        switched = wrong_lfs and selector == LFS_CONTROL
        expected = dict(selector=selector, role=actor, domain=domain, route=data.ROUTES[route] if route else None)
        if path:
            expected["repository"] = data.MOVED if changed else path
        if switched:
            expected["repository"] = data.FINAL
        if status != "observed" or ".reclaim.lfs." in selector:
            expected["expected_status"] = status
        ledger.require(data.matches(row, expected) and isinstance(row["differences"], list)
                       and ("status" in row["differences"]) == (row["status"] != status), "wrong path claim binding")
        if selector.endswith(".fetch"):
            head = replacement if selector.startswith("reclaimed.") else original
            issues = [name for name, valid in (("fetch", row["git_exit"] == 0),
                                               ("bytes", row["sha256"] == ledger.digest(data.PROOF)),
                                               ("commit", row["head"] == head)) if not valid]
            ledger.require(type(row["git_exit"]) is int and row["differences"] == issues, "invalid fetch result")
            if changed:
                ledger.require(row["head"] == original, "wrong retained Git control")
        if ".reclaim.lfs." in selector:
            checks = lfs_checks(row, path, replacement if path == data.OLD else original)
            issues = ["status"] if row["lfs"] is None else []
            issues.extend(key for key, valid in checks.items() if not valid)
            ledger.require(row["status"] == ("blocked" if row["lfs"] is None else "observed")
                           and row["differences"] == issues, "invalid LFS result")
            if switched:
                ledger.require(all(lfs_checks(row, data.FINAL, original).values()), "wrong LFS control source")
        if fault or wrong_lfs:
            issues = ["commit"] if changed else []
            if switched:
                issues = ["repository", "commit", "bytes"]
            ledger.require(row["status"] == status and row["differences"] == issues, "unconfirmed claim control")
        if selector.startswith("reclaimed."):
            _, stage, key = selector.split(".", 2)
            observed = ledger.encode({k: v for k, v in row.items() if k != "selector"})
            if stage == "initial":
                history[key] = observed
            elif history[key] != observed:
                drift.append(key)
    return drift
