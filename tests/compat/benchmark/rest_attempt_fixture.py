"""Manual push jobs and read-only controls for private T02 retry histories."""

import time

import ledger
import pipelines_contract as ci
import rest_client as client
import runner_data as runner

GROUP = "t02-attempts"
PATH = GROUP + "/sample"
BRANCH = "review/attempts"
CONFIG = "gate:\n  stage: test\n  tags: [inert]\n  script: ':'\n  when: manual\n  allow_failure: false\n"
SHAS = {
    "base": "a9b027cc3f41eeee8ddb0b13983b820c29c8a228",
    "owner": "a862c9102ba4916416015a1032a66b49fb70a761",
    "maintainer": "e748b9a979afbeede1a07e3794890ba05df3a2f6",
    "developer": "a5cdd73f2aa5b1176e2bb250b585617423e6b1c9",
}
JOB_FIELDS = ("id status stage name ref tag coverage allow_failure created_at started_at finished_at erased_at "
              "duration queued_duration user commit pipeline web_url project artifacts runner runner_manager "
              "artifacts_expire_at archived tag_list").split()


def commit(root, git, key):
    env = git._environment(root)
    if key == "base":
        root.mkdir()
        git._local(root, env, "init", "--object-format=sha1", "--template=", "-b", "main")
    else:
        if key == "owner":
            git._local(root, env, "checkout", "-b", BRANCH)
        (root / ".gitlab-ci.yml").write_text(CONFIG)
    (root / "revision").write_text(key + "\n")
    git._local(root, env, "add", "--", ".")
    git._local(root, env, "commit", "-m", key)
    sha = git._local(root, env, "rev-parse", "HEAD").decode().strip()
    ledger.require(sha == SHAS[key], "wrong attempt revision")
    return sha


def get(origin, owner, path):
    code, fields, raw = client.resource_exchange(origin, owner, "GET", path, None)
    ledger.require(code == 200 and fields["content-type"].split(";")[0] == "application/json"
                   and "location" not in fields, "missing attempt control")
    return ledger.decode(raw)


def seed(_api, origin, owner, pid, handles, source, git, remote):
    root = source.parent / "attempt-git"
    handles.update(pipelines={}, refs={}, jobs={}, snapshots={})
    for key in SHAS:
        sha = commit(root, git, key)
        branch = "refs/heads/" + ("main" if key == "base" else BRANCH)
        remote(origin, owner, root, "push", git._remote(origin.base, PATH), sha + ":" + branch)
        handles["refs"][branch] = sha
        if key == "base":
            continue
        for attempt in range(21):
            jobs = get(origin, owner, runner.target("jobs", pid))
            rows = [job for job in jobs if job["commit"]["id"] == sha]
            if rows or attempt == 20:
                break
            time.sleep(0.25)
        job, = rows
        pipeline, jid = job["pipeline"]["id"], job["id"]
        ledger.require(job["status"] == "manual" and ci.positive(pipeline) and ci.positive(jid)
                       and pipeline > max(handles["pipelines"].values(), default=0)
                       and jid > max(handles["jobs"].values(), default=0), "wrong initial pipeline")
        handles["pipelines"][key] = pipeline
        handles["jobs"][key] = jid


def job_shape(job):
    if not isinstance(job, dict) or set(job) != set(JOB_FIELDS) or not ci.positive(job["id"]):
        return False
    created = ci.stamp(job["created_at"])
    finished = ci.stamp(job["finished_at"])
    wait = job["queued_duration"]
    if not created or job["status"] not in ("manual", "pending", "canceled"):
        return False
    if job["status"] == "canceled":
        if not finished or finished < created:
            return False
    elif job["finished_at"] is not None:
        return False
    if job["status"] == "pending":
        if type(wait) not in (int, float) or wait < 0:
            return False
    elif wait is not None:
        return False
    return (all(isinstance(job[k], dict) for k in ("pipeline", "commit", "user"))
            and ci.matches(job, dict(stage="test", name="gate", ref=BRANCH, tag=False, coverage=None, allow_failure=False,
                                     started_at=None, erased_at=None, duration=None, artifacts=[], runner=None,
                                     runner_manager=None, artifacts_expire_at=None, tag_list=["inert"], archived=False,
                                     project=dict(ci_job_token_scope_enabled=False))))


def pipeline_shape(row):
    if not isinstance(row, dict) or not {"finished_at", "queued_duration"} <= row.keys():
        return False
    created, updated = (ci.stamp(row.get(k)) for k in ("created_at", "updated_at"))
    return (all(ci.positive(row.get(k)) for k in ("id", "iid", "project_id")) and created is not None
            and updated is not None and updated >= created and isinstance(row.get("user"), dict)
            and isinstance(row.get("detailed_status"), dict) and ci.matches(row, dict(ref=BRANCH, source="push",
                name=None, tag=False, archived=False, yaml_errors=None, committed_at=None, coverage=None,
                started_at=None, duration=None)))


def stable(row):
    return dict(row, queued_duration=None) if row["status"] == "pending" else row


def agrees(earlier, later):
    if not isinstance(earlier, dict) or not isinstance(later, dict):
        return False
    if earlier.get("status") == "pending" and "pipeline" in earlier:
        if not job_shape(earlier) or not job_shape(later) or later["status"] != "pending":
            return False
        if earlier["queued_duration"] > later["queued_duration"]:
            return False
        earlier = dict(earlier, queued_duration=later["queued_duration"])
    return ledger.encode(earlier) == ledger.encode(later)


def history(origin, owner, pid, pipeline):
    path = runner.target("pipeline_jobs", pid, pipeline)
    complete = get(origin, owner, path + "?include_retried=true")
    latest = get(origin, owner, path)
    ledger.require(isinstance(complete, list) and complete and isinstance(latest, list) and len(latest) == 1
                   and agrees(complete[0], latest[0]), "missing latest attempt")
    return dict(pipeline=get(origin, owner, runner.target("pipeline", pid, pipeline)), jobs=complete[::-1])


def valid(history, key, ids, handles, base, states):
    jobs, pipeline = history["jobs"], history["pipeline"]
    if len(jobs) != len(states) or not all(map(job_shape, jobs)) or not pipeline_shape(pipeline):
        return False
    number, sha = handles["pipelines"][key], SHAS[key]
    # A canceled pipeline queued again enters running even before its first runner claim.
    status = "running" if len(states) == 3 else states[-1]
    path = f"/{PATH}/-/pipelines/{number}"
    previous = {"owner": "0"*40, "maintainer": SHAS["owner"], "developer": SHAS["maintainer"]}
    if not (ci.matches(pipeline, dict(id=number, project_id=ids["project"], status=status,
                                     sha=sha, before_sha=previous[key], web_url=base+path))
            and ci.matches(pipeline["detailed_status"], dict(details_path=path))
            and ci.matches(pipeline["user"], dict(id=ids["owner"], username="swap-lab"))):
        return False
    if status == "canceled":
        if ci.stamp(pipeline["finished_at"]) != ci.stamp(jobs[-1]["finished_at"]):
            return False
    elif pipeline["finished_at"] is not None or pipeline["queued_duration"] is not None:
        return False
    numbers = [job["id"] for job in jobs]
    if numbers != sorted(set(numbers)) or numbers[0] != handles["jobs"][key]:
        return False
    for index, (job, state) in enumerate(zip(jobs, states, strict=True)):
        # Keep the unplayed clone's attribution as a separate comparison with CE.
        actors = ("owner",) if index == 0 else ("owner", key) if state == "manual" else (key,)
        if not (job["status"] == state and job["web_url"] == f"{base}/{PATH}/-/jobs/{job['id']}"
                and ci.matches(job["commit"], dict(id=sha, title=key))
                and any(ci.matches(job["user"], dict(id=ids[actor])) for actor in actors)
                and ci.matches(pipeline, job["pipeline"]) and ci.matches(job["pipeline"],
                    dict(id=number, iid=pipeline["iid"], project_id=ids["project"], source="push", sha=sha,
                         status=status, ref=BRANCH, web_url=base+path))):
            return False
    return True


def transition(before, after, change):
    old, new = before["jobs"], after["jobs"]
    if change not in (None, "clone", "cancel", "play") or len(new) != len(old) + int(change == "clone"):
        return False
    if change is None:
        return before["pipeline"] == after["pipeline"] and all(
            agrees(a, b) for a, b in zip(old, new, strict=True))
    for i, (a, b) in enumerate(zip(old, new[:len(old)], strict=True)):
        # Historical attempts expose the current parent pipeline but retain their own data.
        updated = dict(a, pipeline=b["pipeline"])
        if i == len(old)-1 and change == "play":
            updated.update(user=b["user"], status="pending", queued_duration=b["queued_duration"])
        if i == len(old)-1 and change == "cancel":
            updated.update(status="canceled", finished_at=b["finished_at"], queued_duration=None)
        if not agrees(updated, b):
            return False
    return True
