"""Reconcile colliding project-local issue numbers after a private handoff."""

from urllib.parse import quote

import ledger
import rename_data as data
from rename_reclaim import POST
from rest_requests import DENIED

STAGES = {"before": data.OLD, "moved": data.MOVED, "initial.verify": data.FINAL, "restart.verify": data.FINAL}
CONTROL = "restart.verify.fork_issues.active"
CLAIM_CONTROL = "reclaimed.restart.claim_issues.replacement.owner.search"
PATHS = {"source": data.FINAL, "fork": data.FORK, "replacement": data.OLD}


def seed(journey):
    active = journey.issue
    ids = {active["id"], journey.removed["id"]}
    ledger.require(
        len(ids) == 2 and all(data.positive(i) for i in ids)
        and data.positive(active["iid"]) and data.positive(journey.deleted)
        and active["iid"] != journey.deleted and journey.copy != journey.pid
        and data.matches(active, dict(project_id=journey.pid, title=data.TITLE, state="opened"))
        and data.matches(journey.removed, dict(project_id=journey.pid, title=data.REMOVED,
                                               iid=journey.deleted, state="opened")),
        "missing distinct source issues",
    )
    for name, iid, title in (
        ("active", active["iid"], data.TITLE),
        ("removed", journey.deleted, data.REMOVED),
    ):
        item = journey.api("fork_issues." + name, "W04", "issue", journey.copy,
                           data=dict(title=title), expected=201)
        ledger.require(
            journey.rows[-1]["status"] == 201
            and data.matches(item, dict(project_id=journey.copy, title=title, iid=iid, state="opened"))
            and data.positive(item.get("id")) and item["id"] not in ids,
            "missing distinct fork twin",
        )
        ids.add(item["id"])
        journey.tracked["fork_" + name] = item["id"]


def identity(journey, name, source=False):
    active = name == "active"
    iid = journey.issue["iid"] if active else journey.deleted
    path = data.FORK
    if source:
        path = data.FINAL if journey.prefix in POST else STAGES[journey.prefix]
    return dict(
        id=journey.issue["id"] if source else journey.tracked["fork_" + name],
        project_id=journey.pid if source else journey.copy,
        iid=iid,
        title=data.TITLE if active else data.REMOVED,
        state="opened",
        web_url=f"{journey.client.base}/{path}/-/work_items/{iid}",
    )


def observe(journey, fault):
    source = identity(journey, "active", source=True)
    fork = []
    for name in ("active", "removed"):
        expected = identity(journey, name)
        fork.append(expected)
        label = "fork_issues." + name
        substitute = fault and f"{journey.prefix}.{label}" == CONTROL
        project = journey.pid if substitute else journey.copy
        item = journey.api(label, "W04", "get", project, expected["iid"])
        if substitute:
            ledger.require(
                journey.rows[-1]["status"] == 200 and data.matches(item, source),
                "control did not read the renamed source issue",
            )
        journey.check(identity=data.matches(item, expected))
    for label, project, expected in (
        ("source_search", journey.pid, [source]),
        ("fork_search", journey.copy, fork),
    ):
        hits = journey.search_results("fork_issues." + label, project, "issues", "Pending")
        journey.check(
            identities=isinstance(hits, list) and len(hits) == len(expected)
            and all(sum(data.matches(row, item) for row in hits) == 1 for item in expected)
        )


def replacement(journey, number):
    iid = journey.issue["iid"]
    return dict(id=number, project_id=journey.tracked["replacement"],
                iid=iid, title=data.TITLE, state="opened",
                web_url=f"{journey.client.base}/{data.OLD}/-/work_items/{iid}")


def authored(row, expected, actor):
    return data.matches(row, expected) and data.matches(row.get("author"), dict(id=actor))


def claim(journey):
    ids = (journey.issue["id"], journey.removed["id"], journey.tracked["fork_active"], journey.tracked["fork_removed"])
    projects = (journey.pid, journey.copy, journey.tracked["replacement"])
    actors = (journey.ids["owner"], journey.ids["reporter"])
    ledger.require(journey.prefix == "handoff" and "replacement_issue" not in journey.tracked
                   and all(len(set(group)) == len(group) and all(data.positive(i) for i in group)
                           for group in (ids, projects, actors)), "invalid or repeated issue claim")
    journey.tracked["replacement_issue"] = None
    row = journey.api("claim_issues.create", "W04", "issue", data.OLD, expected=201,
                      actor="reporter", data=dict(title=data.TITLE))
    number = row.get("id") if isinstance(row, dict) else None
    ledger.require(journey.rows[-1]["status"] == 201 and data.positive(number) and number not in ids
                   and authored(row, replacement(journey, number), journey.ids["reporter"]), "wrong replacement issue")
    journey.tracked["replacement_issue"] = number


def claim_schedule():
    for project in PATHS:
        for actor in ("owner", "reporter", "maintainer", "outsider"):
            allowed = actor == "owner" or (project, actor) in (("source", "maintainer"), ("replacement", "reporter"))
            for operation in ("detail", "search"):
                yield f"claim_issues.{project}.{actor}.{operation}", project, actor, operation, 200 if allowed else 404


def observe_claim(journey, wrong_search):
    ledger.require(journey.prefix in POST and data.positive(journey.tracked["replacement_issue"]),
                   "unconfirmed issue claim")
    targets = {
        "source": [identity(journey, "active", source=True)],
        "fork": [identity(journey, "active"), identity(journey, "removed")],
        "replacement": [replacement(journey, journey.tracked["replacement_issue"])],
    }
    for label, project, actor, operation, status in claim_schedule():
        switched = wrong_search and f"{journey.prefix}.{label}" == CLAIM_CONTROL
        requested = "source" if switched else project
        search = operation == "search"
        if search:
            pid = targets[requested][0]["project_id"]
            url = f"/api/v4/projects/{pid}/search?scope=issues&search=Pending"
        else:
            path = quote(PATHS[project], safe="")
            url = f"/api/v4/projects/{path}/issues/{journey.issue['iid']}"
        reply = journey.client.request("GET", url, actor)
        journey.record(label, "W06" if search else "W04", reply["status"], None if search else data.ROUTES["get"],
                       status, actor, extension="GET /projects/:id/search" if search else None)
        journey.rows[-1]["requested_project"] = requested
        journey.check(direct=reply["location"] is None)
        body = reply["body"]
        if status == 404:
            journey.check(hidden=body == DENIED)
            continue
        author = journey.ids["reporter" if project == "replacement" else "owner"]
        expected = targets[project]
        if search:
            if switched:
                ledger.require(reply["status"] == 200 and reply["location"] is None
                               and isinstance(body, list) and len(body) == 1
                               and authored(body[0], targets["source"][0], journey.ids["owner"]),
                               "control did not find the source issue")
            journey.check(identities=isinstance(body, list) and len(body) == len(expected)
                          and all(sum(authored(hit, item, author) for hit in body) == 1 for item in expected))
        else:
            journey.check(identity=authored(body, expected[0], author))


def schedule(reclaimed, wrong_search):
    expected = [
        ("seed.active", "issue", 201),
        ("seed.remove.create", "issue", 201),
        ("seed.remove", "remove", 204),
        ("seed.fork_issues.active", "issue", 201),
        ("seed.fork_issues.removed", "issue", 201),
    ]
    for stage in STAGES:
        expected.extend((stage + "." + label, key, status) for label, key, status in (
            ("issue", "get", 200), ("deleted", "get", 404), ("search.issues", None, 200),
            ("fork_issues.active", "get", 200), ("fork_issues.removed", "get", 200),
            ("fork_issues.source_search", None, 200), ("fork_issues.fork_search", None, 200),
        ))
    for selector, key, status in expected:
        yield selector, key, status, "owner", None
    if reclaimed:
        yield "handoff.claim_issues.create", "issue", 201, "reporter", None
        for stage in POST:
            for label, project, actor, operation, status in claim_schedule():
                selector = f"{stage}.{label}"
                requested = "source" if wrong_search and selector == CLAIM_CONTROL else project
                yield selector, "get" if operation == "detail" else None, status, actor, requested


def check(rows, fault, *, reclaimed=False, wrong_search=False):
    ledger.require(not wrong_search or (reclaimed and not fault), "unbound issue search control")
    expected = list(schedule(reclaimed, wrong_search))
    routes = {data.ROUTES[key] for key in ("issue", "remove", "get")}
    probes = [row for row in rows if row["route"] in routes or ".fork_issues." in row["selector"]
              or ".claim_issues." in row["selector"] or row["selector"].endswith(".search.issues")]
    ledger.require(len(probes) == len(expected), "incomplete fork issue schedule")
    initial = {}
    drift = []
    for row, (selector, key, status, actor, requested) in zip(probes, expected, strict=True):
        fields = dict(selector=selector, role=actor, expected_status=status,
                      domain="W04" if key else "W06", route=data.ROUTES[key] if key else None)
        if key is None:
            fields["extension"] = "GET /projects/:id/search"
        if requested:
            fields["requested_project"] = requested
            _, stage, label = selector.split(".", 2)
            observation = ledger.encode({k: v for k, v in row.items() if k != "selector"})
            if stage == "initial":
                initial[label] = observation
            elif initial[label] != observation:
                drift.append(label)
        ledger.require(data.matches(row, fields) and type(row["status"]) is int and 100 <= row["status"] <= 599
                       and isinstance(row["differences"], list)
                       and ("status" in row["differences"]) == (row["status"] != status), "wrong fork issue binding")
        if fault or wrong_search:
            differences = ["identity"] if fault and selector == CONTROL else []
            if wrong_search and selector == CLAIM_CONTROL:
                differences = ["identities"]
            ledger.require(row["status"] == status and row["differences"] == differences,
                           "unconfirmed fork issue control")
    return drift
