"""Private task integrations on the project, legacy services and group routes."""

from urllib.parse import quote

import ledger
import oracle
import rest
from rest_client import resource_exchange as exchange, resource_projection

GROUP = "t02-integrations"
PATH = GROUP + "/sample"
MODE = "single_engine_task_integrations"
FIXTURE = "private-task-integrations"
STATE = "inherited-local-disabled"
CONFIG = {
    "asana": ("Asana", "api_key", "restrict_to_branch"),
    "assembla": ("Assembla", "token", "subdomain"),
    "pivotaltracker": ("Pivotal Tracker", "token", "restrict_to_branch"),
}
BASE = {
    "project": "/projects/:id/integrations",
    "legacy": "/projects/:id/services",
    "group": "/groups/:id/integrations",
}
EVENTS = set(
    """commit_events push_events issues_events incident_events alert_events confidential_issues_events
             merge_requests_events tag_push_events deployment_events note_events confidential_note_events
             pipeline_events wiki_page_events job_events comment_on_event_enabled""".split()
)
PINS = {
    "app/services/integrations/update_service.rb": "e4f3a5107f5fc8dd12b35fc9fc46dcff8aae10dd6f5a1258434b162681413e0e",
    "lib/api/integrations.rb": "95d3cade1910cbe2d22e5827b45c6b86ab707e352162fdac5e8c3a30cced60d0",
    "lib/api/integrations/integratable_operations.rb": "830ae30e3afea8ad5ead4ba0dd0aebdbd3501aaaf048dca461c12cee51f6fda9",
    "lib/api/helpers/integrations_helpers.rb": "c7a6b431ba08a317308e23a5a88d867762779164639deabbf9020e98a3e36a98",
    "lib/api/entities/integration.rb": "5ccdb25814e5e35f648810dab0b527e11b164b2ebb07660ea0dd022eaf4f51f3",
    "lib/api/entities/integration_basic.rb": "e3d8d0abfac57c482846f204e467d9545b9588d632fe769d9fd9dc01a1176fea",
    "spec/requests/api/integrations_spec.rb": "702fe75cac2d1576936cb8263f33f62a6894849597162aedb33a5ce1f9306b07",
    "spec/fixtures/api/schemas/public_api/v4/integration.json": "e2ddfcbf5d33ab55e529c9f0bece60c012c76edab8454c404a0380cbbaa92783",
    "spec/fixtures/api/schemas/public_api/v4/integrations.json": "c7d6ca52b4a5a02f642a691e926e064066d2bb30a62aa7d4b9013e49015239ca",
    "app/models/concerns/integrations/base/asana.rb": "f1d02c7d8ed97766a88fbb044d09f1e3699f1a20557da69d3180aff2364a437c",
    "app/models/concerns/integrations/base/assembla.rb": "2946c7e50a4c4bc9806478ccdc58e25b3230011b9c7388fa4fe996ca5e1523de",
    "app/models/concerns/integrations/base/pivotaltracker.rb": "6ca8dd18582491313855b9cd0c6fa390b81088862531973539e2482a174ad597",
}


def check_ce(repo):
    for path, digest in PINS.items():
        ledger.require(
            ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest, "changed integration definition"
        )


def route(kind, action):
    base = BASE[kind]
    if action in CONFIG:
        return f"PUT {base}/{action}"
    return {"show": f"GET {base}/:slug", "list": f"GET {base}", "disable": f"DELETE {base}/:slug"}[action]


ROUTES = {route(k, a): f"task.{k}.{a}" for k in BASE for a in (*CONFIG, "show", "list", "disable")}
DOMAINS = {key: ("W02" if "/services" in key else "W10") for key in ROUTES}


def item(kind, action, step, slug=None, *, expected=200, role="owner", **options):
    return dict(
        id=route(kind, action),
        action=action,
        kind=kind,
        step=step,
        slug=slug,
        role=role,
        expected=expected,
        **options,
    )


def denied(req):
    for role, status in (("reporter", 403), ("outsider", 404), ("anonymous", 401)):
        yield dict(req, role=role, expected=status)


def writes():
    for kind in BASE:
        yield (
            item(kind, "list", "empty", visible={})
            if kind != "legacy"
            else item(kind, "list", "prior", visible=dict.fromkeys(CONFIG, "project"))
        )
        for slug, (_, secret, option) in CONFIG.items():
            state = "local" if kind == "legacy" else kind
            payload = {secret: "fixture-only-" + kind, option: state, "push_events": kind != "group"}
            if kind != "legacy":
                yield item(kind, "show", slug + ".missing", slug, expected=404)
            yield item(kind, slug, "invalid", slug, expected=400, field=secret, payload={})
            req = item(kind, slug, "set", slug, state=state, payload=payload, encoded=kind == "legacy")
            yield from denied(dict(req, step="denied"))
            yield req
            alias = {"legacy": "project", "project": "legacy"}.get(kind, kind)
            yield item(alias, "show", slug + ".after." + kind, slug, state=state, encoded=True)
    for kind, slug in (("project", "asana"), ("legacy", "pivotaltracker"), ("group", "assembla")):
        req = item(kind, "disable", "disable", slug, expected=204)
        yield from denied(req)
        yield req
        alias = {"legacy": "project", "project": "legacy"}.get(kind, kind)
        yield item(alias, "show", slug + ".disabled", slug, state="disabled", encoded=True)
    yield item(
        "legacy",
        "asana",
        "restore",
        "asana",
        state="restore",
        payload={"api_key": "fixture-only-restore", "use_inherited_settings": True},
    )


def requests(reloaded):
    if not reloaded:
        yield from writes()
    for kind in BASE:
        states = (
            {"asana": "group", "assembla": "disabled", "pivotaltracker": "group"}
            if kind == "group"
            else {"asana": "inherited", "assembla": "local", "pivotaltracker": "disabled"}
        )
        listing = item(
            kind,
            "list",
            "active",
            visible={k: v for k, v in states.items() if v != "disabled"},
            encoded=kind == "legacy",
        )
        yield listing
        yield from denied(listing)
        for slug, state in states.items():
            req = item(kind, "show", slug + ".final", slug, state=state, encoded=kind != "legacy")
            yield req
            yield from denied(req)


def digest():
    return ledger.digest(ledger.encode([PINS, list(requests(False)), list(requests(True))]))


def target(req, ids):
    verb, path = req["id"].split()
    group = req["kind"] == "group"
    key = (
        quote(GROUP if group else PATH, safe="")
        if req.get("encoded")
        else str(ids["group" if group else "project"])
    )
    return verb, "/api/v4" + path.replace(":id", key).replace(":slug", req["slug"] or "")


def identity(req, slug):
    return ("group" if req["kind"] == "group" else "project", slug)


def remember(req, row, handles):
    if (
        not isinstance(row, dict)
        or type(row.get("id")) is not int
        or row["id"] <= 0
        or row.get("slug") != req["slug"]
    ):
        return False
    key = identity(req, req["slug"])
    if key in handles:
        return handles[key] == row["id"]
    if row["id"] in handles.values():
        return False
    handles[key] = row["id"]
    return True


def envelope(row, basic):
    if not isinstance(row, dict):
        return False
    flags = EVENTS | {"inherited", "active"}
    fields = flags | {"id", "slug", "title", "created_at", "updated_at"}
    if not basic:
        fields.add("properties")
    if row.keys() != fields or not all(type(row[k]) is bool for k in flags):
        return False
    try:
        for field in ("created_at", "updated_at"):
            oracle.timestamp(row[field], "/integration")
    except oracle.Failure:
        return False
    return (
        type(row["id"]) is int and row["id"] > 0 and all(isinstance(row[k], str) for k in ("title", "slug"))
    )


def schema(row, slug, basic):
    if slug not in CONFIG or not envelope(row, basic):
        return False
    if not basic:
        props = row.get("properties")
        option = CONFIG[slug][2]
        if (
            not isinstance(props, dict)
            or props.keys() != {option}
            or not isinstance(props[option], (str, type(None)))
        ):
            return False
    return True


def entity(req, row, slug, state, handles, basic):
    if not isinstance(row, dict):
        return False
    title, _, option = CONFIG[slug]
    active = state not in ("disabled", "restore")
    inherited = state in ("restore", "inherited")
    value = ("group" if inherited else state) if active else None
    push = state not in ("group", "inherited") and req["kind"] != "group"
    expected_id = handles.get(identity(req, slug))
    return (
        expected_id is not None
        and type(row.get("id")) is int
        and row["id"] == expected_id
        and row.get("title") == title
        and row.get("slug") == slug
        and row.get("active") is active
        and row.get("inherited") is inherited
        and row.get("push_events") is push
        and ("properties" not in row if basic else row.get("properties") == {option: value})
    )


def valid(req, raw, handles, *, save=False):
    expected = req["expected"]
    if expected == 204:
        return raw == b"", None
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if expected == 200 else None
    if expected >= 400:
        key = "error" if expected == 400 else "message"
        return (
            isinstance(data, dict)
            and data.keys() == {key}
            and isinstance(data[key], str)
            and bool(data[key].strip())
            and req.get("field", "") in data[key].lower()
        ), None
    if req["action"] == "list":
        if not isinstance(data, list) or not all(
            isinstance(x, dict) and isinstance(x.get("slug"), str) for x in data
        ):
            return False, False
        visible = req["visible"]
        ok = (
            len(data) == len(visible)
            and {x["slug"] for x in data} == visible.keys()
            and all(entity(req, x, x["slug"], visible[x["slug"]], handles, True) for x in data)
        )
        return ok, all(schema(x, x["slug"], True) for x in data)
    checked = schema(data, req["slug"], False)
    if save and req["step"] == "set" and req["action"] in CONFIG:
        if not checked or not remember(req, data, handles):
            return False, checked
    return entity(req, data, req["slug"], req["state"], handles, False), checked


def project(req, status, media, headers, body, schema_ok):
    row = resource_projection(req, status, media, headers, body)
    checked = status == req["expected"] == 200
    ledger.require(
        type(schema_ok) is bool if checked else schema_ok is None, "invalid integration schema verdict"
    )
    if schema_ok is False:
        row["differences"].append("schema")
    return dict(row, schema_ok=schema_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    reloaded = bool(handles)
    rows, snapshots = [], []
    for req in requests(reloaded):
        verb, path = target(req, ids)
        status, headers, raw = exchange(origin, credentials[req["role"]], verb, path, req.get("payload"))
        media = headers.get("content-type", "").split(";")[0]
        body, checked = valid(req, raw, handles, save=status == req["expected"] == 200)
        fields = sorted(set(headers) - {"content-type"})
        rows.append(
            project(
                req,
                status,
                media == ("" if req["expected"] == 204 else "application/json"),
                fields,
                body,
                checked if status == req["expected"] else None,
            )
        )
        snapshots.append([status, headers, ledger.digest(raw)])
    handles["initialized"] = True
    return rows, snapshots[-len(list(requests(True))) :]
