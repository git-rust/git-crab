"""Preview a full CE project and replay its completed tag without running job scripts."""
from datetime import datetime, timedelta, timezone
import gzip
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from urllib.request import Request
from zipfile import ZipFile

import ce_ci_inventory
from ce_import import ROOT, BINARY, digest, stage
from ce_lab import VERSION, disposable, require, run
from ce_review_control import matches_id, same_payload

TAG = "history-proof"
TRACE = b"synthetic completed tag job\n"
PROOF = b"archive proof for a private tag\n"
JUNIT = gzip.compress(b'<testsuite name="tag"><testcase classname="Proof" name="retained" time="0.125"/></testsuite>',
                      mtime=0)
JUNIT_PATH = "/artifacts?file_type=junit"


def stage_files(source, folder, project, commit, job_id, archive, trace, *, junit=None, upload_windows=None):
    require(source["project_id"] == project and source["id"] > 0 and source["iid"] > 0
            and source["tag"] is True and source["sha"] == commit and source["ref"] == TAG
            and source["status"] == "success" and trace == TRACE)
    job, = source["jobs"]
    require(job["id"] == job_id and job["tag"] is True and job["ref"] == TAG
            and job["status"] == "success" and "unarchived_trace" not in job)
    artifacts = {file["type"]: file for file in job["artifacts"]}
    require(len(artifacts) == len(job["artifacts"]) == len({f["id"] for f in job["artifacts"]})
            and 1 in artifacts and set(artifacts) <= {1, 2, 3, 4} and (4 in artifacts) == (junit is not None))
    if junit is not None:
        require(junit == JUNIT and artifacts[4]["format"] == 3 and upload_windows is not None)
        # CE computes each expiry from Time.current during that upload. The
        # disposable Linux container shares the host clock. Allow one SQL tick.
        tick = timedelta(microseconds=1)
        for kind, days in ((1, 3), (4, 4)):
            sent, received = upload_windows[kind]
            expiry = instant(artifacts[kind]["expires_at"])
            require(expiry is not None and sent - tick <= expiry - timedelta(days=days) <= received + tick)
        # The last upload also updates the job's legacy expiry column.
        require(instant(artifacts[1]["expires_at"]) < instant(artifacts[4]["expires_at"])
                == instant(job["artifacts_expire_at"]))
    for kind, file in artifacts.items():
        require(type(file["id"]) is int and file["id"] > 0 and file["store"] == 1)
        if kind == 2:
            continue  # The importer reports skipped CE index metadata separately.
        data = {1: archive, 3: trace, 4: junit}[kind]
        require(file["size"] == len(data) and file["sha256"] == sha256(data).hexdigest())
        if kind in (3, 4):
            (folder / f"{file['id']}.bin").write_bytes(data)
    if 3 not in artifacts:
        job["unarchived_trace"] = {"project_id": project, "partition_id": source["partition_id"],
                                   "pipeline_id": source["id"], "job_id": job_id, "size": len(trace),
                                   "sha256": sha256(trace).hexdigest()}
        (folder / f"{job_id}.log").write_bytes(trace)
    # Keep the archive out of this directory for the missing-file preflight.
    return artifacts[1]["id"]


def check_source_jobs(api, source, *, deleted=False, trace=None):
    """Compare the CE job list and detail with the staged, completed tag job."""
    job, = source["jobs"]
    scope = f"/projects/{source['project_id']}"
    names = {1: "archive", 2: "metadata", 3: "trace", 4: "junit"}
    formats = {None: None, 1: "raw", 2: "zip", 3: "gzip"}
    expected = {}
    for file in job["artifacts"]:
        name = names[file["type"]]
        if name == "trace":
            # The CE archiver writes job.log without setting the optional format.
            require(file["format"] in (None, 1) and file["filename"] == "job.log")
            trace = dict(file_type=name, file_format=formats[file["format"]], filename="job.log", size=len(TRACE))
        elif not deleted:
            require(file["format"] == (2 if name == "archive" else 3))
            expected[name] = dict(file_type=name, file_format=formats[file["format"]],
                                  filename=file["filename"], size=file["size"])

    listed, = api(f"{scope}/pipelines/{source['id']}/jobs?include_retried=true")
    for saved in (listed, api(f"{scope}/jobs/{job['id']}")):
        require(matches_id(saved["id"], job["id"]) and matches_id(saved["pipeline"]["id"], source["id"])
                and saved["status"] == "success" and saved["tag"] is True
                and saved.get("tag_list") == job["tag_list"]
                and isinstance(saved.get("runner"), dict) and matches_id(saved["runner"].get("id"), job["runner_id"]))
        files = saved.get("artifacts")
        require(isinstance(files, list) and all(isinstance(file, dict) for file in files))
        inventory = {file.get("file_type"): file for file in files}
        require(len(inventory) == len(files))
        # A live log can become an artifact between any two reads. Once present it survives DELETE.
        if "trace" in inventory and trace is None:
            fmt = inventory["trace"].get("file_format")
            require(fmt in (None, "raw"))
            trace = dict(file_type="trace", file_format=fmt, filename="job.log", size=len(TRACE))
        require(same_payload(inventory.pop("trace", None), trace))
        require(same_payload(inventory, expected))
        if deleted:
            require("artifacts_file" not in saved)
        else:
            legacy = {key: expected["archive"][key] for key in ("filename", "size")}
            require(same_payload(saved.get("artifacts_file"), legacy))
    return trace


def capture_variables(directory, api, *sources):
    # No pipeline variables were supplied. A failed request cannot prove an empty snapshot.
    require(sources)
    snapshots = []
    for source in sources:
        route = f"/projects/{source['project_id']}/pipelines/{source['id']}/variables"
        require(api(route, expected=200) == [])
        row = {key: source[key] for key in ("project_id", "partition_id", "sha")}
        snapshots.append(dict(row, pipeline_id=source["id"], variables=[]))
    fd = os.open(directory / "variables.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as output:
        json.dump(snapshots, output)


def preflight_counts(job, codes):
    # The two expiring uploads belong to one tag pipeline. Decode its lock
    # against the pinned CE export, independently of the importer's report.
    files = job["artifacts"]
    locks = [f["locked"] for f in files if f["type"] in (1, 4)]
    held, released = codes["locked"], codes["unlocked"]
    require(all(type(value) is int for value in (held, released, *locks)) and held != released)
    require(len(locks) == 2 and locks[0] == locks[1] and locks[0] in (held, released))
    archived = any(f["type"] == 3 for f in files)
    require(archived != ("unarchived_trace" in job))
    counts = {"jobs": 1, "pipelines": 1, "new_pipelines": 1, "artifacts": len(files)}
    counts["locked_artifacts" if locks[0] == held else "unlocked_artifacts"] = 2
    counts["archived_traces" if archived else "unarchived_traces"] = 1
    if any(f["type"] == 2 for f in files):
        counts["skipped_metadata"] = 1
    return counts


def check_preflight(result, code, missing, expected):
    require(result["passed"] is (missing is None) and (code == 0) == result["passed"])
    counts = result["counts"]
    require(counts == expected and all(type(n) is int for n in counts.values()))
    if missing is None:
        require(result["blockers"] == {} and result["examples"] == [])
    else:
        require(result["blockers"] == {"missing_artifact": 1}
                and type(result["blockers"]["missing_artifact"]) is int)
        example, = result["examples"]
        numbers = {"source_id": missing["id"], "artifact_type": missing["type"],
                   "store": missing["store"], "access": missing["accessibility"], "size": missing["size"]}
        require(example == {"reason": "missing_artifact", **numbers}
                and all(type(example[key]) is int and type(value) is int for key, value in numbers.items()))


def receipt(source, result, action):
    row, = result["pipelines"]
    job, = source["jobs"]
    require(all(type(result[key]) is int for key in ("skipped_junit", "skipped_metadata")))
    require(row["action"] == action and matches_id(row["source_id"], source["id"])
            and matches_id(row["target_id"], source["id"])
            and same_payload(row["jobs"], {str(job["id"]): job["id"]}) and result["skipped_junit"] == 0
            and result["skipped_metadata"] == sum(f["type"] == 2 for f in job["artifacts"]))


def instant(value):
    if value is None:
        return None
    require(isinstance(value, str))
    date = datetime.fromisoformat(value)
    require(date.tzinfo is not None)
    return date


def check_expiry(job, rows, locked):
    # The job-level timestamp alone cannot establish the retention of each upload.
    types = {1: "archive", 4: "junit"}
    expected = {types[f["type"]]: instant(f["expires_at"]) for f in job["artifacts"] if f["type"] in types}
    require(len(expected) == 2 and all(expected.values()) and isinstance(rows, list) and len(rows) == 2)
    actual = {}
    for job_id, name, expiry, held, released in rows:
        require(matches_id(job_id, job["id"]) and held is locked and released is (not locked))
        actual[name] = instant(expiry)
    require(actual == expected)


def check_deleted(api, link):
    for suffix in ("/artifacts", JUNIT_PATH):
        api(link + suffix, expected=404, raw=True)
    require(api(link + "/trace", raw=True) == TRACE)


def check_reports(detail, summary, job, *, deleted):
    """Check GitCrab's parsed view independently of the gzip download."""
    def check(row, **expected):
        require(expected.keys() <= row.keys() and same_payload({key: row[key] for key in expected}, expected))

    count = 0 if deleted else 1
    duration = 0.125 * count
    totals = dict(total_time=duration, total_count=count, success_count=count,
                  failed_count=0, error_count=0, skipped_count=0)
    check(detail, **totals)
    check(summary["total"], count=count, success=count, failed=0, error=0, skipped=0, time=duration, suite_error=None)
    if deleted:
        require(detail["test_suites"] == summary["test_suites"] == [])
        return
    suite, = detail["test_suites"]
    saved, = summary["test_suites"]
    check(suite, **totals, name=job["name"], suite_error=None)
    check(saved, **totals, name=job["name"], suite_error=None, build_ids=[job["id"]])
    case, = suite["test_cases"]
    check(case, name="retained", classname="Proof", status="success", execution_time=duration)


def check_private_reads(base, outsider, username, route, link, *extra):
    from ci_migration_drain import smoke

    # A missing or expired credential cannot establish a non-member's access.
    auth = "Bearer " + outsider
    status, profile = smoke.api(base, "/api/v4/user", auth)
    require(status == 200 and json.loads(profile)["username"] == username)
    for path in (route, route + "/jobs", route + "/variables", link, link + "/artifacts",
                 link + JUNIT_PATH, link + "/trace", *extra):
        require(smoke.api(base, "/api/v4" + path, auth)[0] == 404)
        require(smoke.api(base, "/api/v4" + path)[0] in (401, 403, 404))


def check_history(source, pipeline, saved_job):
    """Compare the restored REST records to the CE snapshot, including nullable timestamps."""

    job, = source["jobs"]
    require(pipeline["tag"] is True and saved_job["tag"] is True)
    for key in ("project_id", "id", "iid"):
        require(matches_id(pipeline[key], source[key]) and matches_id(saved_job["pipeline"][key], source[key]))
    for key in ("sha", "ref", "status"):
        require(source[key] == pipeline[key] == saved_job["pipeline"][key])
    require(matches_id(saved_job["id"], job["id"]))
    for key in ("status", "name", "stage", "ref"):
        require(saved_job[key] == job[key])
    for key in ("created_at", "updated_at", "started_at", "finished_at"):
        require(instant(source[key]) == instant(pipeline[key]))
    for key in ("created_at", "started_at", "finished_at", "artifacts_expire_at"):
        require(instant(job[key]) == instant(saved_job[key]))


def baseline():
    case = "ci_history_import::preserves_imported_ci_history_and_artifact_permissions"
    output = run("cargo", "test", "--offline", "--locked", "--package", "forge-server", "--test", "server",
                 "--", "--ignored", "--exact", case, timeout=600)
    summaries = re.findall(r"^test result: .*", output, re.M)
    require(len(summaries) == 1 and summaries[0].startswith(
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; "))
    stage("gitcrab.local", 1)


def capture(directory, private, cid, env, *, with_junit=False):
    from ci_migration_drain import wire

    base, token = private["FORGE_TEST_CE_URL"], private["QA_TOKEN"]
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and re.fullmatch("[a-f0-9]{64}", cid))

    def api(*args, **kwargs):
        return wire(base, token, *args, **kwargs)

    stage("ce.lab-ready", 1)
    actor = api("/user")["id"]
    account = run("docker", "exec", "-i", cid, "gitlab-psql", "-XqAt", "-d", "gitlabhq_production",
                  "-v", "username=root", data=(ROOT / "scripts/export-accounts.sql").read_bytes())
    require(json.loads(account)["id"] == actor)
    stage("ce.actor-ready", 1)
    (directory / "actor.ndjson").write_text(account)
    (directory / "existing.tsv").write_text(f"{actor}\towner\n")
    project = api("/projects", "POST", {"name": "tag-history", "visibility": "private",
                                        "initialize_with_readme": True, "auto_devops_enabled": False}, 201)
    return capture_project(directory, private, cid, env, project, "root", token, actor, with_junit=with_junit)


def capture_project(directory, private, cid, env, project, username, token, actor, files_to_commit=(), *,
                    with_junit=False):
    """Create one tagged build in a controlled private project using only the coordinator protocol."""
    from ci_deployments import wait_for
    from ci_job_protocol import upload_archive
    from ci_migration_drain import WIRE, smoke, snapshot, wire
    from runner_execution import claim_job

    base = private["FORGE_TEST_CE_URL"]
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and re.fullmatch("[a-f0-9]{64}", cid))
    require(project["visibility"] == "private")

    def api(*args, **kwargs):
        return wire(base, token, *args, **kwargs)

    def provision(*args, **kwargs):
        return wire(base, private["QA_TOKEN"], *args, **kwargs)

    scope = f"/projects/{project['id']}"
    stage("ce.project-ready", 1)
    old = api(scope + "/repository/branches", "POST", {"branch": TAG, "ref": project["default_branch"]}, 201)
    label = "private-" + secrets.token_hex(8)
    config = f"""workflow:
  rules:
    - if: '$CI_COMMIT_TAG'
proof:
  tags: [{label}]
  script: ['exit 1']
  artifacts:
    paths: [proof.txt]
"""
    if with_junit:
        config += "    reports:\n      junit: junit.xml\n"
        config += ce_ci_inventory.BRIDGE
        files_to_commit = [*files_to_commit, dict(action="create", file_path="inventory-child.yml",
                                                   content="child:\n  script: ['exit 1']\n")]
    commit = api(scope + "/repository/commits", "POST", {"branch": project["default_branch"],
                 "commit_message": "Synthetic tag configuration",
                 "actions": [{"action": "create", "file_path": ".gitlab-ci.yml", "content": config},
                             *files_to_commit]}, 201)["id"]
    require(old["commit"]["id"] != commit)
    api(scope + "/repository/tags", "POST", {"tag_name": TAG, "ref": commit}, 201)
    stage("ce.ref-created", 1)
    pipeline, = wait_for(lambda: api(scope + "/pipelines?ref=" + TAG + "&sha=" + commit), "tag pipeline")
    stage("ce.pipeline-found", 1)
    path = scope + f"/pipelines/{pipeline['id']}"
    job, = wait_for(lambda: api(path + "/jobs"), "pending job")
    require(type(job["id"]) is int and job["id"] > 0)
    stage("ce.job-found", 1)
    runner = provision("/user/runners", "POST", {"runner_type": "project_type", "project_id": project["id"],
                                                "tag_list": [label], "run_untagged": False}, 201)
    try:
        stage("ce.runner-created", 1)
        # Only the coordinator protocol runs. Never execute the returned script.
        claimed = claim_job(base, runner["token"], "s_" + secrets.token_hex(6),
                            retry_conflict=True, upload_multiple_artifacts=with_junit)
        require(matches_id(claimed["id"], job["id"]) and claimed["git_info"]["sha"] == commit)
        stage("ce.job-claimed", 1)
        endpoint = f"/api/v4/jobs/{job['id']}"
        headers = {"JOB-TOKEN": claimed["token"], "Content-Range": f"0-{len(TRACE)-1}", "Content-Type": "text/plain"}
        with WIRE.open(Request(base + endpoint + "/trace", data=TRACE, headers=headers, method="PATCH"), timeout=30) as reply:
            require(reply.status == 202)
        stage("ce.trace-uploaded", 1)
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("proof.txt", PROOF)
        upload_windows = {}
        expiry = "&expire_in=3%20days" if with_junit else ""
        if with_junit:
            sent = datetime.now(timezone.utc)
        require(upload_archive(base, job["id"], claimed["token"], stream.getvalue(),
                               "?artifact_type=archive&artifact_format=zip" + expiry) == 201)
        if with_junit:
            upload_windows[1] = (sent, datetime.now(timezone.utc))
        stage("ce.zip-uploaded", 1)
        if with_junit:
            sent = datetime.now(timezone.utc)
            require(upload_archive(base, job["id"], claimed["token"], JUNIT,
                                   "?artifact_type=junit&artifact_format=gzip&expire_in=4%20days", junit=True) == 201)
            upload_windows[4] = (sent, datetime.now(timezone.utc))
            stage("ce.junit-uploaded", 1)
        code, _ = smoke.api(base, endpoint, None, "PUT", {"token": claimed["token"], "state": "success"})
        require(code in (200, 202))
        stage("ce.completion-accepted", 1)
        wait_for(lambda: api(path)["status"] == "success", "successful tag pipeline")
        stage("ce.tag", 1)
        link = scope + f"/jobs/{job['id']}"
        archive_path = link + "/artifacts"
        data = api(archive_path, raw=True)
        require(data == stream.getvalue())
        trace = api(link + "/trace", raw=True)
        junit = None
        if with_junit:
            junit = api(link + JUNIT_PATH, raw=True)
            check_private_reads(base, private["QA_PEER_TOKEN"], private["QA_PEER_USERNAME"], path, link)
        else:
            require(smoke.api(base, "/api/v4" + archive_path)[0] in (401, 403, 404))
        locks = run("docker", "exec", "-i", cid, "gitlab-rails", "runner", "-", timeout=240,
                    data=(ROOT / "scripts/export-ci-artifact-locks.rb").read_bytes())
        files = directory / "files"
        files.mkdir()
        (files / "artifact-locks.json").write_text(json.dumps(json.loads(locks)))
        source = snapshot(cid, project["id"], "")
        if with_junit:
            # Capture before deleting artifacts. A concurrent trace archival
            # that changes the inventory must invalidate this checkpoint.
            inventory = run("docker", "exec", "-i", cid, "gitlab-psql", "-XqAt", "-d", "gitlabhq_production",
                            "-v", f"project_id={project['id']}", data=(ROOT / "scripts/export-ci-inventory.sql").read_bytes())
            (directory / "inventory.json").write_text(inventory)
        exported, = source["jobs"]
        require(source["id"] == pipeline["id"] and source["user_id"] == actor
                and exported.get("tag_list") == [label] and type(runner["id"]) is int and runner["id"] > 0
                and matches_id(exported.get("runner_id"), runner["id"]))
        archive_id = stage_files(source, files, project["id"], commit, job["id"], data, trace,
                                 junit=junit, upload_windows=upload_windows)
        if with_junit:
            source_trace = check_source_jobs(api, source)
            capture_variables(directory, api, source)
        (directory / "ci.ndjson").write_text(json.dumps(source) + "\n")
        repository = directory / "mirror.git"
        remote = base + "/" + project["path_with_namespace"] + ".git"
        smoke.git(env, "-c", "http.followRedirects=false", "clone", "--bare", remote, repository,
                  credentials=smoke.auth(username, token))
        for kind, expected in (("heads", old["commit"]["id"]), ("tags", commit)):
            sha = smoke.git(env, "rev-parse", f"refs/{kind}/{TAG}^{{commit}}", cwd=repository).stdout
            require(sha.decode().strip() == expected)
        smoke.git(env, "bundle", "create", directory / "project.bundle", "--all", cwd=repository)
        if with_junit:
            ce_ci_inventory.capture(directory, api, cid, source, capture_variables)
            # Delete only after the isolated checkpoint and its files have been captured.
            api(archive_path, method="DELETE", expected=204)
            check_deleted(api, link)
            check_source_jobs(api, source, deleted=True, trace=source_trace)
            check_private_reads(base, private["QA_PEER_TOKEN"], private["QA_PEER_USERNAME"], path, link)
            stage("ce.artifact-deletion", 1)
        return source, archive_id, data
    finally:
        provision(f"/runners/{runner['id']}", "DELETE", expected=204)


def target(directory, env, source, archive_id, archive, *, full_project=False):
    from ci_migration_drain import smoke, wire

    def cli(*args, check=True):
        return smoke.run(BINARY, *args, env=env, check=check)

    def state():
        query = ("SELECT (SELECT count(*) FROM ci_pipelines), (SELECT count(*) FROM ci_jobs), "
                 "(SELECT count(*) FROM ci_job_artifacts), (SELECT count(*) FROM gitlab_ci_pipeline_imports), "
                 "(SELECT count(*) FROM pipeline_webhook_deliveries), "
                 "(SELECT ROW(last_value, is_called) FROM ci_pipelines_id_seq), "
                 "(SELECT ROW(last_value, is_called) FROM ci_jobs_id_seq)")
        return smoke.run("psql", env["DATABASE_URL"], "-XqAt", "-v", "ON_ERROR_STOP=1",
                         "-c", query, env=env).stdout

    def check_work(imported):
        # This isolated tag has no schedule. Check both queues and durable effects
        # while the server is stopped, since a worker could already have sent an event.
        expected = {
            "ci_pipelines": imported, "ci_jobs": imported, "ci_pipeline_schedules": 0, "push_events": 0,
            "ci_pipeline_variables": 0, "gitlab_ci_pipeline_imports": imported,
            "pipeline_webhook_deliveries": 0, "system_webhook_deliveries": 0, "integration_deliveries": 0,
            "project_webhook_events": 0, "system_webhook_events": 0, "integration_hook_logs": 0, "delivery_effects": 0,
        }
        sql = "SELECT " + ", ".join(f"(SELECT count(*) FROM {table})" for table in expected)
        actual = smoke.run("psql", env["DATABASE_URL"], "-XqAt", "-v", "ON_ERROR_STOP=1",
                           "-c", sql, env=env).stdout.strip()
        require(actual == "|".join(map(str, expected.values())).encode())
        if imported:
            # GET also returns [] if the snapshot was never attached.
            rows = smoke.run("psql", env["DATABASE_URL"], "-XqAt", "-v", "ON_ERROR_STOP=1", "-c",
                             "SELECT source_project,source_partition,source_id,pipeline_id,"
                             "encrypted_variable_snapshot IS NOT NULL FROM gitlab_ci_pipeline_imports",
                             env=env).stdout
            require(rows.strip() == f"{project}|{source['partition_id']}|{source['id']}|{source['id']}|t".encode())

    project = str(source["project_id"])
    job, = source["jobs"]
    scope = "/projects/" + project
    route = scope + f"/pipelines/{source['id']}"
    link = scope + f"/jobs/{job['id']}"

    files = directory / "files"
    counts = preflight_counts(job, json.loads((files / "artifact-locks.json").read_text()))
    counts["variable_snapshots"] = 1

    def inspect_reports(base, owner, outsider, *, deleted=False):
        require(wire(base, owner, route + "/variables") == [])
        detail, summary = route + "/test_report", route + "/test_report_summary"
        check_reports(wire(base, owner, detail), wire(base, owner, summary), job, deleted=deleted)
        check_private_reads(base, outsider, "outsider", route, link, detail, summary)

    def inspect_jobs(base, owner, *, deleted=False):
        pipeline = None if deleted else wire(base, owner, route)
        listed, = wire(base, owner, route + "/jobs")
        for saved in (listed, wire(base, owner, link)):
            require(saved.get("tag_list") == job["tag_list"])
            # CE runner IDs are local to the source instance and must never select a new runner here.
            require(all(key in saved and saved[key] is None for key in ("runner", "runner_manager")))
            if deleted:
                require(matches_id(saved["id"], job["id"]) and "artifacts_file" not in saved)
            else:
                check_history(source, pipeline, saved)
            # The trace download can survive a missing or stale job inventory.
            files = saved.get("artifacts")
            require(isinstance(files, list) and all(isinstance(file, dict) for file in files))
            trace, = (file for file in files if file.get("file_type") == "trace")
            require(trace.get("filename") == "job.log" and trace.get("file_format") == "raw"
                    and type(trace.get("size")) is int and trace["size"] == len(TRACE))
            if deleted:
                require(len(files) == 1)
                continue
            # Compare by type. CE can also export an index and an archived trace.
            require(len(files) == 3)
            for kind, name, fmt, data in ((1, "archive", "zip", archive), (4, "junit", "gzip", JUNIT)):
                original, = (file for file in job["artifacts"] if file["type"] == kind)
                item, = (file for file in files if file.get("file_type") == name)
                require(item.get("file_format") == fmt)
                rows = (item, saved.get("artifacts_file")) if kind == 1 else (item,)
                for row in rows:
                    require(isinstance(row, dict) and row.get("filename") == original["filename"]
                            and type(row.get("size")) is int and row["size"] == len(data))

    def inspect_deleted(base, owner, outsider):
        check_deleted(lambda path, **kw: wire(base, owner, path, **kw), link)
        inspect_jobs(base, owner, deleted=True)
        inspect_reports(base, owner, outsider, deleted=True)

    def inspect(root, owner, outsider):
        check_work(1)
        with smoke.application(root, env) as base:
            inspect_jobs(base, owner)
            rows = smoke.run("psql", env["DATABASE_URL"], "-XqAt", "-v", "ON_ERROR_STOP=1", "-c",
                             "SELECT json_agg(json_build_array(a.job_id,a.file_type,a.expires_at,"
                             "p.keep_latest_artifact,forge_ci_artifacts_released(p.id))) "
                             "FROM ci_job_artifacts a JOIN ci_jobs j ON a.job_id=j.id "
                             "JOIN ci_pipelines p ON j.pipeline_id=p.id",
                             env=env).stdout
            check_expiry(job, json.loads(rows), "locked_artifacts" in counts)
            for suffix, payload in (("/artifacts", archive), (JUNIT_PATH, JUNIT), ("/trace", TRACE)):
                require(wire(base, owner, link + suffix, raw=True) == payload)
            inspect_reports(base, owner, outsider)
            for path in (route + "/retry", link + "/retry", link + "/play"):
                code, response = smoke.api(base, "/api/v4" + path, "Bearer " + owner, "POST")
                require(code == 403 and b"Imported CI history cannot be executed" in response)
        check_work(1)

    name = ["--owner", "owner", "--name", "history"]
    backup = directory / "backup"
    for phase in ("converted", "restored"):
        root = directory / phase
        root.mkdir()
        repos = root / "repos"
        history = ["import-ci-history", *name, "--source-project", project, "--source-instance", "ce-ci",
                   "--source", directory / "ci.ndjson", "--files", files, "--repos", repos, "--preserve-source-ids",
                   "--variables-snapshot", directory / "variables.json",
                   "--project-inventory", directory / "inventory.json"]
        with smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            if phase == "converted":
                owner = cli("create-user", "owner").stdout.decode().strip()
                outsider = cli("create-user", "outsider").stdout.decode().strip()
                cli("import-accounts", "--source-instance", "ce-ci", "--source", directory / "actor.ndjson",
                    "--existing", directory / "existing.tsv")
                repo = ["import-repository", *name, "--preserve-source-instance", "ce-ci",
                        "--preserve-source-project-id", project, "--source", directory / "project.bundle", "--repos", repos]
                plan = json.loads(cli(*repo, "--dry-run").stdout)
                cli(*repo, "--expect-snapshot", plan["snapshot_sha256"])
                check_work(0)
                before = state() if full_project else None
                failed = cli(*history, "--preflight", check=False)
                missing, = (f for f in job["artifacts"] if f["type"] == 1)
                require(missing["id"] == archive_id)
                check_preflight(json.loads(failed.stdout), failed.returncode, missing, counts)
                if full_project:
                    require(state() == before)
                check_work(0)
                (files / f"{archive_id}.bin").write_bytes(archive)
                check_preflight(json.loads(cli(*history, "--preflight").stdout), 0, None, counts)
                check_work(0)
                stage("gitcrab.preflight", 2)
                if full_project:
                    require(state() == before)
                    counts["project"] = ce_ci_inventory.preview(directory, history, cli, state, counts)
                    check_work(0)
                    stage("gitcrab.project-preflight", 3)
                receipt(source, json.loads(cli(*history).stdout), "imported")
            else:
                cli("restore", "--source", backup, "--repos", repos)
            # An idempotent replay must never mask missing data on a fresh restore.
            inspect(root, owner, outsider)
            stage("gitcrab." + phase + ".before-replay", 1)
            receipt(source, json.loads(cli(*history).stdout), "matched")
            inspect(root, owner, outsider)
            if phase == "converted":
                cli("backup", "--repos", repos, "--destination", backup)
            else:
                with smoke.application(root, env) as base:
                    wire(base, owner, link + "/artifacts", method="DELETE", expected=204)
                    inspect_deleted(base, owner, outsider)
                check_work(1)
                receipt(source, json.loads(cli(*history).stdout), "matched")
                check_work(1)
                with smoke.application(root, env) as base:
                    inspect_deleted(base, owner, outsider)
                check_work(1)
                stage("gitcrab.artifact-deletion", 1)
            stage("gitcrab." + phase, 1)
    return counts


def exercise():
    os.chdir(ROOT)
    revision = run("git", "rev-parse", "HEAD").strip()
    require(__debug__ and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and Path(os.environ["GITHUB_WORKSPACE"]).resolve() == ROOT
            and os.environ.get("GITHUB_SHA") == revision and re.fullmatch("[a-f0-9]{40}", revision)
            and not run("git", "status", "--porcelain"))
    baseline()
    binary = digest()
    sys.path.insert(0, str(ROOT / "tests/compat"))
    with tempfile.TemporaryDirectory(prefix="ci-tag-", dir="/tmp") as work:
        env = {"HOME": work, "TMPDIR": work, "PATH": os.environ["PATH"], "FORGE_BIN": str(BINARY),
               "NO_PROXY": "*", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8"}
        with disposable(peer=True, project_runner=True, with_container=True) as (private, cid):
            source, archive_id, archive = capture(Path(work), private, cid, env, with_junit=True)
        counts = target(Path(work), env, source, archive_id, archive, full_project=True)
    require(digest() == binary and run("git", "rev-parse", "HEAD").strip() == revision
            and not run("git", "status", "--porcelain"))
    print(json.dumps({"ce": VERSION[0], "revision": VERSION[1], "candidate": revision, "binary_sha256": binary,
                      "tag_pipelines": 1, "jobs": 1, "archives": 1, "junit": 1, "traces": 1, "replays": 3,
                      "variable_snapshots": counts["variable_snapshots"],
                      "metadata_skipped": counts.get("skipped_metadata", 0),
                      "archived_traces": counts.get("archived_traces", 0),
                      "unarchived_traces": counts.get("unarchived_traces", 0),
                      "locked_artifacts": counts.get("locked_artifacts", 0),
                      "unlocked_artifacts": counts.get("unlocked_artifacts", 0),
                      "full_project": counts["project"], "additional_jobs": 0, "deliveries": 0}))


if __name__ == "__main__":
    try:
        exercise()
    except Exception:
        sys.exit("Isolated CI history import failed. Missing evidence or unverified cleanup blocks completion.")
