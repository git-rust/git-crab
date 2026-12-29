"""T02 source-derived error envelopes for unsigned private repository objects."""
import ledger
import rest
import rest_client as client
import rest_requests as plan

COMMIT = plan.DETAIL + "/signature"
TAG = "GET /projects/:id/repository/tags/:tag_name/signature"
ROUTES = {COMMIT: "commit", TAG: "tag"}
ENVELOPES = ("Signature", "Tag", "Project", "Commit")
MODE = "single_engine_unsigned_refs"
STATE = "unsigned-root-and-tags"


def check_ce(checkout):
    for path, checks in {
        "lib/api/api.rb": {274: "mount ::API::Commits", 454: "mount ::API::Tags"},
        "lib/api/commits.rb": {841: "get ':id/repository/commits/:sha/signature'",
                               844: "not_found! 'Signature' unless commit.has_signature?"},
        "lib/api/tags.rb": {192: "get ':id/repository/tags/:tag_name/signature'",
                            195: "not_found! 'Signature' unless tag.has_signature?"},
        "spec/requests/api/commits_spec.rb": {4447: "let(:message) { '404 Commit Not Found' }",
                                              4454: "let(:message) { '404 Signature Not Found' }"},
        "spec/requests/api/tags_spec.rb": {959: "let(:message) { '404 Tag Not Found' }",
                                           968: "let(:message) { '404 Signature Not Found' }"},
    }.items():
        lines = rest.git_blob(checkout, ledger.CE, path).decode().splitlines()
        ledger.require(all(lines[n-1].strip().startswith(text) for n, text in checks.items()),
                       "wrong CE signature source")


def requests(pid, commit):
    ledger.hexadecimal(commit, 40)
    ledger.require(type(pid) is int and pid > 0, "invalid project")
    for addressing, root in (("id", f"/api/v4/projects/{pid}/repository/"), ("path", plan.ROOT)):
        for role in plan.ROLES:
            for route, name, ref, expected in (
                (COMMIT, "sha", commit, "Signature"), (COMMIT, "branch", "main", "Signature"),
                (COMMIT, "missing", "unknown", "Commit"), (TAG, "lightweight", "rel-1", "Signature"),
                (TAG, "missing", "unknown", "Tag"),
            ):
                target = root + ("commits/" if route == COMMIT else "tags/") + ref + "/signature"
                yield dict(id=route, route=addressing, role=role, step=name, target=target,
                           expected=expected if role == "reporter" else "Project")


def digest():
    return ledger.digest(ledger.encode(list(requests(1, "a"*40))))


def differences(row, request):
    extra = row["extra_headers"]
    ledger.require(type(row["status"]) is int and 200 <= row["status"] <= 599
                   and type(row["json_media"]) is bool and row["envelope"] in (*ENVELOPES, "other")
                   and isinstance(extra, list) and extra == sorted(set(extra))
                   and set(extra) <= client.CONTRACT_HEADERS - {"content-type"}, "wrong projection")
    result = []
    if row["status"] != 404:
        result.append("status")
    if not row["json_media"]:
        result.append("content-type")
    result.extend(extra)
    if row["envelope"] != request["expected"]:
        result.append("envelope")
    return result


def inspect(response, request):
    fields = response["headers"].copy()
    media = fields.pop("content-type", None)
    envelope = next((name for name in ENVELOPES if response["body"] == {"message": f"404 {name} Not Found"}), "other")
    row = dict(id=request["id"], step=request["step"], route=request["route"], role=request["role"],
               status=response["status"], envelope=envelope, extra_headers=sorted(fields),
               json_media=isinstance(media, str) and media.split(";")[0].strip().lower() == "application/json")
    return dict(row, differences=differences(row, request))


def attempt(row, request):
    ledger.fields(row, "id step role route status envelope json_media extra_headers differences".split())
    ledger.require(all(row[k] == request[k] for k in ("id", "step", "role", "route"))
                   and row["differences"] == differences(row, request), "wrong signature observation")


def cases_for(cases, route):
    return [case for case in cases if case["case_id"].startswith("t02.signature." + ROUTES[route] + ".")]


def read(origin, credentials, commit, pid):
    rows, responses = [], []
    for req in requests(pid, commit):
        response = client.exchange(origin, credentials[req["role"]], req["target"])
        rows.append(inspect(response, req))
        responses.append(response)
    return rows, responses
