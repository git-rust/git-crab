"""T02 private branch and commit contracts. Transport and the fixture belong to the lab."""

import re
from urllib.parse import parse_qsl, urlsplit

import ledger
import oracle
import rest_requests as plan

PROJECT = plan.PROJECT
SCHEMAS = {plan.ROUTE: "branches.json", plan.BRANCH: "branch.json",
           plan.COMMITS: "commits.json", plan.DETAIL: "commit/detail.json"}


def schemas():
    """Exact subset of public_api/v4, compared to the pinned CE blobs before use."""
    properties = dict.fromkeys(
        "title created_at message author_name author_email authored_date committer_name committer_email "
        "committed_date web_url".split(), {"type": "string"})
    properties.update(id={"type": ["string", "null"]}, short_id={"type": ["string", "null"]},
                      parent_ids={"type": ["array", "null"], "items": {"type": "string", "additionalProperties": False}})
    commit = dict(type="object", required=list(properties), properties=properties)
    props = dict.fromkeys("merged protected default developers_can_push developers_can_merge".split(), {"type": "boolean"})
    props.update(name={"type": "string"}, commit={"$ref": "commit/basic.json"},
                 web_url={"type": "string", "format": "uri"})
    branch = dict(type="object", required=list(props), additionalProperties=False,
                  properties={**props, "can_push": {"type": "boolean"}})
    stats = dict(type="object", required=["additions", "deletions", "total"],
                 properties=dict.fromkeys(("additions", "deletions", "total"), {"type": "integer"}),
                 additionalProperties=False)
    detail = dict(type="object", allOf=[{"$ref": "basic.json"}, {
        "required": ["status", "last_pipeline", "project_id"],
        "properties": {"stats": {"$ref": "../commit_stats.json"}, "status": {"type": ["string", "null"]},
                       "last_pipeline": {"oneOf": [{"type": "null"}, {"$ref": "../pipeline/basic.json"}]},
                       "project_id": {"type": "integer"}}}])
    return {"commits.json": {"type": "array", "items": {"$ref": "commit/basic.json"}},
            "commit/detail.json": detail, "commit_stats.json": stats,
            "branches.json": {"type": "array", "items": {"$ref": "branch.json"}},
            "branch.json": branch, "commit/basic.json": commit}


def schema_valid(body, schema="branches.json"):
    """Only the pinned schemas and the no-pipeline branch of commit detail apply."""
    spec = schemas()

    def valid(value, rule):
        if "$ref" in rule:
            ref = rule["$ref"]
            if ref == "basic.json":
                ref = "commit/basic.json"
            return valid(value, spec[ref.removeprefix("../")])
        if "allOf" in rule:
            basic, extra = rule["allOf"]
            return valid(value, basic) and valid(value, dict(extra, type="object"))
        if "oneOf" in rule:
            return value is None
        kind = rule["type"]
        if isinstance(kind, list):
            if value is None:
                return "null" in kind
            kind = kind[0]
        if kind == "object":
            props = rule["properties"]
            return (isinstance(value, dict) and set(rule["required"]) <= value.keys()
                    and (rule.get("additionalProperties", True) or value.keys() <= props.keys())
                    and all(valid(value[key], props[key]) for key in value.keys() & props.keys()))
        if kind == "array":
            return isinstance(value, list) and all(valid(item, rule["items"]) for item in value)
        return type(value) is {"string": str, "boolean": bool, "integer": int}[kind]

    return valid(body, spec[schema])


def resource_pagination(req, headers, base, path, ids):
    got = {key: value for key, value in headers.items() if key != "content-type"}
    if "page" not in req:
        return sorted(got)
    owner = {} if req["kind"] in ("instance", "personal") else {"id": str(ids[req["kind"]])}
    expected = page_fields(req["page"], len(req["visible"]), per_page=req.get("per_page", 1), **owner, **req["query"])
    if "link" in got:
        got["link"] = links(got["link"], base, path.partition("?")[0])
    values = {k.removeprefix("/headers/"): v for k, v in expected.items() if k.startswith("/headers/")}
    return sorted(k for k in got.keys() | values.keys() if k not in values or got.get(k) != values[k])


def links(raw, origin, path=plan.PATH):
    """Reject duplicate targets, extra arguments, lost filters and cross-instance Links."""
    if not isinstance(raw, str):
        return None
    result = {}
    for part in raw.split(","):
        match = re.fullmatch(r'\s*<([^>]+)>;\s*rel="(prev|next|first|last)"\s*', part)
        if not match or match[2] in result or not match[1].startswith(origin + path + "?"):
            return None
        try:
            url = urlsplit(match[1])
            pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return None
        if url.fragment or len(dict(pairs)) != len(pairs):
            return None
        result[match[2]] = dict(pairs)
    return result


def page_fields(page, total, *, per_page=1, counts=True, **filters):
    # CE keeps page one even when the filter finds nothing. The count-free
    # commits client asks for one more page after a full batch.
    last = max(1, (total + per_page - 1) // per_page)
    previous = page - 1 if page > 1 else None
    following = page + 1 if page < last else None
    pages = dict(prev=previous, next=following, first=1)
    fields = {"/headers/x-page": str(page), "/headers/x-per-page": str(per_page),
              "/headers/x-prev-page": str(previous or ""), "/headers/x-next-page": str(following or ""),
              "/totals": ["x-total", "x-total-pages"] if counts else []}
    if counts:
        pages["last"] = last
        fields.update({"/headers/x-total": str(total), "/headers/x-total-pages": str(last)})
    fields["/headers/link"] = {
        rel: dict(filters, page=str(number), per_page=str(per_page))
        for rel, number in pages.items() if number is not None}
    return fields


def expectations(route, step):
    if route == plan.HEAD:
        return (404 if step in ("missing", "private") else 204), {"/body": None}
    if step == "private":
        return 404, {"/body": plan.DENIED}
    if step == "missing":
        resource = "Branch" if route == plan.BRANCH else "Commit"
        return 404, {"/body": {"message": f"404 {resource} Not Found"}}
    if step == "invalid":
        return 400, {"/body": {"message": "The branch refname is invalid"}}
    if step in plan.INVALID:
        return 400, {"/body": {"error": plan.INVALID[step][1]}}
    if route == plan.ROUTE:
        page, total, name, search = plan.PAGES[step]
        fields = page_fields(page, total, sort="name_asc", **({"search": search} if search else {}))
        fields["/size"] = int(name is not None)
        if not name:
            fields["/body"] = []
        return 200, fields
    if route == plan.BRANCH:
        return 200, {}
    if route == plan.COMMITS:
        maximum = step == "maximum"
        fields = page_fields(2 if step == "exhausted" else 1, 2, per_page=100 if maximum else 1,
                             counts=False, ref_name="main" if maximum else "zulu")
        fields["/size"] = int(step != "exhausted")
        if step == "exhausted":
            fields["/body"] = []
        return 200, fields
    if route == plan.DETAIL:
        fields = {"/body/status": None, "/body/last_pipeline": None, "/stats_present": step == "stats"}
        if step == "stats":
            fields["/body/stats"] = {"additions": 0, "deletions": 0, "total": 0}
        return 200, fields
    if route == plan.SEQUENCE:
        return 200, {"/body": {"count": 1}}
    if route == plan.REFS:
        if step == "no_tags":
            return 200, {"/body": [], **page_fields(1, 0, counts=False, type="tag")}
        page, name = (1, "main") if step == "first_ref" else (2, "zulu")
        return 200, {"/body": [{"type": "branch", "name": name}],
                     **page_fields(page, 2, counts=False, type="branch")}
    if route in plan.EMPTY:
        return 200, {"/body": [], **page_fields(1, 0)}
    raise ValueError("unplanned repository read")


def policy(case, commit):
    route, role = plan.CASES[case["case_id"]]
    steps = []
    for step, target in plan.targets(role, route).items():
        status, expected = expectations(route, step)
        expected.update({"/method": route.split()[0], "/request": target, "/redirected": False})
        if route != plan.HEAD:
            expected["/json_media"] = True
        urls = {}
        if status == 200 and route in SCHEMAS:
            expected["/schema_valid"] = True
            if expected.get("/size", 1):
                prefix = "/body/0" if route in (plan.ROUTE, plan.COMMITS) else "/body"
                if route in (plan.ROUTE, plan.BRANCH):
                    name = plan.PAGES[step][2] if route == plan.ROUTE else step
                    expected.update({prefix + "/name": name, prefix + "/default": name == "main",
                                     prefix + "/can_push": False})
                    urls[prefix + "/web_url"] = PROJECT + "/-/tree/" + name
                    prefix += "/commit"
                expected.update({prefix + "/id": commit, prefix + "/short_id": commit[:8],
                                 prefix + "/parent_ids": []})
                urls[prefix + "/web_url"] = PROJECT + "/-/commit/" + commit
        fields = {key: {"op": "expect", "value": value} for key, value in expected.items()}
        fields.update({key: {"op": "url", "path": path} for key, path in urls.items()})
        if route == plan.DETAIL and status == 200:
            fields["/body/project_id"] = (dict(op="bind", name="project", domain="project") if step == "stats"
                                          else dict(op="ref", name="project"))
        steps.append(dict(id=step, status=status, fields=fields, denial=status >= 400, effects=0))
    return dict(version=1, case_id=case["case_id"], steps=steps)


def collect(run_id, request):
    """The callback returns an F05 observation including observed effects and setup state."""
    rows = []
    for case in plan.profile():
        route, role = plan.CASES[case["case_id"]]
        method = route.split()[0]
        for leg in case["legs"]:
            for step, target in plan.targets(role, route).items():
                for side in ledger.SIDES:
                    event = dict(run_id=run_id, case_id=case["case_id"], leg=leg, attempt=1,
                                 step=step, side=side, state="blocked")
                    result = {"stage": "transfer-unavailable"}
                    if leg == "A":
                        try:
                            result = request(side, role, target, method)
                            event["state"] = "observed"
                        except OSError:
                            event["state"] = "lab_error"
                            result = {"stage": "transport"}
                    rows.append((event, result))
    return rows


def project(row, origins):
    """Reconstruct assertions from sealed bytes. Never accept precomputed success flags."""
    event, raw = row
    if event["state"] != "observed":
        return row
    headers = raw.get("headers")
    route, _ = plan.CASES[event["case_id"]]
    body = raw.get("body")
    data = dict(raw, json_media=False, schema_valid=route in SCHEMAS and schema_valid(body, SCHEMAS[route]),
                size=len(body) if isinstance(body, list) else None, stats_present=isinstance(body, dict) and "stats" in body)
    if isinstance(headers, dict):
        names = {key.lower() for key in headers}
        data["totals"] = sorted(names & {"x-total", "x-total-pages"})
        data["redirected"] = "location" in names
        data["headers"] = headers.copy()
        for key, value in headers.items():
            if key.lower() == "link":
                path = raw.get("request")
                if isinstance(path, str):
                    data["headers"][key] = links(value, origins[event["side"]], path.partition("?")[0])
            if key.lower() == "content-type" and isinstance(value, str):
                data["json_media"] = value.split(";")[0].strip().lower() == "application/json"
    return event, data


def evaluate(directory, receipt, scope, origins, commit):
    """Only evaluate this diagnostic A slice. No source, transfer or performance credit."""
    _, bound, workload, observations = ledger.verify(directory, receipt)
    if ledger.encode(bound) != ledger.encode(scope) or workload != plan.profile():
        raise ValueError("T02 scope or profile mismatch")
    if not re.fullmatch("[a-f0-9]{40}", commit) or origins.keys() != set(ledger.SIDES):
        raise ValueError("invalid branch fixture")
    if (not all(isinstance(value, str) and value for value in origins.values())
            or origins["reference"] == origins["candidate"]):
        raise ValueError("expected separate instance origins")
    if any(event["attempt"] != 1 or (event["leg"] != "A" and event["state"] != "blocked")
           for event, _ in observations):
        raise ValueError("unsupported T02 retry or transfer")
    observed = [project(row, origins) for row in observations]
    results = [oracle.compare_events(observed, policy(case, commit), leg="A", attempt=1, origins=origins)
               for case in workload]
    return {"cases": results, "slice_match": all(x["status"] == "match" for x in results),
            "blocked_legs": list(ledger.LEGS[1:])}
