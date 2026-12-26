"""Push an identical synthetic commit to pinned CE and the converted repository."""
from contextlib import contextmanager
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
from zipfile import ZipFile

from ce_import import ROOT, BINARY, digest, stage
from ce_lab import VERSION, disposable, require, run
from ce_package_import import api, request
import runner_gate as gate

TAG = gate.TAG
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
    output = run("cargo", "test", "--offline", "--locked", "--test", "server", "--", "--ignored",
                 "--exact", CASE, timeout=600)
    summaries = re.findall(r"^test result: .*", output, re.M)
    require(len(summaries) == 1 and summaries[0].startswith(
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; "))
    stage("gitcrab.coordinator", 1)


@contextmanager
def receiver(project, sha, identity, ce=None):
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
                child.stdin.write(json.dumps([project, sha, token]).encode() + b"\n")
                child.stdin.flush()
                require(select([child.stdout], [], [], 30)[0])
                port = int(child.stdout.readline(10))
                require(0 < port < 65536)
                yield f"http://127.0.0.1:{port}", token
                response, _ = child.communicate(input=b"stop\n", timeout=15)
                require(child.returncode == 0 and json.loads(response) == [True])
            finally:
                if child.poll() is None:
                    child.kill()
    finally:
        if ce:
            run("docker", "rm", "-f", cid)


def seed(directory, env, base, token):
    from run import smoke

    project = api(base, token, "/api/v4/projects", "POST", {"name": "proof", "visibility": "private",
                  "initialize_with_readme": True, "auto_devops_enabled": False, "default_branch": "main",
                  "shared_runners_enabled": False}, 201)
    require(project["path_with_namespace"] == gate.PROJECT and project["visibility"] == "private"
            and project["default_branch"] == "main" and type(project["id"]) is int and project["id"] > 0)
    work = directory / "proof"
    smoke.git(env, "-c", "http.followRedirects=false", "clone", "--no-checkout", base + gate.REPO, work,
              credentials=smoke.auth("root", token))

    def git(*args):
        return smoke.git(env, *args, cwd=work).stdout.decode().strip()

    require(git("ls-tree", "-r", "--name-only", "HEAD") == "README.md")
    git("checkout", "main")
    git("bundle", "create", directory / "seed.bundle", "refs/heads/main", "HEAD")
    for name, value in ((".gitlab-ci.yml", CONFIG), ("jobs.yml", JOBS)):
        (work / name).write_text(json.dumps(value))
    git("add", ".gitlab-ci.yml", "jobs.yml")
    git("-c", "user.name=Runner lab", "-c", "user.email=lab@example.invalid", "commit", "-m", "Runner lab")
    require(git("ls-tree", "-r", "--name-only", "HEAD").splitlines() == [".gitlab-ci.yml", "README.md", "jobs.yml"])
    return project["id"], git("rev-parse", "HEAD")


def register(base, owner, project, tag=TAG):
    runner = api(base, owner, "/api/v4/user/runners", "POST", {
        "runner_type": "project_type", "project_id": project, "access_level": "ref_protected",
        "tag_list": [tag], "run_untagged": False}, 201)
    route = f"/api/v4/runners/{runner['id']}"
    details = api(base, owner, route)
    require(details["runner_type"] == "project_type" and details["access_level"] == "ref_protected"
            and details["run_untagged"] is False and details["tag_list"] == [tag])
    listed = api(base, owner, f"/api/v4/projects/{project}/runners")
    require(sum(row["id"] == runner["id"] for row in listed) == 1)
    return route, runner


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
    require(status == expected and (status != 200 or json.loads(data)["id"] == runner["id"]))


def idle(base, runner):
    body = {"token": runner["token"], "system_id": "s_abcdef123456",
            "info": {"name": "gitlab-runner", "version": "19.6.0", "executor": "shell",
                     "platform": "linux", "architecture": "amd64"}}
    require(coordinator(base, gate.ASSIGN, body)[0] == 204)


def queued(rows):
    if not rows or not any(job["name"] == "producer" and job["status"] == "pending" for job in rows):
        return None
    jobs = {job["name"]: job["id"] for job in rows}
    require(len(rows) == len(set(jobs.values())) == 3 and set(jobs) == {"producer", "consumer", "untagged"})
    for job in rows:
        expected = JOBS[job["name"]]
        require(job["stage"] == expected["stage"] and job["tag_list"] == expected.get("tags", [])
                and job["status"] == ("pending" if job["name"] == "producer" else "created"))
    return jobs


def evidence(base, owner, peer, state):
    scope, sha, pipeline, jobs, runner, old, mask, archive, traces = state
    verify_credential(base, old, 403)
    row, = api(base, owner, scope + "/pipelines?sha=" + sha)
    require(row["id"] == pipeline and row["source"] == "push" and row["sha"] == sha
            and row["ref"] == "main" and row["status"] == "canceled")
    path = scope + f"/pipelines/{pipeline}/jobs?include_retried=true"
    rows = api(base, owner, path)
    require(len(rows) == 3 and {job["name"]: job["id"] for job in rows} == jobs
            and {job["name"]: job["status"] for job in rows}
            == {"producer": "success", "consumer": "success", "untagged": "canceled"})
    require(request(base, peer, path)[0] == 404)
    result = {"pipeline_id": pipeline, "job_ids": jobs}
    for job, marker in (("producer", "produced-"), ("consumer", "consumed-")):
        path = scope + f"/jobs/{jobs[job]}"
        detail = api(base, owner, path)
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
    return result


def push(directory, env, base, owner, peer, identity, project, sha, hook, phase):
    from ci_migration_drain import smoke, wait_for

    scope = f"/api/v4/projects/{project}"
    project_row = api(base, owner, scope)
    require(project_row["path_with_namespace"] == gate.PROJECT and project_row["visibility"] == "private")
    branch = scope + "/repository/branches/main"
    if not api(base, owner, branch)["protected"]:
        api(base, owner, scope + "/protected_branches", "POST",
            {"name": "main", "push_access_level": 40, "merge_access_level": 40}, 201)
    require(api(base, owner, branch)["protected"])
    mask = secrets.token_hex(16)
    api(base, owner, scope + "/variables", "POST",
        {"key": "LAB_MASK", "value": mask, "masked": True, "raw": True, "protected": True}, 201)
    origin, token = hook
    api(base, owner, scope + "/hooks", "POST", {"url": origin + "/hooks", "token": token, "push_events": True}, 201)
    old_route, old = register(base, owner, project)
    verify_credential(base, old)
    idle(base, old)
    require(api(base, owner, old_route, "PUT", {"paused": True})["paused"] is True)
    smoke.git(env, "-c", "http.followRedirects=false", "push", base + gate.REPO, "HEAD:refs/heads/main",
              cwd=directory / "proof", credentials=smoke.auth("root", owner))
    listing = scope + "/pipelines?sha=" + sha
    pipeline, = wait_for(lambda: api(base, owner, listing), "pending pipeline")
    jobs_path = scope + f"/pipelines/{pipeline['id']}/jobs?include_retried=true"
    jobs = wait_for(lambda: queued(api(base, owner, jobs_path)), "pending producer and dependent jobs")
    stage(phase + ".jobs", len(jobs))
    idle(base, old)
    api(base, owner, old_route, "DELETE", expected=204)
    verify_credential(base, old, 403)
    other = api(base, owner, "/api/v4/projects", "POST", {"name": "unrelated", "visibility": "private"}, 201)
    unrelated, wrong = register(base, owner, other["id"])
    idle(base, wrong)
    api(base, owner, unrelated, "DELETE", expected=204)
    mismatch, wrong_tag = register(base, owner, project, tag="other-tag")
    idle(base, wrong_tag)
    api(base, owner, mismatch, "DELETE", expected=204)
    route, runner = register(base, owner, project)
    require(runner["id"] != old["id"])
    stage(phase + ".drained", 1)
    try:
        traces = {}
        for name in ("producer", "consumer"):
            policy = gate.Policy(base, sha, project, pipeline["id"], jobs, name, mask)
            gate.execute(identity, runner["token"], policy)
            traces[name] = policy.trace.proof()
            if name == "producer":
                stage(phase + ".trace-recovered", 1)
            stage(phase + "." + name, 1)
        require(policy.artifact)
        pending = scope + f"/jobs/{jobs['untagged']}"
        wait_for(lambda: api(base, owner, pending)["status"] == "pending", "untagged job")
        idle(base, runner)
        api(base, owner, pending + "/cancel", "POST", expected=201)
        wait_for(lambda: api(base, owner, pending)["status"] == "canceled", "canceled job")
        wait_for(lambda: api(base, owner, scope + f"/pipelines/{pipeline['id']}")["status"] == "canceled",
                 "canceled pipeline")
        state = scope, sha, pipeline["id"], jobs, runner, old, mask, policy.artifact, traces
        return state, evidence(base, owner, peer, state), route
    except Exception:
        api(base, owner, route, "DELETE", expected=204)
        raise


def converted(directory, env, identity, project, sha):
    from run import smoke

    root = directory / "converted"
    root.mkdir()

    def cli(*args):
        return smoke.run(BINARY, *args, env=env).stdout

    with smoke.cluster(root, env) as dsn, receiver(project, sha, identity) as hook:
        env.update(DATABASE_URL=dsn, FORGE_WEBHOOK_LOCAL_ORIGINS=hook[0])
        owner, peer = [cli("create-user", name).decode().strip() for name in ("root", "reader")]
        repo = ["import-repository", "--owner", "root", "--name", "proof", "--source", directory / "seed.bundle",
                "--preserve-source-instance", "ce-runner", "--preserve-source-project-id", str(project),
                "--repos", root / "repos"]
        plan = json.loads(cli(*repo, "--dry-run"))
        cli(*repo, "--expect-snapshot", plan["snapshot_sha256"])
        with smoke.application(root, env, binary=BINARY) as base:
            state, before, route = push(directory, env, base, owner, peer, identity, project, sha, hook, "converted")
        with smoke.application(root, env, binary=BINARY) as base:
            require(evidence(base, owner, peer, state) == before)
            idle(base, state[4])
            api(base, owner, route, "DELETE", expected=204)
            stage("restarted.verified-jobs", len(state[3]))
        return before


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
    binary = digest()
    os.umask(0o077)
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    sys.path.insert(0, str(ROOT / "tests/compat"))
    with tempfile.TemporaryDirectory(prefix="runner-", dir="/tmp") as work, \
            tempfile.TemporaryDirectory(prefix="docker-config-", dir="/tmp") as configuration:
        os.environ["DOCKER_CONFIG"] = configuration
        with gate.image() as identity:
            ce, target, sha = paired(Path(work), identity)
    require(digest() == binary and run("git", "rev-parse", "HEAD").strip() == revision
            and not run("git", "status", "--porcelain"))
    print(json.dumps({"ce": VERSION[0], "revision": VERSION[1], "candidate": revision, "binary_sha256": binary,
                      "runner": "19.6.0", "runner_sha256": gate.SHA256, "executor": "shell", "fixture_sha": sha,
                      "ce_digests": ce, "converted_digests": target, "restarted_digests_matched": True,
                      "pushes": 2, "pipelines": 2, "executed_jobs": 4, "canceled_untagged": 2,
                      "deliveries": 2, "trace_acknowledgments_lost_and_recovered": 2,
                      "interrupted_trace": "producer upload retried by Runner on CE and converted target"}))


def allow_receiver(cid, origin):
    # This CE instance is destroyed after the push. Only the ephemeral
    # receiver port should be reachable by its local delivery worker.
    require(re.fullmatch("[a-f0-9]{64}", cid))
    match = re.fullmatch(r"http://(127[.]0[.]0[.]1:([1-9][0-9]{0,4}))", origin)
    require(match and int(match[2]) <= 65535)
    run("docker", "exec", "-i", "-e", "LAB_RECEIVER=" + match[1], cid,
        "gitlab-rails", "runner", "-", timeout=240, data=b"""
abort unless Gitlab::VERSION == '19.6.2' && !Gitlab.ee?
settings = ApplicationSetting.current
settings.with_lock do
  abort if settings.allow_local_requests_from_web_hooks_and_services
  settings.update!(outbound_local_requests_whitelist: [ENV.fetch('LAB_RECEIVER')])
end
Gitlab::CurrentSettings.expire_current_application_settings
""")


def paired(directory, identity):
    stage("image.pinned", 1)
    work = str(directory)
    env = {"HOME": work, "TMPDIR": work, "PATH": os.environ["PATH"], "FORGE_BIN": str(BINARY),
           "NO_PROXY": "*", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8"}
    with disposable(peer=True, project_runner=True, with_container=True) as (private, cid):
        base, owner = private["FORGE_TEST_CE_URL"], private["QA_TOKEN"]
        project, sha = seed(directory, env, base, owner)
        with receiver(project, sha, identity, cid) as hook:
            allow_receiver(cid, hook[0])
            _, ce, route = push(directory, env, base, owner, private["QA_PEER_TOKEN"], identity,
                                project, sha, hook, "ce")
            api(base, owner, route, "DELETE", expected=204)
    stage("ce.delivery", 1)
    target = converted(directory, env, identity, project, sha)
    stage("converted.delivery", 1)
    return ce, target, sha


if __name__ == "__main__":
    try:
        exercise()
    except Exception:
        sys.exit("Isolated Runner rehearsal failed. Missing evidence or unverified cleanup blocks completion.")
