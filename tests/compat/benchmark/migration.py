#!/usr/bin/env python3
"""D06. Import an isolated synthetic multi-project capture through the migration CLI."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
from urllib.parse import quote
import uuid

import ledger
import snapshot

TIME = "2024-01-02T00:00:00Z"
STORES = ("postgresql", "gitaly", "object_pools", "lfs", "uploads", "packages", "ci_artifacts",
          "ci_traces", "secure_files", "redis", "registry_metadata", "registry_blobs")
PATHS = {42: "alice/demo", 43: "crew/core/lib", 44: "bob/demo"}
STEPS = [("accounts", None), ("groups", 2), ("repository", 42), ("repository", 43), ("repository", 44),
         ("project_members", 42), ("project_members", 44), ("labels", 42), ("issues", 42),
         ("issues", 43), ("fork", 44), ("merge_requests", 42)]


def rows(path, entries):
    path.write_bytes(b"".join(ledger.encode(e) for e in entries))


def relation(*ids):
    data = "".join(s+"\n" for s in sorted(map(str, ids)))
    return dict(records=len(ids), identities_sha256=snapshot.digest(data.encode()))


def repositories(env, root):
    """The fork shares its base, the unrelated subgroup has a distinct tree."""
    work = root.parent/"work"
    work.mkdir()

    def git(*args):
        return snapshot.invoke(env, "git", "-C", work, *args).strip().decode()

    git("init", "--template=", "-q", "-b", "main")
    identity = {}
    for number, branch in ((42, "main"), (44, "topic"), (43, "main")):
        if number == 44:
            git("switch", "-q", "-c", branch)
        if number == 43:
            git("switch", "-q", branch)
        data = f"synthetic project {number}\n".encode()
        (work/"payload.txt").write_bytes(data)
        git("add", "payload.txt")
        git("commit", "-q", "-m", f"fixture {number}")
        identity[number] = dict(commit=git("rev-parse", "HEAD"), branch=branch, digest=snapshot.digest(data))
        if number == 44:
            git("switch", "-q", "main")
        directory = root/f"projects/{number}"
        (directory/"tree").mkdir(parents=True)
        git("bundle", "create", "-q", directory/"project.bundle", "HEAD", "main",
            *(["topic"] if number == 44 else []))
    return identity


def fixture(env, root):
    """Adapt the project's tests/server/run_migration.rs with distinct authors and note bodies."""
    ids = repositories(env, root)
    rows(root/"accounts.ndjson", [dict(id=i, username=name, name=name, state="active", user_type=0,
        external=False, verified_primary_email=None, profile={}) for i, name in [(1, "alice"), (20, "bob")]])
    (root/"existing-accounts.tsv").write_text("20\tbob\n")
    groups = root/"groups/2"
    (groups/"3").mkdir(parents=True)
    rows(groups/"_all.ndjson", [2, 3])
    rows(groups/"2.json", [dict(id=2, name="Team", path="team", parent_id=None)])
    rows(groups/"3.json", [dict(id=3, name="Core", path="core", parent_id=2)])
    rows(groups/"3/members.ndjson", [dict(id=9, source_id=3, source_type="Namespace", user_id=20, access_level=30)])
    inventory = [dict(kind="namespace", id=10, type="user", path="alice", owner_id=1),
                 dict(kind="namespace", id=20, type="user", path="bob", owner_id=20),
                 dict(kind="namespace", id=2, type="group", path="team", target_path="crew"),
                 dict(kind="namespace", id=3, type="group", path="team/core", parent_id=2)]
    projects = {}
    for number, namespace in [(42, 10), (43, 3), (44, 20)]:
        path = PATHS[number].replace("crew/", "team/")
        project = dict(kind="project", id=number, path=path, namespace_id=namespace,
                       repository_bytes=(root/f"projects/{number}/project.bundle").stat().st_size, relations={})
        projects[number] = project
        inventory.append(project)
    projects[44]["forked_from"] = 42
    for number, users in [(42, [(1, 1, 50), (2, 20, 30)]), (44, [(3, 20, 50), (4, 1, 20)])]:
        rows(root/f"projects/{number}/tree/project_members.ndjson", [
            dict(id=i, source_id=number, source_type="Project", user_id=u, access_level=level, created_at=TIME)
            for i, u, level in users])
        projects[number]["relations"]["project_members"] = relation(*(row[0] for row in users))
    for number, issue, author, commenter in [(42, 400, 1, 20), (43, 401, 20, 1)]:
        notes = [dict(id=issue*10+offset, project_id=number, noteable_type="Issue", noteable_id=issue,
                      system=offset == 0, author_id=commenter, note=body, created_at=TIME, updated_at=TIME)
                 for offset, body in enumerate(("closed", f"Note {issue}"))]
        rows(root/f"projects/{number}/tree/issues.ndjson", [
            dict(id=issue, project_id=number, iid=1, title=f"Issue {issue}", state="opened", confidential=False,
                 author_id=author, created_at=TIME, updated_at=TIME, notes=notes)])
        evidence = relation(issue*10, issue*10+1)
        evidence["accepted"] = [dict(action="unsupported", reason="system_note", count=1)]
        projects[number]["relations"].update(issues=relation(issue), issue_notes=evidence)
    tree = root/"projects/42/tree"
    rows(tree/"labels.ndjson", [dict(id=7, project_id=42, title="bug", color="#fedcba")])
    rows(tree/"merge_requests.ndjson", [dict(id=87, iid=1, target_project_id=42, source_project_id=44,
         title="Proposal from fork", state="opened", author_id=20, source_branch="topic", target_branch="main",
         source_branch_sha=ids[44]["commit"], target_branch_sha=ids[42]["commit"], created_at=TIME, updated_at=TIME,
         label_links=[dict(label_id=7, target_type="MergeRequest", target_id=87)])])
    projects[42]["relations"].update(labels=relation(7), merge_requests=relation(87),
                                      merge_request_links=relation("87:label:7"))
    rows(root.parent/"inventory.ndjson", inventory)
    capture = dict(format_version=1, source_instance="ce-lab", edition="ce", version="19.6.2",
                   revision="1d622aeef067af01274e9569ac3760c8c15c7e1d", schema_version="20261112221109",
                   freeze=dict(started_at=TIME, ended_at=TIME),
                   keys=[dict(name="db_key_base", reference="vault:lab/db_key_base")], stores=[])
    for kind in STORES:
        store = dict(kind=kind, location="none", state="empty")
        if kind in ("postgresql", "gitaly"):
            files = [dict(path=str(path.relative_to(root)), size=path.stat().st_size,
                          sha256=snapshot.digest(path.read_bytes())) for path in sorted(root.rglob("*"))
                     if path.is_file() and (path.suffix == ".bundle") == (kind == "gitaly")]
            store.update(location="lab", state="captured", captured_at=TIME, files=files)
        capture["stores"].append(store)
    rows(root/"capture.json", [capture])
    return ids


def cli(env, binary, *args, refusal=None):
    trial = subprocess.run([binary, *args], cwd=env["HOME"], env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=180)
    if refusal:
        snapshot.require(trial.returncode > 0 and refusal in trial.stderr, "unexpected refusal")
    else:
        snapshot.require(trial.returncode == 0, args[0]+" failed")
    return trial.stdout


def prepare(env, binary):
    home = Path(env["HOME"])
    root = home/"snapshot"
    manifest = home/"manifest.json"
    ids = fixture(env, root)
    cli(env, binary, "plan-migration", "--capture", root/"capture.json", "--inventory", home/"inventory.ndjson",
        "--output", manifest)
    return ids, manifest


def command(manifest):
    return ["run-migration", "--group-owner", "alice", "--manifest", manifest, "--approved-sha256",
            snapshot.digest(manifest.read_bytes()), "--snapshot", manifest.parent/"snapshot",
            "--repos", manifest.parent/"repos"]


def offline(home):
    return dict(HOME=home, TMPDIR=home, PATH=os.environ["PATH"], LC_ALL="C", TZ="UTC",
                GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_NO_LAZY_FETCH="1",
                GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file", GIT_AUTHOR_NAME="Fixture",
                GIT_COMMITTER_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.org",
                GIT_COMMITTER_EMAIL="fixture@example.org", GIT_AUTHOR_DATE=TIME, GIT_COMMITTER_DATE=TIME)


def steps(entries):
    return [(e["stage"], e["subject"].get("source_id")) for e in entries]


def plan(env, binary, manifest):
    items = ledger.decode(cli(env, binary, *command(manifest), "--plan"))
    snapshot.require(steps(items) == STEPS, "unexpected migration order")
    for item in items:
        subject = item["subject"]
        if subject["type"] == "project":
            snapshot.require(item["target_path"] == PATHS[subject["source_id"]], "target path mismatch")
    snapshot.require(("fork", 44) in steps(items[-1]["depends_on"]), "missing fork dependency")


def report(env, binary, manifest, label, progress, *, interrupted=False, verify=False):
    target = manifest.parent/(label+".json")
    cli(env, binary, *command(manifest), "--report", target, *(["--verify-only"] if verify else []),
        refusal=b"fixture d06 checkpoint interrupted" if interrupted else None)
    value = ledger.decode(target.read_bytes())
    status = "incomplete" if interrupted else "verified"
    snapshot.require(value["manifest_sha256"] == snapshot.digest(manifest.read_bytes())
                     and value["status"] == status and value["ready_for_rehearsal"] is verify,
                     "unexpected report verdict")
    snapshot.require(steps(value["steps"]) == STEPS and [s["progress"] for s in value["steps"]] == progress,
                     "unexpected checkpoint progress")
    if not interrupted:
        snapshot.require(len(value["projects"]) == len(PATHS) and not value["findings"] and all(
            project["verified"] is True and not project["remaining"] and
            project["target_path"] == PATHS[project["source_project"]] for project in value["projects"])
            and {p["source_project"] for p in value["projects"]} == PATHS.keys(), "partial project proof")


def state(env):
    # The only volatile lines in a plain dump of this inactive target are the
    # matching psql restriction markers. Keep the comparison in memory.
    data = snapshot.invoke(env, "pg_dump", "--no-owner", "--no-acl", "--no-comments")
    return snapshot.digest(b"\n".join(line for line in data.splitlines()
                                   if not line.startswith((b"\\restrict ", b"\\unrestrict "))))


def records(env, sql):
    result = snapshot.sql(dict(env, PGOPTIONS="-c default_transaction_read_only=on"),
                          "SELECT coalesce(json_agg(row_to_json(result)),'[]') FROM ("+sql+") result")
    return ledger.decode(result)


def issues(env):
    return records(env, """SELECT p.api_id AS project, x.source_issue AS source, i.iid, i.title, i.author,
       l.source_note AS note, n.author AS commenter, n.body, c.last_iid
       FROM issues i JOIN projects p ON p.id=i.project_id
       JOIN gitlab_issue_imports x ON x.issue_id=i.id AND x.target_project=p.id AND x.source_project=p.api_id
       JOIN issue_notes n ON n.issue_id=i.id JOIN gitlab_issue_note_imports l ON l.note_id=n.id
          AND l.target_project=p.id AND l.source_project=x.source_project AND l.source_issue=x.source_issue
       JOIN issue_counters c ON c.project_id=p.id ORDER BY p.api_id""")


EXPECTED = [dict(project=42, source=400, iid=1, title="Issue 400", author="alice", note=4001,
                 commenter="bob", body="Note 400", last_iid=1),
            dict(project=43, source=401, iid=1, title="Issue 401", author="bob", note=4011,
                 commenter="alice", body="Note 401", last_iid=1)]


def check_issues(actual, n):
    snapshot.require(ledger.encode(actual) == ledger.encode(EXPECTED[:n]), "wrong scoped issue or note")


def check_git(env, refs, ids):
    snapshot.require(refs.keys() == PATHS.keys() and len(set(refs.values())) == 3, "missing or repeated UUID")
    for project, target in refs.items():
        snapshot.require(str(uuid.UUID(target)) == target, "invalid target")
        directory = Path(env["HOME"])/"repos"/(target+".git")
        snapshot.require(not directory.is_symlink() and directory.is_dir(), "missing repository")

        def git(*args):
            return snapshot.invoke(env, "git", "--git-dir", directory, *args)

        expected = {"refs/heads/main": ids[42 if project == 44 else project]["commit"]}
        if project == 44:
            expected["refs/heads/topic"] = ids[44]["commit"]
        observed = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/tags")
        snapshot.require(dict(line.split() for line in observed.decode().splitlines()) == expected
                         and git("symbolic-ref", "HEAD").strip() == b"refs/heads/main", "ref mismatch")
        blob = git("cat-file", "blob", ids[project]["branch"]+":payload.txt")
        snapshot.require(snapshot.digest(blob) == ids[project]["digest"], "payload drift")
        git("fsck", "--strict")


def reconcile(env, ids):
    actual = records(env, """SELECT p.api_id AS project, p.id, n.full_path AS path
        FROM projects p JOIN namespace_routes n ON p.id=n.project_id
        JOIN gitlab_repository_import_projects r ON p.id=r.target_project AND p.api_id=r.source_id
        WHERE r.source_instance='ce-lab' AND p.ready AND p.visibility='private' ORDER BY p.api_id""")
    snapshot.require([(r["project"], r["path"]) for r in actual] == list(PATHS.items()), "project identity mismatch")
    refs = {r["project"]: r["id"] for r in actual}
    check_git(env, refs, ids)
    snapshot.require(snapshot.sql(env, "SELECT forge_project_for_route('team/core','lib')").strip().decode()
                     == refs[43], "old path does not resolve")
    check_issues(issues(env), 2)
    review = records(env, """SELECT p.api_id AS target, s.api_id AS source, x.source_review AS external_id,
       r.iid, r.author, r.title, l.name AS label FROM reviews r JOIN projects p ON p.id=r.project_id
       JOIN gitlab_review_imports x ON x.target_project=p.id AND x.source_project=p.api_id AND x.review_id=r.id
       JOIN review_sources a ON a.review_id=r.id JOIN projects s ON s.id=a.source_project_id
       JOIN project_forks f ON f.project_id=s.id AND f.parent_id=p.id
       JOIN gitlab_fork_imports b ON b.project_id=s.id AND b.parent_id=p.id
         AND b.source_parent=p.api_id AND b.source_child=s.api_id
       JOIN review_labels rl ON rl.project_id=p.id AND rl.review_iid=r.iid
       JOIN project_labels l ON l.id=rl.label_id AND l.project_id=p.id""")
    snapshot.require(review == [dict(target=42, source=44, external_id=87, iid=1, author="bob",
                                     title="Proposal from fork", label="bug")], "MR or fork mismatch")
    counts = dict(projects=3, accounts=2, gitlab_repository_import_projects=3, project_forks=1, reviews=1,
                  issues=2, issue_counters=2, issue_notes=2, gitlab_issue_imports=2, gitlab_issue_note_imports=2,
                  project_labels=1, review_labels=1, migration_runs=1, migration_checkpoints=len(STEPS),
                  ci_pipelines=0, ci_jobs=0, notification_deliveries=0, delivery_effects=0, integration_deliveries=0)
    query = "SELECT "+",".join(f"(SELECT count(*) FROM {table}) AS {table}" for table in counts)
    snapshot.require(records(env, query) == [counts], "unexpected counts or side effects")
    return refs


def interrupt_each(env, binary, manifest):
    # Make the checkpoint write fail after the importer commits. Never alter
    # real receipts or completed checkpoint rows, even for a synthetic retry.
    snapshot.sql(env, """CREATE TABLE d06_boundary (stop_at int);
       INSERT INTO d06_boundary VALUES(0);
       CREATE FUNCTION d06_interrupt() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
         IF (SELECT count(*) FROM migration_checkpoints) = (SELECT stop_at FROM d06_boundary)
         THEN RAISE EXCEPTION 'fixture d06 checkpoint interrupted'; END IF;
         RETURN NEW; END $$;
       CREATE TRIGGER d06_interrupt BEFORE INSERT ON migration_checkpoints
       FOR EACH ROW EXECUTE FUNCTION d06_interrupt()""")
    for index, (stage, source) in enumerate(STEPS):
        snapshot.sql(env, f"UPDATE d06_boundary SET stop_at={index}")
        expected = ["resumed"]*max(0, index-1) + ["completed"]*min(1, index) + ["pending"]*(len(STEPS)-index)
        try:
            report(env, binary, manifest, "stop-"+str(index), expected, interrupted=True)
            saved = records(env, "SELECT object,stage FROM migration_checkpoints")
            keys = {(r["stage"], r["object"]) for r in saved}
            snapshot.require(len(saved) == index and keys == {
                (s, "instance" if n is None else ("group:" if s == "groups" else "project:")+str(n))
                for s, n in STEPS[:index]}, "unexpected checkpoint set")
            if stage == "issues":
                check_issues(issues(env), 1 if source == 42 else 2)
        except snapshot.CheckpointError as exc:
            raise snapshot.CheckpointError(f"boundary {index} {stage} {source}: {exc}") from exc
    snapshot.sql(env, """DROP TRIGGER d06_interrupt ON migration_checkpoints;
                         DROP FUNCTION d06_interrupt(); DROP TABLE d06_boundary""")


def execute(env, binary, ids, manifest):
    actor = cli(env, binary, "create-user", "bob").decode().strip()
    before = state(env)
    plan(env, binary, manifest)
    snapshot.require(state(env) == before and not (manifest.parent/"repos").exists(), "plan changed target")
    interrupt_each(env, binary, manifest)
    report(env, binary, manifest, "resume", ["resumed"]*(len(STEPS)-1)+["completed"])
    baseline = reconcile(env, ids)
    stable = state(env)
    changed = manifest.parent/"different.json"
    changed.write_bytes(manifest.read_bytes()+b"\n")
    cli(env, binary, *command(changed), "--report", manifest.parent/"refused.json",
        refusal=b"this migration started with a different manifest")
    snapshot.require(state(env) == stable, "refusal changed database")
    for action in ("retry", "verify"):
        report(env, binary, manifest, action, ["resumed"]*len(STEPS), verify=action == "verify")
        snapshot.require(reconcile(env, ids) == baseline and state(env) == stable, "unstable replay")
    return actor


def verify_binary(binary, expected):
    with binary.open("rb") as stream:
        snapshot.require(hashlib.file_digest(stream, "sha256").hexdigest() == expected, "wrong executable")


def run(binary, digest, native, *, after_import=None):
    verify_binary(binary, digest)
    with tempfile.TemporaryDirectory(prefix="d06-") as directory:
        home = Path(directory)
        env = offline(directory)
        ids, manifest = prepare(env, binary)
        plan(env, binary, manifest)
        result = dict(kind="migration_fixture", synthetic=True, live_ce="not_run", binary_sha256=digest,
                      manifest_sha256=snapshot.digest(manifest.read_bytes()), plan_steps=len(STEPS),
                      implementation_sha256=snapshot.digest(Path(__file__).read_bytes()), database="not_run")
        if native:
            snapshot.require(shutil.disk_usage(home).free >= 680 * 1024**2, "insufficient scratch")
            with snapshot.cluster(home) as pg:
                env.update(pg)
                env["DATABASE_URL"] = ("postgresql://lab_admin@localhost/postgres?host="
                                       + quote(pg["PGHOST"], safe="")+"&sslmode=disable")
                try:
                    actor = execute(env, binary, ids, manifest)
                    result.update(database=snapshot.sql(env, "SHOW server_version_num").strip().decode(),
                                  interrupted=STEPS, resumed=len(STEPS), verify_only=True, dry_run_unchanged=True,
                                  changed_manifest_refused=True, repeated_target_unchanged=True, paths=PATHS,
                                  issues=[dict(project=e["project"], iid=e["iid"], source=e["source"],
                                               note=e["note"], system_note="unsupported") for e in EXPECTED],
                                  git=ids, fork_mr_label_verified=True)
                    if after_import is not None:
                        result["allocation"] = after_import(env, binary, ids, actor)
                finally:
                    snapshot.sql(env, "CHECKPOINT")
    verify_binary(binary, digest)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--native", action="store_true")
    args = parser.parse_args()
    try:
        result = run(args.binary.resolve(strict=True), args.binary_sha256, args.native)
    except snapshot.CheckpointError as error:
        print(ledger.encode(dict(kind="migration_fixture", error=str(error))).decode().rstrip())
        return 1
    except (subprocess.SubprocessError, OSError, TypeError, KeyError, ValueError):
        print('{"kind":"migration_fixture","error":"invalid_input_or_lab_failure"}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return 0


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
