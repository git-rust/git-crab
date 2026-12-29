"""Negative integration writes, with a non-delivering persisted email control."""

from urllib.parse import quote

import ledger
import rest
import rest_integrations as tasks
from rest_client import resource_exchange as exchange

GROUP = "t02-validation"
PATH = GROUP + "/sample"
MODE = "single_engine_integration_validation"
FIXTURE = "private-integration-validation"
STATE = "rejected-writes-and-email-control"
EMAIL = "emails-on-push"
PROJECT_ONLY = {"apple-app-store", "google-play", "jenkins"}
PINS = {
    "lib/api/helpers.rb": "90ae0bccdbe1117b0d2c15965786c6406f21e5b1b892c3a40931e47575f1a69e",
    "doc/api/openapi/openapi_v3.yaml": "78064963d697e741621d90c2faf50363d75ad0c13276877a7bde34b2688c3d47",
    "app/models/concerns/integrations/base/integration.rb": "7eb9f4515141a94e75fbf1971ff2d919e07b2d68b0d6142b166c6d68bdc1ffcc",
    "app/models/concerns/integrations/base/emails_on_push.rb": "87c149c04154201458d7af6540a6d0172c62dd58e62ac89796b9f51dd3b690c6",
}
# Required string fields from the three sets of CE OpenAPI request schemas.
# The other three production slugs have their own task integration cases.
FIELDS = {
    "apple-app-store": (
        "app_store_issuer_id",
        "app_store_key_id",
        "app_store_private_key_file_name",
        "app_store_private_key",
    ),
    "bamboo": ("bamboo_url", "build_key", "username", "password"),
    "bugzilla": ("project_url", "issues_url", "new_issue_url"),
    "buildkite": ("project_url", "token"),
    "campfire": ("token",),
    "clickup": ("project_url", "issues_url"),
    "confluence": ("confluence_url",),
    "custom-issue-tracker": ("project_url", "issues_url", "new_issue_url"),
    "datadog": ("api_key",),
    "diffblue-cover": ("diffblue_license_key", "diffblue_access_token_name", "diffblue_access_token_secret"),
    "discord": ("webhook",),
    "drone-ci": ("drone_url", "token"),
    "emails-on-push": ("recipients",),
    "ewm": ("project_url", "issues_url", "new_issue_url"),
    "external-wiki": ("external_wiki_url",),
    "gitlab-slack-application": (),
    "google-play": ("package_name", "service_account_key_file_name", "service_account_key"),
    "hangouts-chat": ("webhook",),
    "harbor": ("url", "project_name", "username", "password"),
    "irker": ("recipients",),
    "jenkins": ("jenkins_url", "project_name"),
    "jira": ("url", "password"),
    "jira-cloud-app": (),
    "linear": ("workspace_url",),
    "matrix": ("token", "room"),
    "mattermost": ("webhook",),
    "mattermost-slash-commands": ("token",),
    "microsoft-teams": ("webhook",),
    "packagist": ("username", "token"),
    "phorge": ("project_url", "issues_url"),
    "pipelines-email": ("recipients",),
    "pumble": ("webhook",),
    "pushover": ("api_key", "user_key", "priority"),
    "redmine": ("project_url", "issues_url", "new_issue_url"),
    "slack": ("webhook",),
    "squash-tm": ("url",),
    "teamcity": ("teamcity_url", "build_type", "username", "password"),
    "telegram": ("token", "room"),
    "unify-circuit": ("webhook",),
    "webex-teams": ("webhook",),
    "youtrack": ("project_url", "issues_url"),
    "zentao": ("url", "api_token", "zentao_product_xid"),
}

SERVICE_DOMAINS = {
    "custom-issue-tracker": "W04",
    "squash-tm": "W05",
    "external-wiki": "W06",
    "drone-ci": "W07",
    "pipelines-email": "W07",
    **dict.fromkeys(
        (
            "emails-on-push",
            "gitlab-slack-application",
            "jira",
            "jira-cloud-app",
            "mattermost",
            "mattermost-slash-commands",
            "slack",
        ),
        "W10",
    ),
}


def route(kind, slug):
    return f"PUT {tasks.BASE[kind]}/{slug}"


ROUTES = {route(k, s): f"validation.{k}.{s}" for k in tasks.BASE for s in FIELDS}
DOMAINS = {
    route(k, s): SERVICE_DOMAINS.get(s, "W02") if k == "legacy" else "W10" for k in tasks.BASE for s in FIELDS
}


def check_ce(repo):
    tasks.check_ce(repo)
    for path, digest in PINS.items():
        ledger.require(
            ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest, "changed CE integration contract"
        )


def item(kind, slug, step, expected, **options):
    return dict(
        id=route(kind, slug), kind=kind, slug=slug, step=step, role="owner", expected=expected, **options
    )


def properties(kind):
    return dict(
        recipients=f"{kind}@example.invalid",
        branches_to_be_notified="default",
        disable_diffs=True,
        send_from_committer_email=False,
    )


def absent(kind, slug, step):
    blocked = kind == "group" and slug in PROJECT_ONLY
    return item(kind, slug, step, 400 if blocked else 404, read=True)


def invalid(kind, slug):
    values = dict.fromkeys(FIELDS[slug], "fixture")
    # Authorization must precede validation, including on the legacy alias.
    malformed = dict(values, use_inherited_settings="not-a-boolean")
    req = item(
        kind, slug, "invalid-inheritance", 400, payload=malformed, error="use_inherited_settings is invalid"
    )
    yield from tasks.denied(dict(req, step="denied"))
    yield req
    for name in values:
        yield item(
            kind,
            slug,
            "missing." + name,
            400,
            encoded=True,
            error=name + " is missing",
            payload={k: v for k, v in values.items() if k != name},
        )


def requests(reloaded):
    if not reloaded:
        for kind in tasks.BASE:
            for slug in FIELDS:
                yield from invalid(kind, slug)
                if kind == "legacy" and slug == EMAIL:
                    yield item(kind, slug, "after-rejection", 200, read=True, state="project")
                else:
                    yield absent(kind, slug, "after-rejection")
            # No pushes or delivery. Both event switches are explicitly off.
            payload = dict(properties(kind), push_events=False, tag_push_events=False)
            yield item(kind, EMAIL, "set", 200, payload=payload, state=kind)
            yield item(
                kind,
                EMAIL,
                "bad-update",
                400,
                payload=dict(payload, recipients="other@example.invalid", use_inherited_settings="invalid"),
                error="use_inherited_settings is invalid",
            )
            yield item(kind, EMAIL, "preserved", 200, read=True, state=kind, encoded=True)
    for kind in tasks.BASE:
        for slug in FIELDS:
            if slug == EMAIL:
                yield item(
                    kind,
                    slug,
                    "final",
                    200,
                    read=True,
                    encoded=True,
                    state="group" if kind == "group" else "legacy",
                )
            else:
                yield dict(absent(kind, slug, "final"), encoded=True)


def digest():
    return ledger.digest(ledger.encode([tasks.PINS, PINS, list(requests(False)), list(requests(True))]))


def target(req, ids):
    group = req["kind"] == "group"
    key = (
        quote(GROUP if group else PATH, safe="")
        if req.get("encoded")
        else str(ids["group" if group else "project"])
    )
    path = req["id"].split()[1].replace(":id", key)
    return ("GET" if req.get("read") else "PUT"), "/api/v4" + path


def valid(req, raw, handles, *, save=False):
    expected = req["expected"]
    try:
        data = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, False if expected == 200 else None
    if expected == 400:
        error = {"message": "400 Integration not available"} if req.get("read") else {"error": req["error"]}
        return data == error, None
    if expected != 200:
        parent = "Group" if req["kind"] == "group" else "Project"
        resource = "Integration" if req.get("read") else parent
        message = {401: "401 Unauthorized", 403: "403 Forbidden", 404: f"404 {resource} Not Found"}
        return data == {"message": message[expected]}, None
    schema = tasks.envelope(data, False) and isinstance(data["properties"], dict)
    if not schema:
        return False, False
    if save and req["step"] == "set" and not tasks.remember(req, data, handles):
        return False, True
    props = data["properties"]
    desired = properties(req["state"])
    return (
        data["id"] == handles.get(tasks.identity(req, EMAIL))
        and data["slug"] == EMAIL
        and data["title"] == "Emails on push"
        and data["active"]
        and not data["inherited"]
        and not data["push_events"]
        and not data["tag_push_events"]
        and ledger.encode(props) == ledger.encode(desired)
    ), (props.keys() == desired.keys() and all(type(props[k]) is type(v) for k, v in desired.items()))


project = tasks.project


def read(origin, credentials, _commit, _pid, *, ids, handles):
    rows, snapshots = [], []
    for req in requests(bool(handles)):
        verb, path = target(req, ids)
        status, headers, raw = exchange(origin, credentials[req["role"]], verb, path, req.get("payload"))
        media = headers.get("content-type", "").split(";")[0]
        body, checked = valid(req, raw, handles, save=status == req["expected"] == 200)
        fields = sorted(set(headers) - {"content-type"})
        rows.append(
            project(
                req,
                status,
                media == "application/json",
                fields,
                body,
                checked if status == req["expected"] else None,
            )
        )
        snapshots.append([status, headers, ledger.digest(raw)])
    handles["initialized"] = True
    return rows, snapshots[-len(ROUTES) :]
