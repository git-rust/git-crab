"""Read-only adapters for synthetic W-domain diagnostic reports."""

import re

import ledger
import users


# d68f1347 changed the link rendering oracle, preserving the three denial probes.
WIKI_SHA = "c44f48531a06572a781d9145163bb89e35dcc108db688831a0576fe7e9cb2616"
PREVIOUS_WIKI_SHA = "971a0f7d49ee2962d87f0e9f681df5fe44c20c11422321fecd7cb2106bee907d"
WIKI_DRIVERS = (WIKI_SHA, PREVIOUS_WIKI_SHA)
WIKI = {
    "GET /projects/:id/wikis": (),
    "POST /projects/:id/wikis": ("reporter_post",),
    "GET /projects/:id/wikis/:slug": ("anonymous_get", "private_outsider_get"),
    "GET /projects/:id/search?scope=wiki_blobs": (),
}
BLOCKED = ("blocked", "missing", "skipped", "lab_error", "invalid_oracle")


def route(value):
    ledger.require(
        isinstance(value, str)
        and len(value) <= 512
        and re.fullmatch(r"(?:GET|HEAD|PUT|POST|DELETE|PATCH|OPTIONS) /[!-~]+", value)
        and "?" not in value
        and "#" not in value,
        "not an exact REST selector",
    )
    return value


def unique(lines):
    ledger.require(isinstance(lines, list), "expected list")
    result = set(lines)
    ledger.require(len(result) == len(lines), "duplicate declaration")
    return result


def event(key, case, step, row):
    ledger.token(case)
    ledger.token(step)
    result = dict(id=route(key), selector=case, step=step, state="missing", http_status=None)
    if row is None:
        return result
    status = row["status"]
    if status in BLOCKED:
        result.update(state=status)
        return result
    ledger.require(type(status) is int and 200 <= status <= 599, "invalid HTTP status")
    outcome = row.get("outcome")
    ledger.require(
        outcome in BLOCKED or outcome in (None, "difference", "local_match", "observed"),
        "unexpected outcome",
    )
    result.update(http_status=status, state=outcome if outcome in BLOCKED else "called")
    return result


def direct(data):
    declarations = {route(key) for key in unique(data["requested_routes"])}
    seen = set()
    steps = []
    non_rest = 0
    extensions = []
    for row in data["steps"]:
        selector = row["selector"]
        ledger.token(selector)
        ledger.require(selector not in seen, "duplicate step")
        seen.add(selector)
        key = row["route"]
        if key is None:
            if "extension" in row:
                extensions.append(event(row["extension"], selector, "http", row))
            non_rest += 1
            continue
        item = event(key, selector, "http", row)
        ledger.require(item["http_status"] is None or key in declarations, "unlisted HTTP call")
        steps.append(item)
    return dict(declared=declarations, steps=steps, non_rest=non_rest, extensions=extensions)


def wiki(data):
    declared = set()
    steps = []
    non_rest = 0
    known = data.get("implementation_sha256") in WIKI_DRIVERS
    for key in sorted(unique(data["selectors"])):
        if key == "git-http .wiki.git":
            non_rest += 1
            continue
        # The fixture records no direct status for the page list or wiki search.
        base = route(key.split("?")[0] if key in WIKI else key)
        ledger.require(base not in declared, "duplicate wiki declaration")
        declared.add(base)
        if not known:
            continue
        for field in WIKI.get(key, ()):
            for phase in ("initial", "revised", "restart"):
                record = data.get(phase, {})
                row = dict(status=record[field]) if field in record else None
                steps.append(event(base, field, phase, row))
    return dict(declared=declared, steps=steps, non_rest=non_rest)


def bindings(review):
    routes = {}
    declared = set()
    ledger.require(isinstance(review, list) and review, "missing review")
    for row in review:
        key = route(row["id"])
        ledger.require(
            row["kind"] == "rest" and key not in declared, "wrong kind or duplicate review"
        )
        declared.add(key)
        for case in unique(row["scenario_ids"]):
            ledger.token(case)
            ledger.require(case not in routes, "ambiguous scenario")
            routes[case] = key
    return routes, declared


def reviewed(module, data, sidecar):
    if module == "users":
        profile = users.profile()
        ledger.require(
            data["plan_sha256"] == ledger.digest(ledger.encode(users.plan())),
            "W01 scenario plan changed",
        )
        mapping, declared = bindings(sidecar)
        ledger.require(
            mapping == {row["case_id"]: row["route"] for row in users.plan()},
            "W01 sidecar disagrees with plan",
        )
    else:
        profile = data["profile"]
        mapping, declared = bindings(data["review"])
        if module in ("content", "reviews"):
            canonical = {case: r["route"] for case, r in data["cases"].items()}
        else:
            canonical = {}
            for item in data["plan"]:
                case = item["case_id"]
                ledger.require(case not in canonical, "duplicate operation")
                canonical[case] = data["contracts"][item["operation"]]["route"]
        ledger.require(mapping == canonical, "review disagrees with contract")
    ledger.require(
        ledger.digest(ledger.encode(profile)) == data["profile_sha256"], "changed profile"
    )
    planned = {}
    for entry in profile:
        case = entry["case_id"]
        ledger.require(case not in planned and entry["steps"], "duplicate or empty case")
        planned[case] = unique([s["id"] for s in entry["steps"]])
    ledger.require(planned.keys() == mapping.keys(), "imprecise profile binding")
    records = {}
    if module == "content":
        source = ((row, stage["stage"]) for stage in data["results"] for row in stage["api"])
    else:
        source = (
            (row, row.get("step") if module == "reviews" else row.get("stage"))
            for row in data["records"]
        )
    for row, step in source:
        case = row["case_id"]
        ledger.require(case in planned, "unexpected case")
        if module == "releases" and step is None and len(planned[case]) == 1:
            step = next(iter(planned[case]))
        ledger.require(
            step in planned[case] and (case, step) not in records,
            "unplanned or duplicate observation",
        )
        records[case, step] = row
    steps = [
        event(mapping[case], case, step, records.get((case, step)))
        for case in sorted(planned)
        for step in sorted(planned[case])
    ]
    return dict(declared=declared, steps=steps, non_rest=0)


def parse(module, data, sidecar=None):
    if module == "wiki":
        return wiki(data)
    if module in ("users", "content", "reviews", "packages", "releases"):
        return reviewed(module, data, sidecar)
    return direct(data)
