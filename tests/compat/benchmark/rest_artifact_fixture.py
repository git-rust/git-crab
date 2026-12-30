"""Four inert push pipelines on a temporary GitCrab, driven by local protocol calls."""

from io import BytesIO
import time
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_STORED

import ledger
import pipelines_contract as ci
from rest_archive import exchange
import runner_data as runner

GROUP = "t02-job-artifacts"
PATH = GROUP + "/sample"
FEATURE = "topic/qa"
MEMBER = "assembled.bin"
NESTED = "build/a + b/assembled.bin"
EMPTY = "build/empty.bin"
# The newer failed pipeline still has an archive. The older successful pipeline
# alone has the retired job, which requires the opt-in recent pipeline search.
SHAS = {"old": "e0daf28b16a8dce8375aa1073d7e8c481678a500", "latest": "c484ffd2e82b04be0531ae88563563bdd4dad486",
        "topic": "dbbab5f9a9baf4757ae0c3ba06a878ddd3a64275", "failed": "25992c572855430a05d2e446412e72df66c6efa4"}
PUSHES = {
    "old": ("main", ("producer", "retired"), "success"),
    "latest": ("main", ("producer", "sidecar"), "success"),
    "topic": (FEATURE, ("producer",), "success"),
    "failed": ("main", ("producer",), "failed"),
}


def config(revision):
    return "".join(f"{job}:\n  tags: [receipt]\n  script: ':'\n  artifacts:\n"
                   "    when: always\n    paths: [assembled.bin, build/]\n"
                   for job in PUSHES[revision][1])


def files(key):
    revision, job = key
    ledger.require(job in PUSHES[revision][1], "unknown job fixture")
    # Equal lengths make a wrong selection indistinguishable by size alone.
    return {path: bytes.fromhex(ledger.digest(ledger.encode([key, path]))) * 64
            for path in (MEMBER, NESTED)} | {EMPTY: b""}


def archive(key):
    stream = BytesIO()
    with ZipFile(stream, "w") as z:
        for path, payload in files(key).items():
            z.writestr(ZipInfo(path), payload)
    return stream.getvalue()


def layout(raw, key):
    """Inspect the small stored entries in memory without extracting any paths."""
    if len(raw) != len(archive(key)):
        return False
    expected = files(key)
    try:
        with ZipFile(BytesIO(raw)) as z:
            if z.namelist() != list(expected):
                return False
            for info in z.infolist():
                data = expected[info.filename]
                if (info.compress_type != ZIP_STORED or info.flag_bits or info.orig_filename != info.filename
                        or info.file_size != len(data) or info.compress_size != len(data) or z.read(info) != data):
                    return False
    except (BadZipFile, ValueError, OSError, EOFError, NotImplementedError):
        return False
    return True


def multipart(key):
    prefix = (b'--bench\r\nContent-Disposition: form-data; name="file"; filename="artifacts.zip"\r\n'
              b"Content-Type: application/zip\r\n\r\n")
    return prefix + archive(key) + b"\r\n--bench--\r\n"


def manifest():
    return {revision: dict(ref=ref, sha=SHAS[revision], status=status, config=config(revision),
                           jobs={name: ledger.digest(archive((revision, name))) for name in jobs})
            for revision, (ref, jobs, status) in PUSHES.items()}


def commit(root, git, revision):
    env = git._environment(root)
    if revision == "old":
        root.mkdir()
        git._local(root, env, "init", "--object-format=sha1", "--template=", "-b", "main")
    elif revision == "topic":
        git._local(root, env, "checkout", "-b", FEATURE)
    elif revision == "failed":
        git._local(root, env, "checkout", "main")
    (root / ".gitlab-ci.yml").write_text(config(revision))
    (root / "revision").write_text(revision + "\n")
    git._local(root, env, "add", ".gitlab-ci.yml", "revision")
    git._local(root, env, "commit", "-m", revision)
    sha = git._local(root, env, "rev-parse", "HEAD").decode().strip()
    ledger.require(sha == SHAS[revision], "changed artifact fixture revision")
    return sha


def claim(origin, registration, pid, sha, ref, pending):
    payload = dict(token=registration, system_id=runner.MANAGER, info=runner.INFO)
    # Push processing can finish after the Git transport has returned.
    for attempt in range(21):
        status, _, raw = exchange(origin, "POST", runner.target("poll"),
                                  {"Content-Type": "application/json"}, ledger.encode(payload))
        if status != 204 or raw or attempt == 20:
            break
        time.sleep(0.25)
    ledger.require(status == 201, "no artifact assignment")
    job = ledger.decode(raw)
    info = job["job_info"]
    ledger.require(ci.positive(job["id"]) and ci.positive(info["pipeline_id"])
                   and ci.matches(info, dict(project_id=pid)) and info["name"] in pending
                   and ci.matches(job["git_info"], dict(sha=sha, ref=ref))
                   and isinstance(job["token"], str) and job["token"].strip(), "wrong artifact assignment")
    return job["id"], info["name"], info["pipeline_id"], job["token"]


def finish(origin, key, jid, token, state):
    headers = {"JOB-TOKEN": token, "Content-Type": "multipart/form-data; boundary=bench"}
    status, _, _ = exchange(origin, "POST", runner.target("upload", jid), headers, multipart(key))
    ledger.require(status == 201, "missing job archive")
    complete(origin, jid, token, state)


def complete(origin, jid, token, state):
    payload = dict(token=token, state=state)
    if state == "failed":
        payload.update(failure_reason="script_failure")
    status, _, _ = exchange(origin, "PUT", runner.target("update", jid),
                            {"Content-Type": "application/json"}, ledger.encode(payload))
    ledger.require(status == 200, "incomplete artifact job")


def seed(api, origin, owner, pid, handles, source, git, remote):
    coordinate(api, origin, owner, pid, handles, source, git, remote, PATH, PUSHES, commit, finish)


def coordinate(api, origin, owner, pid, handles, source, git, remote, path, pushes, make_commit, submit):
    root = source.parent / "artifact-git"
    runner_row = api(origin, owner, "/user/runners",
                     dict(runner_type="project_type", project_id=pid, tag_list=["receipt"],
                          run_untagged=False, paused=False, description="Synthetic"))
    ledger.require(ci.positive(runner_row["id"]) and isinstance(runner_row["token"], str)
                   and runner_row["token"].strip(), "missing local coordinator registration")
    jobs, pipelines, refs = {}, {}, {}
    previous = 0
    for revision, (ref, names, state) in pushes.items():
        sha = make_commit(root, git, revision)
        branch = "refs/heads/" + ref
        remote(origin, owner, root, "push", git._remote(origin.base, path), sha + ":" + branch)
        refs[branch] = sha
        pending = set(names)
        while pending:
            jid, name, pipeline, token = claim(origin, runner_row["token"], pid, sha, ref, pending)
            key = revision, name
            ledger.require(jid not in jobs.values() and pipeline > previous
                           and pipelines.setdefault(revision, (pipeline, sha)) == (pipeline, sha),
                           "ambiguous artifact history")
            jobs[key] = jid
            pending.remove(name)
            submit(origin, key, jid, token, state)
        previous = pipelines[revision][0]
    handles.update(jobs=jobs, pipelines=pipelines, refs=refs, runner=runner_row["id"])


def verify(origin, owner, pid, handles):
    def get(path):
        status, fields, raw = exchange(origin, "GET", path, {"PRIVATE-TOKEN": owner})
        ledger.require(status == 200 and "location" not in fields, "missing artifact control")
        return raw

    for revision, (ref, names, state) in PUSHES.items():
        pipeline, sha = handles["pipelines"][revision]
        row = ledger.decode(get(runner.target("pipeline", pid, pipeline)))
        ledger.require(ci.matches(row, dict(id=pipeline, project_id=pid, sha=sha, ref=ref,
                                            source="push", status=state)), "wrong pipeline")
        rows = ledger.decode(get(runner.target("pipeline_jobs", pid, pipeline)))
        ledger.require(isinstance(rows, list) and len(rows) == len(names), "wrong pipeline size")
        for name in names:
            key = revision, name
            jid = handles["jobs"][key]
            expected = dict(id=jid, name=name, status=state, ref=ref)
            raw = archive(key)
            ledger.require(any(ci.matches(job, expected) and ci.matches(job.get("runner"), dict(id=handles["runner"]))
                               and ci.matches(job.get("pipeline"), dict(id=pipeline, sha=sha))
                               and ci.matches(job.get("artifacts_file"), dict(filename="artifacts.zip", size=len(raw)))
                               for job in rows), "wrong artifact metadata")
            download = runner.target("archive", pid, jid)
            ledger.require(get(download) == raw and get(download + "/" + MEMBER) == files(key)[MEMBER],
                           "artifact content differs by job ID")
