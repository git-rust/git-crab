"""D06. Re-export a private GitCrab project on a fresh native receiver."""
import argparse
from copy import deepcopy
from datetime import datetime
import http.client
import io
import os
from pathlib import Path
import signal
import subprocess
import tarfile
import time
import uuid

import conversion_grants as git
import fixtures_local as lab
import ledger
import migration
from migration_allocation import exact, fields, number
from migration_boundaries import EFFECTS
import migration_relations as relations
import rest_client as client
import rest_local
import schema
import snapshot

PROJECT = "/api/v4/projects/42"
TARGET = ("--owner", "alice", "--name", "press")
COMMON = (*TARGET, "--source-project", "42")
KINDS = ("issues", "issue_notes", "project_members")
TREE = "tree/project/"
FILES = {"VERSION", "GITLAB_VERSION", "GITLAB_REVISION", "tree/project.json", "max_iids.json", "project.bundle",
         TREE+"issues.ndjson", TREE+"project_members.ndjson", TREE+"project_feature.ndjson"}
FAULTS = {
    "wrong_author": "UPDATE issue_notes SET author=CASE author WHEN 'bob' THEN 'alice' ELSE 'bob' END",
    "wrong_link": "UPDATE issue_notes n SET issue_id=(SELECT i.id FROM issues i WHERE i.id<>n.issue_id)",
}
SQL = """
SELECT json_build_object(
   'users', (SELECT json_object_agg(username,api_id) FROM accounts WHERE NOT blocked),
   'project', (SELECT p.id FROM projects p JOIN gitlab_repository_import_projects r ON p.id=r.target_project
               WHERE p.api_id=42 AND p.name='press' AND p.owner='alice' AND p.ready
                 AND r.source_id=42 AND r.source_instance='d06'),
   'counter', (SELECT last_iid FROM issue_counters),
   'joined', (SELECT created_at FROM members WHERE username='bob' AND forge_project_member_level(role)=30
              AND expires_at IS NULL),
   'grant', (SELECT x.source_member FROM gitlab_member_imports x JOIN projects p ON p.id=x.project_id
             WHERE x.source_container=42 AND x.username='bob' AND x.access_level=30 AND x.source_member=x.source_user),
   'issues', (SELECT json_agg(t ORDER BY t.iid) FROM (
       SELECT i.id,i.iid,i.title,i.description,i.author,i.created_at,i.updated_at,n.id AS note,
              n.author AS commenter,n.body,n.created_at AS posted,n.updated_at AS edited,
              x.source_issue AS source,l.source_note,l.source_issue AS parent,encode(x.fingerprint,'hex') AS fingerprint
       FROM issues i JOIN issue_notes n ON n.issue_id=i.id
       LEFT JOIN gitlab_issue_imports x ON x.target_project=i.project_id AND x.issue_id=i.id AND x.source_project=42
       LEFT JOIN gitlab_issue_note_imports l ON l.target_project=i.project_id AND l.note_id=n.id AND l.source_project=42
       WHERE NOT i.confidential AND NOT i.is_closed AND NOT n.internal) t))
"""


def read(env, imported):
    counts = dict(projects=1, accounts=2, members=1, issues=2, issue_notes=2, gitlab_repository_import_projects=1,
                  gitlab_member_imports=int(imported), gitlab_issue_imports=2*imported,
                  gitlab_issue_note_imports=2*imported)
    if imported:
        counts.update(dict.fromkeys(EFFECTS, 0))
    check = "SELECT json_build_array("+",".join(f"(SELECT count(*) FROM {table})" for table in counts)+")"
    exact(ledger.decode(lab.local.pg(env, check)), list(counts.values()), "extra rows or retriggered work")
    state = ledger.decode(lab.local.pg(env, SQL))
    snapshot.require(isinstance(state["project"], str) and str(uuid.UUID(state["project"])) == state["project"]
                     and state["joined"],
                     "missing project or grant")
    exact(state["counter"], 2, "wrong local IID counter")
    exact([row["iid"] for row in state["issues"]], [1, 2], "wrong issue set")
    if not imported:
        state["grant"] = state["users"]["bob"]
        for row, name, other in zip(state["issues"], ("alice", "bob"), ("bob", "alice"), strict=True):
            i = row["iid"]
            fields(row, dict(author=name, commenter=other, title=f"Topic {i}", description=f"Details {i}",
                             body=f"Comment {i}"), "different sender fixture")
            row.update(source=row["id"], source_note=row["note"], parent=row["id"])
    return state


def projection(state, issues, member):
    """Match this server's export against SQL, then compare in the sender's ID space."""
    users = state["users"]
    result = {}

    def record(kind, key, row):
        identity = kind, number(key)
        snapshot.require(identity not in result, "duplicate source identity")
        result[identity] = ledger.digest(ledger.encode([42, kind, key, row]))

    fields(member, dict(id=users["bob"], user_id=users["bob"], source_id=42, source_type="Project",
                        created_at=state["joined"], access_level=30, expires_at=None), "different member")
    fields(member["user"], dict(id=users["bob"], username="bob"), "different member identity")
    record("project_members", state["grant"], dict(member, id=state["grant"], user_id=state["grant"],
                                                 user=dict(member["user"], id=state["grant"])))
    for row, issue in zip(state["issues"], issues, strict=True):
        fields(issue, dict(id=row["id"], iid=row["iid"], project_id=42, title=row["title"],
                           description=row["description"], state="opened", confidential=False,
                           author_id=users[row["author"]], created_at=row["created_at"], updated_at=row["updated_at"]),
               "exported issue differs from database")
        note, = issue["notes"]
        fields(note, dict(id=row["note"], noteable_id=row["id"], noteable_type="Issue", project_id=42,
                          author_id=users[row["commenter"]], note=row["body"], system=False, internal=False,
                          created_at=row["posted"], updated_at=row["edited"]), "exported note differs from database")
        record("issues", row["source"], dict(issue, notes=[], id=row["source"], author_id=row["author"]))
        record("issue_notes", row["source_note"], dict(note, id=row["source_note"],
                                                       noteable_id=row["source"], author_id=row["commenter"]))
    return result


def check_details(state, rows, changed):
    """Require the strict audit to identify exactly the same imported rows as SQL."""
    expected = {("project_members", state["grant"]): dict(id=str(state["users"]["bob"]))}
    fingerprints = {}
    for item in state["issues"]:
        issue = "issues", item["source"]
        expected[issue] = dict(id=str(item["id"]), iid=item["iid"])
        expected["issue_notes", item["source_note"]] = dict(id=str(item["note"]))
        fingerprints[issue] = item["fingerprint"]
    hashes = {}
    for row in rows:
        key = row["object"], int(row["source_id"])
        snapshot.require(key in expected, "extra audit outcome")
        action, reason = ("changed", "live_content_differs") if key in changed else ("verified", "matched")
        fields(row, dict(target=expected.pop(key), source_id=str(key[1]), action=action, reason=reason),
               "audit disagrees with live state")
        # Member outcomes carry an account ID only. Compute their content digest independently.
        if key[0] != "project_members":
            snapshot.require("source_sha256" in row, "missing source digest")
            ledger.hexadecimal(row["source_sha256"])
            hashes[key] = row["source_sha256"]
            if key in fingerprints:
                exact(hashes[key], fingerprints[key], "different import fingerprint")
    snapshot.require(not expected, "missing audit outcome")
    return hashes


def contents(raw):
    result = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for item in archive:
            snapshot.require(item.name in FILES and item.name not in result and 0 < item.size <= client.BOUND
                             and item.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and item.sparse is None,
                             "unexpected archive entry")
            with archive.extractfile(item) as stream:
                result[item.name] = stream.read()
    snapshot.require(result.keys() == FILES, "incomplete portable archive")
    return result


def export(origin, token):
    route = PROJECT+"/export"
    response = client.exchange(origin, token, route, {})
    exact(response["status"], 202, "export refused")
    deadline = time.monotonic()+40
    while True:
        response = client.exchange(origin, token, route)
        exact(response["status"], 200, "missing export status")
        status = response["body"]["export_status"]
        if status == "finished":
            break
        snapshot.require(status in ("queued", "started") and time.monotonic() < deadline, "export not ready")
        time.sleep(.2)
    status, headers, raw = client.resource_exchange(origin, token, "GET", route+"/download", None)
    exact([status, headers["content-type"]], [200, "application/octet-stream"], "download refused")
    data = contents(raw)
    snapshot.require(data["VERSION"] == b"0.2.4", "different export format")
    project = dict(id=42, path="press", default_branch="main", visibility_level=0)
    fields(ledger.decode(data["tree/project.json"]), project, "different portable project")
    exact(ledger.decode(data["max_iids.json"]), {"issues": 2}, "different exported counter")
    return data, ledger.digest(raw)


def check_api(origin, token, state):
    def get(path):
        response = client.exchange(origin, token, PROJECT+path)
        exact(response["status"], 200, "REST read failed")
        return response["body"]

    def author(name):
        return dict(username=name, id=state["users"][name])

    def times(body, created, updated):
        for key, value in (("created_at", created), ("updated_at", updated)):
            snapshot.require(datetime.fromisoformat(body[key]) == datetime.fromisoformat(value), "API date mismatch")

    fields(get(""), dict(id=42, path_with_namespace="alice/press", visibility="private"), "wrong API project")
    fields(get("/members/"+str(state["users"]["bob"])), dict(author("bob"), access_level=30), "wrong API grant")
    for row in state["issues"]:
        path = "/issues/"+str(row["iid"])
        issue = get(path)
        fields(issue, dict(id=row["id"], iid=row["iid"], project_id=42, title=row["title"],
                           description=row["description"], state="opened", confidential=False), "wrong API issue")
        fields(issue["author"], author(row["author"]), "wrong API author")
        times(issue, row["created_at"], row["updated_at"])
        note, = get(path+"/notes")
        fields(note, dict(id=row["note"], noteable_id=row["id"], noteable_iid=row["iid"], project_id=42,
                          body=row["body"], system=False, internal=False), "wrong API note")
        fields(note["author"], author(row["commenter"]), "wrong API commenter")
        times(note, row["posted"], row["edited"])


def repository(home, env, binary, source):
    args = ["import-repository", *TARGET, "--repos", home/"repos", "--source", source,
            "--preserve-source-instance", "d06", "--preserve-source-project-id", "42"]
    pin = ledger.decode(migration.cli(env, binary, *args, "--dry-run"))["snapshot_sha256"]
    ledger.hexadecimal(pin)
    migration.cli(env, binary, *args, "--expect-snapshot", pin)


def capture(home, env, binary, tokens, *, seed=False):
    lab.local.verify_database(home, env)
    with rest_local.smoke.application(home, env, binary=binary, with_process=True) as (base, child):
        origin = rest_local.Local(base, child)
        users = {}
        for name, token in tokens.items():
            body = rest_local.api(origin, token, "/user")
            fields(body, dict(username=name), "wrong API actor")
            users[name] = number(body["id"])
        snapshot.require(len(set(users.values())) == 2, "merged identities")
        if seed:
            def post(name, path, body):
                rest_local.api(origin, tokens[name], "/projects/42"+path, body)

            post("alice", "/members", dict(user_id=users["bob"], access_level=30))
            for i, author in enumerate(("alice", "bob"), 1):
                post(author, "/issues", dict(title=f"Topic {i}", description=f"Details {i}"))
            # Reverse insertion order so original note IDs do not identify their parent.
            for i, author in ((2, "alice"), (1, "bob")):
                post(author, f"/issues/{i}/notes", dict(body=f"Comment {i}"))
        state = read(env, not seed)
        exact(users, state["users"], "account map changed")
        check_api(origin, tokens["alice"], state)
        files, sha = export(origin, tokens["alice"])
    exact(read(env, not seed), state, "export changed project state")
    tips = git.history(env, home/"repos"/(state["project"]+".git"), 42)
    issues = [ledger.decode(row) for row in files[TREE+"issues.ndjson"].splitlines()]
    member = ledger.decode(files[TREE+"project_members.ndjson"])
    return state, files, sha, tips, projection(state, issues, member)


def manifest(pins):
    return ledger.encode(dict(format_version=1, projects=[dict(source_project=42, relations={
        key: migration.relation(*(uid for (kind, uid) in pins if key == kind)) for key in KINDS})]))


def audit(env, binary, folder, state, label, changed):
    inputs = folder/"tree"
    args = ["audit-project-export", *COMMON, "--source", inputs]
    counts = ledger.decode(migration.cli(env, binary, *args))
    fields(counts["relations"]["issues"], dict(records=2, imported_present=2), "unexpected issue counts")
    details = folder/(label+".ndjson")
    approved = folder/"manifest.json"
    result = snapshot.invoke(env, str(binary), *args, "--manifest", approved, "--users", folder/"users.tsv",
                             "--details", details, success=False)
    report = ledger.decode(result.stdout)["reconciliation"]
    exact([result.returncode, report["passed"], report["manifest_sha256"]],
          [int(bool(changed)), not changed, ledger.digest(approved.read_bytes())], "unexpected strict audit result")
    rows = [ledger.decode(row) for row in details.read_bytes().splitlines()]
    return counts, check_details(state, rows, changed)


def transfer(home, env, binary, files, sender, pins):
    folder = home/"transfer"
    tree = folder/"tree"
    tree.mkdir(parents=True)
    inputs = {folder/"project.bundle": files["project.bundle"], folder/"manifest.json": manifest(pins),
              folder/"users.tsv": "".join(f"{uid}\t{name}\n" for name, uid in sender["users"].items()).encode()}
    for name in ("project_members.ndjson", "issues.ndjson"):
        inputs[tree/name] = files[TREE+name]
    for path, data in inputs.items():
        path.write_bytes(data)
    repository(home, env, binary, folder/"project.bundle")
    first = None
    for _ in range(2):
        for kind in ("project_members", "issues"):
            migration.cli(env, binary, "import-"+kind.replace("_", "-"), *COMMON,
                          "--source", tree/(kind+".ndjson"), "--users", folder/"users.tsv")
        state = read(env, True)
        if first is not None:
            exact(state, first, "repeated import changed the target")
        first = state
    exact(state["users"], dict(alice=sender["users"]["bob"], bob=sender["users"]["alice"]), "IDs not exchanged")
    exact(state["grant"], sender["grant"], "unmapped membership")
    exact([(r["source"], r["source_note"], r["parent"]) for r in state["issues"]],
          [(r["id"], r["note"], r["id"]) for r in sender["issues"]], "different import mapping")
    snapshot.require(all(a["note"] != b["note"] for a, b in zip(sender["issues"], state["issues"], strict=True)),
                     "note remapping not exercised")
    return folder, inputs, state


def expected_state(clean, fault):
    """No other rows, receipt links or native IDs may change during the control."""
    state = deepcopy(clean)
    a, b = state["issues"]
    if fault == "wrong_author":
        a["commenter"], b["commenter"] = b["commenter"], a["commenter"]
    elif fault == "wrong_link":
        for name in ("note", "commenter", "body", "posted", "edited", "source_note", "parent"):
            a[name], b[name] = b[name], a[name]
    return state


def run(binary, digest, candidate, fault=None):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(digest)
    migration.verify_binary(binary, digest)
    sources = {path: ledger.digest(schema.git(schema.ROOT, "cat-file", "blob", candidate+":"+path))
               for path in ("src/v4/portable/archive.rs", "src/v4/portable/issues.sql", "src/import.rs",
                            "src/import_issues/mod.rs", "src/import_issues/reconcile.rs", "src/import_members.rs")}
    with lab.cluster() as (home, env):
        version = lab.local.verify_database(home, env)
        tokens = {name: lab.local.create(env, binary, name) for name in ("alice", "bob")}
        source = git.generate(home, env, 42)
        repository(home, env, binary, source)
        sender, files, original, tips, pins = capture(home, env, binary, tokens, seed=True)
        del tokens
        exact(tips, git.history(env, source, 42), "sender history changed")

    migration.verify_binary(binary, digest)
    with lab.cluster() as (home, env):
        exact(lab.local.verify_database(home, env), version, "receiver database differs")
        tokens = {name: lab.local.create(env, binary, name) for name in ("bob", "alice")}
        folder, inputs, state = transfer(home, env, binary, files, sender, pins)
        baseline = audit(env, binary, folder, state, "before", set())
        if fault is not None:
            lab.local.verify_database(home, env)
            changed = lab.local.pg(env, "WITH updates AS ("+FAULTS[fault]+" RETURNING 1) SELECT count(*) FROM updates")
            snapshot.require(changed == b"2", "incomplete counterexample")
        receiver, _, final, restored, observed = capture(home, env, binary, tokens)
        exact(receiver, expected_state(state, fault), "unexpected change outside the selected control")
        exact(restored, tips, "different Git history")
        drift = {key for key, pin in pins.items() if observed.get(key) != pin}
        expected = {key for key in pins if key[0] == "issue_notes"} if fault else set()
        snapshot.require(observed.keys() == pins.keys() and drift == expected, "different round-trip objects")
        snapshot.require(audit(env, binary, folder, receiver, "after", drift) == baseline, "changed audit inputs")
        snapshot.require(all(path.read_bytes() == data for path, data in inputs.items()), "modified transfer files")
    migration.verify_binary(binary, digest)
    receipt = relations.compare(42, pins, observed)
    return dict(receipt, kind="migration_roundtrip", synthetic=True, candidate=candidate, candidate_files=sources,
                driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                implementation_sha256=ledger.digest(Path(__file__).read_bytes()),
                database=version, binary_sha256=digest,
                counterexample=fault, original_sha256=original, reexport_sha256=final,
                manifest_sha256=ledger.digest(manifest(pins)), git_refs_sha256=ledger.digest(ledger.encode(tips)),
                strict_audit_passed=not drift, unchanged_counts=True, account_ids_reissued=2, note_ids_reissued=2,
                paired=False, live_ce="not_run", blocked_legs=list(ledger.LEGS), behavioral_passes=0, release=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--counterexample", choices=FAULTS)
    args = parser.parse_args()
    try:
        result = run(args.binary.resolve(strict=True), args.binary_sha256, args.candidate, args.counterexample)
    except snapshot.CheckpointError:
        print('{"kind":"migration_roundtrip","error":"unverified_observation","paired":false}')
        return 1
    except (OSError, http.client.HTTPException, KeyError, TypeError, IndexError, ValueError, RuntimeError, EOFError,
            subprocess.SubprocessError, tarfile.TarError):
        print('{"kind":"migration_roundtrip","error":"invalid_input_or_lab_failure","paired":false}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return int(not result["exact"])


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
