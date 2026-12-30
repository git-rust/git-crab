"""R00. Retain the published object and trace when its synthetic job archive is removed."""
from datetime import datetime

import clients_git as t05
import contributor as c
import contributor_ci as ci
import contributor_publish as publish
import ledger
import rest
import reviews
import runner_data as data

PHASES = ("member", "revoked", "restarted")
ROUTES = {name: data.ROUTES[name] for name in ("job", "archive", "tree", "file", "trace")}
ROUTES.update(delete="DELETE /projects/:id/jobs/:job_id/artifacts",
              keep="POST /projects/:id/jobs/:job_id/artifacts/keep",
              asset="GET "+publish.RELEASES+"/:tag_name/assets/links/:link_id",
              package="GET "+publish.GENERIC)
DETAILS = {
    "tag": publish.TAGS+"/:tag_name",
    "release": publish.RELEASES+"/:tag_name",
    "environment": publish.ENVIRONMENTS+"/:environment_id",
    "deployment": publish.DEPLOYMENTS+"/:deployment_id",
}
ROUTES.update({kind: "GET "+path for kind, path in DETAILS.items()})
SPEC = "spec/requests/api/ci/job_artifacts_spec.rb"


def start(repo, fault):
    source = rest.git_blob(repo, ledger.CE, SPEC)
    lines = source.decode().splitlines()
    for line, expectation in ((61, ":unauthorized"), (71, ":forbidden"), (90, ":no_content"),
                              (1314, ":ok"), (1315, "artifacts_expire_at"), (1322, ":not_found")):
        ledger.require(expectation in lines[line-1], "changed CE artifact contract")
    return dict(control=fault, steps=[], checked=[], spec_sha256=ledger.digest(source))


def requests(phase):
    if phase == "member":
        yield "expiry", "job", c.OWNER, 200
        yield "anonymous", "delete", "anonymous", 401
        yield "developer", "delete", c.DEV, 403
        yield "preserve", "keep", c.DEV, 200
        yield "retained", "job", c.OWNER, 200
        yield "contents", "archive", c.OWNER, 200
        return
    if phase == "revoked":
        yield "hidden_keep", "keep", c.DEV, 404
        yield "hidden_delete", "delete", c.DEV, 404
        yield "retained", "job", c.OWNER, 200
        yield "contents", "archive", c.OWNER, 200
    else:
        # Read before retrying so a second delete cannot hide resurrection.
        for kind in ("archive", "tree", "file"):
            yield "before_retry_"+kind, kind, c.OWNER, 404
    yield "remove", "delete", c.OWNER, 204
    yield "deleted", "job", c.OWNER, 200
    for kind in ("archive", "tree", "file"):
        yield kind, kind, c.OWNER, 404
    if phase == "restarted":
        for kind in DETAILS:
            yield kind, kind, c.OWNER, 200
    for kind in ("trace", "asset", "package"):
        yield kind, kind, c.OWNER, 200


def job_state(job, row, state):
    size = len(data.archive(job.artifact))
    files = [dict(file_type="trace", file_format="raw", filename="job.log", size=len(ci.TRACE))]
    if state == "deleted":
        c.check(isinstance(row, dict) and row.get("artifacts_file") is None, "W07R", "archive_metadata")
    else:
        archive = dict(filename="artifacts.zip", size=size)
        c.fields(row, dict(artifacts_file=archive), "W07R", "archive_metadata")
        files.insert(0, dict(**archive, file_type="archive", file_format="zip"))
    c.fields(row, dict(id=job.job, name="receipt", status="success", pipeline=dict(id=job.pipeline, sha=job.topic),
                       artifacts=files), "W07R", "retained_job")
    if state == "expiring":
        try:
            created = datetime.fromisoformat(row.get("created_at", ""))
            expiry = datetime.fromisoformat(row.get("artifacts_expire_at", ""))
        except (ValueError, TypeError):
            expiry = None
        c.check(expiry is not None and expiry.tzinfo is not None and created.tzinfo is not None
                and expiry > created, "W07R", "missing_expiry")
    else:
        c.fields(row, dict(artifacts_expire_at=None), "W07R", "expiry_not_cleared")


def step(phase, label, kind, role, status):
    return dict(selector=phase+"."+label, route=ROUTES[kind], role=role, status=status)


class Probe:
    def __init__(self, report):
        self.report = report

    def observe(self, phase, job, publication, routes, origin, send):
        ledger.require(set(ROUTES.values()) <= routes and reviews.number(publication["link_id"]),
                       "unregistered lifecycle route")
        ledger.require(self.report["checked"]+[phase] == list(PHASES[:len(self.report["checked"])+1]),
                       "invalid lifecycle order")
        paths = {name: data.target(name, job.pid, job.job) for name in ("job", "archive", "trace", "tree", "file")}
        paths.update(delete=paths["archive"], keep=paths["archive"]+"/keep")
        paths["asset"] = f"/api/v4/projects/{job.pid}/releases/{publish.TAG}/assets/links/{publication['link_id']}"
        detail, records = {}, []
        if phase == "restarted":
            prefix = f"/api/v4/projects/{job.pid}"
            paths.update(tag=prefix+"/repository/tags/"+publish.TAG, release=prefix+"/releases/"+publish.TAG,
                         environment=prefix+f"/environments/{publication['environment_id']}",
                         deployment=prefix+f"/deployments/{publication['deployment_id']}")
        expected = "/api/v4"+publish.upload_path(job.pid, publish.BINARY)
        wrong = phase == "restarted" and self.report["control"] == "wrong-retained-file"
        paths["package"] = "/api/v4"+publish.upload_path(job.pid, publish.BASELINE) if wrong else expected
        for label, kind, actor, wanted in requests(phase):
            status, _, body = send(actor, ROUTES[kind].split()[0], paths[kind], None, {})
            row = step(phase, label, kind, actor, status)
            self.report["steps"].append(row)
            owner = "W09" if kind in DETAILS or kind == "asset" else "W08" if kind == "package" else "W07R"
            c.check(status == wanted, owner, row["selector"]+"_status")
            if status != 200:
                c.check(job.artifact not in body and (status != 204 or not body), owner, "unexpected_body")
            elif kind in ("job", "keep"):
                state = {"expiry": "expiring", "deleted": "deleted"}.get(label, "kept")
                job_state(job, ledger.decode(body), state)
            elif kind == "archive":
                c.check(body == data.archive(job.artifact), owner, "archive_changed")
            elif kind == "trace":
                c.check(body == ci.TRACE, owner, "lost_trace")
            elif kind in DETAILS:
                detail[kind] = ledger.decode(body)
                records.append(row)
            elif kind == "asset":
                # Never dereference a server-provided URL.
                asset = dict(id=publication["link_id"], url=origin+expected, link_type="package")
                c.fields(ledger.decode(body), asset, owner, "lost_release_asset")
                if phase == "restarted":
                    publish.validate_record(publication["merge_sha"], summary=publication, owner_id=job.owner_id,
                                            **detail)
                    c.fields(detail["release"], dict(assets=dict(links=[asset])), owner, "retained_release_link")
                    for record in records:
                        record["merge_sha"] = publication["merge_sha"]
            elif kind == "package":
                if wrong:
                    ledger.require(body == t05.git_ops.MAIN and body != job.artifact, "invalid baseline control")
                row["sha256"] = ledger.digest(body)
        self.report["checked"].append(phase)


def complete(report, publication):
    expected = []
    for phase in PHASES:
        for label, kind, actor, status in requests(phase):
            row = step(phase, label, kind, actor, status)
            if kind in DETAILS:
                row["merge_sha"] = publication["merge_sha"]
            if kind == "package":
                row["sha256"] = publication["sha256"]
            expected.append(row)
    c.check(report["checked"] == list(PHASES) and len(report["steps"]) == len(expected),
            "W07R", "artifact_lifecycle_incomplete")
    for actual, wanted in zip(report["steps"], expected, strict=True):
        if "merge_sha" in wanted:
            c.check(actual.get("merge_sha") == wanted["merge_sha"], "W09", wanted["selector"])
        if "sha256" in wanted:
            c.check(actual.get("sha256") == wanted["sha256"], "W08", wanted["selector"])
        c.check(ledger.encode(actual) == ledger.encode(wanted), "W07R", "artifact_schedule")
    c.check(report["control"] == "none", "W08", "ineffective_artifact_control")
