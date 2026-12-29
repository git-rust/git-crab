"""R00. Follow a pending push pipeline and an independent fork pipeline through the handoff."""

import ledger
import rename_data as data

STAGES = {"before": data.OLD, "moved": data.MOVED, "initial.verify": data.FINAL, "restart.verify": data.FINAL}
CONTROL = "restart.verify.pending.fork.job"
DOMAINS = {"pipeline_create": "W07", "pipeline": "W07", "pipelines": "W07",
           "jobs": "W07R", "pipeline_jobs": "W07R", "job": "W07R"}


def pipeline(journey, alias):
    fork = alias == "fork"
    project = journey.copy if fork else journey.pid
    number = journey.tracked["fork_pipeline" if fork else "pipeline"]
    path = data.FORK if fork else STAGES[journey.prefix]
    return dict(id=number, iid=journey.tracked["fork_iid"], project_id=project, ref="main",
                source="api" if fork else "push", sha=journey.head, status="pending",
                web_url=f"{journey.client.base}/{path}/-/pipelines/{number}")


def job_matches(journey, alias, row):
    fork = alias == "fork"
    number = journey.tracked["fork_job" if fork else "job"]
    path = data.FORK if fork else STAGES[journey.prefix]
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


def check(rows, fault):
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
    routes = {data.ROUTES[key] for key in DOMAINS}
    probes = [row for row in rows if row["route"] in routes or ".pending." in row["selector"]]
    ledger.require(len(probes) == len(expected), "incomplete pending schedule")
    for row, (selector, route, actor, status, extra) in zip(probes, expected, strict=True):
        fields = dict(selector=selector, role=actor, domain=DOMAINS[route], route=data.ROUTES[route],
                      expected_status=status, **extra)
        ledger.require(data.matches(row, fields) and type(row["status"]) is int and 100 <= row["status"] <= 599
                       and isinstance(row["differences"], list)
                       and ("status" in row["differences"]) == (row["status"] != status),
                       "unbound pending observation")
        if fault:
            ledger.require(row["status"] == status and row["differences"] == (["identity"] if selector == CONTROL else []),
                           "unconfirmed pending control")
