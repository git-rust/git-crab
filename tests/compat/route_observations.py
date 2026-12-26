"""Measure four registered routes and the project dispatcher's unknown-slug control."""
import argparse
from contextlib import ExitStack
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
from urllib import request
from urllib.parse import quote, urlencode, urlsplit
from zipfile import ZipFile

from ci_artifact_refs import artifact_ref_path, definition
from ci_deployments import wait_for
from generic_packages import registry_request
from route_inventory import behavior
from run import PIN, api, disposable_server, git, smoke
from runner_execution import claim_job
from ci_job_protocol import upload_archive

ROOT = Path(__file__).resolve().parents[2]
BRANCH = "route/fixture"
FILE = "nested/value.txt"
CONTENT = b"route-probe\n"
DENIED = {401, 403, 404}
TASKS = json.loads((ROOT / "tests/fixtures/task-integrations.json").read_text())
SLUG, SECRET, OPTION, BRANCHES = next(row for row in TASKS if row[0] == "asana")
PROJECT = ("PUT", "/projects/:/integrations/" + SLUG)
GROUP = ("PUT", "/groups/:/integrations/" + SLUG)
ARTIFACT = ("GET", "/projects/:/jobs/artifacts/:/raw/*")
HEAD = ("HEAD", "/projects/:/repository/files/:")
FILE_HEADERS = {"file-path", "file-name", "size", "commit-id", "last-commit-id", "blob-id", "content-sha256", "ref"}


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def media(headers):
    # Never copy untrusted header values, even from a denial.
    name = headers.get("Content-Type", "").partition(";")[0].strip().lower()
    if name in ("application/json", "text/plain", "application/octet-stream", "text/html"):
        return name
    return "other" if name else "absent"


def checked(base, token, path, method="GET", data=None, expected=(200,)):
    status, result = api(base, token, path, method, data)
    assert status in expected, (method, status)
    return result


def integration(base, token, scope, side="forge", group=False):
    key = secrets.token_hex(18)
    option = "group" if group else BRANCHES
    body = {SECRET: key, OPTION: option, "push_events": not group}
    path = scope + "/integrations/" + SLUG

    def put(endpoint, credential, data):
        return registry_request(base, endpoint, credential, "PUT", json.dumps(data).encode(),
                                content_type="application/json")

    def snapshot(data):
        try:
            row = json.loads(data)
        except (ValueError, UnicodeError):
            row = None
        row = row if isinstance(row, dict) else {}
        return {"slug": row.get("slug") == SLUG, "active": row.get("active") is True,
                "events": row.get("push_events") is (not group),
                "properties": row.get("properties") == {OPTION: option},
                "redacted": key.encode() not in data}

    status, headers, raw = put(path, token, body)
    denied, _, refusal = put(path, None, body | {OPTION: "denied"})
    read, _, saved = registry_request(base, path, token)
    result = {"status": status, "response": snapshot(raw), "denied": denied,
              "headers": {"type": media(headers)}, "denial_redacted": key.encode() not in refusal,
              "persisted": {"status": read, **snapshot(saved)}}
    if not group:
        # CE has no PUT registration for an unknown slug. Keep its negative
        # observation with the concrete project route, never invent a signature.
        checkpoint(side, "unknown_slug")
        unknown = scope + "/integrations/not-a-fixture-integration"
        code, error_headers, error = put(unknown, token, body)
        forbidden, _, rejected = put(unknown, None, body)
        lookup, _, missing = registry_request(base, unknown, token)
        after, _, current = registry_request(base, path, token)
        result["unknown_slug"] = {
            "status": code, "headers": {"type": media(error_headers)}, "denied": forbidden,
            "response": {"empty": not error, "redacted": all(key.encode() not in data for data in (error, rejected, missing))},
            "persisted": {"lookup": lookup, "unchanged": after == read and current == saved},
        }
    return result


def checkpoint(side, step):
    # Fixed identifiers only. The compatibility driver discards all other output.
    print("ROUTE_STEP", side, step, flush=True)


def setup_job(base, token, project, scope, label, side):
    pipeline = definition("produce", label, CONTENT.decode().strip())
    checkpoint(side, "commit")
    commit = checked(base, token, scope + "/repository/commits", "POST", {
        "branch": BRANCH, "start_branch": project["default_branch"], "commit_message": "Route fixture",
        "actions": [{"action": "create", "file_path": path, "content": value}
                    for path, value in [(FILE, CONTENT.decode()), (".gitlab-ci.yml", pipeline)]],
    }, (201,))
    checkpoint(side, "runner")
    runner = checked(base, token, "/user/runners", "POST", {
        "runner_type": "project_type", "project_id": project["id"],
        "tag_list": [label], "run_untagged": False,
    }, (201,))
    try:
        search = scope + "/pipelines?" + urlencode({"ref": BRANCH, "sha": commit["id"]})
        checkpoint(side, "pipeline")
        runs = wait_for(lambda: checked(base, token, search), "pipeline")
        assert len(runs) == 1
        path = scope + f"/pipelines/{runs[0]['id']}"
        checkpoint(side, "jobs")
        jobs = wait_for(lambda: checked(base, token, path + "/jobs"), "job")
        assert len(jobs) == 1 and jobs[0]["name"] == "produce"
        checkpoint(side, "claim")
        job = claim_job(base, runner["token"], "s_" + secrets.token_hex(6))
        assert job["id"] == jobs[0]["id"]
        archive = io.BytesIO()
        with ZipFile(archive, "w") as data:
            data.writestr(FILE, CONTENT)
        payload = archive.getvalue()
        checkpoint(side, "upload")
        assert upload_archive(base, job["id"], job["token"], payload,
                              "?artifact_type=archive&artifact_format=zip") == 201
        checkpoint(side, "finish")
        status, _ = smoke.api(base, f"/api/v4/jobs/{job['id']}", None, "PUT",
                              {"token": job["token"], "state": "success"})
        assert status in (200, 202)
        checkpoint(side, "completion")
        wait_for(lambda: checked(base, token, path)["status"] == "success", "pipeline completion")
        checkpoint(side, "runner_cleanup")
        return commit["id"], job["id"], payload
    finally:
        checked(base, token, f"/runners/{runner['id']}", "DELETE", expected=(204,))


def artifact(base, token, scope, job, archive):
    path = scope + artifact_ref_path(BRANCH, "produce", FILE)
    status, headers, raw = registry_request(base, path, token)
    denied, _, rejection = registry_request(base, path)
    stored, _, payload = registry_request(base, scope + f"/jobs/{job}/artifacts", token)
    digest = hashlib.sha256(archive).hexdigest()
    expected = hashlib.sha256(f"{digest}:{FILE}".encode()).hexdigest()
    return {"status": status, "response": {"bytes": raw == CONTENT}, "denied": denied,
            "denial_redacted": CONTENT not in rejection,
            "headers": {"type": media(headers), "etag": match(headers.get("ETag"), f'"{expected}"')},
            "persisted": {"status": stored, "archive": payload == archive}}


def match(actual, expected):
    return "absent" if actual is None else "match" if actual == expected else "different"


def file_head(base, token, scope, commit):
    path = scope + "/repository/files/" + quote(FILE, safe="") + "?" + urlencode({"ref": BRANCH})
    before = checked(base, token, path)
    status, headers, body = registry_request(base, path, token, "HEAD")
    denied, denied_headers, _ = registry_request(base, path, None, "HEAD")
    read, after = api(base, token, path)
    expected = {"file-path": FILE, "file-name": FILE.split("/")[-1], "size": str(len(CONTENT)),
                "commit-id": commit, "last-commit-id": commit, "blob-id": before["blob_id"],
                "content-sha256": hashlib.sha256(CONTENT).hexdigest(), "ref": BRANCH}
    return {"status": status, "response": {"empty": not body}, "denied": denied,
            "denial_redacted": all("X-Gitlab-" + key not in denied_headers for key in expected),
            "headers": {key: match(headers.get("X-Gitlab-" + key), value) for key, value in expected.items()},
            "persisted": {"status": read, "unchanged": before == after}}


def observe(base, token, side):
    label = "routes-" + secrets.token_hex(8)
    with ExitStack() as cleanup:
        checkpoint(side, "group_create")
        group = checked(base, token, "/groups", "POST", {
            "name": label, "path": label, "visibility": "private",
        }, (201,))
        group_scope = f"/groups/{group['id']}"
        cleanup.callback(checked, base, token, group_scope, "DELETE", expected=(202, 204))
        checkpoint(side, "project_create")
        project = checked(base, token, "/projects", "POST", {
            "name": label, "visibility": "private", "initialize_with_readme": True,
            "auto_devops_enabled": False,
        }, (201,))
        scope = f"/projects/{project['id']}"
        cleanup.callback(checked, base, token, scope, "DELETE", expected=(202, 204))
        assert group["visibility"] == project["visibility"] == "private"
        commit, job, archive = setup_job(base, token, project, scope, label, side)
        # Activate push integrations only after the fixture's last commit.
        checkpoint(side, "file_head")
        head = file_head(base, token, scope, commit)
        checkpoint(side, "artifact")
        entry = artifact(base, token, scope, job, archive)
        checkpoint(side, "project")
        project_settings = integration(base, token, scope, side)
        checkpoint(side, "group")
        group_settings = integration(base, token, group_scope, side, group=True)
        checkpoint(side, "cleanup")
        return {HEAD: head, ARTIFACT: entry, PROJECT: project_settings, GROUP: group_settings}


def checks(probe, row):
    """Report each strict control separately, without echoing any measured value."""
    if probe == "unknown_slug":
        return {"status": row["status"] in (400, 404), "denied": row["denied"] in DENIED,
                "response": row["response"]["redacted"] is True,
                "persisted": row["persisted"]["lookup"] in (400, 404) and row["persisted"]["unchanged"] is True}
    required = {"status": row["status"] == 200, "denied": row["denied"] in DENIED,
                "denial_redacted": row["denial_redacted"] is True}
    if probe == "file_head":
        headers = dict.fromkeys(FILE_HEADERS, "match")
        body, persisted = {"empty": True}, {"status": 200, "unchanged": True}
    elif probe == "artifact":
        headers = {"type": "text/plain", "etag": "match"}
        body, persisted = {"bytes": True}, {"status": 200, "archive": True}
    else:
        headers = {"type": "application/json"}
        body = dict.fromkeys(("slug", "active", "events", "properties", "redacted"), True)
        persisted = body | {"status": 200}
    # Keep JSON booleans distinct from integers, including in the read-back.
    return required | {"headers": row["headers"] == headers,
                       "response": same(row["response"], body),
                       "persisted": same(row["persisted"], persisted)}


def same(first, second):
    return json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def probe_result(name, forge, ce):
    def failures(row):
        return [field for field, ok in checks(name, row).items() if not ok]

    result = {"name": name, "forge_failed": failures(forge)}
    if ce is not None:
        result["ce_failed"] = failures(ce)
        fields = ("status", "response", "headers", "denied", "denial_redacted", "persisted")
        result["different"] = [field for field in fields if not same(ce.get(field), forge.get(field))]
        if "headers" in result["different"]:
            result["different_headers"] = [key for key in sorted(FILE_HEADERS | {"type", "etag"})
                                           if ce["headers"].get(key) != forge["headers"].get(key)]
    result["passed"] = not any(result.get(key) for key in ("ce_failed", "forge_failed", "different"))
    print("PASS" if result["passed"] else "FAIL", name, flush=True)
    return result


def clean_revision():
    if git(ROOT, "status", "--porcelain"):
        raise ValueError("dirty checkout")
    return git(ROOT, "rev-parse", "HEAD")


def binary_digest():
    with open(smoke.BINARY, "rb") as binary:
        return hashlib.file_digest(binary, "sha256").hexdigest()


def reference(base, token, username):
    if (not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}", base)
            or not urlsplit(base).port or not token or not username):
        raise ValueError("expected a disposable CE endpoint")
    version = checked(base, token, "/version")
    if (version["version"] != "19.6.2" or version["revision"] not in (PIN, PIN[:11])
            or version["enterprise"] is not False or checked(base, token, "/user")["username"] != username):
        raise ValueError("wrong CE revision, edition or account")
    return observe(base, token, "ce")


def compare(forge, ce, revision, digest):
    cases = []
    failed = False
    for name, signature in (("project", PROJECT), ("group", GROUP), ("artifact", ARTIFACT), ("file_head", HEAD)):
        method, template = signature
        case = {"method": method, "template": template, "forge": forge[signature]}
        current = forge[signature].copy()
        reference = ce[signature].copy() if ce is not None else None
        if reference is not None:
            case["ce"] = ce[signature]
        if signature == PROJECT:
            unknown = current.pop("unknown_slug")
            expected = reference.pop("unknown_slug") if reference is not None else None
        probes = [probe_result(name, current, reference)]
        if signature == PROJECT:
            probes.append(probe_result("unknown_slug", unknown, expected))
        case["probes"] = probes
        cases.append(case)
        # A failed reference blocks credit for its own route. Keep measuring
        # independent routes and retain every failed comparison in the report.
        failed |= any(not probe["passed"] for probe in probes)
        if reference is not None:
            failed |= behavior(case) != "verified"
    return {"forge_revision": revision, "forge_binary_sha256": digest,
            "ce_revision": PIN if ce is not None else None, "cases": cases}, int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-ce", help="Also write to a pinned disposable CE on loopback")
    parser.add_argument("--output", type=Path, required=True, help="New evidence file outside this tree")
    args = parser.parse_args()
    if not __debug__ or args.output.exists() or args.output.resolve().is_relative_to(ROOT):
        parser.error("Use enabled assertions and a new output file outside this checkout")
    request.install_opener(request.build_opener(request.ProxyHandler({}), NoRedirect()))
    # Keep CE credentials out of local cluster and server subprocesses.
    token, username = os.environ.pop("QA_TOKEN", ""), os.environ.pop("QA_USERNAME", "")
    checkpoint("forge", "startup")
    revision = clean_revision() if args.disposable_ce else None
    digest = binary_digest()
    with disposable_server(None, prefix="routes-") as (_, _, base, _, owner):
        forge = observe(base, owner, "forge")
    if args.disposable_ce:
        checkpoint("ce", "identity")
    ce = reference(args.disposable_ce, token, username) if args.disposable_ce else None
    if digest != binary_digest() or (revision and clean_revision() != revision):
        raise ValueError("changed candidate")
    checkpoint("both", "compare")
    report, status = compare(forge, ce, revision, digest)
    checkpoint("both", "report")
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2)
        output.write("\n")
    return status


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        # Never echo HTTP errors, account identifiers, subprocess logs or URLs.
        raise SystemExit("Route fixture failed: " + type(error).__name__) from None
