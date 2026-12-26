"""Rehearse one synthetic tag pipeline without executing any runner script."""
from datetime import datetime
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

from ce_import import ROOT, BINARY, digest, stage
from ce_lab import VERSION, disposable, require, run

TAG = "history-proof"
TRACE = b"synthetic completed tag job\n"
PROOF = b"archive proof for a private tag\n"


def stage_files(source, folder, project, commit, job_id, archive, trace):
    require(source["project_id"] == project and source["id"] > 0 and source["iid"] > 0
            and source["tag"] is True and source["sha"] == commit and source["ref"] == TAG
            and source["status"] == "success" and trace == TRACE)
    job, = source["jobs"]
    require(job["id"] == job_id and job["tag"] is True and job["ref"] == TAG
            and job["status"] == "success" and "unarchived_trace" not in job)
    artifacts = {file["type"]: file for file in job["artifacts"]}
    require(len(artifacts) == len(job["artifacts"]) and 1 in artifacts and set(artifacts) <= {1, 2, 3})
    for kind, file in artifacts.items():
        require(type(file["id"]) is int and file["id"] > 0 and file["store"] == 1)
        if kind == 2:
            continue  # The importer reports skipped CE index metadata separately.
        data = archive if kind == 1 else trace
        require(file["size"] == len(data) and file["sha256"] == sha256(data).hexdigest())
        if kind == 3:
            (folder / f"{file['id']}.bin").write_bytes(data)
    if 3 not in artifacts:
        job["unarchived_trace"] = {"project_id": project, "partition_id": source["partition_id"],
                                   "pipeline_id": source["id"], "job_id": job_id, "size": len(trace),
                                   "sha256": sha256(trace).hexdigest()}
        (folder / f"{job_id}.log").write_bytes(trace)
    # Keep the archive out of this directory for the missing-file preflight.
    return artifacts[1]["id"]


def check_preflight(result, code, missing, files):
    require(result["passed"] is (missing is None) and (code == 0) == result["passed"])
    counts = result["counts"]
    require(counts.get("jobs") == counts.get("pipelines") == 1 and counts.get("artifacts") == files)
    if missing is None:
        require(result["blockers"] == {} and result["examples"] == [])
    else:
        require(result["blockers"] == {"missing_artifact": 1})
        example, = result["examples"]
        require(example["reason"] == "missing_artifact" and example["source_id"] == missing)


def receipt(source, result, action):
    row, = result["pipelines"]
    job, = source["jobs"]
    require(row["action"] == action and row["source_id"] == row["target_id"] == source["id"]
            and row["jobs"] == {str(job["id"]): job["id"]} and result["skipped_junit"] == 0
            and result["skipped_metadata"] == sum(f["type"] == 2 for f in job["artifacts"]))


def check_history(source, pipeline, saved_job):
    """Compare the restored REST records to the CE snapshot, including nullable timestamps."""
    def instant(value):
        if value is None:
            return None
        require(isinstance(value, str))
        date = datetime.fromisoformat(value)
        require(date.tzinfo is not None)
        return date

    job, = source["jobs"]
    require(pipeline["tag"] is True and saved_job["tag"] is True)
    for key in ("project_id", "id", "iid", "sha", "ref", "status"):
        require(source[key] == pipeline[key] == saved_job["pipeline"][key])
    for key in ("id", "status", "name", "stage", "ref"):
        require(saved_job[key] == job[key])
    for key in ("created_at", "updated_at", "started_at", "finished_at"):
        require(instant(source[key]) == instant(pipeline[key]))
    for key in ("created_at", "started_at", "finished_at", "artifacts_expire_at"):
        require(instant(job[key]) == instant(saved_job[key]))


def baseline():
    case = "ci_history_import::preserves_imported_ci_history_and_artifact_permissions"
    output = run("cargo", "test", "--offline", "--locked", "--test", "server", "--", "--ignored",
                 "--exact", case, timeout=600)
    summaries = re.findall(r"^test result: .*", output, re.M)
    require(len(summaries) == 1 and summaries[0].startswith(
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; "))
    stage("gitcrab.local", 1)


def capture(directory, private, cid, env):
    from ci_deployments import wait_for
    from ci_job_protocol import upload_archive
    from ci_migration_drain import WIRE, smoke, snapshot, wire
    from runner_execution import claim_job

    base, token = private["FORGE_TEST_CE_URL"], private["QA_TOKEN"]
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and re.fullmatch("[a-f0-9]{64}", cid))

    def api(*args, **kwargs):
        return wire(base, token, *args, **kwargs)

    actor = api("/user")["id"]
    account = run("docker", "exec", "-i", cid, "gitlab-psql", "-XqAt", "-d", "gitlabhq_production",
                  "-v", "username=root", data=(ROOT / "scripts/export-accounts.sql").read_bytes())
    require(json.loads(account)["id"] == actor)
    (directory / "actor.ndjson").write_text(account)
    (directory / "existing.tsv").write_text(f"{actor}\towner\n")
    project = api("/projects", "POST", {"name": "tag-history", "visibility": "private",
                                        "initialize_with_readme": True, "auto_devops_enabled": False}, 201)
    require(project["visibility"] == "private")
    scope = f"/projects/{project['id']}"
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
    commit = api(scope + "/repository/commits", "POST", {"branch": project["default_branch"],
                 "commit_message": "Synthetic tag configuration",
                 "actions": [{"action": "create", "file_path": ".gitlab-ci.yml", "content": config}]}, 201)["id"]
    require(old["commit"]["id"] != commit)
    api(scope + "/repository/tags", "POST", {"tag_name": TAG, "ref": commit}, 201)
    pipeline, = wait_for(lambda: api(scope + "/pipelines?ref=" + TAG + "&sha=" + commit), "tag pipeline")
    path = scope + f"/pipelines/{pipeline['id']}"
    job, = wait_for(lambda: api(path + "/jobs"), "pending job")
    runner = api("/user/runners", "POST", {"runner_type": "project_type", "project_id": project["id"],
                                          "tag_list": [label], "run_untagged": False}, 201)
    try:
        # Only the coordinator protocol runs. Never execute the returned script.
        claimed = claim_job(base, runner["token"], "s_" + secrets.token_hex(6))
        require(claimed["id"] == job["id"] and claimed["git_info"]["sha"] == commit)
        endpoint = f"/api/v4/jobs/{job['id']}"
        headers = {"JOB-TOKEN": claimed["token"], "Content-Range": f"0-{len(TRACE)-1}", "Content-Type": "text/plain"}
        with WIRE.open(Request(base + endpoint + "/trace", data=TRACE, headers=headers, method="PATCH"), timeout=30) as reply:
            require(reply.status == 202)
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("proof.txt", PROOF)
        require(upload_archive(base, job["id"], claimed["token"], stream.getvalue(),
                               "?artifact_type=archive&artifact_format=zip") == 201)
        code, _ = smoke.api(base, endpoint, None, "PUT", {"token": claimed["token"], "state": "success"})
        require(code in (200, 202))
        wait_for(lambda: api(path)["status"] == "success", "successful tag pipeline")
        stage("ce.tag", 1)
        archive_path = scope + f"/jobs/{job['id']}/artifacts"
        data = api(archive_path, raw=True)
        require(data == stream.getvalue() and smoke.api(base, "/api/v4" + archive_path)[0] in (401, 403, 404))
        trace = api(scope + f"/jobs/{job['id']}/trace", raw=True)
        locks = run("docker", "exec", "-i", cid, "gitlab-rails", "runner", "-", timeout=240,
                    data=(ROOT / "scripts/export-ci-artifact-locks.rb").read_bytes())
        files = directory / "files"
        files.mkdir()
        (files / "artifact-locks.json").write_text(json.dumps(json.loads(locks)))
        source = snapshot(cid, project["id"], "")
        require(source["id"] == pipeline["id"] and source["user_id"] == actor)
        archive_id = stage_files(source, files, project["id"], commit, job["id"], data, trace)
        (directory / "ci.ndjson").write_text(json.dumps(source) + "\n")
        repository = directory / "mirror.git"
        remote = base + "/" + project["path_with_namespace"] + ".git"
        smoke.git(env, "-c", "http.followRedirects=false", "clone", "--bare", remote, repository,
                  credentials=smoke.auth("root", token))
        for kind, expected in (("heads", old["commit"]["id"]), ("tags", commit)):
            sha = smoke.git(env, "rev-parse", f"refs/{kind}/{TAG}^{{commit}}", cwd=repository).stdout
            require(sha.decode().strip() == expected)
        smoke.git(env, "bundle", "create", directory / "project.bundle", "--all", cwd=repository)
        return source, archive_id, data
    finally:
        api(f"/runners/{runner['id']}", "DELETE", expected=204)


def target(directory, env, source, archive_id, archive):
    from ci_migration_drain import smoke, wire

    def cli(*args, check=True):
        return smoke.run(BINARY, *args, env=env, check=check)

    def totals():
        sql = "SELECT " + ", ".join(f"(SELECT count(*) FROM {table})" for table in
                                    ("ci_pipelines", "ci_jobs", "pipeline_webhook_deliveries", "integration_deliveries"))
        return smoke.run("psql", env["DATABASE_URL"], "-XqAt", "-v", "ON_ERROR_STOP=1",
                         "-c", sql, env=env).stdout.strip()

    project = str(source["project_id"])
    job, = source["jobs"]
    scope = "/projects/" + project
    route = scope + f"/pipelines/{source['id']}"
    link = scope + f"/jobs/{job['id']}"

    def inspect(root, owner, outsider):
        require(totals() == b"1|1|0|0")
        with smoke.application(root, env) as base:
            saved = wire(base, owner, route)
            saved_job, = wire(base, owner, route + "/jobs")
            check_history(source, saved, saved_job)
            for suffix, payload in (("/artifacts", archive), ("/trace", TRACE)):
                require(wire(base, owner, link + suffix, raw=True) == payload)
            for path in (route, link, link + "/artifacts", link + "/trace"):
                require(smoke.api(base, "/api/v4" + path, "Bearer " + outsider)[0] == 404)
            for path in (route + "/retry", link + "/retry", link + "/play"):
                code, response = smoke.api(base, "/api/v4" + path, "Bearer " + owner, "POST")
                require(code == 403 and b"Imported CI history cannot be executed" in response)
        require(totals() == b"1|1|0|0")

    name = ["--owner", "owner", "--name", "history"]
    files = directory / "files"
    backup = directory / "backup"
    for phase in ("converted", "restored"):
        root = directory / phase
        root.mkdir()
        repos = root / "repos"
        history = ["import-ci-history", *name, "--source-project", project, "--source-instance", "ce-ci",
                   "--source", directory / "ci.ndjson", "--files", files, "--repos", repos, "--preserve-source-ids"]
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
                failed = cli(*history, "--preflight", check=False)
                check_preflight(json.loads(failed.stdout), failed.returncode, archive_id, len(job["artifacts"]))
                require(totals() == b"0|0|0|0")
                (files / f"{archive_id}.bin").write_bytes(archive)
                check_preflight(json.loads(cli(*history, "--preflight").stdout), 0, None, len(job["artifacts"]))
                require(totals() == b"0|0|0|0")
                stage("gitcrab.preflight", 2)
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
            stage("gitcrab." + phase, 1)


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
        with disposable(project_runner=True, with_container=True) as (private, cid):
            source, archive_id, archive = capture(Path(work), private, cid, env)
        target(Path(work), env, source, archive_id, archive)
    require(digest() == binary and run("git", "rev-parse", "HEAD").strip() == revision
            and not run("git", "status", "--porcelain"))
    print(json.dumps({"ce": VERSION[0], "revision": VERSION[1], "candidate": revision, "binary_sha256": binary,
                      "tag_pipelines": 1, "jobs": 1, "archives": 1, "traces": 1, "replays": 2,
                      "metadata_skipped": sum(f["type"] == 2 for f in source["jobs"][0]["artifacts"]),
                      "additional_jobs": 0, "deliveries": 0}))


if __name__ == "__main__":
    try:
        exercise()
    except Exception:
        sys.exit("Isolated CI history import failed. Missing evidence or unverified cleanup blocks completion.")
