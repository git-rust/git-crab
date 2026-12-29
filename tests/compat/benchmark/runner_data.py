"""Inert inputs and public CE evidence for the W07R coordinator client."""

from io import BytesIO
import re
from zipfile import ZipFile, ZipInfo

import ledger
import pipelines_contract as c

SPEC = "spec/requests/api/"
RUN = SPEC + "ci/runner/"
RULES = {
    "runner-create": (SPEC + "user_runners_spec.rb", 56, "have_gitlab_http_status(:created)"),
    "runner-deny": (SPEC + "user_runners_spec.rb", 31, "have_gitlab_http_status(:forbidden)"),
    "verify": (RUN + "runners_verify_post_spec.rb", 61, "have_gitlab_http_status(:ok)"),
    "paused": (RUN + "jobs_request_post_spec.rb", 81, "have_gitlab_http_status(:no_content)"),
    "assign": (RUN + "jobs_request_post_spec.rb", 188, "have_gitlab_http_status(:created)"),
    "trace": (RUN + "jobs_trace_spec.rb", 81, "have_gitlab_http_status(:accepted)"),
    "gap": (RUN + "jobs_trace_spec.rb", 207, "have_gitlab_http_status(:range_not_satisfiable)"),
    "update": (RUN + "jobs_put_spec.rb", 72, "have_gitlab_http_status(:ok)"),
    "upload": (RUN + "jobs_artifacts_spec.rb", 441, "have_gitlab_http_status(:created)"),
    "archive": (SPEC + "ci/job_artifacts_spec.rb", 221, "have_gitlab_http_status(:ok)"),
    "tree": (SPEC + "ci/job_artifacts_spec.rb", 1087, "/artifacts/tree"),
    "range": ("workhorse/internal/sendfile/sendfile_test.go", 100, 'r.Header.Set("Range"'),
}
ROUTES = {
    "create": "POST /user/runners",
    "verify": "POST /runners/verify",
    "list": "GET /projects/:id/runners",
    "detail": "GET /runners/:id",
    "edit": "PUT /runners/:id",
    "remove": "DELETE /runners/:id",
    "poll": "POST /jobs/request",
    "append": "PATCH /jobs/:id/trace",
    "update": "PUT /jobs/:id",
    "upload": "POST /jobs/:id/artifacts",
    "dependency": "GET /jobs/:id/artifacts",
    "jobs": "GET /projects/:id/jobs",
    "job": "GET /projects/:id/jobs/:job_id",
    "pipeline_jobs": "GET /projects/:id/pipelines/:pipeline_id/jobs",
    "pipeline": "GET /projects/:id/pipelines/:pipeline_id",
    "trace": "GET /projects/:id/jobs/:job_id/trace",
    "archive": "GET /projects/:id/jobs/:job_id/artifacts",
    "file": "GET /projects/:id/jobs/:job_id/artifacts/*artifact_path",
    "tree": "GET /projects/:id/jobs/:job_id/artifacts/tree",
    "keep": "POST /projects/:id/jobs/:job_id/artifacts/keep",
    "erase": "POST /projects/:id/jobs/:job_id/erase",
}
CONFIG = """stages: [verify, package]
producer:
  stage: verify
  tags: [receipt]
  script: ':'
  artifacts:
    paths: [receipt.txt]
consumer:
  stage: package
  tags: [receipt]
  needs: [producer]
  script: ':'
"""
RETENTION_CONFIG = CONFIG.replace(
    "    paths: [receipt.txt]", '    paths: [receipt.txt]\n    expire_in: "5 minutes"'
) + """  artifacts:
    paths: [receipt.txt]
    expire_in: "5 seconds"
"""
SHORT = b"synthetic temporary receipt\n"
RECEIPT = b"synthetic\n"
HEAD = b"lab-start\n"
TAIL = b"end\n"
MANAGER = "s_123456789abc"
# The claimed client version is protocol metadata, never evidence of executable provenance.
INFO = dict(
    name="gitlab-runner", version="19.6.0", platform="linux", architecture="amd64", executor="shell"
)


def target(kind, *ids):
    route = ROUTES[kind].split()[1].replace("*artifact_path", "receipt.txt")
    ledger.require(
        len(ids) == route.count(":") and all(c.positive(n) for n in ids), "unbound W07R target"
    )
    values = iter(ids)
    path = re.sub(r":\w+", lambda _: str(next(values)), route)
    if kind == "upload":
        path += "?artifact_type=archive&artifact_format=zip"
    return "/api/v4" + path


def archive(payload=RECEIPT):
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr(ZipInfo("receipt.txt"), payload)
    return buf.getvalue()


def multipart(payload=RECEIPT):
    prefix = (
        b'--bench\r\nContent-Disposition: form-data; name="file"; filename="artifacts.zip"\r\n'
        b"Content-Type: application/zip\r\n\r\n"
    )
    return prefix + archive(payload) + b"\r\n--bench--\r\n", "multipart/form-data; boundary=bench"


def assigned(row, pid, pipeline, sha, job, name):
    return (
        c.matches(row, dict(id=job))
        and isinstance(row.get("token"), str)
        and bool(row["token"].strip())
        and c.matches(row.get("job_info"), dict(name=name, pipeline_id=pipeline, project_id=pid))
        and c.matches(row.get("git_info"), dict(sha=sha, ref="main"))
    )


def metadata(row):
    return c.matches(row, dict(filename="artifacts.zip", size=len(archive())))


def dependency(rows, producer, token):
    return (
        isinstance(rows, list)
        and len(rows) == 1
        and c.matches(rows[0], dict(id=producer, token=token))
        and metadata(rows[0].get("artifacts_file"))
    )


def ack(headers, size):
    interval = headers.get("x-gitlab-trace-update-interval")
    return (
        headers.get("range") == f"0-{size}"
        and headers.get("job-status") == "running"
        and isinstance(interval, str)
        and re.fullmatch(r"[1-9][0-9]*", interval) is not None
    )
