"""Reconcile colliding project-local issue numbers after a private handoff."""

import ledger
import rename_data as data

STAGES = {"before": data.OLD, "moved": data.MOVED, "initial.verify": data.FINAL, "restart.verify": data.FINAL}
CONTROL = "restart.verify.fork_issues.active"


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
    path = STAGES[journey.prefix] if source else data.FORK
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


def check(rows, fault):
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
    routes = {data.ROUTES[key] for key in ("issue", "remove", "get")}
    probes = [row for row in rows if row["route"] in routes or ".fork_issues." in row["selector"]
              or row["selector"].endswith(".search.issues")]
    ledger.require(len(probes) == len(expected), "incomplete fork issue schedule")
    for row, (selector, key, status) in zip(probes, expected, strict=True):
        fields = dict(selector=selector, role="owner", expected_status=status,
                      domain="W04" if key else "W06", route=data.ROUTES[key] if key else None)
        if key is None:
            fields["extension"] = "GET /projects/:id/search"
        ledger.require(data.matches(row, fields), "wrong fork issue binding")
        if fault:
            ledger.require(
                row["status"] == status
                and row["differences"] == (["identity"] if selector == CONTROL else []),
                "unconfirmed fork issue control",
            )
