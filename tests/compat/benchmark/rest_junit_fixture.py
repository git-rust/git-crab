"""Local push pipelines and deterministic gzip members for T02 test reports."""

from gzip import GzipFile
from io import BytesIO

import ledger
import pipelines_contract as ci
import rest_artifact_fixture as coordinator
import runner_data as runner

GROUP = "t02-reports"
PATH = GROUP + "/sample"
PUSHES = {
    "baseline": ("main", ("plain",), "success"),
    "mixed": ("main", ("audit", "lint", "unit"), "failed"),
    "topic": ("topic/qa", ("unit",), "success"),
    "broken": ("topic/broken", ("invalid",), "success"),
}
SHAS = {
    "baseline": "134f32f961dc126bcf252ae5971de5bb8222d887",
    "mixed": "c0b78a2295ff936277fa7451c72162dc255bc82c",
    "topic": "8d3f0872e2be6ecc487042af9add58ccf3946d05",
    "broken": "db7f5ab1202f0995e4d81d0aec7dd6dda727a0e2",
}
ACCESS = {"audit": "developer", "lint": "maintainer"}
XML = {
    ("mixed", "audit"): (b"""<testsuite name="third-party" time="5.25">
        <testcase name="policy" classname="Audit" time="2"><system-out>audit log</system-out></testcase>
    </testsuite>""",),
    ("mixed", "lint"): (b"""<testsuite name="internal">
        <testcase name="style" file="check.py" time="0.125"/>
        <testcase name="check" file="check.py" time="0.875"/>
    </testsuite>""",),
    ("mixed", "unit"): (b"""<testsuites time="7.5">
      <testsuite name="api">
        <testcase name="ok" classname="API" file="api.py" time="0.5"/>
        <testcase name="ignored" time="0"><skipped>later</skipped></testcase>
        <testcase name="bad" classname="API" time="1"><failure>a &amp; b</failure>
          <system-out>out</system-out><system-err>err</system-err></testcase>
      </testsuite>
      <testsuite name="io"><testcase name="read" time="0.25"><error>offline</error></testcase></testsuite>
    </testsuites>""",),
    ("topic", "unit"): (
        b'<testsuite name="first" time="2.5"><testcase name="ok" classname="API" time="0.25"/></testsuite>',
        b'<testsuite name="second"><testcase name="ok" classname="API" time="0.5"/></testsuite>',
    ),
    ("broken", "invalid"): (b"",),
}


def config(revision):
    lines = ["stages: [verify, publish]"]
    for name in PUSHES[revision][1]:
        stage = "publish" if name == "unit" else "verify"
        lines.extend((name + ":", "  stage: " + stage, "  tags: [receipt]", "  script: ':'"))
        if (revision, name) in XML:
            lines.append("  artifacts:")
            if name in ACCESS:
                lines.append("    access: " + ACCESS[name])
            lines.extend(("    reports:", "      junit: report.xml"))
    return "\n".join(lines) + "\n"


def content(key):
    stream = BytesIO()
    for member in XML[key]:
        with GzipFile(fileobj=stream, mode="wb", mtime=0, compresslevel=0) as gzip:
            gzip.write(member)
    return stream.getvalue()


def manifest():
    return {revision: dict(ref=ref, sha=SHAS[revision], status=state, config=config(revision),
                           members={name: [ledger.digest(xml) for xml in XML.get((revision, name), ())] for name in names})
            for revision, (ref, names, state) in PUSHES.items()}


def commit(root, git, revision):
    env = git._environment(root)
    if revision == "baseline":
        root.mkdir()
        git._local(root, env, "init", "--object-format=sha1", "--template=", "-b", "main")
    elif revision != "mixed":
        git._local(root, env, "checkout", "-b", PUSHES[revision][0], "main")
    (root / ".gitlab-ci.yml").write_text(config(revision))
    git._local(root, env, "add", ".gitlab-ci.yml")
    git._local(root, env, "commit", "-m", revision)
    sha = git._local(root, env, "rev-parse", "HEAD").decode().strip()
    ledger.require(sha == SHAS[revision], "wrong JUnit input revision")
    return sha


def job_state(key, state):
    return "success" if key[1] in ACCESS else state


def finish(origin, key, jid, token, state):
    if key in XML:
        media = "multipart/form-data; boundary=reports"
        headers = {"JOB-TOKEN": token, "Content-Type": media}
        prefix = (b'--reports\r\nContent-Disposition: form-data; name="file"; filename="junit.xml.gz"\r\n'
                  b"Content-Type: application/gzip\r\n\r\n")
        target = f"/api/v4/jobs/{jid}/artifacts?artifact_type=junit&artifact_format=gzip"
        payload = prefix + content(key) + b"\r\n--reports--\r\n"
        status, _, _ = coordinator.exchange(origin, "POST", target, headers, payload)
        ledger.require(status == 201, "missing JUnit upload")
    coordinator.complete(origin, jid, token, job_state(key, state))


def seed(api, origin, owner, pid, handles, source, git, remote):
    coordinator.coordinate(api, origin, owner, pid, handles, source, git, remote, PATH, PUSHES, commit, finish)


def verify(origin, owner, pid, handles):
    def get(path):
        status, fields, raw = coordinator.exchange(origin, "GET", path, {"PRIVATE-TOKEN": owner})
        ledger.require(status == 200 and "location" not in fields, "missing pipeline control")
        return raw

    details = {}
    for revision, (ref, names, state) in PUSHES.items():
        pipeline, sha = handles["pipelines"][revision]
        row = ledger.decode(get(runner.target("pipeline", pid, pipeline)))
        ledger.require(ci.matches(row, dict(id=pipeline, project_id=pid, sha=sha, ref=ref,
                                            source="push", status=state)) and ci.positive(row["iid"]), "wrong pipeline")
        details[revision] = row
        rows = ledger.decode(get(runner.target("pipeline_jobs", pid, pipeline)))
        ledger.require(isinstance(rows, list) and len(rows) == len(names), "wrong pipeline size")
        for name in names:
            key = revision, name
            jid = handles["jobs"][key]
            expected = dict(id=jid, name=name, status=job_state(key, state), ref=ref)
            job, = (job for job in rows if ci.matches(job, expected))
            ledger.require(ci.matches(job["runner"], dict(id=handles["runner"]))
                           and ci.matches(job["pipeline"], dict(id=pipeline, sha=sha)), "wrong report owner")
            reports = [entry for entry in job["artifacts"] if entry["file_type"] == "junit"]
            if key not in XML:
                ledger.require(not reports, "unexpected report")
                continue
            raw = content(key)
            meta = dict(filename="junit.xml.gz", size=len(raw), file_format="gzip")
            ledger.require(len(reports) == 1 and ci.matches(reports[0], meta)
                           and get(runner.target("archive", pid, jid) + "?file_type=junit") == raw,
                           "different JUnit member")
    return details
