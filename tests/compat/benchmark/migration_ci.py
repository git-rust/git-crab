"""D06. Import completed jobs twice and reconcile stored history after active worker cycles."""
import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime
import gzip
import http.client
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import zipfile

import conversion_grants as git
import fixtures_local as lab
import ledger
import migration
from migration_allocation import fields, exact, number
import rest_client as client
import rest_local
import schema
import snapshot

PROJECT = "/api/v4/projects/42"
OWNER = ("--owner", "owner", "--name", "press")
COMMON = (*OWNER, "--source-project", "42")
SWAPS = {
    "archive": """UPDATE ci_job_artifacts a SET data=x.data,digest=x.digest FROM ci_job_artifacts x
                WHERE a.job_id<>x.job_id AND a.file_type=x.file_type AND a.file_type='archive'""",
    "junit": """UPDATE ci_job_artifacts a SET data=x.data,digest=x.digest FROM ci_job_artifacts x
                WHERE a.job_id<>x.job_id AND a.file_type=x.file_type AND a.file_type='junit'""",
    "trace": "UPDATE ci_jobs a SET trace=x.trace FROM ci_jobs x WHERE a.id<>x.id",
}
# Sequence use can reveal an enqueued delivery even if workers already consumed it.
COUNTS = """
SELECT json_build_array(
  (SELECT count(*) FROM ci_pipelines), (SELECT count(*) FROM ci_jobs),
  (SELECT count(*) FROM ci_job_artifacts), (SELECT count(*) FROM gitlab_ci_pipeline_imports),
  (SELECT last_iid FROM ci_pipeline_counters),
  (SELECT json_build_array(last_value,is_called) FROM ci_pipelines_id_seq),
  (SELECT json_build_array(last_value,is_called) FROM ci_jobs_id_seq),
  (SELECT count(*) FROM pipeline_webhook_deliveries), (SELECT count(*) FROM integration_deliveries),
  (SELECT count(*) FROM system_webhook_deliveries), (SELECT count(*) FROM delivery_effects),
  (SELECT count(*) FROM project_webhook_events), (SELECT count(*) FROM system_webhook_events),
  (SELECT count(*) FROM integration_hook_logs), (SELECT count(*) FROM ci_pipeline_schedule_plays),
  (SELECT is_called FROM pipeline_webhook_deliveries_id_seq),
  (SELECT is_called FROM integration_deliveries_id_seq),
  (SELECT is_called FROM system_webhook_deliveries_id_seq))
"""
HISTORY = """
SELECT json_agg(json_build_object(
   'receipt',json_build_array(r.source_instance,r.source_project,r.source_partition,r.source_id,
                              encode(r.source_digest,'hex'),r.job_ids),
   'pipeline',json_build_array(p.id,p.iid,p.source,p.sha,p.before_sha,p.branch,p.actor,u.source_user,p.status,
                               p.imported_history,p.tag,p.protected_ref,p.keep_latest_artifact,
                               p.created_at,p.history_started_at,p.history_finished_at,p.updated_at),
   'job',json_build_array(j.id,j.pipeline_id,j.name,j.stage,j.stage_index,j.status,j.tags,j.script,j.after_script,
                          j.runner_id,j.job_token_digest IS NULL,j.allow_failure,j.created_at,j.pending_at,
                          j.started_at,j.finished_at,j.artifacts_expire_at),
   'trace',json_build_array(octet_length(j.trace),encode(sha256(j.trace),'hex')),
   'artifacts',(SELECT json_agg(json_build_array(a.file_type,a.filename,octet_length(a.data),encode(a.digest,'hex'),
                    encode(sha256(a.data),'hex'),a.created_at,a.expires_at) ORDER BY a.file_type)
                FROM ci_job_artifacts a WHERE a.job_id=j.id)
) ORDER BY r.source_id)
FROM gitlab_ci_pipeline_imports r JOIN ci_pipelines p ON p.id=r.pipeline_id
JOIN projects x ON x.id=p.project_id AND x.api_id=r.source_project AND x.ready
JOIN gitlab_account_imports u ON u.source_instance=r.source_instance AND u.username=p.actor AND NOT u.restricted
JOIN ci_jobs j ON j.pipeline_id=p.id
"""


START = "2026-01-02T03:04:05Z"
END = "2026-01-02T03:04:15Z"
REF = "feature-02"
ACTORS = {11: "owner", 22: "reporter"}


def payloads(index):
    content = f"result for run {index}\n".encode()
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(zipfile.ZipInfo("proof.txt"), content)
    xml = '<testsuite name="Import"><testcase classname="Probe" name="{}" time="{}"/></testsuite>'
    junit = b"".join(gzip.compress(xml.format(f"{index}-{name}", delay).encode(), compresslevel=0, mtime=0)
                     for name, delay in (("unit", "0.125"), ("test", "0.25")))
    return dict(archive=stream.getvalue(), trace=f"historical run {index}\n".encode(), junit=junit)


def fixture(tips):
    # Keep the declared field order of src/import_ci_history.rs for the receipt fingerprint.
    rows, files = [], {}
    for i, user in enumerate(ACTORS, 1):
        aid, pid, jid = i*100, 50+i, 70+i
        data = payloads(i)
        artifacts = []
        for kind, key, fmt, filename in ((1, "archive", 2, "artifacts.zip"), (3, "trace", None, "job.log"),
                                          (4, "junit", 3, "junit.xml.gz")):
            content = data[key]
            if i == 2 and kind == 3:
                files[f"{jid}.log"] = content
                continue
            files[f"{aid+kind}.bin"] = content
            artifacts.append(dict(id=aid+kind, type=kind, format=fmt, location=None, path=None, store=1,
                                  filename=filename, size=len(content), sha256=ledger.digest(content), accessibility=0,
                                  locked=2 if kind == 3 else 1, created_at=END, expires_at=None))
        job = dict(id=jid, user_id=user, runner_id=None, type="Ci::Build", name="verify", stage="test",
                   stage_index=2, status="success", ref=REF, tag=False, when="on_success", retried=False,
                   allow_failure=False, failure_reason=None, created_at=START, queued_at=START, started_at=START,
                   finished_at=END, erased_at=None, artifacts_expire_at=None, artifacts=artifacts,
                   tag_list=["zeta", "alpha"])
        if i == 2:
            job["unarchived_trace"] = dict(project_id=42, partition_id=100, pipeline_id=pid, job_id=jid,
                                          size=len(data["trace"]), sha256=ledger.digest(data["trace"]))
        rows.append(dict(project_id=42, partition_id=100, id=pid, iid=16+i, source=5 if i == 1 else 1,
                         user_id=user, status="success", sha=tips["refs/heads/"+REF],
                         before_sha="0"*40 if i == 1 else tips["refs/heads/main"], ref=REF, tag=False, protected=False,
                         pipeline_schedule_id=None, trigger_id=None, merge_request_id=None, created_at=START,
                         updated_at=END, started_at=START, finished_at=END, jobs=[job]))
    return rows, files


def fingerprint(row):
    return ledger.digest(json.dumps(row, separators=(",", ":")).encode())


def receipt(rows, action):
    entries = [dict(source_id=p["id"], target_id=i, action=action, jobs={str(p["jobs"][0]["id"]): i})
               for i, p in enumerate(rows, 1)]
    return dict(pipelines=entries, skipped_metadata=0, skipped_junit=0)


def verify_receipt(data, rows, action):
    exact(data, receipt(rows, action), "wrong import action or target IDs")


def check_preview(result, imported, refusal=None):
    counts = dict(archived_traces=1, artifacts=5, jobs=2, pipelines=2, unarchived_traces=1)
    counts["matched_receipts" if imported else "new_pipelines"] = 2
    exact(result["passed"], refusal is None, "unexpected preflight result")
    exact(result["blockers"], {refusal[0]: 1} if refusal else {}, "wrong preflight blocker")
    if refusal:
        example, = result["examples"]
        fields(example, dict(reason=refusal[0], source_id=refusal[1]), "wrong blocked source")
    else:
        exact(result["examples"], [], "unexplained preflight examples")
        exact(result["counts"], counts, "wrong preflight totals")


def expected(row, i, fault=None):
    job, = row["jobs"]
    start, end = (datetime.fromisoformat(x).isoformat() for x in (START, END))
    files = payloads(i)
    if fault:
        files[fault] = payloads(3-i)[fault]
    artifacts = []
    for key, name in (("archive", "artifacts.zip"), ("junit", "junit.xml.gz")):
        sha = ledger.digest(files[key])
        artifacts.append([key, name, len(files[key]), sha, sha, end, None])
    return dict(receipt=["d06", 42, 100, row["id"], fingerprint(row), {str(job["id"]): i}],
                pipeline=[i, row["iid"], "api" if i == 1 else "push", row["sha"], row["before_sha"], REF,
                          ACTORS[row["user_id"]], row["user_id"], "success", True, False, False, True,
                          start, start, end, end],
                job=[i, i, job["name"], "test", 2, "success", job["tag_list"], [], [], None, True, False,
                     start, start, start, end, None],
                trace=[len(files["trace"]), ledger.digest(files["trace"])], artifacts=artifacts)


def verify_row(actual, row, i, fault=None):
    exact(actual, expected(row, i, fault), "stored metadata, job link or payload mismatch")


def read(env, rows=None, fault=None):
    ids = [2, True] if rows else [1, False]
    objects = [2, 2, 4, 2, 18] if rows else [0, 0, 0, 0, None]
    counts = ledger.decode(lab.local.pg(env, COUNTS))
    exact(counts, objects+[ids, ids]+[0]*8+[False]*3, "unexpected CI or delivery side effect")
    if rows:
        observed = ledger.decode(lab.local.pg(env, HISTORY))
        for i, (actual, source) in enumerate(zip(observed, rows, strict=True), 1):
            verify_row(actual, source, i, fault)


def idle(body):
    fields(body, dict(phase="serving", workers_paused=False), "workers are paused")
    complete = True
    for name in ("schedule", "ci"):
        queue = body["queues"][name]
        exact(queue["depth"], 0, "queued work")
        last = queue["last_success_unix_seconds"]
        complete &= type(last) is int and last > 0
    return complete


def wait_workers(app, operator):
    deadline = time.monotonic()+25
    while time.monotonic() < deadline:
        response = client.exchange(app, operator, "/api/v4/admin/worker_status")
        snapshot.require(response["status"] in (200, 503), "missing worker status")
        if response["status"] == 200 and idle(response["body"]):
            return
        time.sleep(.2)
    raise snapshot.CheckpointError("worker cycle not observed")


def download(app, tokens, path, expected_bytes, totals):
    def get(token):
        code, _, data = client.resource_exchange(app, token, "GET", path, None)
        return code, data

    code, content = get(tokens["reporter"])
    snapshot.require(code == 200 and content == expected_bytes, "download differs from storage")
    totals["downloads"] += 1
    for actor, denied in ((tokens["outsider"], 404), ("", 401 if path.endswith("/trace") else 404)):
        code, body = get(actor)
        error = b'{"message":"Credentials required"}' if denied == 401 else b'{"message":"Not found"}'
        snapshot.require(code == denied and body == error, "unexpected artifact access")
        totals["download_denials"] += 1
    return ledger.digest(content)


def deny_actions(app, owner, pipeline, job, totals):
    for path in (pipeline+"/retry", pipeline+"/cancel", job+"/retry", job+"/play"):
        code, _, body = client.resource_exchange(app, owner, "POST", path, None)
        snapshot.require(code == 403 and b"Imported CI history cannot be executed" in body, "missing history refusal")
        totals["execution_denials"] += 1


def dispositions(rows, observed):
    records = []
    for i, row in enumerate(rows, 1):
        for kind, content in payloads(i).items():
            digest = ledger.digest(content)
            actual = observed[i, kind]
            ledger.hexadecimal(actual)
            records.append(dict(source_pipeline=row["id"], source_job=row["jobs"][0]["id"], kind=kind,
                                bytes=len(content), expected_sha256=digest, observed_sha256=actual,
                                disposition="restored" if digest == actual else "changed"))
    snapshot.require(len(records) == len(observed) == 6, "incomplete download observations")
    return records


def setup(home, env, binary):
    admin = lab.operator(env, binary)
    tokens = {name: lab.local.create(env, binary, name) for name in ("owner", "reporter", "outsider")}
    tokens["operator"] = admin
    users, accounts, members = home/"users.tsv", home/"accounts", home/"members"
    users.write_text("".join(f"{uid}\t{name}\n" for uid, name in ACTORS.items()))
    migration.rows(accounts, [dict(id=uid, username="old-"+name, name=name, state="active", user_type=0,
                                   external=False, verified_primary_email=None) for uid, name in ACTORS.items()])
    mapping = migration.cli(env, binary, "import-accounts", "--source-instance", "d06",
                            "--source", accounts, "--existing", users)
    snapshot.require(mapping == users.read_bytes(), "unexpected account mapping")
    repo = git.generate(home, env, 42)
    args = ["import-repository", *OWNER, "--repos", home/"repos", "--source", repo,
            "--preserve-source-instance", "d06", "--preserve-source-project-id", "42"]
    pin = ledger.decode(migration.cli(env, binary, *args, "--dry-run"))["snapshot_sha256"]
    ledger.hexadecimal(pin)
    migration.cli(env, binary, *args, "--expect-snapshot", pin)
    migration.rows(members, [dict(id=200, source_id=42, user_id=22, source_type="Project",
                                  access_level=20, created_at=START)])
    migration.cli(env, binary, "import-project-members", *COMMON, "--users", users, "--source", members)
    tips, = git.histories(home, env, [42]).values()
    return tokens, tips


def attempt(env, args, *, imported=False, refusal=None):
    trial = snapshot.invoke(env, *args, "--preflight", success=False)
    exact(trial.returncode, int(refusal is not None), "unexpected preflight exit")
    check_preview(ledger.decode(trial.stdout), imported, refusal)
    if refusal:
        rejected = snapshot.invoke(env, *args, success=False)
        exact(rejected.returncode, 1, "invalid staged history not refused")
        check_preview(ledger.decode(rejected.stdout), imported, refusal)


def import_history(home, env, binary, rows, files):
    history, folder = home/"history.ndjson", home/"files"
    folder.mkdir()
    for name, value in files.items():
        (folder/name).write_bytes(value)
    migration.rows(history, rows)
    inputs = {folder/name: data for name, data in files.items()}
    inputs[history] = history.read_bytes()
    args = [str(binary), "import-ci-history", *COMMON, "--source-instance", "d06",
            "--repos", home/"repos", "--source", history, "--files", folder]
    read(env)
    misplaced = deepcopy(rows)
    misplaced[1]["jobs"][0]["unarchived_trace"]["pipeline_id"] = rows[0]["id"]
    migration.rows(history, misplaced)
    attempt(env, args, refusal=("unarchived_trace_mismatch", 72))
    read(env)
    history.write_bytes(inputs[history])
    attempt(env, args)
    read(env)
    verify_receipt(ledger.decode(snapshot.invoke(env, *args)), rows, "imported")
    read(env, rows)

    # A same-size replacement must fail both before and after updating its declared SHA.
    (folder/"101.bin").write_bytes(files["201.bin"])
    attempt(env, args, imported=True, refusal=("invalid_artifact_bytes", 101))
    read(env, rows)
    altered = deepcopy(rows)
    altered[0]["jobs"][0]["artifacts"][0]["sha256"] = ledger.digest(files["201.bin"])
    migration.rows(history, altered)
    attempt(env, args, imported=True, refusal=("source_pipeline_changed", 51))
    read(env, rows)
    history.write_bytes(inputs[history])
    (folder/"101.bin").write_bytes(files["101.bin"])
    (folder/"72.log").write_bytes(files["103.bin"])
    attempt(env, args, imported=True, refusal=("invalid_unarchived_trace_bytes", 72))
    read(env, rows)
    (folder/"72.log").write_bytes(files["72.log"])
    return args, inputs


def report(api, pipeline, target, content_index):
    data = api(pipeline+"/test_report")
    fields(data, dict(total_count=2, success_count=2, total_time=.375, error_count=0, failed_count=0,
                      skipped_count=0), "wrong JUnit totals")
    suite, = data["test_suites"]
    snapshot.require(suite.get("suite_error") is None, "invalid JUnit suite")
    exact([entry["name"] for entry in suite["test_cases"]], [f"{content_index}-test", f"{content_index}-unit"],
          "wrong JUnit test cases")
    summary = api(pipeline+"/test_report_summary")
    fields(summary["total"], dict(success=2, time=.375), "wrong JUnit summary")
    snapshot.require(summary["total"].get("suite_error") is None, "invalid JUnit summary")
    summary_suite, = summary["test_suites"]
    fields(summary_suite, dict(build_ids=[target]), "JUnit report belongs to another job")


def check_job(api, source, target, users, content_index):
    pipeline, job = PROJECT+f"/pipelines/{target}", PROJECT+f"/jobs/{target}"
    row = api(pipeline)
    expected = dict(id=target, iid=source["iid"], project_id=42, sha=source["sha"], ref=REF,
                    status="success", source="api" if target == 1 else "push")
    fields(row, dict(expected, before_sha=source["before_sha"], tag=False), "wrong pipeline")
    item = api(job)
    listed, = api(pipeline+"/jobs")
    author = ACTORS[source["user_id"]]
    for data in (row, item, listed):
        fields(data["user"], dict(username=author, id=users[author]), "wrong actor")
        for field in ("created_at", "started_at", "finished_at"):
            exact_time = datetime.fromisoformat(source[field])
            snapshot.require(datetime.fromisoformat(data[field]) == exact_time, "wrong historical timestamp")
    for result in (item, listed):
        fields(result, dict(id=target, name="verify", runner=None, runner_manager=None, status="success",
                            tag_list=["alpha", "zeta"], stage="test", ref=REF, tag=False), "wrong job state")
        fields(result["pipeline"], expected, "wrong job parent")
    report(api, pipeline, target, content_index)
    return pipeline, job


def observe(home, env, binary, tokens, rows, fault, totals):
    lab.local.verify_database(home, env)
    observed = {}
    with rest_local.smoke.application(home, env, binary=binary, with_process=True) as (base, child):
        app = rest_local.Local(base, child)
        wait_workers(app, tokens["operator"])
        totals["api_starts"] += 1
        query = "SELECT json_object_agg(username,api_id) FROM accounts WHERE NOT blocked"
        users = ledger.decode(lab.local.pg(env, query))
        for name, token in tokens.items():
            body = rest_local.api(app, token, "/user")
            fields(body, dict(username=name, id=number(users[name])), "wrong authenticated actor")

        def api(path):
            result = client.exchange(app, tokens["reporter"], path)
            exact(result["status"], 200, "history read failed")
            return result["body"]

        fields(api(PROJECT+"/members/"+str(users["reporter"])), dict(access_level=20), "wrong reporter grant")
        for i, row in enumerate(rows, 1):
            pipeline, job = check_job(api, row, i, users, 3-i if fault == "junit" else i)
            content = payloads(i)
            if fault:
                content[fault] = payloads(3-i)[fault]
            for kind, path in (("trace", "trace"), ("archive", "artifacts"), ("junit", "artifacts?file_type=junit")):
                observed[i, kind] = download(app, tokens, job+"/"+path, content[kind], totals)
            with zipfile.ZipFile(io.BytesIO(content["archive"])) as archive:
                download(app, tokens, job+"/artifacts/proof.txt", archive.read("proof.txt"), totals)
            deny_actions(app, tokens["owner"], pipeline, job, totals)
        wait_workers(app, tokens["operator"])
        read(env, rows, fault)
    read(env, rows, fault)
    return dispositions(rows, observed)


def run(binary, digest, candidate, fault=None):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(digest)
    migration.verify_binary(binary, digest)
    sources = {path: ledger.digest(schema.git(schema.ROOT, "cat-file", "blob", candidate+":"+path))
               for path in ("src/import_ci_history.rs", "src/import_ci_history/preflight.rs", "src/v4/ci_jobs.rs",
                            "scripts/export-project-ci-history.sql", "migrations/0239_import_ci_history.sql")}
    with lab.cluster() as (home, env):
        database = lab.local.verify_database(home, env)
        tokens, tips = setup(home, env, binary)
        rows, files = fixture(tips)
        args, inputs = import_history(home, env, binary, rows, files)
        totals = Counter()
        for phase in (None, fault):
            migration.verify_binary(binary, digest)
            lab.local.verify_database(home, env)
            if phase:
                sql = "WITH updates AS ("+SWAPS[phase]+" RETURNING 1) SELECT count(*) FROM updates"
                snapshot.require(lab.local.pg(env, sql) == b"2", "incomplete control")
            read(env, rows, phase)
            attempt(env, args, imported=True)
            read(env, rows, phase)
            verify_receipt(ledger.decode(snapshot.invoke(env, *args)), rows, "matched")
            totals["matched_retries"] += 1
            read(env, rows, phase)
            records = observe(home, env, binary, tokens, rows, phase, totals)
            changes = [r["kind"] for r in records if r["disposition"] != "restored"]
            exact(changes, [phase]*2 if phase else [], "wrong observed change set")
            current, = git.histories(home, env, [42]).values()
            exact(current, tips, "repository changed")
            snapshot.require(all(path.read_bytes() == data for path, data in inputs.items()), "changed staging files")
        exact(totals, dict(api_starts=2, matched_retries=2, execution_denials=16, downloads=16, download_denials=32),
              "incomplete CI history exercise")
        pins = {path.name: ledger.digest(data) for path, data in inputs.items()}
    migration.verify_binary(binary, digest)
    return dict(kind="migration_ci_history", synthetic=True, candidate=candidate, candidate_files=sources,
                driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                implementation_sha256=ledger.digest(Path(__file__).read_bytes()), database=database,
                binary_sha256=digest, git_refs_sha256=ledger.digest(ledger.encode(tips)), files=pins,
                records=records, exact=not changes, counterexample=fault, **totals,
                paired=False, live_ce="not_run", blocked_legs=list(ledger.LEGS), behavioral_passes=0, release=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--counterexample", choices=SWAPS)
    args = parser.parse_args()
    try:
        result = run(args.binary.resolve(strict=True), args.binary_sha256, args.candidate, args.counterexample)
    except snapshot.CheckpointError:
        print('{"kind":"migration_ci_history","error":"unverified_observation","paired":false}')
        return 1
    except (OSError, http.client.HTTPException, KeyError, TypeError, IndexError, ValueError, RuntimeError,
            subprocess.SubprocessError, zipfile.BadZipFile):
        print('{"kind":"migration_ci_history","error":"invalid_input_or_lab_failure","paired":false}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return int(not result["exact"])


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
