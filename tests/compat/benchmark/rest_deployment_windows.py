"""T02. Exercise private deployment records and freeze periods, without launching a job."""

from urllib.parse import quote, urlencode

import ledger
import rest
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange, resource_projection
from reviews import valid_time

MODE = "single_engine_deployment_windows"
FIXTURE = "private-deployment-windows"
STATE = "superseded-deployment-and-edited-window"
GROUP = "t02-delivery"
GUEST = "deliveryguest"
PATH = GROUP + "/sample"
PINS = {
    "spec/fixtures/api/schemas/public_api/v4/user/basic.json": "333cb546e302e732670430c307a5c2e8babb0ec59f486486a619a073c3e95675",
    "lib/api/deployments.rb": "5140bb91c18ba749bf497fc18540dec46a746553ed2c5efd1dc1a92beb08c199",
    "lib/api/freeze_periods.rb": "43fdf6d77e60d2aa2200f55a7603f2f720f02bb4cf9aed36477ee45f884f0e8e",
    "lib/api/entities/deployment.rb": "f1a8c841d8eacc86034e7522d988deb4c24e8bd651700bb45b56aa53315fc56b",
    "lib/api/entities/deployment_extended.rb": "286c234f8815eb5cdc0719879f8223d470689da67e53d9dd4d6dc6c7d3802aed",
    "lib/api/entities/environment_basic.rb": "32db237e42a64b1531f4790023ebcf6912af8b37987cb33ce69b2d8546a57ad8",
    "lib/api/entities/freeze_period.rb": "8d0917f89ead95667bf9f809545930c7b119d89d5f5a88fe90dca7f9f93aad74",
    "config/authz/roles/guest.yml": "f45822b32cddbd9df95fba8ba1dd0471ffc2ec0da561863c2bfa1cb8bd8fe86d",
    "config/authz/roles/reporter.yml": "87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211",
    "config/authz/roles/maintainer.yml": "2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623",
    "app/finders/ci/freeze_periods_finder.rb": "e1bdd396837533af6c3efe7b867469f9f73ac3dd923e5e18953557b01740c5ca",
    "app/finders/deployments_finder.rb": "7c6f86a2f7284836f5ad214069ae64dc710dde117e076d12006fe8d58a7cce78",
    "app/models/deployment.rb": "c94eecd232104216cfa1834363bb53dc2fb471ce60c860f549a88c76e4662cb7",
    "app/models/ci/freeze_period.rb": "d6342fccf7145de170672fb335639f90326b6e18e50227e66ff3251c7f6604b2",
    "app/models/environment.rb": "d16b9a68deb76d5d5aa5b14c37d3a9f6b4b5eac882a58e75b59dd2762c981c57",
    "app/services/deployments/create_service.rb": "656aabbb2036ee20389be55afd043ec5da024df001b1a28b0b9248f125062e0b",
    "app/services/deployments/update_service.rb": "6acdb8c854fedc52778fdc613a9be3904261e1b699159ca1cc18a22e96539453",
    "app/services/ci/deployments/destroy_service.rb": "5b2f19f1442e5e64bc97b2822393992d51c8ba02a323fd51118817b1a7b7f09a",
    "spec/requests/api/deployments_spec.rb": "2f6ae9290755ea6573e0a2efbe89126ad8d646e2f061d5f994e5133c17645d64",
    "spec/requests/api/freeze_periods_spec.rb": "0fa3b3d11be69f8253cf9b3a31a9bcaa717cd0aa1f2857df0fc1653060ffcfce",
    "spec/fixtures/api/schemas/public_api/v4/deployment.json": "cdc8483fd988ab1e9949c4196ad04f4814731514e095621eeef34a3d2d224ee1",
    "spec/fixtures/api/schemas/public_api/v4/freeze_period.json": "d7a9c89f561f39bf14c478dc68fef90342e469d5b3cf27d641ad6cc984c03548",
    "spec/fixtures/api/schemas/public_api/v4/freeze_periods.json": "6aa2ecf80353126380fb9e1390a636028af7e1437d4ba06c99dde24438571e83",
}
FREEZE = "freeze_periods"
DEPLOY = "deployments"
ID = {FREEZE: "freeze_period_id", DEPLOY: "deployment_id"}
METHOD = dict(create="POST", edit="PUT", remove="DELETE", show="GET", list="GET", reviews="GET")
EARLY = dict(freeze_start="0 8 * * 1", freeze_end="0 9 * * 1", cron_timezone="UTC")
LATE = dict(freeze_start="0 18 * * 5", freeze_end="0 20 * * 5", cron_timezone="UTC")
FINAL = dict(EARLY, freeze_end="15 11 * * 1", cron_timezone="Asia/Tokyo")


def route(resource, action):
    path = f"{METHOD[action]} /projects/:id/{resource}"
    if action not in ("list", "create"):
        path += "/:" + ID[resource]
    return path + ("/merge_requests" if action == "reviews" else "")


ROUTES = {
    route(res, action): f"delivery.{res}.{action}"
    for res in ID
    for action in METHOD
    if action != "reviews" or res == DEPLOY
}
DOMAINS = {key: "W05" if key.endswith("/merge_requests") else "W09" for key in ROUTES}


def check_ce(repo):
    for path, digest in PINS.items():
        ledger.require(
            ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest, "changed delivery contract"
        )


def item(resource, action, step, slot=None, *, status=200, role="owner", **rest):
    return dict(
        id=route(resource, action),
        resource=resource,
        kind="project",
        action=action,
        step=step,
        slot=slot,
        role=role,
        expected=status,
        **rest,
    )


def rejected(resource, action, slot, payload=None):
    for role, status, message in (
        ("anonymous", 401, "401 Unauthorized"),
        ("outsider", 404, "404 Project Not Found"),
        ("guest" if action in ("list", "show", "reviews") else "reporter", 403, "403 Forbidden"),
    ):
        yield item(
            resource,
            action,
            "denied",
            slot,
            role=role,
            status=status,
            payload=payload,
            error=dict(message=message),
        )


def freeze_changes():
    for key, spec in (("early", EARLY), ("late", LATE), ("drop", dict(LATE, freeze_start="30 17 * * 5"))):
        yield item(FREEZE, "create", key, key, status=201, payload=spec, row=spec, role="maintainer")
    yield item(
        FREEZE,
        "create",
        "missing",
        status=400,
        payload=dict(freeze_start=EARLY["freeze_start"]),
        error=dict(error="freeze_end is missing"),
    )
    yield item(
        FREEZE,
        "create",
        "invalid",
        status=400,
        payload=dict(EARLY, freeze_end="invalid"),
        error=dict(message=dict(freeze_end=["syntax is invalid"])),
    )
    for action, payload in (("create", LATE), ("edit", LATE), ("remove", None)):
        yield from rejected(FREEZE, action, "early", payload)
    yield item(
        FREEZE,
        "edit",
        "replace",
        "early",
        payload=dict(freeze_end=FINAL["freeze_end"], cron_timezone=FINAL["cron_timezone"]),
        row=FINAL,
        encoded=True,
        role="maintainer",
    )
    yield item(
        FREEZE,
        "edit",
        "bad-end",
        "early",
        payload=dict(freeze_end="bad"),
        status=400,
        error=dict(message=dict(freeze_end=["syntax is invalid"])),
    )
    yield item(FREEZE, "remove", "discard", "drop", status=204, role="maintainer")
    yield item(FREEZE, "remove", "retry", "drop", status=404, error=dict(message="404 Not found"))


def record(slot, status):
    return dict(
        environment="canary" if slot == "canary" else "staging",
        ref="main",
        tag=False,
        sha="$head",
        status=status,
    )


def deployment_changes():
    running = record("early", "running")
    done = record("early", "success")
    for action, payload in (("create", running), ("edit", dict(status="success")), ("remove", None)):
        if action == "create":
            yield item(
                DEPLOY,
                "create",
                "running",
                "early",
                status=201,
                payload=running,
                row=running,
                role="maintainer",
            )
        yield from rejected(DEPLOY, action, "early", payload)
    yield item(
        DEPLOY,
        "remove",
        "running",
        "early",
        status=400,
        error=dict(message="Cannot destroy running deployment"),
    )
    for field, value, message in (
        ("sha", "0" * 40, "The commit does not exist"),
        ("ref", "missing", "The branch or tag does not exist"),
    ):
        yield item(
            DEPLOY,
            "create",
            "unknown-" + field,
            status=400,
            payload={**running, field: value},
            error=dict(message={field: [message]}),
        )
    yield item(
        DEPLOY,
        "create",
        "blank",
        status=400,
        payload=dict(running, environment=""),
        error=dict(error="environment is empty"),
    )
    yield item(DEPLOY, "edit", "complete", "early", payload=dict(status="success"), row=done)
    yield item(DEPLOY, "create", "retry-success", "early", status=201, payload=done, row=done)
    yield item(
        DEPLOY,
        "remove",
        "current",
        "early",
        status=400,
        error=dict(message="Deployment currently deployed to environment"),
    )
    for slot, status in (("canary", "failed"), ("late", "running")):
        spec = record(slot, status)
        yield item(
            DEPLOY, "create", slot, slot, status=201, payload=spec, row=spec, encoded=True, role="maintainer"
        )
    yield item(
        DEPLOY, "edit", "supersede", "late", payload=dict(status="success"), row=done, role="maintainer"
    )
    yield item(DEPLOY, "remove", "old", "early", status=204, role="maintainer")
    yield item(DEPLOY, "remove", "retry", "early", status=404, error=dict(message="404 Not found"))


def requests(reloaded):
    if not reloaded:
        yield from freeze_changes()
        yield from deployment_changes()
    for resource, saved, gone in (
        (FREEZE, dict(early=FINAL, late=LATE), "drop"),
        (DEPLOY, dict(canary=record("canary", "failed"), late=record("late", "success")), "early"),
    ):
        for slot, spec in saved.items():
            yield item(resource, "show", slot, slot, row=spec, role="reporter")
            yield item(resource, "show", "path-" + slot, slot, row=spec, encoded=True)
        for action in ("list", "show"):
            yield from rejected(resource, action, "late")
        yield item(resource, "show", "gone", gone, status=404, error=dict(message="404 Not found"))
        filters = [("all", {}, list(saved))]
        if resource == DEPLOY:
            filters.extend(
                [
                    ("reverse", dict(order_by="id", sort="desc"), ["late", "canary"]),
                    ("success", dict(status="success"), ["late"]),
                    ("environment", dict(environment="canary"), ["canary"]),
                    ("running", dict(status="running"), []),
                ]
            )
        for name, query, keys in filters:
            for page in range(1, len(keys) + 2):
                yield item(
                    resource,
                    "list",
                    f"{name}-{page}",
                    role="reporter",
                    page=page,
                    query=query,
                    visible=keys,
                    rows=[saved[k] for k in keys[page - 1 : page]],
                )
    yield item(DEPLOY, "reviews", "unlinked", "late", role="reporter", visible=[], rows=[], page=1, query={})
    yield from rejected(DEPLOY, "reviews", "late")


def digest():
    return ledger.digest(ledger.encode([PINS, list(requests(False)), list(requests(True))]))


def target(req, ids, handles):
    verb, path = req["id"].split()
    parent = quote(PATH, safe="") if req.get("encoded") else str(ids["project"])
    resource = req["resource"]
    path = "/api/v4" + path.replace(":id", parent)
    key = (resource, req["slot"])
    if ":" + ID[resource] in path:
        # Use a missing ID when the requested creation failed. Never address a different record.
        path = path.replace(":" + ID[resource], str(handles.get(key, {}).get("id", 2147483647)))
    if "page" in req:
        path += "?" + urlencode(dict(req["query"], page=req["page"], per_page=1))
    payload = req.get("payload")
    if payload and payload.get("sha") == "$head":
        payload = dict(payload, sha=handles["head"])
    return verb, path, payload


def positive(value):
    return type(value) is int and value > 0


def observe(req, obj, handles):
    if not isinstance(obj, dict) or not positive(obj.get("id")):
        return False
    res, slot = req["resource"], req["slot"]
    key = res, slot
    if key in handles:
        return handles[key]["id"] == obj["id"]
    identity = dict(id=obj["id"], created_at=obj.get("created_at"))
    if res == DEPLOY:
        identity["iid"] = obj.get("iid")
    for other in ("early", "late", "drop", "canary"):
        old = handles.get((res, other))
        if old is not None and (
            identity["id"] == old["id"] or res == DEPLOY and identity["iid"] == old["iid"]
        ):
            return False
    handles[key] = identity
    return True


def user_shape(actor):
    return actor is None or (
        isinstance(actor, dict)
        and positive(actor.get("id"))
        and all(isinstance(actor.get(k), str) for k in ("name", "username", "state", "web_url"))
        and "avatar_url" in actor
        and (actor["avatar_url"] is None or isinstance(actor["avatar_url"], str))
    )


def entity(resource, slot, obj, expected, ids, handles):
    if not isinstance(obj, dict):
        return False, False
    fixed = handles.get((resource, slot), {})
    shape = positive(obj.get("id")) and all(valid_time(obj.get(f)) for f in ("created_at", "updated_at"))
    identity = bool(fixed) and all(ledger.encode(obj.get(k)) == ledger.encode(v) for k, v in fixed.items())
    if resource == FREEZE:
        shape = (
            shape
            and obj.keys() == {"id", "created_at", "updated_at", *EARLY}
            and all(isinstance(obj[k], str) for k in EARLY)
        )
        return shape and identity and all(obj[k] == v for k, v in expected.items()), shape
    actor = obj.get("user")
    env = obj.get("environment")
    shape = (
        shape
        and positive(obj.get("iid"))
        and all(isinstance(obj.get(k), str) for k in ("ref", "sha", "status"))
        and "deployable" in obj
        and (obj["deployable"] is None or isinstance(obj["deployable"], dict))
        and "user" in obj
        and user_shape(actor)
    )
    if not (
        shape
        and identity
        and isinstance(actor, dict)
        and positive(actor.get("id"))
        and actor["id"] == ids["maintainer"]
        and obj["deployable"] is None
        and isinstance(env, dict)
        and positive(env.get("id"))
        and env.get("name") == expected["environment"]
        and env.get("external_url", "") is None
        and isinstance(env.get("slug"), str)
        and env["slug"]
        and all(valid_time(env.get(k)) for k in ("created_at", "updated_at"))
    ):
        return False, shape
    name = env["name"]
    linked = (env["id"], env["slug"], env["created_at"])
    same = handles.setdefault(("environment", name), linked) == linked
    distinct = all(
        handles.get(("environment", other), (None,))[0] != env["id"]
        for other in ("staging", "canary")
        if other != name
    )
    return (
        same
        and distinct
        and obj["sha"] == handles["head"]
        and obj["ref"] == expected["ref"]
        and obj["status"] == expected["status"]
    ), shape


def valid(req, raw, ids, handles, *, save=False):
    code = req["expected"]
    if code == 204:
        return raw == b"", None
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if code < 400 else None
    if code >= 400:
        return ledger.encode(data) == ledger.encode(req["error"]), None
    if req["action"] == "create" and save and not observe(req, data, handles):
        return False, False
    if "rows" not in req:
        return entity(req["resource"], req["slot"], data, req["row"], ids, handles)
    if not isinstance(data, list) or len(data) != len(req["rows"]):
        return False, False
    keys = req["visible"][req["page"] - 1 : req["page"]]
    comparisons = [
        entity(req["resource"], key, obj, spec, ids, handles)
        for key, obj, spec in zip(keys, data, req["rows"], strict=True)
    ]
    return all(value for value, _ in comparisons), all(shape for _, shape in comparisons)


def project(req, status, media, headers, body, schema_ok):
    row = resource_projection(req, status, media, headers, body)
    checked = status == req["expected"] and status in (200, 201)
    ledger.require(type(schema_ok) is bool if checked else schema_ok is None, "invalid delivery schema")
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    reloaded = "head" in handles
    base = f"/api/v4/projects/{ids['project']}/repository/branches/main"
    status, _, raw = exchange(origin, credentials["owner"], "GET", base, None)
    ledger.require(status == 200, "missing delivery branch")
    head = ledger.decode(raw)["commit"]["id"]
    ledger.hexadecimal(head, 40)
    ledger.require(handles.setdefault("head", head) == head, "different branch after restart")
    rows, snapshots = [], []
    for req in requests(reloaded):
        method, path, payload = target(req, ids, handles)
        status, headers, raw = exchange(origin, credentials[req["role"]], method, path, payload)
        body, shape = valid(req, raw, ids, handles, save=status == req["expected"])
        media = headers.get("content-type", "").split(";")[0]
        query = dict(req.get("query", {}))
        if req["action"] == "reviews" and "page" in req:
            query["deployment_id"] = path.split("/")[-2]
        fields = resource_pagination(dict(req, query=query), headers, origin.base, path, ids)
        rows.append(
            project(
                req,
                status,
                media == ("" if req["expected"] == 204 else "application/json"),
                fields,
                body,
                shape if status == req["expected"] else None,
            )
        )
        snapshots.append([status, headers, ledger.digest(raw)])
    return rows, snapshots[-len(list(requests(True))) :]
