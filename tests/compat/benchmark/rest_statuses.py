"""T02 reads of external commit statuses, including one retried attempt."""
from urllib.parse import urlencode

import ledger
import oracle
import rest
import rest_branches as adapter
import rest_client as client
import rest_requests as plan

ROUTE = plan.DETAIL + "/statuses"
MODE = "single_engine_commit_statuses"
FIXTURE = "private-external-statuses"
STATE = "one-pipeline-four-attempts"
SEED = (("scan", "success"), ("lint", "success"), ("check", "failed"), ("scan", "failed"))
FIELDS = set("id sha ref status name target_url description created_at started_at finished_at "
             "allow_failure coverage pipeline_id author".split())


def check_ce(checkout):
    for path, checks in {
        "lib/api/api.rb": {275: "mount ::API::CommitStatuses"},
        "lib/api/commit_statuses.rb": {22: "before { authenticate! }",
                                       59: "get ':id/repository/commits/:sha/statuses'",
                                       64: "pipelines = user_project.ci_pipelines.where(sha: params[:sha])",
                                       67: "statuses = statuses.latest unless to_boolean(params[:all])",
                                       72: "present paginate(statuses), with: Entities::CommitStatus",
                                       115: "post ':id/statuses/:sha'"},
        "lib/api/entities/commit_status.rb": {34: "expose :pipeline_id,", 36: "expose :author,"},
        "spec/requests/api/commit_statuses_spec.rb": {146: "it 'returns every status exactly once across pages'",
                                                      160: "expect(response).to have_gitlab_http_status(:bad_request)",
                                                      195: "expect(response).to have_gitlab_http_status(:unauthorized)"},
    }.items():
        lines = rest.git_blob(checkout, ledger.CE, path).decode().splitlines()
        ledger.require(all(lines[n-1].strip().startswith(prefix) for n, prefix in checks.items()),
                       "wrong CE commit status source")


def positive(value):
    return type(value) is int and value > 0


def matches(item, commit, index, owner):
    if not isinstance(item, dict) or item.keys() != FIELDS:
        return False
    author = item["author"]
    if not (isinstance(author, dict) and positive(author.get("id")) and author["id"] == owner
            and author.get("username") == "swap-lab" and positive(item["id"]) and positive(item["pipeline_id"])
            and item["sha"] == commit and item["ref"] == "main" and (item["name"], item["status"]) == SEED[index]
            and item["allow_failure"] is False and all(item[k] is None for k in ("coverage", "target_url", "description"))):
        return False
    try:
        created = oracle.timestamp(item["created_at"], "/created_at")[0]
        finished = oracle.timestamp(item["finished_at"], "/finished_at")[0]
        started = item["started_at"]
        return created <= (created if started is None else oracle.timestamp(started, "/started_at")[0]) <= finished
    except oracle.Failure:
        return False


def seed(origin, token, commit, pid, owner):
    ledger.hexadecimal(commit, 40)
    ledger.require(positive(pid) and positive(owner) and token, "wrong status fixture")
    rows = []
    for index, (name, state) in enumerate(SEED):
        payload = dict(name=name, state=state, ref="main")
        if rows:
            payload.update(pipeline_id=rows[0]["pipeline_id"])
        result = client.exchange(origin, token, f"/api/v4/projects/{pid}/statuses/{commit}", payload)
        entry = result["body"]
        ledger.require(result["status"] == 201 and matches(entry, commit, index, owner)
                       and (not rows or (entry["id"] > rows[-1]["id"] and entry["pipeline_id"] == rows[0]["pipeline_id"])),
                       "wrong status setup")
        rows.append(entry)
    return rows


def requests(pid, commit, pipeline):
    ledger.hexadecimal(commit, 40)
    ledger.require(positive(pid) and positive(pipeline), "wrong status identity")
    for address, project, root in (("id", str(pid), f"/api/v4/projects/{pid}/repository/"),
                                   ("path", "swap-lab/sample", plan.ROOT)):
        def case(step, query, status, body, *, role="reporter", sha=commit, headers=None):
            url = root + "commits/" + sha + "/statuses"
            return dict(id=ROUTE, route=address, role=role, step=step, expected=status, body=body,
                        headers=headers or {}, target=url + ("?" + urlencode(query) if query else ""))

        latest = [1, 2, 3]
        by_pipeline = dict(all="true", order_by="pipeline_id", sort="desc")
        by_name = dict(all="true", name="scan")
        for step, entries, page, size, params in (
            ("first", latest, 1, 2, {}), ("last", latest, 2, 2, {}),
            ("all-first", [3, 2, 1, 0], 1, 2, by_pipeline), ("all-last", [3, 2, 1, 0], 2, 2, by_pipeline),
            ("name-first", [0, 3], 1, 1, by_name), ("name-last", [0, 3], 2, 1, by_name),
            ("pipeline", latest, 1, 100, dict(ref="main", stage="external", pipeline_id=str(pipeline))),
            ("other-ref", [], 1, 2, dict(ref="zulu")), ("empty-stage", [], 1, 2, dict(stage="absent")),
            ("branch", [], 1, 2, {}),
        ):
            sha = "main" if step == "branch" else commit
            link_params = {"order_by": "id", **params}
            fields = adapter.page_fields(page, len(entries), per_page=size, id=project, sha=sha, **link_params)
            headers = {k.removeprefix("/headers/"): v for k, v in fields.items() if k.startswith("/headers/")}
            yield case(step, dict(params, page=page, per_page=size), 200, entries[(page-1)*size:page*size],
                       headers=headers, sha=sha)
        for step, key, value, message in (("order", "order_by", "name", "does not have a valid value"),
                                           ("sort", "sort", "sideways", "does not have a valid value"),
                                           ("all", "all", "perhaps", "is invalid"),
                                           ("pipeline", "pipeline_id", "abc", "is invalid")):
            yield case("bad-" + step, {key: value}, 400, {"error": key + " " + message})
        yield case("missing", {}, 404, {"message": "404 Commit Not Found"}, sha="unknown")
        yield case("anonymous", {}, 401, {"message": "401 Unauthorized"}, role="anonymous")
        yield case("outsider", {}, 404, plan.DENIED, role="outsider")


def digest():
    return ledger.digest(ledger.encode(dict(seed=SEED, requests=list(requests(1, "a"*40, 1)))))


def differences(row, request):
    headers = row["header_diff"]
    ledger.require(type(row["status"]) is int and 200 <= row["status"] <= 599 and type(row["body_ok"]) is bool
                   and type(headers) is list and all(isinstance(h, str) and h in client.CONTRACT_HEADERS for h in headers)
                   and headers == sorted(set(headers)), "wrong status projection")
    return ((["status"] if row["status"] != request["expected"] else []) + headers
            + ([] if row["body_ok"] else ["body"]))


def inspect(response, req, base, commit, seeded):
    fields = response["headers"].copy()
    media = fields.pop("content-type", None)
    if "link" in fields:
        fields["link"] = adapter.links(fields["link"], base, req["target"].partition("?")[0])
    expected = req["headers"]
    headers = [key for key in fields.keys() | expected.keys()
               if key not in fields or key not in expected or fields[key] != expected[key]]
    if not isinstance(media, str) or media.split(";")[0].strip().lower() != "application/json":
        headers.append("content-type")
    body, want = response["body"], req["body"]
    if isinstance(want, list):
        ok = (isinstance(body, list) and len(body) == len(want) and all(
            matches(item, commit, i, seeded[i]["author"]["id"]) and item["id"] == seeded[i]["id"]
            and all(item[k] == seeded[i][k] for k in ("pipeline_id", "created_at", "started_at", "finished_at"))
            for item, i in zip(body, want, strict=True)))
    else:
        ok = body == want
    row = dict(id=ROUTE, role=req["role"], route=req["route"], step=req["step"],
               status=response["status"], header_diff=sorted(headers), body_ok=ok)
    return dict(row, differences=differences(row, req))


def attempt(row, request):
    ledger.fields(row, "id role route step status header_diff body_ok differences".split())
    ledger.require(all(row[k] == request[k] for k in ("id", "route", "role", "step"))
                   and row["differences"] == differences(row, request), "wrong status read")


def read(origin, credentials, commit, pid, *, seeded):
    rows, responses = [], []
    for req in requests(pid, commit, seeded[0]["pipeline_id"]):
        reply = client.exchange(origin, credentials[req["role"]], req["target"])
        rows.append(inspect(reply, req, origin.base, commit, seeded))
        responses.append(reply)
    return rows, responses
