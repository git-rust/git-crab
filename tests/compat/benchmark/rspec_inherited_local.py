"""Run translated T01 inherited writes on one disposable GitCrab and PostgreSQL 17."""
import argparse
import base64
from contextlib import chdir
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.parse import quote

import ledger
import projects_local as projects
import rest_client as client
import rest_local as local
import rspec
import rspec_inherited as upstream

NAMES = {"owner": local.OWNER, "parent": "parent-dev", "subgroup": "subgroup-dev"}
GROUPS = {"parent": "fixture", "subgroup": "fixture/nested"}
FORBIDDEN = "403 Forbidden"
DENIAL = FORBIDDEN + " - You are not allowed to push into this branch"
REASONS = {FORBIDDEN: "forbidden", DENIAL: "branch_denied", "Forbidden": "short_forbidden",
           "Not found": "not_found", "404 Project Not Found": "unknown_project"}


def target(membership):
    return {"parent": "subgroup", "subgroup": "parent"}[membership]


def payload(name):
    line, membership, kind = upstream.MAPPING[name]
    branch = f"new_branch_{line:016x}"
    project = GROUPS[target(membership)] + "/sample"
    root = "/projects/" + quote(project, safe="") + "/repository/"
    base = dict(branch=branch, start_branch="main")
    if kind == "file":
        path = "QA Test - File name"
        text = "QA Test - File content"
        route = "files/" + quote(path, safe="")
        body = dict(base, content=text, commit_message="QA Test - Commit message")
    else:
        path = "test.txt"
        text = "new file"
        route = "commits"
        body = dict(base, commit_message="Add new file", actions=[dict(action="create", file_path=path, content=text)])
    return root + route, body, path, text


def matches(membership, kind, status, body):
    if membership == "parent":
        return type(status) is int and status == 201 and isinstance(body, dict)
    expected = DENIAL if kind == "commit" else FORBIDDEN
    return (type(status) is int and status == 403 and isinstance(body, dict)
            and isinstance(body.get("message"), str) and expected in body["message"])


def reason(answer):
    if answer["status"] == 201:
        return "created"
    body = answer["body"]
    message = body.get("message") if isinstance(body, dict) else None
    return REASONS.get(message, "other") if isinstance(message, str) else "unavailable"


def actors(origin, tokens):
    ids = {}
    for role, name in NAMES.items():
        row = local.api(origin, tokens[role], "/user")
        identifier = row["id"]
        ledger.require(type(identifier) is int and identifier > 0 and identifier not in ids.values()
                       and row["username"] == name and row.get("is_admin", False) is False, "wrong actor")
        ids[role] = identifier
    return ids


def seed(origin, tokens, ids):
    groups, projects_by_group = {}, {}
    token = tokens["owner"]
    for role, path in GROUPS.items():
        slug = path.split("/")[-1]
        data = dict(name=slug, path=slug, visibility="public")
        if role == "subgroup":
            data.update(parent_id=groups["parent"])
        group = local.api(origin, token, "/groups", data)
        ledger.require(group["full_path"] == path and group["visibility"] == "public"
                       and group.get("parent_id") == data.get("parent_id"), "unexpected group")
        gid = groups[role] = group["id"]
        info = local.api(origin, token, "/projects",
                         dict(name="sample", path="sample", namespace_id=gid, visibility="public",
                              initialize_with_readme=True, default_branch="main", auto_devops_enabled=False,
                              builds_access_level="disabled"))
        projects_by_group[role] = info["id"]
    for role, gid in groups.items():
        local.api(origin, token, f"/groups/{gid}/members", dict(user_id=ids[role], access_level=30))
    return groups, projects_by_group


def verify(origin, tokens, ids, groups, projects_by_group):
    ledger.require(actors(origin, tokens) == ids, "replaced user")
    token = tokens["owner"]
    for role, gid in groups.items():
        members = local.api(origin, token, f"/groups/{gid}/members")
        grants = {r["id"]: r["access_level"] for r in members}
        ledger.require(grants.get(ids[role]) == 30 and ids[target(role)] not in grants, "wrong group membership")
        pid = projects_by_group[role]
        info = local.api(origin, token, f"/projects/{pid}")
        ledger.require(info["path_with_namespace"] == GROUPS[role] + "/sample"
                       and info["default_branch"] == "main" and info["visibility"] == "public",
                       "wrong project")
        direct = local.api(origin, token, f"/projects/{pid}/members")
        ledger.require(not any(r["id"] in (ids["parent"], ids["subgroup"]) for r in direct), "direct grant")
        members = local.api(origin, token, f"/projects/{pid}/members/all")
        access = {r["id"]: r["access_level"] for r in members}
        ledger.require(access.get(ids["parent"]) == 30 and
                       (access.get(ids["subgroup"]) == 30 if role == "subgroup" else ids["subgroup"] not in access),
                       "unverified effective permissions")


def refs(root, origin, tokens):
    result = {}
    for role, path in GROUPS.items():
        remote = origin.base + "/" + path + "/sample.git"
        output = local.remote(origin, tokens["owner"], root, "ls-remote", "--refs", "--heads", remote)
        branches = {}
        for pair in output.splitlines():
            sha, branch = pair.split("\t")
            ledger.hexadecimal(sha, 40)
            ledger.require(branch.startswith("refs/heads/"), "non-branch")
            branches[branch.removeprefix("refs/heads/")] = sha
        result[role] = branches
    return result


def reads(origin, token, group, pid, head):
    path = GROUPS[group] + "/sample"
    result = {}
    for label, key in (("id", str(pid)), ("path", quote(path, safe=""))):
        project = "/api/v4/projects/" + key
        meta = client.exchange(origin, token, project)
        branch = client.exchange(origin, token, project + "/repository/branches/main")
        info, row = meta["body"], branch["body"]
        result[label] = dict(
            project_status=meta["status"], branch_status=branch["status"],
            public=(meta["status"] == 200 and isinstance(info, dict) and info.get("id") == pid
                    and info.get("visibility") == "public" and info.get("path_with_namespace") == path
                    and info.get("default_branch") == "main"),
            main=(branch["status"] == 200 and isinstance(row, dict) and row.get("name") == "main"
                  and isinstance(row.get("commit"), dict) and row["commit"].get("id") == head),
        )
    return result


def perform(origin, tokens, ids, baseline, report):
    for name, (line, membership, kind) in upstream.MAPPING.items():
        route, data, _, _ = payload(name)
        group = target(membership)
        control = reads(origin, tokens[membership], group, ids[group], baseline[group]["main"])
        answer = client.exchange(origin, tokens[membership], "/api/v4" + route, data)
        report["cases"][name] = dict(line=line, membership=membership, operation=kind,
                                     expected=201 if membership == "parent" else 403, status=answer["status"],
                                     reason=reason(answer), reads=control,
                                     expectation=matches(membership, kind, answer["status"], answer["body"]))


def readback(origin, tokens, ids, heads, report, stage):
    for name, record in report["cases"].items():
        _, data, path, text = payload(name)
        branch = data["branch"]
        group = target(record["membership"])
        present = branch in heads[group]
        if record["membership"] == "subgroup":
            record[stage] = not present
            continue
        if not present:
            record[stage] = False
            continue
        route = f"/api/v4/projects/{ids[group]}/repository/files/{quote(path, safe='')}?ref={branch}"
        result = client.exchange(origin, tokens["owner"], route)
        row = result["body"]
        record[stage] = (result["status"] == 200 and isinstance(row, dict) and row.get("file_path") == path
                         and row.get("ref") == branch and row.get("encoding") == "base64"
                         and row.get("commit_id") == heads[group][branch]
                         and isinstance(row.get("content"), str)
                         and "".join(row["content"].split()) == base64.b64encode(text.encode()).decode())


def run(report, binary):
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    ledger.require(pg.startswith("17."), "PostgreSQL 17 required")
    report.update(stage="postgres", postgres=pg)
    with tempfile.TemporaryDirectory(prefix="t01-") as work, chdir(work):
        root = Path(work)
        ledger.require(shutil.disk_usage(root).free >= 750 << 20, "insufficient space")
        env.update(HOME=work, TMPDIR=work, LC_ALL="C", TZ="UTC", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with local.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            report["stage"] = "accounts"
            tokens = {role: local.smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                      for role, name in NAMES.items()}
            port = 0
            for stage in ("initial", "restart"):
                report["stage"] = stage
                with local.smoke.application(root, env, with_process=True, binary=binary, port=port) as (base, child):
                    origin = local.Local(base, child)
                    ledger.require(projects.binary_digest(f"/proc/{child.pid}/exe") == report["binary_sha256"],
                                   "wrong binary")
                    if stage == "initial":
                        report["stage"] = "groups"
                        port = client.endpoint(origin)
                        previous = child.pid
                        ids = actors(origin, tokens)
                        groups, project_ids = seed(origin, tokens, ids)
                    else:
                        ledger.require(previous != child.pid and client.endpoint(origin) == port, "invalid restart")
                    report["stage"] = stage + "_membership"
                    verify(origin, tokens, ids, groups, project_ids)
                    if stage == "initial":
                        report["stage"] = "before"
                        before = refs(root, origin, tokens)
                        ledger.require(all(set(r) == {"main"} for r in before.values()), "unverified baseline")
                        report["stage"] = "requests"
                        perform(origin, tokens, project_ids, before, report)
                    report["stage"] = stage + "_readback"
                    heads = refs(root, origin, tokens)
                    if stage == "initial":
                        after = heads
                        report["main_unchanged"] = all(heads[k].get("main") == before[k]["main"] for k in heads)
                    else:
                        report["stable_refs"] = after == heads
                    readback(origin, tokens, project_ids, heads, report, stage)
                ledger.require(child.poll() is not None, "receiver still running")
    report.update(stage="done", outcome=verdict(report))


def flags(record, *keys):
    values = [record[key] for key in keys]
    ledger.require(all(type(value) is bool for value in values), "invalid observation flag")
    return all(values)


def http_status(value):
    ledger.require(type(value) is int and 100 <= value <= 599, "invalid observation status")
    return value


def check_reads(reads):
    ledger.fields(reads, ("id", "path"))
    matched = True
    for control in reads.values():
        matched &= http_status(control["project_status"]) == 200
        matched &= http_status(control["branch_status"]) == 200
        matched &= flags(control, "public", "main")
    return matched


def verdict(report):
    ledger.require(report["cases"].keys() == upstream.MAPPING.keys(), "incomplete T01 observations")
    matched = flags(report, "main_unchanged", "stable_refs")
    for key, (line, membership, operation) in upstream.MAPPING.items():
        row = report["cases"][key]
        expected = 201 if membership == "parent" else 403
        status = http_status(row["status"])
        ledger.require(http_status(row["expected"]) == expected, "changed write expectation")
        label = row["reason"]
        ledger.require(type(row["line"]) is int and label in (*REASONS.values(), "other", "unavailable", "created")
                       and (label == "created") == (status == 201),
                       "inconsistent write observation")
        if membership == "subgroup" and row["expectation"] is True:
            # A longer message may pass the upstream substring check but lack an exact label.
            ledger.require(status == 403 and (label in ("branch_denied", "other")
                           or (operation == "file" and label == "forbidden")), "inconsistent denial")
        matched &= check_reads(row["reads"])
        matched &= (row["line"], row["membership"], row["operation"], status) == (
            line, membership, operation, expected
        )
        matched &= flags(row, "expectation", "initial", "restart")
    return "local_match" if matched else "difference"


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    if (args.out.is_symlink() or args.out.exists() or any(
            args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.scope))
            or any(os.environ.get(k) for k in ("DATABASE_URL", "FORGE_REPOS", "BASE_URL"))):
        parser.error("use an isolated process and fresh output outside source trees")
    os.umask(0o077)
    report = dict(stage="pins", mode="translated_api", paired=False, behavioral_passes=0, cases={},
                  outcome="blocked", ce_sha=ledger.CE, source_blob=upstream.BLOB, blocked_legs=list(ledger.LEGS))
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        ledger.require(projects.binary_digest(binary) == args.binary_sha256, "wrong binary")
        scope, plan = rspec.read_plan(args.scope)
        ledger.require(all(plan[name]["ce_blob"] == upstream.BLOB for name in upstream.MAPPING), "changed QA source")
        report.update(binary_sha256=args.binary_sha256, source_sha=args.source_sha, plan_sha256=scope["plan_sha256"],
                      scope_approved=scope["approved"], scope_gitcrab_sha=scope["gitcrab_sha"],
                      driver_sha256=ledger.digest(Path(__file__).read_bytes()))
        run(report, binary)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        report["outcome"] = "blocked"
        report["failure"] = type(error).__name__
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(ledger.encode(report).decode().strip())
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    raise SystemExit(main())
