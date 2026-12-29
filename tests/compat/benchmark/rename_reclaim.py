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


def push(transport):
    endpoint(transport)
    git = local.git_ops
    root = transport.root/"replacement"
    root.mkdir()
    env = git._environment(root)
    git._local(root, env, "init", "--template=", "-b", "main")
    (root/"proof.txt").write_bytes(data.PROOF)
    git._local(root, env, "add", "proof.txt")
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


def create(journey):
    ledger.require(journey.prefix == "restart.verify" and "replacement" not in journey.tracked
                   and all(data.positive(k) for k in (journey.pid, journey.copy))
                   and journey.pid != journey.copy, "invalid or repeated path claim")
    journey.prefix = "handoff"
    journey.tracked["replacement"] = None
    project = journey.api("reclaim.create", "W02", "project", expected=201,
                          data=dict(name="origin", path="origin", namespace_id=journey.tracked[data.SOURCE],
                                    visibility="private", initialize_with_readme=False, auto_devops_enabled=False,
                                    default_branch="main"))
    pid = project.get("id") if isinstance(project, dict) else None
    journey.tracked["replacement"] = pid
    ledger.require(journey.rows[-1]["status"] == 201 and data.positive(pid) and pid not in (journey.pid, journey.copy)
                   and matches(journey, project, True), "unconfirmed replacement project")
    head = push(journey.client)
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


def observe(journey, stage, fault):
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


def schedule():
    for stage in PRE:
        yield stage+".reclaim.fetch", "W03", None, "owner", "observed", data.OLD
    yield "handoff.reclaim.create", "W02", "project", "owner", 201, None
    yield "handoff.reclaim.push", "W03", None, "owner", "observed", None
    for stage in POST:
        for label, path, actor, status in paths():
            yield stage+"."+label, "W02", "read", actor, status, path
        for label in ("replacement", "source"):
            yield f"{stage}.reclaim.{label}.id", "W02", "read", "owner", 200, None
            yield f"{stage}.reclaim.{label}.file", "W03", "file", "owner", 200, None
        yield stage+".reclaim.fork", "W03", "read", "owner", 200, None
        yield stage+".reclaim.fetch", "W03", None, "owner", "observed", data.OLD


def check(rows, fault):
    probes = [row for row in rows if ".reclaim." in row["selector"]]
    push_row, = (row for row in probes if row["selector"] == "handoff.reclaim.push")
    original, replacement = push_row["source_head"], push_row["head"]
    ledger.hexadecimal(original, 40)
    ledger.hexadecimal(replacement, 40)
    ledger.require(original != replacement, "identical handoff histories")
    history = {}
    drift = []
    for row, (selector, domain, route, actor, status, path) in zip(probes, schedule(), strict=True):
        changed = fault and selector == CONTROL
        expected = dict(selector=selector, role=actor, domain=domain, route=data.ROUTES[route] if route else None)
        if path:
            expected["repository"] = data.MOVED if changed else path
        if route:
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
        if fault:
            ledger.require(row["status"] == status and row["differences"] == (["commit"] if changed else []),
                           "unconfirmed retained Git control")
        if selector.startswith("reclaimed."):
            _, stage, key = selector.split(".", 2)
            observed = ledger.encode({k: v for k, v in row.items() if k != "selector"})
            if stage == "initial":
                history[key] = observed
            elif history[key] != observed:
                drift.append(key)
    return drift
