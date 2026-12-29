"""W07R lifecycle of two distinct disposable ZIPs. No executor or job script."""

from datetime import datetime, timedelta, timezone
import time

import pipelines_contract as c
import runner_data as d

ARTIFACTS = d.SPEC + "ci/job_artifacts_spec.rb"
JOBS = d.SPEC + "ci/jobs_spec.rb"
RULES = {
    "preserved": (ARTIFACTS, 1315, "expect(job.reload.artifacts_expire_at).to be_nil"),
    "private": (ARTIFACTS, 1322, "have_gitlab_http_status(:not_found)"),
    "missing": (ARTIFACTS, 1336, "have_gitlab_http_status(:not_found)"),
    "erase": (JOBS, 1546, "have_gitlab_http_status(:created)"),
    "erase-files": (JOBS, 1547, "expect(job.job_artifacts.count).to eq(0)"),
    "erase-trace": (JOBS, 1548, "expect(job.trace.exist?).to be_falsy"),
    "erase-time": (JOBS, 1563, "expect(job.erased_at).to be_truthy"),
    "trace-empty": (JOBS, 1085, "expect(response.body).to be_empty"),
}


def inventory(label, state, row):
    data = d.RECEIPT if label == "producer" else d.SHORT
    archive = dict(filename="artifacts.zip", size=len(d.archive(data)))
    entry = dict(archive, file_type="archive", file_format="zip")
    trace = dict(
        filename="job.log", size=len(d.HEAD + d.TAIL), file_type="trace", file_format="raw"
    )
    if state in ("erased", "expired"):
        return "artifacts_file" not in row and c.matches(row, dict(artifacts=[]))
    if state == "released":
        # The archive row can outlive member access until the local sweeper runs.
        return "artifacts_file" not in row and any(
            c.matches(row, dict(artifacts=items)) for items in ([], [entry])
        )
    return c.matches(
        row,
        dict(artifacts_file=archive, artifacts=[entry, trace] if label == "producer" else [entry]),
    )


class Lifecycle:
    def __init__(self, lab, clock=lambda: datetime.now(timezone.utc)):
        self.lab = lab
        self.clock = clock
        self.ready = False
        self.expiry = {}
        self.erased_at = None

    def request(self, name, kind, *ids, **options):
        row = self.lab.ask(name, kind, *(ids if self.ready else (None,)), **options)
        if self.lab.row["differences"]:
            self.ready = False
        return row

    def download(self, name, kind, key, expected, actor="owner"):
        self.ready = self.lab.download(
            name, kind, self.lab.pid, key if self.ready else None, actor=actor, expected=expected
        )

    def check(self, condition, label):
        if self.ready and not self.lab.check(condition, label):
            self.ready = False

    def upload(self, token):
        body, media = d.multipart(d.SHORT)
        self.sent = self.clock()
        result = self.lab.ask(
            "short.upload",
            "upload",
            self.lab.consumer,
            actor="anonymous",
            status=201,
            raw=True,
            data=body,
            headers={"JOB-TOKEN": token, "Content-Type": media},
        )
        self.received = self.clock()
        return result is not None

    def metadata(self, row, label, state):
        if not self.ready:
            return
        lab = self.lab
        expected = dict(id=getattr(lab, label), name=label, status="success", ref="main")
        self.check(
            c.matches(row, expected)
            and c.matches(row.get("pipeline"), dict(id=lab.pipeline, sha=lab.sha))
            and c.matches(row.get("runner"), dict(id=lab.runner)),
            "job_binding",
        )
        if not self.ready:
            return
        self.check(inventory(label, state, row), "artifact_inventory")
        expires = row.get("artifacts_expire_at")
        if state in ("kept", "erased"):
            self.check(c.matches(row, dict(artifacts_expire_at=None)), "expiry_not_cleared")
        else:
            self.check(label in self.expiry and expires == self.expiry[label], "changed_expiry")
        self.check(
            c.matches(row, dict(erased_at=self.erased_at if state == "erased" else None)),
            "erasure_time",
        )

    def fresh(self, label, begin, end, seconds):
        lab = self.lab
        row = self.request(label + ".fresh", "job", lab.pid, getattr(lab, label))
        if row is None:
            return
        value = row.get("artifacts_expire_at")
        deadline = c.stamp(value)
        self.check(
            deadline is not None
            and begin <= end < deadline
            and begin - timedelta(seconds=1)
            <= deadline - timedelta(seconds=seconds)
            <= end + timedelta(seconds=1),
            "expiry_window",
        )
        self.expiry[label] = value
        self.metadata(row, label, "fresh")

    def resume(self):
        lab = self.lab
        begin = self.clock()
        lab.resume(consumer_archive=self.upload)
        self.ready = lab.completed
        if not self.ready:
            return
        self.fresh("producer", begin, self.clock(), 300)
        self.fresh("consumer", self.sent, self.received, 5)
        for kind, expected in (("archive", d.archive(d.SHORT)), ("file", d.SHORT)):
            self.download("short." + kind, kind, lab.consumer, expected, "reporter")
            self.request(
                "short.denied." + kind, kind, lab.pid, lab.consumer, actor="outsider", status=404
            )
        path = (lab.pid, lab.producer)
        self.request("keep.reporter", "keep", *path, actor="reporter", status=403)
        self.request("keep.outsider", "keep", *path, actor="outsider", status=404)
        self.metadata(self.request("keep.unchanged", "job", *path), "producer", "fresh")
        for selector in ("keep.owner", "keep.repeat"):
            self.metadata(self.request(selector, "keep", *path), "producer", "kept")
        if self.ready:
            deadline = c.stamp(self.expiry["consumer"])
            delay = (deadline - self.clock()).total_seconds()
            self.check(delay <= 6, "clock_shift")
            if self.ready and delay > 0:
                time.sleep(delay + 0.02)
            self.check(self.clock() >= deadline, "premature_expiry_check")
        short = (lab.pid, lab.consumer)
        released = self.request("expiry.released", "job", *short)
        self.metadata(released, "consumer", "released")
        for kind in ("file", "tree"):
            self.request("expiry." + kind, kind, *short, actor="reporter", status=404)
        self.request("expiry.keep", "keep", *short, status=404)
        self.request(
            "expiry.collected", "archive", *short, actor="reporter", status=404, collecting=True
        )
        if self.ready and not released["artifacts"]:
            self.check(lab.row["first_status"] == 404, "deleted_archive_returned")

    def verify(self, stage, *, erased=False):
        lab = self.lab
        states = dict(producer="erased" if erased else "kept", consumer="expired")
        for label, state in states.items():
            path = (lab.pid, getattr(lab, label))
            row = self.request(stage + "." + label, "job", *path, actor="reporter")
            self.metadata(row, label, state)
            if state in ("expired", "erased"):
                for kind in ("archive", "file", "tree"):
                    self.request(
                        f"{stage}.{label}.{kind}", kind, *path, actor="reporter", status=404
                    )
                self.request(stage + "." + label + ".owner", "archive", *path, status=404)
                self.request(
                    stage + "." + label + ".outsider.archive",
                    "archive",
                    *path,
                    actor="outsider",
                    status=404,
                )
        for kind, keys in (("jobs", (lab.pid,)), ("pipeline_jobs", (lab.pid, lab.pipeline))):
            rows = self.request(stage + ".inventory." + kind, kind, *keys)
            if rows is None:
                continue
            self.check(len(rows) == 2, "job_count")
            for label, state in states.items():
                job = next((row for row in rows if row.get("name") == label), None)
                self.metadata(job, label, state)
        if erased:
            self.download(stage + ".empty", "trace", lab.producer, b"", "reporter")
            self.request(
                stage + ".hidden", "trace", lab.pid, lab.producer, actor="outsider", status=404
            )

    def erase(self):
        lab = self.lab
        path = (lab.pid, lab.producer)
        self.request("keep.expired", "keep", lab.pid, lab.consumer, status=404)
        self.request("erase.reporter", "erase", *path, actor="reporter", status=403)
        self.request("erase.outsider", "erase", *path, actor="outsider", status=404)
        self.metadata(self.request("erase.unchanged", "job", *path), "producer", "kept")
        for kind, expected in (("archive", d.archive()), ("trace", d.HEAD + d.TAIL)):
            self.download("erase.unchanged." + kind, kind, lab.producer, expected)
        begin = self.clock()
        row = self.request("erase.owner", "erase", *path, status=201)
        if row is not None:
            self.erased_at = row.get("erased_at")
            stamp = c.stamp(self.erased_at)
            end = self.clock()
            self.check(
                stamp is not None
                and begin <= end
                and begin - timedelta(seconds=1) <= stamp <= end + timedelta(seconds=1),
                "erase_window",
            )
            self.metadata(row, "producer", "erased")
