"""R00. Link a push job to the reviewed change and the published bytes without an executor."""
import re

import contributor as c
import ledger
import rest
import rest_local
import reviews
import runner_data as data
import runner_local
import runner_protocol


PHASES = ("review", "merged", "reloaded", "after_restart", "after_revoked")
TRACE = b"synthetic contribution\n"


def config(branch):
    ledger.require(re.fullmatch("issue-[1-9][0-9]*", branch), "unexpected topic")
    return f"""workflow:
  rules:
    - if: '$CI_COMMIT_BRANCH == "{branch}"'
receipt:
  tags: [receipt]
  script: ':'
  artifacts:
    paths: [receipt.txt]
""".encode()


def sources(repo):
    result = {}
    for name in ("runner-create", "assign", "trace", "upload", "update", "archive"):
        path, line, text = data.RULES[name]
        body = rest.git_blob(repo, ledger.CE, path)
        ledger.require(text in body.decode().splitlines()[line-1], "changed CE spec")
        result[name] = dict(path=path, line=line, sha256=ledger.digest(body))
    return result


def start():
    return dict(steps=[], verified=[], readbacks={}, checked=[], executor=False, synthetic_result=True)


def binding(job, pid, pipeline, key, sha, branch):
    c.fields(job, dict(id=key, job_info=dict(name="receipt", pipeline_id=pipeline, project_id=pid),
                       git_info=dict(sha=sha, ref=branch), dependencies=[]), "W07R", "assignment")
    c.check(isinstance(job.get("token"), str) and bool(job["token"].strip()), "W07R", "assignment_token")


def schedule():
    def row(name, route, status=200, role=c.OWNER):
        return dict(selector=name, route=data.ROUTES[route], role=role, expected_status=status,
                    status=status, differences=[])

    yield row("queued", "jobs")
    yield row("create", "create", 201)
    for name, code in (("poll", 201), ("append", 202), ("upload", 201), ("update", 200)):
        yield row(name, name, code, "anonymous")
    for phase in PHASES:
        for kind in ("pipeline", "job", "trace", "archive", "file"):
            yield row(phase+"."+kind, kind)
        yield row(phase+".developer", "file", 404 if phase.startswith("after_") else 200, c.DEV)
    yield row("remove", "remove", 204)
    yield row("removed", "list")


def complete(report, publication, commits):
    c.check(ledger.encode(report["steps"]) == ledger.encode(list(schedule())), "W07R", "ci_schedule")
    c.check(report["verified"] == list(PHASES) and report["checked"] == list(c.timeline())
            and report["executor"] is False and report["synthetic_result"] is True, "W07", "ci_checkpoints")
    c.check(report["topic"] == commits["topic"] and publication["merge_sha"] == commits["merged"],
            "W07", "reviewed_revision")
    c.check(report["readbacks"] == dict.fromkeys(PHASES, publication["sha256"]), "W07R", "artifact_to_package")


def transport(origin, tokens, proc):
    return runner_local.exchange(rest_local.Local(origin, proc), tokens | {"anonymous": ""})


class Coordinator:
    def __init__(self, report):
        self.report = report

    def ask(self, label, kind, *ids, **options):
        result = self.lab.ask(label, kind, *ids, **options)
        c.check(result is not None and not self.lab.row["differences"], "W07R", label)
        return result

    def submit(self, journey, origin, tokens, proc, artifact):
        self.pid, self.branch = journey.values["id"], journey.values["branch"]
        self.owner_id = journey.actors[c.OWNER]
        self.topic, self.artifact = journey.topic, artifact
        self.lab = runner_protocol.Lab(transport(origin, tokens, proc), self.pid, self.topic)
        self.report.update(steps=self.lab.rows, topic=self.topic)
        rows = self.ask("queued", "jobs", self.pid, waiting=True)
        c.check(len(rows) == 1 and reviews.number(rows[0].get("id")), "W07", "queued_jobs")
        row = rows[0]
        c.fields(row, dict(name="receipt", status="pending", runner=None, ref=self.branch,
                           pipeline=dict(sha=self.topic)), "W07", "queued_topic")
        self.job = row["id"]
        self.pipeline = row["pipeline"].get("id")
        c.check(reviews.number(self.pipeline), "W07", "pipeline_id")
        opts = dict(runner_type="project_type", project_id=self.pid, description="Synthetic",
                    tag_list=["receipt"], run_untagged=False, paused=False)
        registration = self.ask("create", "create", data=opts, status=201)
        self.runner = registration.get("id")
        token = registration.get("token")
        c.check(reviews.number(self.runner) and isinstance(token, str) and bool(token.strip()),
                "W07R", "registration")
        job = self.ask("poll", "poll", actor="anonymous", status=201,
                       data=dict(token=token, system_id=data.MANAGER, info=data.INFO))
        binding(job, self.pid, self.pipeline, self.job, self.topic, self.branch)
        self.lab.producer, self.lab.active = self.job, job["token"]
        c.check(self.lab.append("append", 0, TRACE), "W07R", "trace_ack")
        payload, media = data.multipart(artifact)
        self.ask("upload", "upload", self.job, actor="anonymous", status=201, raw=True,
                 data=payload, headers={"JOB-TOKEN": job["token"], "Content-Type": media})
        c.check(self.lab.finish("update", self.job, job["token"], TRACE), "W07R", "job_result")
        self.lab.active = None
        self.verify("review", origin, tokens, proc)

    def verify(self, phase, origin, tokens, proc):
        self.lab.http = transport(origin, tokens, proc)
        path = (self.pid, self.job)
        prefix = phase + "."
        pipeline = self.ask(prefix+"pipeline", "pipeline", self.pid, self.pipeline)
        c.fields(pipeline, dict(id=self.pipeline, project_id=self.pid, sha=self.topic, ref=self.branch,
                                source="push", status="success"), "W07", "push_pipeline")
        row = self.ask(prefix+"job", "job", *path)
        c.fields(row, dict(id=self.job, name="receipt", ref=self.branch, status="success",
                           runner=dict(id=self.runner), pipeline=dict(id=self.pipeline, sha=self.topic)),
                 "W07R", "job_to_pipeline")
        for name, expected in (("trace", TRACE), ("archive", data.archive(self.artifact)), ("file", self.artifact)):
            value = self.ask(prefix+name, name, *path, raw=True)
            c.check(value == expected, "W07R", prefix+name+"_bytes")
            if name == "file":
                self.report["readbacks"][phase] = ledger.digest(value)
        denied = phase in ("after_restart", "after_revoked")
        body = self.ask(prefix+"developer", "file", *path, actor=c.DEV, raw=True, status=404 if denied else 200)
        c.check(self.artifact not in body if denied else body == self.artifact, "W07R", "developer_artifact")
        if phase == PHASES[-1]:
            self.ask("remove", "remove", self.runner, status=204)
            c.check(self.ask("removed", "list", self.pid) == [], "W07R", "registration_cleanup")
        self.report["verified"].append(phase)
