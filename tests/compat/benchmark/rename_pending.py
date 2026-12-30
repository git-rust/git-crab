"""R00. Follow a pending push pipeline and an independent fork pipeline through the handoff."""

from urllib.parse import quote

import ledger
import rename_data as data
from rename_reclaim import POST

STAGES = {"before": data.OLD, "moved": data.MOVED, "initial.verify": data.FINAL, "restart.verify": data.FINAL}
CONTROL = "restart.verify.pending.fork.job"
CLAIM_CONTROL = "reclaimed.restart.claim_ci.replacement.path.jobs"
PATHS = {"source": data.FINAL, "fork": data.FORK, "replacement": data.OLD}
DOMAINS = {"pipeline_create": "W07", "pipeline": "W07", "pipelines": "W07",
           "jobs": "W07R", "pipeline_jobs": "W07R", "job": "W07R"}


def project_path(journey, alias):
    if journey.prefix in POST or alias == "fork":
        return PATHS[alias]
    return STAGES[journey.prefix]


def pipeline(journey, alias):
    fork = alias == "fork"
    project = journey.copy if fork else journey.pid
    number = journey.tracked["fork_pipeline" if fork else "pipeline"]
    path = project_path(journey, alias)
    return dict(id=number, iid=journey.tracked["fork_iid"], project_id=project, ref="main",
                source="api" if fork else "push", sha=journey.head, status="pending",
                web_url=f"{journey.client.base}/{path}/-/pipelines/{number}")


def job_matches(journey, alias, row):
    fork = alias == "fork"
    number = journey.tracked["fork_job" if fork else "job"]
    path = project_path(journey, alias)
    return (
        data.matches(row, dict(id=number, status="pending", ref="main", name="pending", stage="test",
                               runner=None, started_at=None, finished_at=None, artifacts=[],
                               web_url=f"{journey.client.base}/{path}/-/jobs/{number}"))
        and data.matches(row.get("user"), dict(id=journey.ids["owner"]))
        and data.matches(row.get("commit"), dict(id=journey.head))
        and data.matches(row.get("pipeline"), pipeline(journey, alias))
    )


def seed(journey):
    ledger.hexadecimal(journey.head, 40)
    ledger.require(data.positive(journey.copy) and data.positive(journey.pid) and journey.copy != journey.pid
                   and data.positive(journey.ids["owner"]), "invalid pending project")
    ledger.require(journey.prefix == "seed" and "fork_pipeline_attempted" not in journey.tracked,
                   "repeated fork pipeline submission")
    journey.tracked["fork_pipeline_attempted"] = True
    row = journey.api("pending.create", "W07", "pipeline_create", journey.copy,
                      data=dict(ref="main"), expected=201)
    ledger.require(journey.rows[-1]["status"] == 201 and isinstance(row, dict)
                   and data.positive(row.get("id")) and data.positive(row.get("iid")), "missing fork pipeline")
    journey.tracked.update(fork_pipeline=row["id"], fork_iid=row["iid"])
    ledger.require(data.matches(row, pipeline(journey, "fork")), "unexpected fork pipeline")
    job = journey.one(journey.api("pending.bind", "W07R", "pipeline_jobs", journey.copy, row["id"]))
    ledger.require(journey.rows[-1]["status"] == 200 and data.positive(job.get("id")), "missing fork job")
    journey.tracked["fork_job"] = job["id"]
    ledger.require(job_matches(journey, "fork", job), "unexpected fork job")


def schedule(stage):
    for alias, other in (("source", "fork"), ("fork", "source")):
        # Journey.verify has already read the two source lists.
        if alias == "fork":
            for route in ("pipelines", "jobs"):
                yield f"{alias}.{route}", route, alias, alias, "owner", 200
        for route in ("pipeline", "pipeline_jobs", "job"):
            yield f"{alias}.{route}", route, alias, alias, "owner", 200
            yield f"{alias}.foreign_{route}", route, alias, other, "owner", 404
        for actor in ("reporter", "maintainer", "outsider"):
            allowed = alias == "source" and actor == ("reporter" if stage == "before" else "maintainer")
            yield f"{alias}.{actor}", "job", alias, alias, actor, 200 if allowed else 404


def observe(journey, fault):
    for key in ("pipeline", "job"):
        value = journey.tracked.get(key)
        ledger.require(data.positive(value) and value != journey.tracked["fork_" + key],
                       "missing or shared pending identity")
    for label, route, target, identity, actor, expected in schedule(journey.prefix):
        substitute = fault and f"{journey.prefix}.pending.{label}" == CONTROL
        project, keys = ("source", "source") if substitute else (target, identity)
        ids = [journey.pid if project == "source" else journey.copy]
        if route not in ("pipelines", "jobs"):
            key = "job" if route == "job" else "pipeline"
            ids.append(journey.tracked["fork_" + key if keys == "fork" else key])
        result = journey.api("pending." + label, DOMAINS[route], route, *ids, actor=actor, expected=expected)
        journey.rows[-1].update(requested_project=project, requested_identity=keys)
        if expected == 404:
            journey.check(hidden=isinstance(result, dict) and result.keys() == {"message"}
                          and isinstance(result["message"], str) and result["message"].strip())
            continue
        if route in ("pipelines", "pipeline_jobs", "jobs"):
            result = journey.one(result)
        if route in ("pipeline", "pipelines"):
            valid = data.matches(result, pipeline(journey, target))
        else:
            if substitute:
                ledger.require(journey.rows[-1]["status"] == 200 and job_matches(journey, "source", result),
                               "control did not read the actual source job")
            valid = job_matches(journey, target, result)
        journey.check(identity=valid)


def claim_schedule():
    for project in PATHS:
        for lookup in ("id", "path"):
            for route in ("pipelines", "jobs"):
                yield f"claim_ci.{project}.{lookup}.{route}", project, lookup, route


def observe_claim(journey, wrong_jobs):
    ids = dict(source=journey.pid, fork=journey.copy, replacement=journey.tracked["replacement"])
    ledger.require(journey.prefix in POST and all(data.positive(n) for n in ids.values())
                   and len(set(ids.values())) == 3, "unbound CI handoff")
    for label, project, lookup, route in claim_schedule():
        switched = wrong_jobs and f"{journey.prefix}.{label}" == CLAIM_CONTROL
        requested = "source" if switched else project
        key = str(ids[requested]) if lookup == "id" else quote(PATHS[requested], safe="")
        reply = journey.client.request("GET", f"/api/v4/projects/{key}/{route}", "owner", None, None)
        journey.record(label, DOMAINS[route], reply["status"], data.ROUTES[route], 200)
        journey.rows[-1].update(lookup=lookup, requested_project=requested)
        journey.check(direct=reply["location"] is None)
        items = reply["body"]
        if project == "replacement":
            if switched:
                ledger.require(reply["status"] == 200 and reply["location"] is None
                               and isinstance(items, list) and len(items) == 1
                               and job_matches(journey, "source", items[0]), "control did not read the original job")
            journey.check(empty=items == [])
        else:
            item = journey.one(items)
            if route == "pipelines":
                journey.check(identity=data.matches(item, pipeline(journey, project)))
            else:
                journey.check(identity=job_matches(journey, project, item))


def check(rows, fault, *, reclaimed=False, wrong_jobs=False):
    ledger.require(not wrong_jobs or (reclaimed and not fault), "unbound CI handoff control")
    expected = [("seed.pending.create", "pipeline_create", "owner", 201, {}),
                ("seed.pending.bind", "pipeline_jobs", "owner", 200, {})]
    for stage in STAGES:
        expected.extend((f"{stage}.{key}", key, "owner", 200, {}) for key in ("pipelines", "jobs"))
        for label, route, project, identity, actor, status in schedule(stage):
            selector = f"{stage}.pending.{label}"
            if fault and selector == CONTROL:
                project = identity = "source"
            expected.append((selector, route, actor, status,
                             dict(requested_project=project, requested_identity=identity)))
    if reclaimed:
        for stage in POST:
            for label, project, lookup, route in claim_schedule():
                selector = f"{stage}.{label}"
                requested = "source" if wrong_jobs and selector == CLAIM_CONTROL else project
                expected.append((selector, route, "owner", 200, dict(requested_project=requested, lookup=lookup)))
    routes = {data.ROUTES[key] for key in DOMAINS}
    probes = [row for row in rows if row["route"] in routes or ".pending." in row["selector"]
              or ".claim_ci." in row["selector"]]
    ledger.require(len(probes) == len(expected), "incomplete pending schedule")
    initial = {}
    drift = []
    for row, (selector, route, actor, status, extra) in zip(probes, expected, strict=True):
        fields = dict(selector=selector, role=actor, domain=DOMAINS[route], route=data.ROUTES[route],
                      expected_status=status, **extra)
        ledger.require(data.matches(row, fields) and type(row["status"]) is int and 100 <= row["status"] <= 599
                       and isinstance(row["differences"], list)
                       and ("status" in row["differences"]) == (row["status"] != status),
                       "unbound pending observation")
        if "lookup" in extra:
            ledger.fields(row, [*fields, "status", "differences"])
            _, stage, label = selector.split(".", 2)
            observation = ledger.encode({k: v for k, v in row.items() if k != "selector"})
            if stage == "initial":
                initial[label] = observation
            elif initial[label] != observation:
                drift.append(label)
        if fault or wrong_jobs:
            differences = ["identity"] if fault and selector == CONTROL else []
            if wrong_jobs and selector == CLAIM_CONTROL:
                differences = ["empty"]
            ledger.require(row["status"] == status and row["differences"] == differences,
                           "unconfirmed pending control")
    return drift
