"""T02 HEAD metadata for a private nested file and its blame endpoint."""
import hashlib
from urllib.parse import quote

import ledger
import rest
import rest_client as client
import rest_requests as plan

FILE = "HEAD /projects/:id/repository/files/:file_path"
ROUTES = {FILE: "file", FILE + "/blame": "blame"}
MODE = "single_engine_file_head"
FIXTURE = "private-nested-file"
STATE = "one-nonexecutable-blob"
PATH = "docs/T02 guide.txt"
CONTENT = b"first line\nsecond line\n"
BLOB = hashlib.sha1(b"blob %d\0" % len(CONTENT) + CONTENT, usedforsecurity=False).hexdigest()


def check_ce(checkout):
    for path, anchors in {
        "lib/api/api.rb": {297: "mount ::API::Files"},
        "lib/api/files.rb": {17: 'after_validation { content_type "application/json" }',
                             58: "not_found!('Commit') unless @commit", 63: "not_found!('File') unless @blob",
                             183: "def blob_data(sha: content_sha)", 194: "execute_filemode: @blob.executable?",
                             262: "requires :ref,", 266: 'head ":id/repository/files/:file_path/blame",',
                             269: "set_http_headers(blob_data(sha: size_limited_content_sha))",
                             357: "requires :ref,", 361: 'head ":id/repository/files/:file_path",',
                             364: "set_http_headers(blob_data(sha: size_limited_content_sha))"},
        "lib/api/helpers/headers_helpers.rb": {14: 'header "X-Gitlab-'},
        "spec/requests/api/files_spec.rb": {370: "expect(response.headers['X-Gitlab-File-Path'])",
                                            814: "context 'HEAD /projects/:id/repository/files/:file_path/blame'"},
    }.items():
        lines = rest.git_blob(checkout, ledger.CE, path).decode().splitlines()
        ledger.require(all(lines[n-1].strip().startswith(text) for n, text in anchors.items()),
                       "wrong CE file metadata source")


def metadata(commit, ref):
    fields = dict(file_name=PATH.split("/")[-1], file_path=PATH, size=str(len(CONTENT)), encoding="base64",
                  content_sha256=ledger.digest(CONTENT), ref=ref, blob_id=BLOB, commit_id=commit,
                  last_commit_id=commit, execute_filemode="false")
    return {"x-gitlab-" + k.replace("_", "-"): v for k, v in fields.items()}


def requests(pid, commit):
    ledger.hexadecimal(commit, 40)
    ledger.require(type(pid) is int and pid > 0, "invalid project")
    for address, root in (("id", f"/api/v4/projects/{pid}/repository/"), ("path", plan.ROOT)):
        for route in ROUTES:
            suffix = "" if route == FILE else "/blame"
            for role in plan.ROLES:
                checks = [("branch", PATH, "main", 200), ("sha", PATH, commit, 200),
                          ("missing_file", "docs/absent.txt", "main", 404),
                          ("missing_ref", PATH, "absent", 404), ("no_ref", PATH, None, 400)]
                if role != "reporter":
                    checks = [("private", PATH, "main", 404)]
                for step, path, ref, status in checks:
                    target = root + "files/" + quote(path, safe="") + suffix
                    if ref:
                        target += "?ref=" + ref
                    yield dict(id=route, role=role, route=address, step=step, target=target, expected=status,
                               metadata=metadata(commit, ref) if status == 200 else {})


def digest():
    return ledger.digest(ledger.encode(list(requests(1, "a"*40))))


def differences(row, request):
    fields = row["metadata"]
    extra = row["extra_headers"]
    ledger.require(type(row["status"]) is int and 200 <= row["status"] <= 599
                   and type(row["json_media"]) is bool and type(row["empty"]) is bool
                   and isinstance(extra, list) and extra == sorted(set(extra))
                   and set(extra) <= client.CONTRACT_HEADERS - {"content-type"}
                   and isinstance(fields, dict) and fields.keys() == client.FILE_HEADERS
                   and all(state in ("absent", "wrong", "match") for state in fields.values())
                   and all(k in request["metadata"] for k, state in fields.items() if state == "match"),
                   "invalid file metadata projection")
    result = []
    if row["status"] != request["expected"]:
        result.append("status")
    if not row["json_media"]:
        result.append("content-type")
    if not row["empty"]:
        result.append("body")
    result.extend(extra)
    return result + sorted(k for k, state in fields.items()
                           if state != ("match" if k in request["metadata"] else "absent"))


def inspect(response, request):
    headers = response["headers"].copy()
    media = headers.pop("content-type", None)
    states = {}
    for key in client.FILE_HEADERS:
        if key in headers:
            states[key] = "match" if key in request["metadata"] and headers[key] == request["metadata"][key] else "wrong"
            del headers[key]
        else:
            states[key] = "absent"
    row = dict(id=request["id"], step=request["step"], role=request["role"], route=request["route"],
               status=response["status"], metadata=states, extra_headers=sorted(headers), empty=response["body"] is None,
               json_media=isinstance(media, str) and media.split(";")[0].strip().lower() == "application/json")
    return dict(row, differences=differences(row, request))


def attempt(row, request):
    ledger.fields(row, "id step role route status metadata extra_headers empty json_media differences".split())
    ledger.require(all(row[k] == request[k] for k in ("id", "step", "role", "route"))
                   and row["differences"] == differences(row, request), "wrong file observation")


def read(origin, credentials, commit, pid):
    rows, responses = [], []
    for req in requests(pid, commit):
        response = client.exchange(origin, credentials[req["role"]], req["target"], head=True, file_metadata=True)
        rows.append(inspect(response, req))
        responses.append(response)
    return rows, responses
