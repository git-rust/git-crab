"""Rehearse CE external diff storage on a separate, disposable private project."""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
import tempfile

import ce_import as trial
from ce_lab import VERSION, disposable, require, run
import ce_review_control as control
import ce_review_history as reviews

EXPORTER = trial.ROOT / "tools/ce/migration/export-project-external-diffs.rb"
ORIGINAL = "rails-export.ndjson"
MANIFEST = "external-diffs.ndjson"
STORE = "/tmp/review-external"


def compare(row, details, records, read_blob, directory):
    """Match the two CE objects to SQL, REST and the ordered Git inventory."""
    require(len(records) == 2)
    prepared = []
    for saved, detail, record in zip(row["inline_diffs"], reversed(details), records, strict=True):
        version = saved["id"]
        require(type(version) is int and version > 0 and saved["stored_externally"] is True)
        name = f"external-diff-{version}.bin"
        require(control.same_payload([record[key] for key in ("source_project", "source_review", "version_id", "blob")],
                                     [row["target_project_id"], row["id"], version, name]))
        for key in ("base_commit_sha", "start_commit_sha", "head_commit_sha"):
            require(record[key] == saved[key])
        exported = datetime.fromisoformat(record["created_at"])
        source = datetime.fromisoformat(saved["created_at"])
        require(exported == datetime.fromisoformat(detail["created_at"])
                and exported in (source, reviews.milliseconds(saved["created_at"])))
        metadata = record["metadata"]
        for key in ("state", "patch_id_sha", "real_size"):
            require(metadata[key] == saved[key])
        control.check_commits(metadata, control.version_commits(detail))
        require([item["id"] for item in metadata["commits"]] == saved["commits"])
        sql_file, = saved["files"]
        file, = metadata["files"]
        expected, = detail["diffs"]
        blob = read_blob(name)
        require(len(blob) > 0 and type(record["size"]) is int and record["size"] == len(blob)
                and record["sha256"] == sha256(blob).hexdigest() and blob == expected["diff"].encode()
                and sql_file["diff"] is None and control.same_payload(sql_file | {"diff": expected["diff"]}, expected))
        require(control.same_payload(file, {k: v for k, v in expected.items() if k != "diff"}
                                     | {"offset": 0, "size": len(blob), "binary": False}))
        (directory / name).write_bytes(blob)
        # CE REST can truncate the SQL timestamp to milliseconds. The import
        # and strict audit need all six digits even when the object is intact.
        prepared.append(record | {"created_at": saved["created_at"]})
        sql_file["diff"] = blob.decode()
    return prepared


def export(directory, cid, row, details):
    project = row["target_project_id"]
    require(type(project) is int and project > 0 and re.fullmatch("[a-f0-9]{64}", cid))
    settings = f"ENV['FORGE_SOURCE_PROJECT_ID'] = '{project}'\nENV['FORGE_EXTERNAL_DIFF_DIR'] = '{STORE}'\n"
    run("docker", "exec", "-i", cid, "gitlab-rails", "runner", "-",
        data=settings.encode() + EXPORTER.read_bytes(), timeout=240)

    def read(name):
        # Both known patches are plain ASCII. Never use a manifest-supplied path.
        return run("docker", "exec", cid, "cat", f"{STORE}/{name}").encode()

    data = read(MANIFEST)
    original = directory / ORIGINAL
    original.write_bytes(data)
    original.chmod(0o400)
    records = [json.loads(line) for line in data.splitlines()]
    prepared = compare(row, details, records, read, directory)
    (directory / MANIFEST).write_text("".join(json.dumps(item) + "\n" for item in prepared))


def capture(directory, private, cid):
    sys.path.insert(0, str(trial.ROOT / "tests/compat"))
    from ci_migration_drain import wire

    base = private["FORGE_TEST_CE_URL"]
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and re.fullmatch("[a-f0-9]{64}", cid))

    def owner(*args, **kwargs):
        return wire(base, private["QA_TOKEN"], *args, **kwargs)

    def peer(*args, **kwargs):
        return wire(base, private["QA_PEER_TOKEN"], *args, **kwargs)

    actor, admin = peer("/user")["id"], owner("/user")["id"]
    project = owner("/projects", "POST", {"name": control.PROJECT, "visibility": "private",
                                        "initialize_with_readme": True, "auto_devops_enabled": False}, 201)["id"]
    owner(f"/projects/{project}/members", "POST", {"user_id": actor, "access_level": 30}, 201)
    sql = ["docker", "exec", "-i", cid, "gitlab-psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
           "-d", "gitlabhq_production"]
    _, _, paths = reviews.capture(directory, private, owner, peer, sql, project, actor, admin, retained=True,
                                  read_external=lambda row, details: export(directory, cid, row, details))
    return trial.check_outsider(base, private["QA_TOKEN"], admin, actor, paths, tagged_only=True)


def exercise():
    revision, binary = trial.candidate()
    helper = run("git", "rev-parse", "HEAD:tools/ce").strip()
    require(re.fullmatch("[a-f0-9]{40}", helper) and run("git", "-C", "tools/ce", "rev-parse", "HEAD").strip() == helper)
    with tempfile.TemporaryDirectory(prefix="ci-", dir="/tmp") as work:
        directory = Path(work)
        with disposable(peer=True, with_container=True, external_diffs=True) as (private, cid):
            denied = capture(directory, private, cid)
        original = (directory / ORIGINAL).read_bytes()
        result = control.target(directory, trial.target_env(directory, private), trial.BINARY,
                                external=directory / MANIFEST)
        require((directory / ORIGINAL).read_bytes() == original)
    require((revision, binary) == trial.candidate() and type(denied) is int and denied == 10
            and control.same_payload(result, trial.TAGGED))
    print(json.dumps(dict(candidate=revision, binary_sha256=binary, ce=VERSION[0], revision=VERSION[1],
                          helper=helper, ce_outsider_denied_reads=denied, external_review=result,
                          missing_blob_rejected=True, bad_blob_checksum_rejected=True)))


if __name__ == "__main__":
    try:
        exercise()
    except Exception as error:
        if sites := trial.failure_sites(error):
            print("External review check failed at", sites, file=sys.stderr)
        sys.exit("Isolated CE external review comparison failed.")
