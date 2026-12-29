#!/usr/bin/env python3
"""D06. Read imported objects, allocate the next IDs and recheck after restart."""
import argparse
from contextlib import chdir
import os
from pathlib import Path
import signal
import subprocess

import ledger
import migration
import rest_client
import rest_local
import schema
import snapshot

ISSUE = "issues"
MR = "merge_requests"
SCOPE = ((ISSUE, 42), (ISSUE, 43), (MR, 42))
IMPORTED = ((400, "alice", "Issue 400"), (401, "bob", "Issue 401"), (87, "bob", "Proposal from fork"))
NEW_PATH = "fresh-after-import"
TOPIC = "d06-followup"
PAYLOAD = "local d06"
READS = [dict(phase="write", gets=21, posts=5), dict(phase="restart", gets=13, posts=0)]
ITEMS = """
 SELECT 'issues' AS kind, p.api_id AS project, i.iid, i.id, i.author, i.title, c.last_iid,
        x.source_issue AS source
 FROM issues i JOIN projects p ON p.id=i.project_id
 LEFT JOIN issue_counters c ON c.project_id=p.id
 LEFT JOIN gitlab_issue_imports x ON x.target_project=p.id AND x.issue_id=i.id AND x.source_project=p.api_id
 UNION ALL
 SELECT 'merge_requests', p.api_id, r.iid, r.api_id, r.author, r.title, c.last_iid, x.source_review
 FROM reviews r JOIN projects p ON p.id=r.project_id
 LEFT JOIN review_counters c ON c.project_id=p.id
 LEFT JOIN gitlab_review_imports x ON x.target_project=p.id AND x.review_id=r.id AND x.source_project=p.api_id
 ORDER BY kind,project,iid
"""
ACTORS = """
 SELECT x.source_user AS source, a.api_id AS id, a.username
 FROM gitlab_account_imports x JOIN accounts a USING(username)
 WHERE x.source_instance='ce-lab' ORDER BY x.source_user
"""
PROJECTS = """
 SELECT p.api_id AS id, n.full_path AS path, r.source_id AS source
 FROM projects p LEFT JOIN namespace_routes n ON p.id=n.project_id
 LEFT JOIN gitlab_repository_import_projects r ON p.id=r.target_project AND r.source_instance='ce-lab'
 ORDER BY p.api_id
"""


def exact(value, expected, message):
    # JSON comparison distinguishes a boolean from IID 1 and null from zero.
    snapshot.require(ledger.encode(value) == ledger.encode(expected), message)


def number(value):
    snapshot.require(type(value) is int and value > 0, "invalid target identifier")
    return value


def first_project(state):
    last, called = state["last_value"], state["is_called"]
    snapshot.require(type(called) is bool, "missing sequence state")
    next_id = number(last) + int(called)
    snapshot.require(max(migration.PATHS) < next_id <= 2**63-1, "project sequence behind or exhausted")
    return next_id


def title(kind, project):
    return f"New {kind} for {project}"


def reconcile(rows, projects, fresh=None):
    """Use source receipts to derive native IDs independently of HTTP responses."""
    paths = [dict(id=k, path=v, source=k) for k, v in migration.PATHS.items()]
    if fresh is not None:
        paths.append(dict(id=number(fresh), path="bob/"+NEW_PATH, source=None))
    exact(projects, paths, "project receipt or allocation mismatch")
    expected = []
    used = {ISSUE: set(), MR: set()}
    for (kind, project), (source, author, text) in zip(SCOPE, IMPORTED, strict=True):
        expected.append(dict(kind=kind, project=project, iid=1, title=text, author=author,
                             source=source, last_iid=1 if fresh is None else 2))
        if fresh is not None:
            expected.append(dict(kind=kind, project=project, iid=2, title=title(kind, project),
                                 author="bob", source=None, last_iid=2))
    exact([{k: v for k, v in row.items() if k != "id"} for row in rows], expected,
          "import receipt, local counter or item mismatch")
    for row in rows:
        identity, kind = number(row["id"]), row["kind"]
        snapshot.require(identity not in used[kind], "reused global identifier")
        used[kind].add(identity)
    return {(r["kind"], r["project"], r["iid"]): r for r in rows}


def fields(body, expected, error):
    snapshot.require(isinstance(body, dict) and expected.keys() <= body.keys(), error)
    exact({k: body[k] for k in expected}, expected, error)


def identities(actors):
    exact([(r["source"], r["username"]) for r in actors], [(1, "alice"), (20, "bob")], "wrong account receipts")
    snapshot.require(len({number(r["id"]) for r in actors}) == 2, "duplicate local account")
    return {r["username"]: dict(id=r["id"], username=r["username"]) for r in actors}


def item(body, row, users):
    fields(body, dict(id=row["id"], iid=row["iid"], project_id=row["project"],
                      title=row["title"], state="opened"), "API item identity mismatch")
    fields(body.get("author"), users[row["author"]], "API author mismatch")


def read(api, graph, projects, commits, users):
    for project in projects:
        pid = project["id"]
        fields(api(f"/projects/{pid}"), dict(id=pid, path_with_namespace=project["path"], visibility="private"),
               "API project mismatch")
    for (kind, pid, iid), row in graph.items():
        data = api(f"/projects/{pid}/{kind}/{iid}")
        item(data, row, users)
        if kind == MR:
            fields(data, dict(source_project_id=44 if iid == 1 else 42, target_project_id=42,
                              source_branch="topic" if iid == 1 else TOPIC, target_branch="main",
                              sha=commits[iid]), "MR ref mismatch")
        elif iid == 1:
            notes = api(f"/projects/{pid}/issues/1/notes")
            expected = next(e for e in migration.EXPECTED if e["project"] == pid)
            snapshot.require(isinstance(notes, list) and len(notes) == 1, "unexpected imported notes")
            fields(notes[0], dict(noteable_id=row["id"], body=expected["body"]), "API note mismatch")
            fields(notes[0].get("author"), users[expected["commenter"]], "API commenter mismatch")


def write(api, fresh):
    project = api("/projects", dict(name=NEW_PATH, path=NEW_PATH, visibility="private",
                  initialize_with_readme=False, auto_devops_enabled=False, builds_access_level="disabled"))
    fields(project, dict(id=fresh, path_with_namespace="bob/"+NEW_PATH), "first project ID mismatch")
    created = {}
    for kind, pid in SCOPE:
        payload = dict(title=title(kind, pid))
        if kind == MR:
            api("/projects/42/repository/files/after.txt", dict(branch=TOPIC, start_branch="main",
                commit_message="First write after import [skip ci]", content=PAYLOAD))
            payload.update(source_branch=TOPIC, target_branch="main")
        created[(kind, pid, 2)] = api(f"/projects/{pid}/{kind}", payload)
    return created


def branch(env, parent):
    rows = migration.records(env, "SELECT id FROM projects WHERE api_id=42")
    directory = Path(env["HOME"])/"repos"/(rows[0]["id"]+".git")
    git = ("git", "--git-dir", directory)
    tip = snapshot.invoke(env, *git, "rev-parse", "refs/heads/"+TOPIC).decode().strip()
    ledger.hexadecimal(tip, 40)
    exact(snapshot.invoke(env, *git, "show", "-s", "--format=%P", tip).decode().strip(), parent, "wrong base")
    snapshot.require(snapshot.invoke(env, *git, "cat-file", "blob", tip+":after.txt") == PAYLOAD.encode(),
                     "file content mismatch")
    return tip


def exercise(env, binary, ids, actor):
    snapshot.require(actor and actor.isprintable(), "missing fixture actor")
    home = Path(env["HOME"])
    env = dict(env, FORGE_GRAVATAR_ENABLED="false")
    seq, = migration.records(env, "SELECT last_value,is_called FROM projects_api_id_seq")
    fresh = first_project(seq)
    projects = migration.records(env, PROJECTS)
    users = identities(migration.records(env, ACTORS))
    imported = reconcile(migration.records(env, ITEMS), projects)
    commits = {1: ids[44]["commit"]}
    counts = []
    previous = None
    with chdir(home):
        for phase in ("write", "restart"):
            with rest_local.smoke.application(home, env, with_process=True, binary=binary) as (base, child):
                snapshot.require(previous is None or (previous.pid != child.pid and previous.poll() is not None),
                                 "service not restarted")
                previous = child
                origin = rest_local.Local(base, child)
                statuses = []

                def api(path, payload=None):
                    response = rest_client.exchange(origin, actor, "/api/v4"+path, payload)
                    code = response["status"]
                    snapshot.require(code == (200 if payload is None else 201),
                                     f"{phase} request {len(statuses)+1} status {code}")
                    statuses.append(code)
                    return response["body"]

                fields(api("/user"), users["bob"], "wrong actor")
                if phase == "write":
                    read(api, imported, projects, commits, users)
                    created = write(api, fresh)
                    commits[2] = branch(env, ids[42]["commit"])
                exact(identities(migration.records(env, ACTORS)), users, "account map changed")
                projects = migration.records(env, PROJECTS)
                current = reconcile(migration.records(env, ITEMS), projects, fresh)
                for key, row in imported.items():
                    exact(current[key], dict(row, last_iid=2), "imported ID changed after write")
                for key, data in created.items():
                    item(data, current[key], users)
                exact(branch(env, ids[42]["commit"]), commits[2], "persisted Git tip changed")
                read(api, current, projects, commits, users)
                counts.append(dict(phase=phase, gets=statuses.count(200), posts=statuses.count(201)))
    exact(counts, READS, "incomplete HTTP observations")
    return dict(next_project=fresh, restart=True, requests=counts,
                objects=[{k: row[k] for k in ("kind", "project", "source", "id", "iid", "last_iid")}
                         for row in current.values()])


def run(binary, digest, candidate):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(digest)
    sources = {path: ledger.digest(schema.git(schema.ROOT, "cat-file", "blob", candidate+":"+path))
               for path in ("src/import_accounts.rs", "src/import/identity.rs", "src/import_issues/mod.rs", "src/import_reviews.rs",
                            "src/v4/issues.rs", "src/reviews.rs")}
    result = migration.run(binary, digest, True, after_import=exercise)
    allocation = result.get("allocation")
    snapshot.require(isinstance(allocation, dict) and allocation.get("restart") is True
                     and allocation.get("requests") == READS and len(allocation.get("objects", ())) == 6,
                     "missing post-import proof")
    return dict(kind="migration_allocation", candidate=candidate, candidate_files=sources, binary_sha256=digest,
                driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                implementation_sha256=ledger.digest(Path(__file__).read_bytes()), synthetic=True,
                database=result["database"], boundaries=result["boundaries"],
                import_driver_sha256=result["implementation_sha256"],
                manifest_sha256=result["manifest_sha256"], allocation=allocation, ce_target=ledger.CE,
                live_ce="not_run", paired=False, blocked_legs=list(ledger.LEGS), behavioral_passes=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args()
    try:
        result = run(args.binary.resolve(strict=True), args.binary_sha256, args.candidate)
    except snapshot.CheckpointError as error:
        print(ledger.encode(dict(kind="migration_allocation", error=str(error), paired=False)).decode().rstrip())
        return 1
    except (OSError, KeyError, TypeError, IndexError, ValueError, RuntimeError, subprocess.SubprocessError):
        print('{"kind":"migration_allocation","error":"invalid_input_or_lab_failure","paired":false}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return 0


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
