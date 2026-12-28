"""D06. Verify the migration planner, conflicting inventories and a restricted historical author."""
import argparse
from copy import deepcopy
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
from urllib.parse import quote

import ledger
import migration
import migration_boundaries as boundaries
import schema
import snapshot

SOURCES = ("src/migration_plan.rs", "src/migration_plan/inventory.rs", "src/migration_plan/support.rs",
           "src/migration_run.rs", "src/migration_run/source.rs", "src/import_accounts.rs")
CONTROLS = {
    "reserved": ("invalid_path", ["team"]),
    "duplicate_project": ("duplicate_source_id", ["44"]),
    "duplicate_namespace": ("duplicate_source_id", ["2"]),
    "fork_cycle": ("invalid_fork", ["alice/demo", "bob/demo"]),
    "unsupported": ("unsupported_records", ["alice/demo:epics"]),
}
NAMESPACE = {
    "existing_mapping": b"existing accounts require a target-specific namespace check",
    "ghost_owner": b"inactive namespace owner",
    "missing_owner": b"missing personal namespace account",
    "duplicate_account": b"need valid accounts without explicit mappings",
}
ISSUES = [dict(migration.EXPECTED[0], author="ghost"), dict(migration.EXPECTED[1], commenter="ghost", note=400)]
ACCOUNT = dict(source_user=400, restricted=True, blocked=True, member=False, private_fields=False)
DEPENDENCIES = ((), (0,), (0,), (1,), (0,), (2,), (4,), (5,), (7,), (3,), (6, 2), (8, 10))


def exact(actual, expected, message):
    snapshot.require(ledger.encode(actual) == ledger.encode(expected), message)


def refresh(root):
    path = root/"capture.json"
    capture = ledger.decode(path.read_bytes())
    for store in capture["stores"]:
        if "files" in store:
            for entry in store["files"]:
                raw = (root/entry["path"]).read_bytes()
                entry.update(size=len(raw), sha256=ledger.digest(raw))
            store["files"].sort(key=lambda entry: entry["path"])
    migration.rows(path, [capture])


def fixture(env, home):
    root = home/"snapshot"
    ids = migration.fixture(env, root)
    records = [ledger.decode(line) for line in (home/"inventory.ndjson").read_bytes().splitlines()]
    accounts = root/"accounts.ndjson"
    users = [ledger.decode(line) for line in accounts.read_bytes().splitlines()]
    # CE user_type 5 represents the shared historical ghost, even with state active.
    users.append(dict(id=400, username="ghost", name="Ghost", state="active", user_type=5,
                      external=False, verified_primary_email="ghost@example.invalid", profile={}))
    migration.rows(accounts, users)
    for project in (42, 43):
        path = root/f"projects/{project}/tree/issues.ndjson"
        issue = ledger.decode(path.read_bytes())
        if project == 42:
            issue["author_id"] = 400
        else:
            issue["notes"][1].update(id=400, author_id=400)
            note = next(r for r in records if r["id"] == project)["relations"]["issue_notes"]
            note.update(migration.relation(4010, 400))
        migration.rows(path, [issue])
    migration.rows(home/"inventory.ndjson", records)
    refresh(root)
    return ids, records


def expected_manifest(home, ids, records):
    capture = ledger.decode((home/"snapshot/capture.json").read_bytes())
    namespaces, projects, repositories = [], [], []
    for item in records:
        row = dict(item)
        kind = row.pop("kind")
        if kind == "namespace":
            row["target_path"] = row["path"].replace("team", "crew")
            namespaces.append(row)
            continue
        pid = row.pop("id")
        projects.append(dict(row, source_project=pid, target_path=migration.PATHS[pid],
                             records={}, untracked={}, stores={}, support=dict.fromkeys(row["relations"], "supported")))
        refs = {"refs/heads/main": ids[42 if pid == 44 else pid]["commit"]}
        if pid == 44:
            refs["refs/heads/topic"] = ids[pid]["commit"]
        repositories.append(dict(source_project=pid, kind="project", path=f"projects/{pid}/project.bundle",
                                 storage="lab", default_branch="main", refs=refs,
                                 reachable_objects=3 if pid == 42 else 6, object_format="sha1",
                                 object_dependencies="self_contained", lfs={}))
    stores = capture.pop("stores")
    capture.pop("format_version")
    return dict(format_version=1, source=dict(capture, features=[]), stores=stores,
                namespaces=sorted(namespaces, key=lambda row: row["id"]), projects=projects,
                repositories=repositories, findings=[])


def validate_manifest(observed, expected):
    exact(observed, expected, "manifest identity or support mismatch")


def expected_steps():
    keys = []
    for stage, source in migration.STEPS:
        subject = {"type": "instance"} if source is None else dict(
            type="group" if stage == "groups" else "project", source_id=source)
        keys.append(dict(stage=stage, subject=subject))
    result = []
    for key, dependencies in zip(keys, DEPENDENCIES, strict=True):
        item = dict(key, depends_on=[keys[index] for index in dependencies])
        if key["subject"]["type"] == "project":
            item["target_path"] = migration.PATHS[key["subject"]["source_id"]]
        result.append(item)
    return result


def validate_steps(items):
    exact(items, expected_steps(), "wrong dependency or target")


def variants(records):
    for case in CONTROLS:
        rows = deepcopy(records)
        if case == "reserved":
            rows[2]["target_path"] = "api"
        elif case == "duplicate_project":
            rows.append(rows[-1])
        elif case == "duplicate_namespace":
            rows.append(rows[2])
        elif case == "fork_cycle":
            rows[4]["forked_from"] = 44
        else:
            rows[4]["records"] = {"epics": 1}
        yield case, rows


def findings(case, summary, details, written):
    code, subjects = CONTROLS[case]
    snapshot.require(not written and summary["status"] == "blocked" and "manifest_sha256" not in summary,
                     "unexpected manifest for blocked source")
    exact([(row["severity"], row["code"], row["count"]) for row in summary["findings"]],
          [["blocked", code, len(subjects)]], "wrong blocked count")
    exact([(row["severity"], row["code"], row["subject"]) for row in details],
          [["blocked", code, subject] for subject in subjects], "wrong blocked subjects")
    return dict(code=code, count=len(subjects))


def compile_plan(env, binary, inventory, manifest, *, case=None):
    details = manifest.with_suffix(".details")
    raw = migration.cli(env, binary, "plan-migration", "--capture", manifest.parent/"snapshot/capture.json",
                        "--inventory", inventory, "--output", manifest, "--details", details,
                        refusal=b"blocking findings" if case else None)
    summary = ledger.decode(raw)
    notes = ledger.decode(details.read_bytes())["findings"]
    if case:
        return findings(case, summary, notes, manifest.exists() or manifest.is_symlink())
    data = manifest.read_bytes()
    snapshot.require(summary["status"] == "ready" and summary["manifest_sha256"] == ledger.digest(data)
                     and summary["findings"] == notes == [], "wrong manifest approval")
    return ledger.decode(data)


def namespace_counts(result):
    exact(result, dict(group_collisions=2, personal_id_changes=2, unlisted_accounts=1),
          "incorrect pristine namespace analysis")


def pristine(original, home, case):
    root = shutil.copytree(original/"snapshot", home/"snapshot")
    (root/"existing-accounts.tsv").unlink()
    capture = ledger.decode((root/"capture.json").read_bytes())
    store = next(row for row in capture["stores"] if row["kind"] == "postgresql")
    store["files"] = [row for row in store["files"] if row["path"] != "existing-accounts.tsv"]
    migration.rows(root/"capture.json", [capture])
    records = [ledger.decode(row) for row in (original/"inventory.ndjson").read_bytes().splitlines()]
    if case == "duplicate_account":
        path = root/"accounts.ndjson"
        users = [ledger.decode(row) for row in path.read_bytes().splitlines()]
        migration.rows(path, [*users, users[-1]])
    elif case in ("ghost_owner", "missing_owner"):
        records[0]["owner_id"] = 400 if case == "ghost_owner" else 999
    migration.rows(home/"inventory.ndjson", records)
    refresh(root)


def namespace_refusal(env, binary, manifest, case):
    result = migration.cli(env, binary, *migration.command(manifest), "--plan", "--check-namespace-ids",
                           refusal=NAMESPACE[case])
    snapshot.require(result == b"", "misleading namespace counts")


def namespace_checks(env, binary, manifest):
    namespace_refusal(env, binary, manifest, "existing_mapping")
    for case in ("collisions", "ghost_owner", "missing_owner", "duplicate_account"):
        home = manifest.parent/case
        home.mkdir()
        pristine(manifest.parent, home, case)
        fresh = home/"manifest.json"
        compile_plan(env, binary, home/"inventory.ndjson", fresh)
        if case == "collisions":
            counts = ledger.decode(migration.cli(env, binary, *migration.command(fresh), "--plan",
                                   "--check-namespace-ids", refusal=b"namespace ID check did not pass"))
            namespace_counts(counts)
        else:
            namespace_refusal(env, binary, fresh, case)
    return counts


def fingerprint(env, manifest):
    files = migration.import_files(manifest)
    files["inventory.ndjson"] = ledger.digest((manifest.parent/"inventory.ndjson").read_bytes())
    return ledger.digest(ledger.encode(files)), migration.state(env) if "DATABASE_URL" in env else None


def unchanged(env, manifest, operation):
    before = fingerprint(env, manifest)
    result = operation()
    snapshot.require(fingerprint(env, manifest) == before, "preview or replay changed files or database")
    return result


def preview(env, binary, manifest):
    def dry_run():
        data = migration.cli(env, binary, *migration.command(manifest), "--plan")
        validate_steps(ledger.decode(data))
        return ledger.digest(data)
    return unchanged(env, manifest, dry_run)


def verify_ghost(issues, accounts):
    exact(issues, ISSUES, "wrong historical attribution")
    exact(accounts, [ACCOUNT], "ghost account gained access or lost identity")


def expected_graph(manifest, ids, digest):
    run = ["ce-lab", ledger.digest(manifest.read_bytes()), digest, str((manifest.parent/"repos").resolve())]
    counts = dict(boundaries.counts(len(migration.STEPS)), accounts=3, gitlab_account_imports=3)
    checkpoints = boundaries.pins(manifest, ids)
    # The account checkpoint hashes the source mapping and ordered attribution-only IDs.
    checkpoints[0][-1] = ledger.digest(b'[{"1":"alice","20":"bob","400":"ghost"},[400]]')
    evidence = [["run", None, run], ["counts", None, counts]]
    evidence.extend(["checkpoint", None, item] for item in checkpoints)
    # The boundary query selects only active accounts. Check the ghost separately.
    evidence.extend([stage, source, item] for (stage, source), items in boundaries.WRITES.items()
                    for item in items if stage != "issues")
    for row in ISSUES:
        fields = ("source", "iid", "author", "title", "note", "commenter", "body", "last_iid")
        evidence.append(["issues", row["project"], [row[field] for field in fields]])
    return evidence


def verify_graph(rows, expected):
    actual = [[r["stage"], r["source"], r["facts"]] for r in rows]
    snapshot.require(sorted(map(ledger.encode, actual)) == sorted(map(ledger.encode, expected)),
                     "unmatched imported graph or checkpoint")
    public = sorted(ledger.encode(item) for item in actual if item[0] != "run")
    return ledger.digest(b"".join(public))


def native(env, binary, manifest, ids, expected, digest):
    migration.cli(env, binary, "create-user", "bob")
    exact(preview(env, binary, manifest), expected, "database altered preview")
    migration.report(env, binary, manifest, "first", ["completed"]*len(migration.STEPS))
    accounts = migration.records(env, """
        SELECT x.source_user, x.restricted, a.blocked,
          EXISTS(SELECT FROM members WHERE username=a.username)
            OR EXISTS(SELECT FROM group_members WHERE username=a.username) AS member,
          a.primary_email IS NOT NULL OR a.profile_details IS NOT NULL AS private_fields
        FROM gitlab_account_imports x JOIN accounts a USING(username)
        WHERE x.source_instance='ce-lab' AND a.username='ghost'""")
    verify_ghost(migration.issues(env), accounts)
    projection = verify_graph(migration.records(env, boundaries.SQL), expected_graph(manifest, ids, digest))
    refs = migration.records(env, "SELECT api_id, id FROM projects WHERE ready")
    migration.check_git(env, {row["api_id"]: row["id"] for row in refs}, ids)
    exact(preview(env, binary, manifest), expected, "populated preview changed")
    for mode in ("retry", "verify"):
        unchanged(env, manifest, lambda: migration.report(env, binary, manifest, mode,
                  ["resumed"]*len(migration.STEPS), verify=mode == "verify"))
    return dict(version=snapshot.sql(env, "SHOW server_version_num").strip().decode(),
                unchanged_previews=["seeded", "imported"], ghost_restricted=True,
                projection_sha256=projection, history_preserved=True, duplicate_import_unchanged=True, verified=True)


def run(binary, digest, candidate, *, use_database=False):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(digest)
    migration.verify_binary(binary, digest)
    sources = {path: ledger.digest(schema.git(schema.ROOT, "cat-file", "blob", candidate+":"+path))
               for path in SOURCES}
    with tempfile.TemporaryDirectory(prefix="d06m-") as directory:
        home = Path(directory)
        env = migration.offline(directory)
        ids, records = fixture(env, home)
        manifest = home/"manifest.json"
        expected = expected_manifest(home, ids, records)
        observed = compile_plan(env, binary, home/"inventory.ndjson", manifest)
        validate_manifest(observed, expected)
        (home/"repos").mkdir()
        steps = preview(env, binary, manifest)
        exact(preview(env, binary, manifest), steps, "unstable repeated preview")
        blocked = {}
        for case, rows in variants(records):
            path = home/(case+".ndjson")
            migration.rows(path, rows)
            blocked[case] = compile_plan(env, binary, path, home/(case+".json"), case=case)
        collisions = unchanged(env, manifest, lambda: namespace_checks(env, binary, manifest))
        result = dict(kind="migration_manifest", synthetic=True, candidate=candidate, candidate_files=sources,
                      binary_sha256=digest, manifest_sha256=ledger.digest(manifest.read_bytes()),
                      implementation_sha256=ledger.digest(Path(__file__).read_bytes()), steps_sha256=steps,
                      planned_steps=len(migration.STEPS), blocked=blocked, pristine=collisions,
                      namespace_refusals=list(NAMESPACE), unsupported_system_notes=2,
                      prior_deleted_identity="unrecoverable_from_shared_ghost",
                      database="not_run", live_ce="not_run", paired=False, behavioral_passes=0)
        if use_database:
            snapshot.require(shutil.disk_usage(home).free >= 680 * 1024**2, "insufficient scratch")
            with snapshot.cluster(home) as pg:
                env.update(pg)
                env["DATABASE_URL"] = ("postgresql://lab_admin@localhost/postgres?host="
                                       + quote(pg["PGHOST"], safe="")+"&sslmode=disable")
                result["database"] = native(env, binary, manifest, ids, steps, digest)
    migration.verify_binary(binary, digest)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--native", action="store_true")
    args = parser.parse_args()
    try:
        result = run(args.binary.resolve(strict=True), args.binary_sha256, args.candidate, use_database=args.native)
    except snapshot.CheckpointError as error:
        print(ledger.encode(dict(kind="migration_manifest", error=str(error))).decode().rstrip())
        return 1
    except (OSError, KeyError, TypeError, IndexError, ValueError, subprocess.SubprocessError):
        print('{"kind":"migration_manifest","error":"invalid_input_or_lab_failure"}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return 0


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
