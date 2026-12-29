"""Reconcile E8 round A job traces with the CE export and storage archive."""

from datetime import datetime
import gzip
import hashlib
import io
from pathlib import PurePosixPath
import re
import tarfile
from typing import NamedTuple
import zipfile
import zlib

import ledger


# tools/e7/ci.sh runs two warmups then twenty measured pipelines.
PIPELINES = 22
STAGES = {"producer": "build", "consumer": "test"}
ARTIFACTS = {1: "artifacts.zip", 2: "metadata.gz", 3: "job.log"}


class Member(NamedTuple):
    job: int
    kind: int
    digest: str
    size: int | None
    assembled: str | None


def positive(value):
    ledger.require(type(value) is int and 0 < value < 2**63, "invalid CI identifier or length")
    return value


def trace_digests(data):
    traces = {}
    for line in data.splitlines(keepends=True):
        match = re.fullmatch(rb"([0-9a-f]{64})  ([1-9][0-9]{0,18})\.log\n", line)
        ledger.require(match and int(match[2]) not in traces, "invalid or repeated API trace")
        traces[int(match[2])] = match[1].decode()
    return traces


def job_files(job, project, prefix, traces, artifacts, assembled):
    jid, role = positive(job["id"]), job["name"]
    ledger.require(jid in traces and job["type"] == "Ci::Build" and job["status"] == "success"
                   and job["stage"] == STAGES[role] and isinstance(job["artifacts"], list),
                   "wrong job or missing API trace")
    trace = traces.pop(jid)
    marker = assembled if role == "consumer" else None
    kinds = set()
    for item in job["artifacts"]:
        aid, kind = positive(item["id"]), positive(item["type"])
        ledger.require(aid not in artifacts and kind not in kinds and kind in ARTIFACTS
                       and item["filename"] == ARTIFACTS[kind] and positive(item["store"]) == 1
                       and item["path"] is item["location"] is None, "invalid CI artifact")
        artifacts.add(aid)
        kinds.add(kind)
        ledger.hexadecimal(item["sha256"])
        if kind == 3:
            ledger.require(item["sha256"] == trace, "archived trace differs from API")
        date = datetime.fromisoformat(item["created_at"]).strftime("%Y_%m_%d")
        path = f"{prefix}/{date}/{jid}/{aid}/{item['filename']}"
        yield path, Member(jid, kind, item["sha256"], positive(item["size"]), marker if kind == 3 else assembled)
    ledger.require(kinds - {3} == ({1, 2} if role == "producer" else set()), "wrong job artifacts")
    if 3 not in kinds:
        month = datetime.fromisoformat(job["created_at"]).strftime("%Y_%m")
        yield f"gitlab-ci/builds/{month}/{project}/{jid}.log", Member(jid, 3, trace, None, marker)


def push_receipt(state):
    # Older captures have only API submissions. Current ones replace the second warmup.
    if "standalone_push" not in state["supplemental"]:
        return False
    row = state["supplemental"]["standalone_push"]
    ledger.require(row["passed"] is True and row["source"] == "push" and row["branch"] == "e8-proof-a"
                   and positive(row["iid"]) == 2 and positive(row["deliveries"]) == 1
                   and row["sha"] == state["ci"]["sha"], "unrelated round A push")
    return True


def planned(data, checksums, state, owner):
    """Match the paths used by examples/e8_ci.rs without writing any files."""
    ci, bounds = state["ci"], state["pipelines"]
    project = positive(state["projects"]["ci"])
    push = push_receipt(state)
    ledger.hexadecimal(ci["sha"], 40)
    ledger.require(ci["status"] == "success" and ci["jobs"] == list(STAGES)
                   and ci["artifact_verified"] is True and type(ci["outsider"]) is int and ci["outsider"] == 404,
                   "incomplete CI read")
    traces = trace_digests(checksums)
    rows = data.splitlines()
    ledger.require(len(rows) == PIPELINES and data.endswith(b"\n")
                   and len(traces) == PIPELINES * len(STAGES), "wrong CI history size")
    root = ledger.digest(str(project).encode())
    prefix = f"gitlab-rails/shared/artifacts/{root[:2]}/{root[2:4]}/{root}"
    payload = hashlib.sha256(hashlib.shake_256(b"forge-e7\n").digest(65536))
    wanted, artifacts, iids = {}, set(), set()
    previous = 0
    for index, line in enumerate(rows):
        pipeline = ledger.decode(line)
        number, iid = positive(pipeline["id"]), positive(pipeline["iid"])
        jobs = pipeline["jobs"]
        if push and index == 1:
            ledger.require(iid == 2 and pipeline["ref"] == "e8-proof-a" and positive(pipeline["source"]) == 1,
                           "wrong push pipeline")
        else:
            ledger.require(pipeline["ref"] == "main" and positive(pipeline["source"]) == 5, "wrong API pipeline")
        ledger.require(number > previous and iid not in iids and positive(pipeline["project_id"]) == project
                       and positive(pipeline["user_id"]) == owner and pipeline["status"] == "success"
                       and pipeline["sha"] == ci["sha"]
                       and isinstance(jobs, list) and len(jobs) == 2
                       and {job["name"] for job in jobs} == STAGES.keys(), "wrong CE pipeline")
        previous = number
        iids.add(iid)
        digest = payload.copy()
        digest.update(f"{number}-{ci['sha']}\n".encode())
        assembled = digest.hexdigest()
        if index == 0:
            ledger.require(number == positive(bounds["first"]), "different first pipeline")
        if index == PIPELINES - 1:
            ledger.require(number == positive(bounds["last"]) and assembled == bounds["last_artifact_sha256"],
                           "different final pipeline or payload")
        for job in jobs:
            wanted.update(job_files(job, project, prefix, traces, artifacts, assembled))
    ledger.require(not traces, "unrelated API trace")
    return wanted


def trace_bytes(stream, member):
    marker = (member.assembled + "  assembled.bin").encode() if member.assembled else None
    digest = hashlib.sha256()
    tail = b""
    while chunk := stream.read(65536):
        digest.update(chunk)
        if marker:
            # The consumer checksum can cross a read boundary.
            if marker in tail + chunk:
                marker = None
            else:
                tail = chunk[1 - len(marker):]
    ledger.require(marker is None and digest.hexdigest() == member.digest, "wrong trace or consumer digest")


def zip_entry(data, expected):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entry, = archive.infolist()
        ledger.require(entry.orig_filename == "assembled.bin" and entry.file_size <= 66000
                       and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED),
                       "unexpected producer archive")
        with archive.open(entry) as stream:
            content = stream.read(66001)
        ledger.require(len(content) == entry.file_size and ledger.digest(content) == expected, "different assembled output")
        return entry.file_size, entry.compress_size, entry.CRC


def workhorse_entry(data):
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
        raw = compressed.read(4097)
    ledger.require(len(raw) <= 4096, "oversized Workhorse metadata")
    fields = io.BytesIO(raw)

    def field():
        length = fields.read(4)
        size = int.from_bytes(length, "big")
        ledger.require(len(length) == 4 and size <= len(raw), "invalid index length")
        value = fields.read(size)
        ledger.require(len(value) == size, "truncated index")
        return value

    ledger.require(field() == b"GitLab Build Artifacts Metadata 0.0.2\n" and field() == b"{}"
                   and field() == b"assembled.bin", "unexpected artifact metadata")
    entry = ledger.decode(field())
    values = entry["size"], entry["zipped"], entry["crc"]
    ledger.require(not fields.read(1) and all(type(v) is int for v in values), "invalid metadata entry")
    return values


class History:
    def __init__(self, pipelines, checksums, state, owner):
        self.files = planned(pipelines, checksums, state, owner)
        self.parents = {str(parent) for path in self.files for parent in PurePosixPath(path).parents}
        self.seen = set()
        self.archives = {}
        self.indexes = {}

    def observe(self, archive, item):
        path = item.name
        if path not in self.files and path not in self.parents:
            return
        ledger.require(path not in self.seen, "duplicate CI member")
        self.seen.add(path)
        if path in self.parents:
            ledger.require(item.isdir(), "indirect CI directory")
            return
        member = self.files[path]
        ledger.require(item.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and item.sparse is None
                       and item.size > 0 and (member.size is None or member.size == item.size), "wrong CI member")
        with archive.extractfile(item) as stream:
            if member.kind == 3:
                trace_bytes(stream, member)
                return
            # One 64 KiB fixture and its single-entry index. Never unpack arbitrary files.
            ledger.require(item.size <= 1024 * 1024, "oversized producer file")
            data = stream.read()
        ledger.require(ledger.digest(data) == member.digest, "producer bytes differ from export")
        try:
            if member.kind == 1:
                self.archives[member.job] = zip_entry(data, member.assembled)
            else:
                self.indexes[member.job] = workhorse_entry(data)
        except (zipfile.BadZipFile, gzip.BadGzipFile, EOFError, zlib.error) as error:
            raise ValueError("invalid producer file") from error

    def summary(self):
        ledger.require(self.files.keys() <= self.seen, "missing CI member")
        ledger.require(self.archives == self.indexes and len(self.archives) == PIPELINES, "inconsistent CI index")
        return dict(ci_pipelines=len(self.archives), ci_jobs=sum(m.kind == 3 for m in self.files.values()),
                    ci_live_traces=sum(m.size is None for m in self.files.values()))
