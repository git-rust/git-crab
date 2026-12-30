"""Six local jobs with distinct archives, byte-for-byte logs and known expiry windows."""

from datetime import datetime, timedelta, timezone
import time
import zlib

import ledger
import pipelines_contract as ci
import rest_artifact_fixture as source
from rest_attempt_fixture import JOB_FIELDS
import runner_data as runner

GROUP = "t02-cleanup"
PATH = GROUP + "/sample"
OLD, RETIRED = ("old", "producer"), ("old", "retired")
LATEST, SIDECAR = ("latest", "producer"), ("latest", "sidecar")
TOPIC, FAILED = ("topic", "producer"), ("failed", "producer")
KEYS = (OLD, RETIRED, LATEST, SIDECAR, TOPIC, FAILED)
EXPIRY = "&expire_in=1%20day"


def trace(key):
    return f"receipt {key[0]}/{key[1]}\n".encode()


def submit(origin, key, jid, token, state):
    raw = trace(key)
    headers = {"JOB-TOKEN": token, "Content-Type": "text/plain", "Content-Range": f"0-{len(raw)-1}"}
    status, _, _ = source.exchange(origin, "PATCH", runner.target("append", jid), headers, raw)
    ledger.require(status == 202, "missing job log")
    media = {"JOB-TOKEN": token, "Content-Type": "multipart/form-data; boundary=bench"}
    status, _, _ = source.exchange(origin, "POST", runner.target("upload", jid) + EXPIRY, media, source.multipart(key))
    ledger.require(status == 201, "missing job archive")
    payload = dict(token=token, state=state, output=dict(bytesize=len(raw), checksum=f"crc32:{zlib.crc32(raw):08x}"))
    if state == "failed":
        payload.update(failure_reason="script_failure")
    status, _, _ = source.exchange(origin, "PUT", runner.target("update", jid),
                                   {"Content-Type": "application/json"}, ledger.encode(payload))
    ledger.require(status == 200, "trace or job completion not acknowledged")


def seed(api, origin, owner, pid, handles, root, git, remote):
    handles["begin"] = datetime.now(timezone.utc)
    source.coordinate(api, origin, owner, pid, handles, root, git, remote, PATH, source.PUSHES, source.commit, submit)
    handles["end"] = datetime.now(timezone.utc)
    ledger.require(handles["jobs"].keys() == set(KEYS), "missing job in cleanup fixture")


def shape(row):
    if not isinstance(row, dict):
        return False
    keys = set(JOB_FIELDS)
    if row.get("status") == "failed":
        keys.add("failure_reason")
    if "artifacts_file" in row:
        keys.add("artifacts_file")
    return (row.keys() == keys and ci.positive(row["id"]) and row["status"] in ("success", "failed")
            and isinstance(row["artifacts"], list)
            and all(isinstance(row[k], dict) for k in ("pipeline", "runner", "commit", "user"))
            and all(ci.stamp(row[k]) for k in ("created_at", "started_at", "finished_at")))


def inventory(key):
    file = dict(filename="artifacts.zip", size=len(source.archive(key)))
    logs = dict(filename="job.log", size=len(trace(key)), file_type="trace", file_format="raw")
    return dict(artifacts_file=file, artifacts=[dict(file, file_type="archive", file_format="zip"), logs])


def fresh(row, key, ids, handles, base):
    if not shape(row):
        return False
    revision, name = key
    ref, _, state = source.PUSHES[revision]
    pipeline, sha = handles["pipelines"][revision]
    jid = handles["jobs"][key]
    expected = dict(id=jid, name=name, stage="test", status=state, ref=ref, tag=False, erased_at=None,
                    web_url=f"{base}/{PATH}/-/jobs/{jid}", tag_list=["receipt"], **inventory(key))
    if state == "failed":
        expected["failure_reason"] = "script_failure"
    deadline = ci.stamp(row["artifacts_expire_at"])
    return (deadline is not None and handles["begin"] <= handles["end"] < deadline
            and handles["begin"] - timedelta(seconds=1) <= deadline - timedelta(days=1)
            <= handles["end"] + timedelta(seconds=1)
            and ci.matches(row, expected) and ci.matches(row["runner"], dict(id=handles["runner"]))
            and ci.matches(row["user"], dict(id=ids["owner"], username="swap-lab"))
            and ci.matches(row["commit"], dict(id=source.SHAS[revision]))
            and ci.matches(row["pipeline"], dict(id=pipeline, sha=sha, ref=ref, status=state,
                                                 source="push", project_id=ids["project"])))


def get(origin, owner, path):
    status, fields, raw = source.exchange(origin, "GET", path, {"PRIVATE-TOKEN": owner})
    ledger.require("location" not in fields, "unexpected redirect in cleanup control")
    return status, raw


def jobs(origin, owner, pid, handles):
    status, raw = get(origin, owner, runner.target("jobs", pid))
    rows = ledger.decode(raw)
    ledger.require(status == 200 and isinstance(rows, list) and all(map(shape, rows))
                   and [job["id"] for job in rows] == sorted(handles["jobs"].values(), reverse=True),
                   "changed project job inventory")
    index = {job["id"]: job for job in rows}
    return {key: index[handles["jobs"][key]] for key in KEYS}


def removed(status, raw):
    return status == 404 and ledger.decode(raw) == {"message": "Not found"}


def collect(origin, owner, pid, handles):
    # The archive row may outlive download access until the 30-second sweeper runs.
    for key in (OLD, RETIRED):
        path = runner.target("archive", pid, handles["jobs"][key]) + "/" + source.MEMBER
        ledger.require(removed(*get(origin, owner, path)), "expired entry still accessible")
    deadline = time.monotonic() + 45
    while True:
        current = jobs(origin, owner, pid, handles)
        released = [current[key] for key in (OLD, RETIRED)]
        ledger.require(all("artifacts_file" not in job for job in released), "missing project expiry")
        if all(not any(a["file_type"] == "archive" for a in job["artifacts"]) for job in released):
            return current
        ledger.require(time.monotonic() < deadline, "project collection timed out")
        time.sleep(0.5)


def transition(before, after, effect=None, key=None, start=None, end=None):
    if before.keys() != after.keys() or after.keys() != set(KEYS):
        return False
    if effect is not None and (key not in KEYS or effect not in {"keep", "bulk", "remove", "erase"}):
        return False
    if effect in ("keep", "remove") and "artifacts_file" not in before[key]:
        return False
    if effect == "keep" and before[key]["artifacts_expire_at"] is None:
        return False
    if effect == "bulk" and any("artifacts_file" not in before[k] for k in (OLD, RETIRED)):
        return False
    if effect == "erase" and (start is None or end is None or start > end or before[key]["erased_at"] is not None
                              or not any(a["file_type"] == "trace" for a in before[key]["artifacts"])):
        return False
    for k, old in before.items():
        row = after[k]
        expected = dict(old)
        if effect == "keep" and k == key:
            expected["artifacts_expire_at"] = None
        if (effect == "bulk" and k in (OLD, RETIRED)) or (effect in ("remove", "erase") and k == key):
            expected.pop("artifacts_file", None)
            expected["artifacts"] = [a for a in old["artifacts"] if a["file_type"] == "trace"]
        if effect == "erase" and k == key:
            stamp = ci.stamp(row.get("erased_at"))
            if not stamp or not start - timedelta(seconds=1) <= stamp <= end + timedelta(seconds=1):
                return False
            expected.update(artifacts=[], erased_at=row["erased_at"], artifacts_expire_at=None)
        if ledger.encode(expected) != ledger.encode(row):
            return False
    return True


def verify(origin, owner, pid, records, keys):
    for key in keys:
        row = records[key]
        jid = row["id"]
        status, raw = get(origin, owner, runner.target("job", pid, jid))
        ledger.require(status == 200 and ledger.encode(ledger.decode(raw)) == ledger.encode(row),
                       "job detail and inventory disagree")
        status, raw = get(origin, owner, runner.target("trace", pid, jid))
        ledger.require(status == 200 and raw == (trace(key) if row["erased_at"] is None else b""), "wrong job log")
        path = runner.target("archive", pid, jid)
        status, raw = get(origin, owner, path)
        entry, content = get(origin, owner, path + "/" + source.MEMBER)
        if "artifacts_file" in row:
            ledger.require(status == entry == 200 and raw == source.archive(key) and source.layout(raw, key)
                           and content == source.files(key)[source.MEMBER], "wrong retained archive")
        else:
            ledger.require(removed(status, raw) and removed(entry, content), "removed archive still available")
