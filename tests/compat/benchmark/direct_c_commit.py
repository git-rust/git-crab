"""D04. Calibrate committed row witnesses on a cold Rust copy using the native receiver."""
import argparse
import http.client
import os
from pathlib import Path
import signal
import subprocess
from uuid import UUID

import admin_local as local
import fixtures_local as lab
import fixtures_restore as cold
import ledger
import migration
import rest_local
import schema
from snapshot import CheckpointError, require

TITLES = ("Verify guide", "Check permissions", "Retest permissions")
NOTES = ("Confirmed before exchange", "Confirmed after exchange")
# The aborted insert consumes global ID 3. The next local IID is still 3.
IDS = (1, 2, 4)
REWRITE = {
    "counter": "UPDATE issue_counters SET last_iid=last_iid WHERE last_iid=3 RETURNING last_iid",
    "note": "UPDATE issue_notes SET body=body WHERE id=2 RETURNING id",
}
READ = """
SELECT json_build_object(
    'projects',(SELECT json_agg(json_build_array(id,api_id,owner,name,ready)) FROM projects),
    'issues',(SELECT json_agg(json_build_array(id,project_id,iid,title,author,xmin::text::bigint,
                pg_xact_status(xmin::text::xid8)) ORDER BY id) FROM issues),
    'notes',(SELECT json_agg(json_build_array(id,issue_id,body,author,xmin::text::bigint,
                pg_xact_status(xmin::text::xid8)) ORDER BY id) FROM issue_notes),
    'counter',(SELECT json_agg(json_build_array(project_id,last_iid,xmin::text::bigint,
                  pg_xact_status(xmin::text::xid8))) FROM issue_counters),
    'sequences',json_build_array(
       (SELECT json_build_array(last_value,is_called) FROM issues_id_seq),
       (SELECT json_build_array(last_value,is_called) FROM issue_notes_id_seq)))
"""
ROLLBACK = """BEGIN;
    INSERT INTO issues(project_id,iid,title,author)
        SELECT project_id,last_iid+1,'Discarded issue','owner' FROM issue_counters
        RETURNING json_build_array(id,iid,xmin::text::bigint);
    ROLLBACK;"""


def exact(value, expected):
    require(ledger.encode(value) == ledger.encode(expected), "unexpected fixture state")


def expected(project, phase):
    uid, pid = project
    require(phase in ("seed", "rollback", "written"), "unknown observation")
    count = 3 if phase == "written" else 2
    last = 3 if phase == "rollback" else IDS[count-1]
    return dict(projects=[[uid, pid, "owner", "sample", True]],
                issues=[[IDS[i], uid, i+1, TITLES[i], "owner"] for i in range(count)],
                notes=[[i+1, IDS[0], NOTES[i], "reporter"] for i in range(count-1)],
                counter=[[uid, count]], sequences=[[last, True], [count-1, True]])


def versions(observed, project, phase):
    """Separate logical records from their transaction IDs. Restoring a dump changes xmin."""
    rows = dict(observed)
    result = {}
    for kind in ("issues", "notes", "counter"):
        rows[kind] = []
        for index, row in enumerate(observed[kind], 1):
            values, xid, status = row[:-2], row[-2], row[-1]
            require(type(xid) is int and 2 < xid < 2**32 and status == "committed", "uncommitted row")
            rows[kind].append(values)
            result[f"{kind}.{index}"] = xid
    exact(rows, expected(project, phase))
    return result


def read(env, project, phase):
    fresh = dict(env, PGOPTIONS="-c default_transaction_read_only=on -c search_path=pg_catalog,public")
    return versions(ledger.decode(local.pg(fresh, READ)), project, phase)


def aborted(env):
    issue, iid, xid = ledger.decode(local.pg(env, ROLLBACK))
    exact([issue, iid], [3, 3])
    require(type(xid) is int and 2 < xid < 2**32, "invalid transaction ID")
    # xid8 and xmin share an epoch only on these new, short-lived clusters.
    exact(local.pg(env, f"SELECT pg_xact_status('{xid}'::xid8)").decode(), "aborted")
    return xid


def validate_commit(before, rollback, after):
    require(before.keys() == {"issues.1", "issues.2", "notes.1", "counter.1"}
            and after.keys() == {*before, "notes.2", "issues.3"}, "missing transaction evidence")
    require(all(before[k] == after[k] for k in before if k != "counter.1"), "seed row rewritten")
    require(max(before.values()) < rollback < after["notes.2"] < after["issues.3"]
            and after["issues.3"] == after["counter.1"], "unexpected transaction boundaries")


def issue(row, pid, iid):
    exact([row["id"], row["iid"], row["project_id"], row["title"], row["state"], row["author"]["username"]],
          [IDS[iid-1], iid, pid, TITLES[iid-1], "opened", "owner"])


def note(row, pid, index):
    exact([row["id"], row["project_id"], row["noteable_type"], row["noteable_id"], row["noteable_iid"],
           row["author"]["username"], row["body"], row["system"]],
          [index, pid, "Issue", IDS[0], 1, "reporter", NOTES[index-1], False])


def post_issue(app, tokens, pid, iid):
    value = rest_local.api(app, tokens["owner"], f"/projects/{pid}/issues", {"title": TITLES[iid-1]})
    issue(value, pid, iid)


def post_note(app, tokens, pid, index):
    value = rest_local.api(app, tokens["reporter"], f"/projects/{pid}/issues/1/notes", {"body": NOTES[index-1]})
    note(value, pid, index)


def reread(app, tokens, pid, written):
    def get(suffix):
        return rest_local.api(app, tokens["reporter"], f"/projects/{pid}"+suffix)

    project = get("")
    exact([project["id"], project["path_with_namespace"], project["visibility"]], [pid, "owner/sample", "private"])
    head = get("/repository/branches/main")["commit"]["id"]
    ledger.hexadecimal(head, 40)
    count = 3 if written else 2
    for iid in range(1, count+1):
        issue(get(f"/issues/{iid}"), pid, iid)
    notes = get("/issues/1/notes")
    exact(len(notes), count-1)
    for index, row in enumerate(sorted(notes, key=lambda n: n["id"]), 1):
        note(row, pid, index)
    return head


def seed(app, tokens):
    owner = tokens["owner"]
    reporter = rest_local.api(app, tokens["reporter"], "/user")
    project = rest_local.api(app, owner, "/projects", dict(name="sample", visibility="private",
                            initialize_with_readme=True, builds_access_level="disabled", auto_devops_enabled=False))
    pid = project["id"]
    require(type(pid) is int and pid > 0, "invalid project")
    rest_local.api(app, owner, f"/projects/{pid}/members", dict(user_id=reporter["id"], access_level=20))
    post_issue(app, tokens, pid, 1)
    post_note(app, tokens, pid, 1)
    post_issue(app, tokens, pid, 2)
    return pid, reread(app, tokens, pid, False)


def history(env, sources):
    rows = ledger.decode(local.pg(env, """SELECT json_agg(json_build_array(version,success,encode(checksum,'hex'))
                                        ORDER BY version) FROM _sqlx_migrations"""))
    require(not schema.check_history(sources, rows), "unexpected SQLx history")


def replay(root, env, binary, tokens, project, head, fault):
    before = read(env, project, "seed")
    rollback = aborted(env)
    exact(read(env, project, "rollback"), before)
    pid = project[1]
    with lab.application(root, env, binary, tokens["admin"]) as app:
        exact(reread(app, tokens, pid, False), head)
        exact(read(env, project, "rollback"), before)
        post_note(app, tokens, pid, 2)
        post_issue(app, tokens, pid, 3)
        after = read(env, project, "written")
        validate_commit(before, rollback, after)
        exact(reread(app, tokens, pid, True), head)
    exact(read(env, project, "written"), after)
    if fault:
        require(local.pg(env, REWRITE[fault]).isdigit(), "fault did not update one row")
    with lab.application(root, env, binary, tokens["admin"]) as restarted:
        exact(reread(restarted, tokens, pid, True), head)
        latest = read(env, project, "written")
    exact(read(env, project, "written"), latest)
    return sorted(key for key in after if latest[key] != after[key])


def run(binary, digest, candidate, fault=None):
    ledger.hexadecimal(digest)
    ledger.hexadecimal(candidate, 40)
    migration.verify_binary(binary, digest)
    sources = schema.native_sources(candidate)
    with lab.cluster() as (home, env):
        database = local.verify_database(home, env)
        tokens = dict(admin=lab.operator(env, binary))
        tokens.update({role: local.create(env, binary, role) for role in ("owner", "reporter")})
        require(all(tokens.values()) and len(set(tokens.values())) == 3, "invalid local actors")
        with lab.application(home, env, binary, tokens["admin"]) as origin:
            pid, head = seed(origin, tokens)
        history(env, sources)
        project = str(UUID(local.pg(env, "SELECT id FROM projects").decode())), pid
        original = read(env, project, "seed")
        sample = dict(system=cold.storage(home, env)["system"], versions=original)
        archive = home/"cold"
        archive.mkdir(mode=0o700)
        receipt = cold.save(home, env, archive, origin, sample)
        with cold.offline_source(home, env, receipt["volume"]), lab.cluster() as (root, target):
            system = cold.load(root, target, archive, receipt, sample, {sample["system"]})
            history(target, sources)
            changed = replay(root, target, binary, tokens, project, head, fault)
            history(target, sources)
            exact(cold.storage(root, target)["system"], system)
        exact(read(env, project, "seed"), original)
        exact(cold.tree(home/"repos"), receipt["layers"]["repositories"])
    migration.verify_binary(binary, digest)
    return dict(kind="native_commit_control", synthetic=True, paired=False, live_ce="not_run",
                phase_c_verified=False, behavioral_passes=0, database=database, candidate=candidate,
                binary_sha256=digest, driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                implementation_sha256=ledger.digest(Path(__file__).read_bytes()), sqlx_rows=len(sources),
                independent_clusters=2, source_unchanged=True, aborted_insert=True, consumed_id_gap=True,
                committed_writes=2, restart_readback=True, counterexample=fault,
                changed_versions=changed, exact=not changed)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--counterexample", choices=REWRITE)
    args = parser.parse_args()
    try:
        result = run(args.binary.resolve(strict=True), args.binary_sha256, args.candidate, args.counterexample)
    except CheckpointError:
        print('{"kind":"native_commit_control","error":"unverified_observation","phase_c_verified":false}')
        return 1
    except (OSError, http.client.HTTPException, KeyError, TypeError, IndexError, ValueError, RuntimeError,
            subprocess.SubprocessError):
        print('{"kind":"native_commit_control","error":"invalid_input_or_lab_failure","phase_c_verified":false}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return int(not result["exact"])


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
