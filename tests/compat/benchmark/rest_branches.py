"""T02 read-only branch listing. Transport and the private fixture belong to the lab."""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit

import ledger
import oracle

ROUTE = "GET /projects/:id/repository/branches"
PROJECT = "/swap-lab/sample"
PATH = "/api/v4/projects/swap-lab%2Fsample/repository/branches"
FIXTURE = "private-two-branches-v1"
ROLES = ("reporter", "outsider", "anonymous")
DENIED = {"message": "404 Project Not Found"}
# Keep the expected cursor walk independent of potentially broken response Links.
PAGES = {
    "first": (1, 2, "main", None),
    "last": (2, 2, "zulu", None),
    "filter": (1, 1, "zulu", "zulu"),
    "empty": (1, 0, None, "absent"),
}
INVALID = {
    "zero": ("page=0", "page does not have a valid value"),
    "malformed": ("per_page=a", "per_page is invalid"),
}


def query(page, search):
    params = dict(page=str(page), per_page="1", sort="name_asc")
    if search:
        params["search"] = search
    return params


def targets(role):
    if role not in ROLES:
        raise ValueError("unexpected T02 role")
    if role != "reporter":
        return {"private": PATH}
    return {
        **{key: PATH + "?" + urlencode(query(page, search)) for key, (page, _, _, search) in PAGES.items()},
        **{key: PATH + "?" + params for key, (params, _) in INVALID.items()},
    }


def profile():
    return [
        dict(case_id="rest.branches.offset." + role, role=role, client="rest-v4", data_state=FIXTURE,
             config="offset-counts-v1", domain="W03", driver="contract", legs=list(ledger.LEGS),
             steps=[dict(id=step, kind="read") for step in targets(role)])
        for role in ROLES
    ]


def review():
    """Suggested F01 input. The reviewer owns its adoption in the next lock."""
    return dict(kind="rest", id=ROUTE, domain="W03", fixture=FIXTURE, clients=["rest-v4"],
                data_states=[FIXTURE], roles=list(ROLES), scenario_ids=[case["case_id"] for case in profile()])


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
    return {"branches.json": {"type": "array", "items": {"$ref": "branch.json"}},
            "branch.json": branch, "commit/basic.json": commit}


def schema_valid(body):
    """Only these three checked schemas. Exact URL rules below also enforce URI format."""
    spec = schemas()

    def valid(value, rule):
        if "$ref" in rule:
            return valid(value, spec[rule["$ref"]])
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
        return type(value) is {"string": str, "boolean": bool}[kind]

    return valid(body, spec["branches.json"])


def links(raw, origin):
    """Reject duplicate targets, extra arguments, lost filters and cross-instance Links."""
    if not isinstance(raw, str):
        return None
    result = {}
    for part in raw.split(","):
        match = re.fullmatch(r'\s*<([^>]+)>;\s*rel="(prev|next|first|last)"\s*', part)
        if not match or match[2] in result or not match[1].startswith(origin + PATH + "?"):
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


def page_headers(page, total, search):
    # OffsetPagination#total_pages keeps page one even when the filter finds nothing.
    last = max(1, total)
    previous = page - 1 if page > 1 else None
    following = page + 1 if page < total else None
    pages = dict(prev=previous, next=following, first=1, last=last)
    return {"x-page": str(page), "x-per-page": "1", "x-prev-page": str(previous or ""),
            "x-next-page": str(following or ""), "x-total": str(total), "x-total-pages": str(last),
            "link": {rel: query(number, search) for rel, number in pages.items() if number is not None}}


def expectations(step, commit):
    if step == "private":
        return 404, {"/body": DENIED}
    if step in INVALID:
        return 400, {"/body": {"error": INVALID[step][1]}}
    page, total, name, search = PAGES[step]
    fields = {"/headers/" + k: v for k, v in page_headers(page, total, search).items()}
    fields.update({"/schema_valid": True, "/size": int(name is not None)})
    if name:
        fields.update({"/body/0/name": name, "/body/0/default": name == "main",
                       "/body/0/can_push": False, "/body/0/commit/id": commit})
    else:
        fields["/body"] = []
    return 200, fields


def policy(case, commit):
    steps = []
    for step, target in targets(case["role"]).items():
        status, expected = expectations(step, commit)
        expected.update({"/json_media": True, "/request": target})
        fields = {key: {"op": "expect", "value": value} for key, value in expected.items()}
        if step in PAGES and (name := PAGES[step][2]):
            fields["/body/0/web_url"] = {"op": "url", "path": PROJECT + "/-/tree/" + name}
            fields["/body/0/commit/web_url"] = {"op": "url", "path": PROJECT + "/-/commit/" + commit}
        steps.append(dict(id=step, status=status, fields=fields, denial=status >= 400, effects=0))
    return dict(version=1, case_id=case["case_id"], steps=steps)


def collect(run_id, get):
    """The callback returns an F05 observation including observed effects and setup state."""
    rows = []
    for case in profile():
        for leg in case["legs"]:
            for step, target in targets(case["role"]).items():
                for side in ledger.SIDES:
                    event = dict(run_id=run_id, case_id=case["case_id"], leg=leg, attempt=1,
                                 step=step, side=side, state="blocked")
                    result = {"stage": "transfer-unavailable"}
                    if leg == "A":
                        try:
                            result = dict(get(side, case["role"], target), request=target)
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
    data = dict(raw, json_media=False, schema_valid=schema_valid(raw.get("body")),
                size=len(raw["body"]) if isinstance(raw.get("body"), list) else None)
    if isinstance(headers, dict):
        data["headers"] = headers.copy()
        for key, value in headers.items():
            if key.lower() == "link":
                data["headers"][key] = links(value, origins[event["side"]])
            if key.lower() == "content-type" and isinstance(value, str):
                data["json_media"] = value.split(";")[0].strip().lower() == "application/json"
    return event, data


def evaluate(directory, receipt, scope, origins, commit):
    """Only evaluate this diagnostic A slice. No source, transfer or performance credit."""
    _, bound, workload, observations = ledger.verify(directory, receipt)
    if ledger.encode(bound) != ledger.encode(scope) or workload != profile():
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
    return {"id": ROUTE, "cases": results, "slice_match": all(x["status"] == "match" for x in results),
            "blocked_legs": list(ledger.LEGS[1:])}
