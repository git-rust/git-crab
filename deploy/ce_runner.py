"""Push an identical synthetic commit to pinned CE and the converted repository."""
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
from select import select
import subprocess
import sys
import tempfile
import time
from zipfile import ZipFile

from ce_import import ROOT, BINARY, digest, stage
from ce_lab import VERSION, disposable, require, run
from ce_package_import import api, request
import ce_ci_history as history
import runner_gate as gate
import runner_receiver

TAG = gate.TAG
STATUSES = {"producer": "success", "consumer": "success", "untagged": "canceled"}
CASE = "run_migration::stores::push::one_push_after_import_survives_restart_without_delivery_or_job_replay"
CONFIG = {"include": [{"local": "/jobs.yml"}], "workflow": {"rules": [{"if": '$CI_PIPELINE_SOURCE == "push"'}]},
          "stages": ["build", "test", "stop"]}
JOBS = {
    "producer": {"stage": "build", "tags": [TAG], "script": gate.SCRIPTS["producer"],
                 "artifacts": {"paths": ["proof.txt"]}},
    "consumer": {"stage": "test", "tags": [TAG], "script": gate.SCRIPTS["consumer"],
                 "needs": [{"job": "producer", "artifacts": True}]},
    "untagged": {"stage": "stop", "script": ["exit 1"]},
    "scheduled": {"stage": "stop", "rules": [{"if": '$CI_PIPELINE_SOURCE == "schedule"'}], "script": ["exit 1"]},
}


def proof(archive, sha):
    with ZipFile(BytesIO(archive)) as files:
        require(files.namelist() == ["proof.txt"] and files.getinfo("proof.txt").file_size == len(sha) + 1
                and files.read("proof.txt") == (sha + "\n").encode())
    return sha256(archive).hexdigest()


def baseline():
    output = run("cargo", "test", "--offline", "--locked", "--package", "forge-server", "--test", "server",
                 "--", "--ignored", "--exact", CASE, timeout=600)
    summaries = re.findall(r"^test result: .*", output, re.M)
    require(len(summaries) == 1 and summaries[0].startswith(
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; "))
    stage("gitcrab.coordinator", 1)


@dataclass
class Hook:
    origin: str
    token: str = field(repr=False)
    deliveries: int = 0
    observed: tuple[int, str] | None = field(default=None, repr=False)

    def observe(self, base, owner, project, hook_id, before, sha):
        from ci_migration_drain import wait_for

        # CE persists the event asynchronously. Read the unfiltered journal
        # so a failed attempt cannot disappear behind a successful response.
        require(type(hook_id) is int and hook_id > 0)
        path = f"/api/v4/projects/{project}/hooks/{hook_id}/events"
        rows = wait_for(lambda: api(base, owner, path), "push event", timeout=30)
        require(isinstance(rows, list) and len(rows) == 1)
        event = rows[0]
        require(type(event["id"]) is int and event["id"] > 0 and event["response_status"] == "200"
                and event["url"] == self.origin + "/hooks" and event["trigger"] == "push_hooks"
                and runner_receiver.matching_push(event["request_data"], project, before, sha)
                and isinstance(event["request_headers"], dict))
        key = runner_receiver.delivery_digest(event["request_headers"])
        require(key is not None and self.observed in (None, (event["id"], key)))
        self.observed = (event["id"], key)
        return event["id"]

    def finish(self, response):
        results = json.loads(response)
        require(self.observed is not None and results == [self.observed[1]])
        self.deliveries = len(results)


@contextmanager
def receiver(project, before, sha, identity, ce=None):
    token = secrets.token_hex(24)
    if ce:
        require(re.fullmatch("[a-f0-9]{64}", ce))
        cid = run("docker", "create", "-i", "--network=container:" + ce, "--read-only", "--cap-drop=ALL",
                  "--security-opt=no-new-privileges", "--user=10001:10001", "--log-driver=none",
                  "--entrypoint=python3", identity, "-I", "-B", "-u", "/runner_receiver.py").strip()
        require(re.fullmatch("[a-f0-9]{64}", cid))
        command = ["docker", "start", "-ai", cid]
    else:
        command = [sys.executable, "-I", "-B", "-u", str(ROOT / "deploy/runner_receiver.py")]
    try:
        with subprocess.Popen(command, env=None if ce else {"PATH": os.environ["PATH"]},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                child.stdin.write(json.dumps([project, before, sha, token]).encode() + b"\n")
                child.stdin.flush()
                require(select([child.stdout], [], [], 30)[0])
                port = int(child.stdout.readline(10))
                require(0 < port < 65536)
                hook = Hook(f"http://127.0.0.1:{port}", token)
                yield hook
                response, _ = child.communicate(input=b"stop\n", timeout=15)
                require(child.returncode == 0)
                hook.finish(response)
            finally:
                if child.poll() is None:
                    child.kill()
    finally:
        if ce:
            run("docker", "rm", "-f", cid)


def seed(directory, env, base, token, source):
    from run import smoke

    scope = f"/api/v4/projects/{source['project_id']}"
    project = api(base, token, scope, "PUT", {"shared_runners_enabled": False})
    require(project["path_with_namespace"] == gate.PROJECT and project["visibility"] == "private"
            and project["default_branch"] == "main" and project["shared_runners_enabled"] is False
            and api(base, token, scope + "/runners") == [])
    work = directory / "proof"
    smoke.git(env, "-c", "http.followRedirects=false", "clone", "--no-checkout", base + gate.REPO, work,
              credentials=smoke.auth("root", token))

    def git(*args):
        return smoke.git(env, *args, cwd=work).stdout.decode().strip()

    require(git("rev-parse", "HEAD") == source["sha"]
            and git("ls-tree", "-r", "--name-only", "HEAD").splitlines() == [".gitlab-ci.yml", "README.md"])
    git("checkout", "main")
    for name, value in ((".gitlab-ci.yml", CONFIG), ("jobs.yml", JOBS)):
        (work / name).write_text(json.dumps(value))
    git("add", ".gitlab-ci.yml", "jobs.yml")
    git("-c", "user.name=Runner lab", "-c", "user.email=lab@example.invalid", "commit", "-m", "Runner lab")
    require(git("ls-tree", "-r", "--name-only", "HEAD").splitlines() == [".gitlab-ci.yml", "README.md", "jobs.yml"])
    return git("rev-parse", "HEAD")


def register(base, owner, project, tag=TAG):
    runner = api(base, owner, "/api/v4/user/runners", "POST", {
        "runner_type": "project_type", "project_id": project, "access_level": "ref_protected",
        "tag_list": [tag], "run_untagged": False}, 201)
    route = check_registration(base, owner, f"/api/v4/projects/{project}", runner, tag)
    return route, runner


def check_registration(base, owner, scope, runner, tag):
    require(type(runner["id"]) is int and runner["id"] > 0)
    route = f"/api/v4/runners/{runner['id']}"
    details = api(base, owner, route)
    require(type(details["id"]) is int and details["id"] == runner["id"] and details["paused"] is False
            and details["runner_type"] == "project_type" and details["access_level"] == "ref_protected"
            and details["run_untagged"] is False and details["tag_list"] == [tag])
    listed = api(base, owner, scope + "/runners")
    require(isinstance(listed, list) and all(type(row["id"]) is int for row in listed)
            and sum(row["id"] == runner["id"] for row in listed) == 1)
    return route


def coordinator(base, path, body):
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and path in (gate.ASSIGN, gate.VERIFY))
    client = HTTPConnection("127.0.0.1", int(base.rsplit(":", 1)[1]), timeout=75)
    try:
        client.request("POST", path, json.dumps(body).encode(), {"Content-Type": "application/json"})
        response = client.getresponse()
        return response.status, response.read(1024 * 1024)
    finally:
        client.close()


def verify_credential(base, runner, expected=200):
    body = {"token": runner["token"], "system_id": "s_abcdef123456"}
    status, data = coordinator(base, gate.VERIFY, body)
    require(status == expected)
    if status == 200:
        identity = json.loads(data)["id"]
        require(type(identity) is int and identity == runner["id"])


def idle(base, runner, *, ce_owner=None):
    body = {"token": runner["token"], "system_id": "s_abcdef123456",
            "info": {"name": "gitlab-runner", "version": "19.6.0", "executor": "shell",
                     "platform": "linux", "architecture": "amd64"}}

    def check():
        status = coordinator(base, gate.ASSIGN, body)[0]
        if status == 409 and ce_owner:
            return False
        require(status == 204)
        return True

    if not check():
        from ci_migration_drain import wait_for

        # CE can report a queue conflict without assigning a job. A paused
        # runner also gets 204, so recheck its state after the successful poll.
        wait_for(check, "idle CE runner", timeout=30)
        details = api(base, ce_owner, f"/api/v4/runners/{runner['id']}")
        require(details["id"] == runner["id"] and details["paused"] is False
                and details["job_execution_status"] == "idle")


def queued(rows):
    if not rows or not any(job["name"] == "producer" and job["status"] == "pending" for job in rows):
        return None
    jobs = {job["name"]: job["id"] for job in rows}
    require(len(rows) == len(set(jobs.values())) == len(STATUSES) and set(jobs) == set(STATUSES)
            and all(type(value) is int and value > 0 for value in jobs.values()))
    for job in rows:
        expected = JOBS[job["name"]]
        require(job["stage"] == expected["stage"] and job["tag_list"] == expected.get("tags", [])
                and job["status"] == ("pending" if job["name"] == "producer" else "created"))
    return jobs


def evidence(base, owner, peer, state, *, converted):
    scope, sha, pipeline, jobs, runner, old, mask, archive, traces, other = state
    # Historical job metadata alone cannot prove the replacement still has
    # the same access after import replay and restart.
    verify_credential(base, old, 403)
    check_registration(base, owner, scope, runner, TAG)
    unrelated = api(base, owner, f"/api/v4/projects/{other}/runners")
    require(isinstance(unrelated, list)
            and all(type(row["id"]) is int and row["id"] != runner["id"] for row in unrelated))
    require(api(base, owner, scope + "/repository/branches/main")["protected"] is True)
    row, = api(base, owner, scope + "/pipelines?sha=" + sha)
    require(row["id"] == pipeline and row["source"] == "push" and row["sha"] == sha
            and row["ref"] == "main" and row["status"] == "canceled")
    path = scope + f"/pipelines/{pipeline}/jobs?include_retried=true"
    rows = api(base, owner, path)
    statuses = {job["name"]: job["status"] for job in rows}
    require(len(rows) == len(STATUSES) and statuses == STATUSES and set(jobs) == set(STATUSES))

    def check_job(row, name):
        # Producer and consumer share a commit and Runner, but are different jobs.
        require(row["name"] == name and row["id"] == jobs[name] and row["status"] == STATUSES[name]
                and f"/api/v4/projects/{row['pipeline']['project_id']}" == scope
                and row["pipeline"]["id"] == pipeline and row["pipeline"]["sha"] == sha
                and row["stage"] == JOBS[name]["stage"] and row["tag_list"] == JOBS[name].get("tags", []))
        if name == "untagged":
            require(row["runner"] is None and row["runner_manager"] is None and row["started_at"] is None)

    for row in rows:
        check_job(row, row["name"])
    # A missing or expired credential cannot establish a non-member's access.
    status, profile = request(base, peer, "/api/v4/user")
    require(status == 200 and json.loads(profile)["username"] == ("reader" if converted else "rollbackpeer"))
    require(request(base, peer, path)[0] == 404)
    canceled = scope + f"/jobs/{jobs['untagged']}"
    check_job(api(base, owner, canceled), "untagged")
    require(request(base, peer, canceled)[0] == 404)
    if not converted:
        stage("ce.canceled-readback", 1)
    result = {"pipeline_id": pipeline, "job_ids": jobs, "statuses": statuses}
    for job, marker in (("producer", "produced-"), ("consumer", "consumed-")):
        path = scope + f"/jobs/{jobs[job]}"
        detail = api(base, owner, path)
        check_job(detail, job)
        manager = detail["runner_manager"]
        require(detail["commit"]["id"] == sha and detail["runner"]["id"] == runner["id"]
                and manager["version"] == "19.6.0" and manager["system_id"])
        status, trace = request(base, owner, path + "/trace")
        require(status == 200 and trace.count((marker + sha).encode()) == 1
                and sha256(trace).hexdigest() == traces[job]
                and not any(value.encode() in trace for value in (mask, runner["token"], owner, peer)))
        require(request(base, peer, path + "/trace")[0] == 404)
        result[job] = traces[job]
        if job == "producer":
            require(b"test-value=[MASKED]" in trace)
            status, data = request(base, owner, path + "/artifacts")
            require(status == 200 and data == archive and request(base, peer, path + "/artifacts")[0] == 404)
            result["artifact"] = proof(data, sha)
        if not converted:
            stage("ce." + job + "-readback", 1)
    # A successful verification updates the manager heartbeat. Read the
    # original job and manager records before contacting the coordinator.
    verify_credential(base, runner)
    return result


def hook_validation(data):
    # Match only complete CE 19.6.2 errors. Keep duplicate keys visible.
    try:
        fields = json.loads(data, object_pairs_hook=tuple)
    except (ValueError, RecursionError):
        return None
    for message, label in (
        ("Invalid url given", "url"),
        ("Invalid branch filter given", "branch_filter"),
        ("Project can't be blank", "project"),
        ("Custom headers validation failed: must be a valid json schema", "custom_headers"),
    ):
        if fields == (("error", message),):
            return label
    return None


def subscribe(base, owner, project, hook, *, include_history, existing=None):
    """Observe job and pipeline events during imports. The one live push gets only a push subscription."""
    require(type(project) is int and project > 0)
    path = f"/api/v4/projects/{project}/hooks"
    settings = {"push_events": True, "pipeline_events": include_history, "job_events": include_history}
    url = hook.origin + "/hooks"

    def check(row):
        require(isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0 and row.get("url") == url
                and type(row.get("project_id")) is int and row["project_id"] == project
                and row.get("token_present") is True
                and all(row.get(key) is expected for key, expected in settings.items()))
        return row["id"]

    if existing is None:
        payload = json.dumps(settings | {"url": url, "token": hook.token}).encode()
        status, data = request(base, owner, path, "POST", payload)
        # Never retry creation or log an error body that can contain the receiver URL or token.
        event = {"stage": "hook.create", "status": status}
        if status == 422 and (label := hook_validation(data)):
            event["validation"] = label
        print(json.dumps(event), flush=True)
        require(status == 201)
        existing = check(json.loads(data))
    else:
        require(check(api(base, owner, path + f"/{existing}", "PUT", settings)) == existing)
    # Acknowledging a write alone does not confirm what the next push will use.
    require(check(api(base, owner, path + f"/{existing}")) == existing)
    return existing


def push(directory, env, base, owner, peer, identity, project, sha, phase):
    from ci_migration_drain import smoke, wait_for

    scope = f"/api/v4/projects/{project}"
    project_row = api(base, owner, scope)
    require(project_row["path_with_namespace"] == gate.PROJECT and project_row["visibility"] == "private")
    branch = scope + "/repository/branches/main"
    if not api(base, owner, branch)["protected"]:
        api(base, owner, scope + "/protected_branches", "POST",
            {"name": "main", "push_access_level": 40, "merge_access_level": 40}, 201)
    require(api(base, owner, branch)["protected"] is True)
    mask = secrets.token_hex(16)
    api(base, owner, scope + "/variables", "POST",
        {"key": "LAB_MASK", "value": mask, "masked": True, "raw": True, "protected": True}, 201)
    old_route, old = register(base, owner, project)
    verify_credential(base, old)
    ce_owner = owner if phase == "ce" else None
    idle(base, old, ce_owner=ce_owner)
    require(api(base, owner, old_route, "PUT", {"paused": True})["paused"] is True)
    smoke.git(env, "-c", "http.followRedirects=false", "push", base + gate.REPO, "HEAD:refs/heads/main",
              cwd=directory / "proof", credentials=smoke.auth("root", owner))
    listing = scope + "/pipelines?sha=" + sha
    pipeline, = wait_for(lambda: api(base, owner, listing), "pending pipeline")
    require(type(pipeline["id"]) is int and pipeline["id"] > 0)
    jobs_path = scope + f"/pipelines/{pipeline['id']}/jobs?include_retried=true"
    jobs = wait_for(lambda: queued(api(base, owner, jobs_path)), "pending producer and dependent jobs")
    stage(phase + ".jobs", len(jobs))
    idle(base, old)
    api(base, owner, old_route, "DELETE", expected=204)
    verify_credential(base, old, 403)
    other = api(base, owner, "/api/v4/projects", "POST", {"name": "unrelated", "visibility": "private"}, 201)
    unrelated, wrong = register(base, owner, other["id"])
    idle(base, wrong, ce_owner=ce_owner)
    api(base, owner, unrelated, "DELETE", expected=204)
    mismatch, wrong_tag = register(base, owner, project, tag="other-tag")
    idle(base, wrong_tag, ce_owner=ce_owner)
    api(base, owner, mismatch, "DELETE", expected=204)
    route, runner = register(base, owner, project)
    require(runner["id"] != old["id"])
    stage(phase + ".drained", 1)
    try:
        traces = {}
        recovered = False
        for name in ("producer", "consumer"):
            policy = gate.Policy(base, sha, project, pipeline["id"], jobs, name, mask)
            gate.execute(identity, runner["token"], policy)
            traces[name] = policy.trace.proof()
            if name == "producer":
                recovered = policy.trace.dropped and policy.trace.recovered
                require(recovered)
                stage(phase + ".trace-recovered", 1)
            stage(phase + "." + name, 1)
        require(policy.artifact)
        pending = scope + f"/jobs/{jobs['untagged']}"
        wait_for(lambda: api(base, owner, pending)["status"] == "pending", "untagged job")
        idle(base, runner, ce_owner=ce_owner)
        api(base, owner, pending + "/cancel", "POST", expected=201)
        wait_for(lambda: api(base, owner, pending)["status"] == "canceled", "canceled job")
        wait_for(lambda: api(base, owner, scope + f"/pipelines/{pipeline['id']}")["status"] == "canceled",
                 "canceled pipeline")
        stage(phase + ".canceled", 1)
        state = scope, sha, pipeline["id"], jobs, runner, old, mask, policy.artifact, traces, other["id"]
        return state, evidence(base, owner, peer, state, converted=phase == "converted"), route, recovered
    except Exception:
        api(base, owner, route, "DELETE", expected=204)
        raise


def archive_evidence(base, owner, peer, source, archive, *, converted, live=None):
    """An old tag job must remain the only history alongside the known live jobs."""
    job, = source["jobs"]
    scope = f"/api/v4/projects/{source['project_id']}"
    route, link = scope + f"/pipelines/{source['id']}", scope + f"/jobs/{job['id']}"
    pipelines, jobs = [source["id"]], [job["id"]]
    if live:
        pipelines.append(live["pipeline_id"])
        jobs.extend(live["job_ids"].values())
    for path, ids in (("/pipelines", pipelines), ("/jobs", jobs)):
        rows = api(base, owner, scope + path)
        require(len(rows) == len(ids) == len(set(ids)) and {row["id"] for row in rows} == set(ids))
    saved = api(base, owner, route)
    saved_job, = api(base, owner, route + "/jobs?include_retried=true")
    require(saved_job["id"] == job["id"] and saved_job["status"] == saved["status"] == "success"
            and saved["id"] == source["id"] and saved["ref"] == history.TAG and saved["sha"] == source["sha"])
    # A direct download can still work after the archive disappears from the job listing.
    original, = (file for file in job["artifacts"] if file["type"] == 1)
    files = saved_job.get("artifacts")
    require(isinstance(files, list) and all(isinstance(file, dict) for file in files))
    listed, = (file for file in files if file.get("file_type") == "archive")
    require(listed.get("file_format") == "zip" and listed.get("filename") == original["filename"]
            and type(listed.get("size")) is int and listed["size"] == len(archive))
    if converted:
        history.check_history(source, saved, saved_job)
        for url in (route, link):
            status, body = request(base, owner, url + "/retry", "POST")
            require(status == 403 and b"Imported CI history cannot be executed" in body)
    result = {"pipeline_id": saved["id"], "job_id": saved_job["id"]}
    for kind, expected in (("trace", history.TRACE), ("artifacts", archive)):
        path = link + "/" + kind
        status, data = request(base, owner, path)
        require(status == 200 and data == expected and request(base, peer, path)[0] == 404)
        result[kind] = sha256(data).hexdigest()
    return result


def inventory(env, *, hook_id=None):
    # This database has one imported project and one unrelated empty runner scope.
    # Inspect the queues while the server is stopped, before changing subscriptions.
    # Equal counts can hide a replaced push or webhook delivery. Keep their IDs
    # private and bind the persisted event to the pipeline's actual push receipt.
    sql = """SELECT json_build_object(
        'imported', (SELECT count(*) FROM ci_pipelines WHERE imported_history),
        'live', (SELECT count(*) FROM ci_pipelines WHERE NOT imported_history),
        'jobs', (SELECT count(*) FROM ci_jobs),
        'pushes', (SELECT count(*) FROM push_events),
        'events', (SELECT count(*) FROM project_webhook_events) + (SELECT count(*) FROM system_webhook_events),
        'accepted', (SELECT count(*) FROM project_webhook_events
            WHERE response_status='200' AND request_data->>'object_kind'='push'
              AND request_data->>'after'=(SELECT sha FROM ci_pipelines WHERE NOT imported_history)),
        'records', (SELECT json_build_array(p.id,h.id,e.id)
            FROM push_events p JOIN ci_pipelines c ON c.push_receipt=p.receipt AND c.project_id=p.project_id
            JOIN project_webhooks h ON h.project_id=p.project_id
            JOIN project_webhook_events e ON e.hook_id=h.id
            WHERE NOT c.imported_history AND p.branch='main' AND c.branch=p.branch
              AND p.old_oid=c.before_sha AND p.new_oid=c.sha
              AND e.request_data->>'before'=p.old_oid AND e.request_data->>'after'=p.new_oid
              AND e.request_data->>'ref'='refs/heads/main'),
        'queued', (SELECT count(*) FROM pipeline_webhook_deliveries) +
                  (SELECT count(*) FROM system_webhook_deliveries) +
                  (SELECT count(*) FROM integration_deliveries)
    )"""
    totals = json.loads(run("psql", env["DATABASE_URL"], "-XqAt", "-v", "ON_ERROR_STOP=1", "-c", sql, env=env))
    records = totals.pop("records")
    count = int(hook_id is not None)
    require(totals == {"imported": 1, "live": count, "jobs": 1 + count * len(STATUSES),
                       "pushes": count, "events": count, "accepted": count, "queued": 0}
            and all(type(value) is int for value in totals.values()))
    if hook_id is None:
        require(records is None)
    else:
        require(type(hook_id) is int and isinstance(records, list) and len(records) == 3 and records[1] == hook_id
                and all(type(value) is int and value > 0 for value in records))
    return totals, records


def converted(directory, env, identity, source, archive, sha, archived, ce_runners):
    from run import smoke

    project = source["project_id"]
    root = directory / "converted"
    root.mkdir()

    def cli(*args):
        return smoke.run(BINARY, *args, env=env).stdout

    with smoke.cluster(root, env) as dsn, receiver(project, source["sha"], sha, identity) as hook:
        env.update(DATABASE_URL=dsn, FORGE_WEBHOOK_LOCAL_ORIGINS=hook.origin)
        owner, peer = [cli("create-user", name).decode().strip() for name in ("root", "reader")]
        mapping = directory / "runner.tsv"
        mapping.write_text(f"{source['user_id']}\troot\n")
        cli("import-accounts", "--source-instance", "ce-runner", "--source", directory / "actor.ndjson",
            "--existing", mapping)
        target = ["--owner", "root", "--name", "tag-history", "--repos", root / "repos"]
        repo = ["import-repository", *target, "--source", directory / "project.bundle",
                "--preserve-source-instance", "ce-runner", "--preserve-source-project-id", str(project)]
        plan = json.loads(cli(*repo, "--dry-run"))
        cli(*repo, "--expect-snapshot", plan["snapshot_sha256"])
        command = ["import-ci-history", *target, "--source-project", str(project), "--source-instance", "ce-runner",
                   "--source", directory / "ci.ndjson", "--files", directory / "files", "--preserve-source-ids"]
        with smoke.application(root, env, binary=BINARY) as base:
            hook_id = subscribe(base, owner, project, hook, include_history=True)
        history.receipt(source, json.loads(cli(*command)), "imported")
        inventory(env)
        stage("converted.history", 1)
        with smoke.application(root, env, binary=BINARY) as base:
            for runner in ce_runners:
                verify_credential(base, runner, 403)
            require(archive_evidence(base, owner, peer, source, archive, converted=True) == archived)
            subscribe(base, owner, project, hook, include_history=False, existing=hook_id)
            state, before, route, recovered = push(directory, env, base, owner, peer, identity, project, sha, "converted")
            event_id = hook.observe(base, owner, project, hook_id, source["sha"], sha)
            subscribe(base, owner, project, hook, include_history=True, existing=hook_id)
            require(archive_evidence(base, owner, peer, source, archive, converted=True, live=before) == archived)
        snapshot = inventory(env, hook_id=hook_id)
        require(snapshot[1][2] == event_id)
        history.receipt(source, json.loads(cli(*command)), "matched")
        require(inventory(env, hook_id=hook_id) == snapshot)
        stage("converted.history-replay", 1)
        with smoke.application(root, env, binary=BINARY) as base:
            for runner in ce_runners:
                verify_credential(base, runner, 403)
            require(evidence(base, owner, peer, state, converted=True) == before)
            require(archive_evidence(base, owner, peer, source, archive, converted=True, live=before) == archived)
            idle(base, state[4])
            api(base, owner, route, "DELETE", expected=204)
            hook.observe(base, owner, project, hook_id, source["sha"], sha)
            stage("restarted.verified-jobs", len(state[3]))
        require(inventory(env, hook_id=hook_id) == snapshot)
    return before | {"deliveries": hook.deliveries, "trace_recovered": recovered}, snapshot[0]


def live_totals(ce, target):
    phases = [ce, target]
    for phase in phases:
        require(type(phase["pipeline_id"]) is int and phase["pipeline_id"] > 0
                and phase["deliveries"] == 1 and phase["trace_recovered"] is True and phase["statuses"] == STATUSES
                and set(phase["job_ids"]) == set(STATUSES) and len(set(phase["job_ids"].values())) == len(STATUSES))
    return {"pushes": len(phases), "pipelines": len(phases),
            "executed_jobs": sum(status == "success" for phase in phases for status in phase["statuses"].values()),
            "canceled_untagged": sum(phase["statuses"]["untagged"] == "canceled" for phase in phases),
            "deliveries": sum(phase["deliveries"] for phase in phases),
            "trace_acknowledgments_lost_and_recovered": sum(phase["trace_recovered"] for phase in phases)}


def exercise():
    os.chdir(ROOT)
    revision = run("git", "rev-parse", "HEAD").strip()
    require(__debug__ and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.environ.get("LAB_ENVIRONMENT") == "github-hosted"
            and Path(os.environ["GITHUB_WORKSPACE"]).resolve() == ROOT
            and os.environ.get("GITHUB_SHA") == revision and re.fullmatch("[a-f0-9]{40}", revision)
            and not run("git", "status", "--porcelain"))
    baseline()
    history.baseline()
    binary = digest()
    os.umask(0o077)
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    sys.path.insert(0, str(ROOT / "tests/compat"))
    with tempfile.TemporaryDirectory(prefix="runner-", dir="/tmp") as work, \
            tempfile.TemporaryDirectory(prefix="docker-config-", dir="/tmp") as configuration:
        os.environ["DOCKER_CONFIG"] = configuration
        with gate.image() as identity:
            ce, target, sha, archived, totals = paired(Path(work), identity)
    require(digest() == binary and run("git", "rev-parse", "HEAD").strip() == revision
            and not run("git", "status", "--porcelain"))
    print(json.dumps({"ce": VERSION[0], "revision": VERSION[1], "candidate": revision, "binary_sha256": binary,
                      "runner": "19.6.0", "runner_sha256": gate.SHA256, "executor": "shell", "fixture_sha": sha,
                      "ce_digests": ce, "converted_digests": target, "restarted_digests_matched": True,
                      "archived_tag": archived, "converted_inventory_after_restart": totals,
                      **live_totals(ce, target),
                      "interrupted_trace": "producer upload retried by Runner on CE and converted target"}))


def allow_receiver(cid, origin):
    # This CE instance is destroyed after the push. Only the ephemeral
    # receiver port should be reachable by its local delivery worker.
    require(re.fullmatch("[a-f0-9]{64}", cid))
    match = re.fullmatch(r"http://(127[.]0[.]0[.]1:([1-9][0-9]{0,4}))", origin)
    require(match and int(match[2]) <= 65535)
    result = run("docker", "exec", "-i", "-e", "LAB_RECEIVER=" + match[1], cid,
                 "gitlab-rails", "runner", "-", timeout=240, data=b"""
abort unless Gitlab::VERSION == '19.6.2' && !Gitlab.ee?
settings = ApplicationSetting.current
settings.with_lock do
  abort if settings.allow_local_requests_from_web_hooks_and_services
  settings.update!(outbound_local_requests_whitelist: [ENV.fetch('LAB_RECEIVER')])
end
Gitlab::CurrentSettings.expire_current_application_settings
abort unless settings.reload.outbound_local_requests_whitelist == [ENV.fetch('LAB_RECEIVER')]
abort if settings.allow_local_requests_from_web_hooks_and_services
puts "LAB_CACHE_SECONDS=#{Gitlab.config.gitlab['application_settings_cache_seconds'] || 60}"
""")
    # CE 19.6.2 uses a process-local ApplicationSetting cache. Expiring it in
    # rails runner cannot invalidate the copies in Puma and Sidekiq.
    intervals = re.findall(r"^LAB_CACHE_SECONDS=(.*)$", result, re.M)
    require(len(intervals) == 1 and re.fullmatch(r"[1-9][0-9]{0,2}", intervals[0]))
    seconds = int(intervals[0])
    require(seconds <= 120)
    time.sleep(seconds + 1)


def paired(directory, identity):
    stage("image.pinned", 1)
    work = str(directory)
    env = {"HOME": work, "TMPDIR": work, "PATH": os.environ["PATH"], "FORGE_BIN": str(BINARY),
           "NO_PROXY": "*", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8"}
    with disposable(peer=True, project_runner=True, with_container=True) as (private, cid):
        base, owner = private["FORGE_TEST_CE_URL"], private["QA_TOKEN"]
        peer = private["QA_PEER_TOKEN"]
        source, archive_id, archive = history.capture(directory, private, cid, env)
        (directory / "files" / f"{archive_id}.bin").write_bytes(archive)
        stage("ce.history-captured", 1)
        project = source["project_id"]
        archived = archive_evidence(base, owner, peer, source, archive, converted=False)
        stage("ce.archive-verified", 1)
        sha = seed(directory, env, base, owner, source)
        stage("ce.commit-prepared", 1)
        with receiver(project, source["sha"], sha, identity, cid) as hook:
            stage("ce.receiver-listening", 1)
            allow_receiver(cid, hook.origin)
            stage("ce.receiver-allowed", 1)
            hook_id = subscribe(base, owner, project, hook, include_history=False)
            stage("ce.push-subscribed", 1)
            state, ce, route, recovered = push(directory, env, base, owner, peer, identity, project, sha, "ce")
            stage("ce.live-verified", 1)
            # Check the worker that ran both jobs as well as the drained registration.
            worker, drained = state[4:6]
            require(archive_evidence(base, owner, peer, source, archive, converted=False, live=ce) == archived)
            stage("ce.archive-rechecked", 1)
            api(base, owner, route, "DELETE", expected=204)
            verify_credential(base, worker, 403)
            stage("ce.worker-retired", 1)
            hook.observe(base, owner, project, hook_id, source["sha"], sha)
            stage("ce.journal-verified", 1)
        stage("ce.receiver-verified", 1)
    ce.update(deliveries=hook.deliveries, trace_recovered=recovered)
    stage("ce.delivery", ce["deliveries"])
    target, totals = converted(directory, env, identity, source, archive, sha, archived, (worker, drained))
    stage("converted.delivery", target["deliveries"])
    return ce, target, sha, archived, totals


if __name__ == "__main__":
    try:
        exercise()
    except Exception:
        sys.exit("Isolated Runner rehearsal failed. Missing evidence or unverified cleanup blocks completion.")
