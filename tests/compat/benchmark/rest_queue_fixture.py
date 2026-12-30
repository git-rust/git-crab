"""Drive one held resource and a later-stage job on an isolated coordinator."""

import time

import ledger
import pipelines_contract as ci
import rest_artifact_fixture as coordinator
import runner_data as runner

GROUP = "t02-queues"
PATH = GROUP + "/sample"
KEY, IDLE = "deploy/eu.west", "idle.v2.1"
SHAS = {
    "idle": "18e786dc83f17dbf34405c8cf4300c76e5c90677",
    "holder": "e3e1d7a9f4fa999713e7a32f894a9abdf4efe87e",
    "older": "7fe2b0df54c9c46ab64099be30690b328bee916c",
    "newer": "b7cb1df16602bcdae5def11dcc5e6b4b9a24333e",
    "future": "53f871731d6af021c8d8ddd4c548daba4092e1f1",
}


def config(revision):
    if revision == "idle":
        return f"standby:\n  script: ':'\n  when: manual\n  allow_failure: false\n  resource_group: {IDLE}\n"
    barrier = "prepare:\n  stage: test\n  tags: [barrier]\n  script: ':'\n" if revision == "future" else ""
    return barrier + f"deploy:\n  stage: deploy\n  tags: [receipt]\n  script: ':'\n  resource_group: {KEY}\n"


def commit(root, git, revision):
    env = git._environment(root)
    if revision == "idle":
        root.mkdir()
        git._local(root, env, "init", "--object-format=sha1", "--template=", "-b", "main")
    (root / ".gitlab-ci.yml").write_text(config(revision))
    (root / "revision").write_text(revision + "\n")
    git._local(root, env, "add", ".gitlab-ci.yml", "revision")
    git._local(root, env, "commit", "-m", revision)
    sha = git._local(root, env, "rev-parse", "HEAD").decode().strip()
    ledger.require(sha == SHAS[revision], "wrong queue revision")
    return sha


def job_list(origin, owner, pid):
    status, _, raw = coordinator.exchange(origin, "GET", runner.target("jobs", pid), {"PRIVATE-TOKEN": owner})
    ledger.require(status == 200, "missing queue controls")
    jobs = ledger.decode(raw)
    ledger.require(isinstance(jobs, list), "wrong queue controls")
    return jobs


def claim(origin, handles, revision, slot):
    registration = handles["registrations"][slot]
    jid, _, pipeline, token = coordinator.claim(origin, registration["token"], handles["pid"],
                                                SHAS[revision], "main", {"deploy"})
    ledger.require((jid, pipeline) == handles["ids"][revision], "wrong resource claim")
    handles["active"] = revision, slot, token


def exclusive(origin, handles):
    # The other receipt runner is independently eligible for the queued deployment.
    other = handles["registrations"][1 - handles["active"][1]]
    payload = dict(token=other["token"], system_id=runner.MANAGER, info=runner.INFO)
    status, _, raw = coordinator.exchange(origin, "POST", runner.target("poll"),
                                          {"Content-Type": "application/json"}, ledger.encode(payload))
    ledger.require(status == 204 and not raw, "concurrent resource claim")


def rotate(origin, handles):
    exclusive(origin, handles)
    revision, _, token = handles["active"]
    coordinator.complete(origin, handles["ids"][revision][0], token, "success")
    claim(origin, handles, "newer", 1)
    exclusive(origin, handles)


def seed(api, origin, owner, pid, handles, source, git, remote):
    root = source.parent / "queue-git"
    registrations = []
    for index in range(2):
        row = api(origin, owner, "/user/runners",
                  dict(runner_type="project_type", project_id=pid, tag_list=["receipt"],
                       run_untagged=False, paused=False, description=f"Synthetic {index}"))
        ledger.require(ci.positive(row["id"]) and isinstance(row["token"], str) and row["token"].strip()
                       and all(row["id"] != r["id"] and row["token"] != r["token"] for r in registrations),
                       "missing independent queue runner")
        registrations.append(row)
    handles.update(pid=pid, ids={}, registrations=registrations)
    previous = 0
    for revision in SHAS:
        sha = commit(root, git, revision)
        remote(origin, owner, root, "push", git._remote(origin.base, PATH), sha + ":refs/heads/main")
        name = "standby" if revision == "idle" else "deploy"
        for attempt in range(21):
            matches = [j for j in job_list(origin, owner, pid) if j["commit"]["id"] == sha and j["name"] == name]
            if matches or attempt == 20:
                break
            time.sleep(0.25)
        job, = matches
        jid, pipeline = job["id"], job["pipeline"]["id"]
        ledger.require(ci.positive(jid) and ci.positive(pipeline) and pipeline > previous, "unstable queue sequence")
        handles["ids"][revision] = jid, pipeline
        previous = pipeline
        if revision == "holder":
            claim(origin, handles, revision, 0)
    exclusive(origin, handles)


def verify(origin, owner, ids, handles):
    jobs = job_list(origin, owner, ids["project"])
    ledger.require(len(jobs) == 6 and len({job["id"] for job in jobs}) == 6, "changed job count")
    active, slot, _ = handles["active"]
    states = dict(idle="manual", holder="success", older="pending", newer="pending", future="created")
    states[active] = "running"
    controls = {}
    for revision, state in states.items():
        jid, pipeline = handles["ids"][revision]
        job, = (j for j in jobs if j["id"] == jid)
        name = "standby" if revision == "idle" else "deploy"
        expected = dict(id=jid, name=name, stage="test" if revision == "idle" else "deploy",
                        ref="main", status=state, tag=False, allow_failure=False,
                        web_url=f"{origin.base}/{PATH}/-/jobs/{jid}")
        source = dict(id=pipeline, project_id=ids["project"], sha=SHAS[revision], source="push", ref="main")
        ledger.require(ci.matches(job, expected) and ci.matches(job["pipeline"], source)
                       and ci.matches(job["user"], dict(id=ids["owner"], username="swap-lab"))
                       and ci.matches(job["commit"], dict(id=SHAS[revision])), "wrong job identity")
        if state in ("running", "success"):
            index = slot if state == "running" else 0
            ledger.require(ci.matches(job["runner"], dict(id=handles["registrations"][index]["id"])),
                           "changed runner")
        else:
            ledger.require(job["runner"] is None, "premature claim")
        if state == "pending":
            queued = job["queued_duration"]
            ledger.require(type(queued) in (int, float) and queued >= 0, "invalid waiting clock")
        controls[revision] = job
    barrier, = (j for j in jobs if j["name"] == "prepare")
    ledger.require(ci.matches(barrier, dict(stage="test", status="pending", runner=None))
                   and barrier["pipeline"] == controls["future"]["pipeline"], "missing stage barrier")
    return controls


def audit_jobs(origin, owner, ids, handles, before):
    after = verify(origin, owner, ids, handles)
    for revision, old in before.items():
        current = after[revision]
        if current["status"] == "pending":
            ledger.require(current["queued_duration"] >= old["queued_duration"], "queue clock reversal")
            current = dict(current, queued_duration=old["queued_duration"])
        ledger.require(ledger.encode(current) == ledger.encode(old), "changed queue job")
