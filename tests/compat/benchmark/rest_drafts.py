"""Private draft reviews and the resource histories of a merge request and issue."""

from urllib.parse import quote, urlencode

import ledger
import oracle
import rest
import rest_issuable_awards as parents
import rest_snippet_notes as common
import rest_subscriptions as personal
from rest_branches import resource_pagination
from rest_client import resource_exchange as exchange

GROUP, PATH = parents.GROUP, parents.PATH
MODE = "single_engine_drafts"
FIXTURE = "private-draft-reviews"
STATE = "published-and-private-comments"
MEMBERS, ROLES = personal.MEMBERS, personal.ROLES
ISSUE, REVIEW = personal.ISSUE, personal.REVIEW
PINS = ledger.unique((path, sha) for sha, path in (
    ("9a7c04cb3444f75b4ab2e3243157cfbf58387d6c43adff70f5ac0b56a6720c13", "app/finders/resource_milestone_event_finder.rb"),
    ("4751840ae70818b6f45c5cd152f203b5dc490e91e89d791b95b7b75ac159b831", "app/finders/resource_state_event_finder.rb"),
    ("b6daf433006c7d72024c16134630d482afa7f7e0ac3dbac35058e35d01a1fe6f", "app/models/concerns/diff_positionable_note.rb"),
    ("e93241eec1b45588ac19d189e2d201ec47f979d3ad2340aca194b0b676882af3", "app/models/draft_note.rb"),
    ("f52f0c2733397bba7b565d90515dd0b9b130c70c8a1280d66623e50a749b3542", "app/models/merge_request.rb"),
    ("2bacde4f7e04a309ce48d398aca0bbca89f10c0e93b83ec1d0a8c42c2138e4b0", "app/models/resource_label_event.rb"),
    ("63f9a0d165183126467ba24b5a9d25a449953e51a16008520b98fa6b51c3b33d", "app/models/resource_milestone_event.rb"),
    ("3156321c6a74cced4572e93fb8a3087dfddf08558af8222d2f81c995ff535591", "app/models/resource_state_event.rb"),
    ("da3e5dd6d6085a5ecbafcb3318502cd5a8c8a3d907e82b404182d6c05f6d0170", "app/models/resource_timebox_event.rb"),
    ("ca54ee8cfabe6bb686ed82fbc5e485c42fb4a8a925df48dc973729d9895e4c3d", "app/policies/draft_note_policy.rb"),
    ("fae16088f2c4404cb28bcfe1dc907c88bd4d93fa000ae36c2c68337ecb64ceb8", "app/policies/merge_request_policy.rb"),
    ("ce27f7f1213006899ec19e06101e1b77500f8bd7c40b84f7bde1b866534cb3c4", "app/services/draft_notes/base_service.rb"),
    ("d2ad687267b7a1aecfd96bb4532fffd9655bef490323e0fdc13fe6bebb188d89", "app/services/draft_notes/create_service.rb"),
    ("6c0912c792c5ec8e4673cf96684811288f32f8d907bc7fac9ed041110a4229ab", "app/services/draft_notes/destroy_service.rb"),
    ("2e1c8548beeafcec0b9a01df60deeb6e32175494b055bf2ef5351c331afa0bd1", "app/services/draft_notes/publish_service.rb"),
    ("8dfccfbb923a4a627dbfe950ca36b9732293ce735f05e0251d5456c96ad99362", "app/services/resource_events/base_change_timebox_service.rb"),
    ("6b9320e6845ac4357f5ce48d8385d31d0560c1f91cca8cc5349b4090e2d2a72c", "app/services/resource_events/change_labels_service.rb"),
    ("8c461a1d4008d7018df4609c89e86257f17749a1fbfa4410be24ccef58116019", "app/services/resource_events/change_milestone_service.rb"),
    ("6d496f43f1c70d60677c4907370274cb56e65a72dba11714023fffca9d7161a0", "app/services/resource_events/change_state_service.rb"),
    ("2b26a0126e7d934f0dffa6aa7238b19fbb210546ab4cb7a1d942e29530c1b623", "config/authz/roles/maintainer.yml"),
    ("87d6cb3f8ac877a1c2023f60c5b2d8228b664fe7e9639da45b973da11495e211", "config/authz/roles/reporter.yml"),
    ("f0cdb14f347d9feb1617eb66c592ee94e15ce7804250f90242fa8d76e8bb4a2d", "gems/gitlab-diff/lib/gitlab/diff/formatters/base_formatter.rb"),
    ("b1d92404fa37e8ab1f13eaa2e6164c16180a446b976057d37f156f87efd0d5a4", "gems/gitlab-diff/lib/gitlab/diff/formatters/text_formatter.rb"),
    ("4f73fe910533e295c26942499ce570a8e146197b2e6816e64f19687398454287", "lib/api/draft_notes.rb"),
    ("206ce3a43c28bb0f639d058e0072f9b5f09bdb9282f3ffe1523357a3a19ae0a9", "lib/api/entities/draft_note.rb"),
    ("281ad985bc6d11a427fc740639e689786b1d0f8e7e671053493f596bf0f67f41", "lib/api/entities/label_basic.rb"),
    ("5be517ae547f09aa0a79cd4cb895913561a4591fc9e07ca4014cd1206a832254", "lib/api/entities/milestone.rb"),
    ("6c0f7e3c9f94ccc14c78a8133e8091e5878daef4f1427a59ccad384bd8b4ea6e", "lib/api/entities/resource_label_event.rb"),
    ("3cf9cfcbb751f4bda5b5f59f9d3c20450b5371c41831ee6af59f0267e5d6b139", "lib/api/entities/resource_milestone_event.rb"),
    ("47a5d27a80e1ad271e5fc4db2a0c8d9fa6df20d5826204626555a6a2c28af817", "lib/api/entities/resource_state_event.rb"),
    ("4acdc0edb39f9f2abb4411e5ba2a7fad1c8ed32a47719a2e07f845ae750a99fd", "lib/api/helpers/resource_events_helpers.rb"),
    ("385bdcf143c8d01f81499191e9f61d7bb72f2fcb4411d20492971872d08ebb51", "lib/api/labels.rb"),
    ("5a87b34ae9979b532222140b0b47c66cdc29aeda8570fc134c81b0535406393b", "lib/api/pagination_params.rb"),
    ("3295715df78ad14d4cfde7913f32883b24a8c718780eb7ae0699b34463d6670d", "lib/api/project_milestones.rb"),
    ("c340c43fc34c58ce3cea729d5eafe90e426cb9ea0ecf29dd38bf527840275d91", "lib/api/resource_label_events.rb"),
    ("892c66061623b2e1f747998cf1dd022c677cc89368bb1a13fa3eecf3af1fc39f", "lib/api/resource_milestone_events.rb"),
    ("cb17de351315e8a5a020c0f6feaa7aa69cc4be8898a39f6e5b4d1d2ed580e35e", "lib/api/resource_state_events.rb"),
    ("549cebf708c533a44df6c262e92b9b91eced419199fbd916762fb10f0c9fadc0", "lib/gitlab/diff/position.rb"),
    ("dd3df7dac89212cd30c5e280099c0c705977270b64b1abc0ef653e5510f83ba5", "spec/lib/api/entities/draft_note_spec.rb"),
    ("129988d7aaa1e88ad0f663ecb28067a976ac8aa4c1e573111049d4796ffb3e27", "spec/requests/api/draft_notes_spec.rb"),
    ("60dd27bf422c64f65f77fc6414b8b3be4d37709d52961b917c211a008b62bbdb", "spec/requests/api/merge_requests_spec.rb"),
    ("694d626d8c21fd44b21e6e4f8b11760b46ab4e1cd5480081c399560fdbbd078d", "spec/requests/api/resource_label_events_spec.rb"),
    ("9a3f49cc8b64535d692d6e40b71dc668418f68d0744b2bf8a03892eb6cc04274", "spec/requests/api/resource_milestone_events_spec.rb"),
    ("e00ed446fcc0a612ed6ae7b2cd69203a28283236ee279f4c556e1ff1e81ef5c4", "spec/requests/api/resource_state_events_spec.rb"),
    ("6e16aa81b68cdbf2d1bf7ea88eee8be46a5fce9127a214fa41ca8668c509838b", "spec/support/shared_examples/requests/api/resource_label_events_api_shared_examples.rb"),
    ("bb3ea9cad6a9f08d5ebcc6b6a212d633961859f4f7c97329698af79ec47db5d9", "spec/support/shared_examples/requests/api/resource_milestone_events_api_shared_examples.rb"),
    ("4f35a41e1df5b5155b8be14e45d064db53c8a057db3174a185325c6ffa6b4c31", "spec/support/shared_examples/requests/api/resource_state_events_api_shared_examples.rb"),
))


def check_ce(repo):
    parents.check_ce(repo)
    for path, digest in PINS.items():
        ledger.require(ledger.digest(rest.git_blob(repo, ledger.CE, path)) == digest, "changed draft or event source")
    lines = rest.git_blob(repo, ledger.CE, "lib/api/api.rb").decode().splitlines()
    mounts = {289: "DraftNotes", 380: "ResourceMilestoneEvents", 437: "Labels", 442: "ProjectMilestones",
              447: "ResourceLabelEvents", 448: "ResourceStateEvents"}
    ledger.require(all(lines[n - 1].strip() == "mount ::API::" + name for n, name in mounts.items()),
                   "missing draft or event mount")


COLLECTION = "/projects/:id/merge_requests/:merge_request_iid/draft_notes"
DETAIL = COLLECTION + "/:draft_note_id"
EVENTS = ("label", "milestone", "state")
STATES = ("closed", "reopened")
DETAILS = {"issue": (ISSUE, "state"), "issue_label": (ISSUE, "label"),
           **{key + "_event": (REVIEW, key) for key in EVENTS}}
OPERATIONS = {
    "list": "GET " + COLLECTION, "show": "GET " + DETAIL, "create": "POST " + COLLECTION,
    "edit": "PUT " + DETAIL, "delete": "DELETE " + DETAIL, "publish": "PUT " + DETAIL + "/publish",
    "bulk": "POST " + COLLECTION + "/bulk_publish",
    **{op: f"GET /projects/:id/{kind}/:eventable_id/resource_{feed}_events/:event_id"
       for op, (kind, feed) in DETAILS.items()},
    **{key: f"GET /projects/:id/merge_requests/:eventable_id/resource_{key}_events" for key in EVENTS},
}
ROUTES = {route: "drafts." + name for name, route in OPERATIONS.items()}
DOMAINS = {route: "W04" if "/issues/" in route else "W05" for route in ROUTES}
# The Rails typed serializer supplies a default Gitlab::Diff::Position.
# DraftNote uses the text formatter and removes ignore_whitespace_change.
POSITION = dict(base_sha=None, start_sha=None, head_sha=None, new_path=None, old_path=None,
                position_type="text", new_line=None, old_line=None, line_range=None)
TEXT = dict(single="Review · 原文", edited="Review · исправлено", first="First", second="Second",
            trash="Removed", summary="Summary", kept="Private · 未公開")
PUBLIC = ("edited", "first", "second", "summary")
LABEL, COLOR, TITLE = "Reviewed", "#123456", "Next review"


def item(name, role, step, expected=200, **args):
    if expected in (401, 404):
        message = "404 Project Not Found" if step == "denied" else "404 Not found"
        args["error"] = {"message": "401 Unauthorized" if expected == 401 else message}
    return dict(id=OPERATIONS[name], name=name, role=role, step=step, expected=expected, **args)


def create(role, ref):
    return item("create", role, ref, 201, ref=ref, payload=dict(note=TEXT[ref]))


def mutations():
    yield item("create", "owner", "missing", 400, payload={}, error={"error": "note is missing"})
    for role in MEMBERS:
        for ref in ("single", "first", "second", "trash"):
            yield create(role, ref)
    for role in ROLES:
        foreign = "maintainer" if role == "owner" else "owner"
        for name in ("edit", "delete", "publish"):
            payload = dict(note="Changed") if name == "edit" else None
            if role in MEMBERS:
                yield item(name, role, "foreign", 404, actor=foreign, ref="single", payload=payload)
                yield item(name, role, "wrong", 404, other=True, ref="single", payload=payload)
            else:
                yield item(name, role, "denied", 401 if role == "anonymous" else 404,
                           actor=foreign, ref="single", payload=payload)
        if role not in MEMBERS:
            for name in ("create", "bulk"):
                yield item(name, role, "denied", 401 if role == "anonymous" else 404, payload=dict(note="Denied"))
    # Identical private text across authors forces comparison by ID and actor.
    for role in MEMBERS:
        yield item("list", role, "private", visible=["single", "first", "second", "trash"], public=[])
        yield item("show", role, "original", ref="single")
        yield item("edit", role, "correct", ref="single", text="edited", payload=dict(note=TEXT["edited"]))
        yield item("delete", role, "remove", 204, ref="trash")
        yield item("delete", role, "repeat", 404, ref="trash")
        yield item("show", role, "removed", 404, ref="trash")
        yield item("bulk", role, "invalid", 400, payload=dict(reviewer_state="invalid"),
                   error={"error": "reviewer_state does not have a valid value"})
    published = []
    for role in MEMBERS:
        yield item("show", role, "corrected", ref="single", text="edited", public=published)
        published = [*published, [role, "edited"]]
        yield item("publish", role, "one", 204, ref="single", public=published)
        yield item("publish", role, "repeat", 404, ref="single")
        yield item("show", role, "published", 404, ref="single")
        yield item("list", role, "remaining", visible=["first", "second"], public=published)
        published = [*published, *[[role, key] for key in PUBLIC[1:]]]
        yield item("bulk", role, "review", 204, payload=dict(note=TEXT["summary"]), public=published)
        yield item("list", role, "empty", visible=[], public=published)
        yield create(role, "kept")


def requests(reloaded):
    if not reloaded:
        yield from mutations()
    for role in ROLES:
        if role not in MEMBERS:
            for name in ("list", "show", *DETAILS, *EVENTS):
                yield item(name, role, "denied", 401 if role == "anonymous" else 404,
                           actor="owner", ref="kept", action="closed" if name in DETAILS and DETAILS[name][1] == "state" else "add")
            continue
        yield item("list", role, "final", visible=["kept"], public=[[r, k] for r in MEMBERS for k in PUBLIC])
        yield item("list", role, "other", visible=[], other=True)
        yield item("show", role, "retained", ref="kept")
        foreign = "maintainer" if role == "owner" else "owner"
        yield item("show", role, "foreign", 404, ref="kept", actor=foreign)
        yield item("show", role, "wrong", 404, ref="kept", other=True)
        yield item("show", role, "gone", 404, ref="second")
        for name, (_, feed) in DETAILS.items():
            for action in STATES if feed == "state" else ("add", "remove"):
                yield item(name, role, action, action=action)
                yield item(name, role, action + ".wrong", 404, action=action, other=True)
        for name in EVENTS:
            actions = list(STATES) if name == "state" else ["add", "remove"]
            yield item(name, role, "all", page=1, per_page=100, visible=actions)
            for n in (1, 2, 3):
                yield item(name, role, f"page.{n}", page=n, per_page=1, visible=actions)
            yield item(name, role, "other", page=1, per_page=1, visible=[], other=True)
            yield item(name, role, "malformed", 400, query={"per_page": "a"}, error={"error": "per_page is invalid"})
            yield item(name, role, "zero", 400, query={"per_page": "0"}, error={"error": "per_page has a value not allowed"})


def digest():
    return ledger.digest(ledger.encode([parents.PINS, PINS, ROUTES, DOMAINS, personal.USERS, PATH, parents.KINDS,
                                        TEXT, POSITION, LABEL, COLOR, TITLE, DETAILS, changes(REVIEW, "$milestone"),
                                        changes(ISSUE, None), list(requests(False)), list(requests(True))]))


def root(req, ids, kind):
    project = quote(parents.project_key(req, ids), safe="")
    return f"/api/v4/projects/{project}/{kind}/{ids['iid']}"


def target(req, ids, handles):
    method, path = req["id"].split()
    path = path.replace(":id", quote(parents.project_key(req, ids), safe=""))
    for key in (":merge_request_iid", ":eventable_id"):
        path = path.replace(key, str(ids["iid"]))
    if ":draft_note_id" in path:
        ref = ("draft", req.get("actor", req["role"]), req["ref"])
        path = path.replace(":draft_note_id", str(handles[ref]))
    if ":event_id" in path:
        path = path.replace(":event_id", str(handles[req["name"], req["action"]]["id"]))
    params = dict(req.get("query", {}))
    if "page" in req:
        params.update(page=req["page"], per_page=req["per_page"])
    return method, "/api/v4" + path + ("?" + urlencode(params) if params else ""), req.get("payload")


def draft(row, req, ref, ids, handles):
    if not isinstance(row, dict):
        return False, False
    expected = dict(id=handles["draft", req["role"], ref], author_id=ids[req["role"]], merge_request_id=ids[REVIEW],
                    note=TEXT[req.get("text", ref)], position=POSITION, line_code=None, commit_id=None,
                    discussion_id=None, resolve_discussion=False)
    shape = (row.keys() == expected.keys() and all(common.numeric(row[k]) for k in ("id", "author_id", "merge_request_id"))
             and type(row["resolve_discussion"]) is bool and isinstance(row["note"], str)
             and isinstance(row["position"], dict) and row["position"].keys() == POSITION.keys()
             and all(row[k] is None for k in ("line_code", "commit_id", "discussion_id")))
    return shape and row == expected, shape


def draft_list(obj, req, ids, handles):
    # CE does not promise draft ordering. Match a bijection, not just a count.
    if not isinstance(obj, list) or len(obj) != len(req["visible"]):
        return False, False
    refs = {handles["draft", req["role"], key]: key for key in req["visible"]}
    checks = []
    for row in obj:
        if not isinstance(row, dict) or not common.numeric(row.get("id")) or row["id"] not in refs:
            return False, False
        checks.append(draft(row, req, refs.pop(row["id"]), ids, handles))
    return not refs and all(c[0] for c in checks), all(c[1] for c in checks)


def event(row, op, action, ids):
    kind, name = DETAILS[op]
    fields = {"id", "user", "created_at", "resource_type", "resource_id"}
    fields |= ({"state", "source_commit", "source_merge_request_id"} if name == "state"
               else {"action", "label"} if name == "label" else {"action", "state", "milestone"})
    if not (isinstance(row, dict) and row.keys() == fields and common.numeric(row["id"])
            and common.numeric(row["resource_id"]) and personal.basic(row["user"])):
        return False, False
    try:
        oracle.timestamp(row["created_at"], "/created_at")
    except oracle.Failure:
        return False, False
    role = "owner" if action in ("closed", "add") else "maintainer"
    valid = (row["resource_type"] == parents.KINDS[kind] and row["resource_id"] == ids[kind]
             and personal.actor(row["user"], role, ids))
    if name == "state":
        return (valid and row["state"] == action and row["source_commit"] is None
                and row["source_merge_request_id"] is None, isinstance(row["state"], str))
    nested = row[name]
    if not isinstance(nested, dict) or not common.numeric(nested.get("id")):
        return False, False
    valid = valid and row["action"] == action and nested["id"] == ids[name]
    if name == "label":
        return (valid and nested.get("name") == LABEL and nested.get("color") == COLOR and nested.get("archived") is False,
                nested.keys() == {"id", "name", "color", "text_color", "description", "description_html", "archived"}
                and type(nested["archived"]) is bool and isinstance(nested["text_color"], str)
                and all(isinstance(nested[k], (str, type(None))) for k in ("description", "description_html")))
    return (valid and row["state"] == "opened" and nested.get("project_id") == ids["project"]
            and nested.get("title") == TITLE and nested.get("iid") == ids["milestone_iid"] and nested.get("state") == "active",
            nested.keys() == {"id", "iid", "project_id", "title", "state", "description", "start_date", "due_date",
                              "expired", "web_url", "created_at", "updated_at"}
            and all(common.numeric(nested[k]) for k in ("iid", "project_id")) and parents.uri(nested["web_url"])
            and personal.dates(nested) and nested["expired"] is False
            and all(nested[k] is None for k in ("start_date", "due_date")))


def pair(rows, op, ids):
    """Match both transitions without assuming a default SQL result order."""
    name = DETAILS[op][1]
    if not isinstance(rows, list) or len(rows) != 2 or not all(isinstance(row, dict) for row in rows):
        return None
    actions = STATES if name == "state" else ("add", "remove")
    key = "state" if name == "state" else "action"
    if not all(row.get(key) in actions and all(event(row, op, row[key], ids)) for row in rows):
        return None
    events = {row[key]: row for row in rows}
    if events.keys() != set(actions) or rows[0]["id"] == rows[1]["id"]:
        return None
    before, after = (oracle.timestamp(events[k]["created_at"], "/created_at")[0] for k in actions)
    return events if before <= after else None


def collection(req, obj, ids, handles):
    if not req["visible"]:
        return obj == [], isinstance(obj, list)
    name = req["name"]
    if req["step"] == "all":
        checked = pair(obj, name + "_event", ids) is not None
        return checked and ledger.encode(obj) == ledger.encode(handles[name]), checked
    start = req["page"] - 1
    # Match the order and identity observed on the complete validated list.
    expected = handles[name][start:start + 1]
    shape = isinstance(obj, list) and all(event(r, name + "_event", req["visible"][0], ids)[1] for r in obj)
    return ledger.encode(obj) == ledger.encode(expected), shape


def valid(req, raw, ids, handles, *, save=False):
    if req["expected"] == 204:
        return raw == b"", None
    try:
        row = ledger.decode(raw)
    except (ValueError, RecursionError):
        return False, None if "error" in req else False
    if "error" in req:
        return row == req["error"], None
    name = req["name"]
    if name in DETAILS:
        ok, shape = event(row, name, req["action"], ids)
        return ok and ledger.encode(row) == ledger.encode(handles[req["name"], req["action"]]), shape
    if name in EVENTS:
        return collection(req, row, ids, handles)
    if name == "list":
        return draft_list(row, req, ids, handles)
    if save:
        key = ("draft", req["role"], req["ref"])
        ledger.require(name == "create" and isinstance(row, dict) and common.numeric(row.get("id"))
                       and key not in handles and all(value != row["id"] for k, value in handles.items()
                                                    if k[0] == "draft"), "missing or repeated draft ID")
        handles[key] = row["id"]
    return draft(row, req, req["ref"], ids, handles)


def fetch(origin, token, path, payload=None):
    status, headers, raw = exchange(origin, token, "GET" if payload is None else "PUT", path, payload)
    evidence = [status, headers, ledger.digest(raw)]
    if status == 200 and headers.get("content-type", "").split(";")[0] == "application/json":
        try:
            return ledger.decode(raw), evidence
        except (ValueError, RecursionError):
            pass
    return None, evidence


def seed(api, origin, owner, ids):
    project = f"/projects/{ids['project']}"
    label = api(origin, owner, project + "/labels", dict(name=LABEL, color=COLOR))
    milestone = api(origin, owner, project + "/milestones", dict(title=TITLE))
    ledger.require(label["name"] == LABEL and label["color"] == COLOR and milestone["title"] == TITLE
                   and milestone["project_id"] == ids["project"], "wrong metadata fixtures")
    ids.update(label=label["id"], milestone=milestone["id"], milestone_iid=milestone["iid"])


def changes(kind, milestone_id):
    add, remove = dict(labels=LABEL), dict(labels="")
    if kind == REVIEW:
        add.update(milestone_id=milestone_id)
        remove.update(milestone_id=0)
    return [("owner", add), ("maintainer", remove), ("owner", dict(state_event="close")),
            ("maintainer", dict(state_event="reopen"))]


def transitions(origin, credentials, ids, handles):
    for kind in (REVIEW, ISSUE):
        path = root(dict(role="owner"), ids, kind)
        for role, payload in changes(kind, ids["milestone"]):
            state = "closed" if payload.get("state_event") == "close" else "opened"
            labels = [LABEL] if payload.get("labels") else []
            # Confirm successful edits on a separate reader before testing the journal.
            for token, body in ((credentials[role], payload), (credentials["reporter"], None)):
                row, _ = fetch(origin, token, path, body)
                ledger.require(isinstance(row, dict) and row.get("state") == state
                               and row.get("labels") == labels and all(common.numeric(row.get(k)) and row[k] == ids[ref]
                                   for k, ref in (("id", kind), ("iid", "iid"), ("project_id", "project"))),
                               "unconfirmed parent transition")
                milestone = row.get("milestone", "")
                assigned = (isinstance(milestone, dict) and common.numeric(milestone.get("id"))
                            and milestone["id"] == ids["milestone"] and milestone.get("title") == TITLE)
                ledger.require(assigned if labels and kind == REVIEW else milestone is None, "unconfirmed milestone change")
    # Do not synthesize event IDs, even when a server exposes only a subset
    # of the feeds. The list supplies both identifiers and the page order.
    for op, (kind, feed) in DETAILS.items():
        path = root(dict(role="owner"), ids, kind) + f"/resource_{feed}_events?page=1&per_page=100"
        rows, _ = fetch(origin, credentials["owner"], path)
        events = pair(rows, op, ids)
        ledger.require(events is not None, "missing event pair for " + op)
        for action, row in events.items():
            handles[op, action] = row
        if kind == REVIEW:
            handles[feed] = rows


def published(rows, expected, ids, handles):
    if not isinstance(rows, list) or len(rows) != len(expected):
        return False, False
    remaining = {(ids[role], TEXT[key]): (role, key) for role, key in expected}
    seen, pending, threads = set(), {}, True
    for row in rows:
        if not (isinstance(row, dict) and parents.schema(row, "note") and row["system"] is False
                and row.get("internal") is False and row.get("noteable_type") == "MergeRequest"
                and all(common.numeric(row.get(k)) and row[k] == ids[ref] for k, ref in
                        (("noteable_id", REVIEW), ("noteable_iid", "iid"), ("project_id", "project")))
                and row["id"] not in seen and personal.dates(row)):
            return False, False
        key = (row["author"]["id"], row["body"])
        if key not in remaining:
            return False, False
        role, ref = remaining.pop(key)
        handle = ("public", role, ref)
        if not personal.actor(row["author"], role, ids) or handles.get(handle, row["id"]) != row["id"]:
            return False, False
        pending[handle] = row["id"]
        seen.add(row["id"])
        if ref == "summary":
            threads &= row.get("type", "") is None and row.get("resolvable") is False
        else:
            threads &= (row.get("type") == "DiscussionNote" and row.get("resolvable") is True
                        and row.get("resolved") is False and row.get("resolved_by", "") is None
                        and row.get("resolved_at", "") is None)
    if remaining:
        return False, False
    handles.update(pending)
    return True, threads


def cross_check(req):
    return "public" in req or (req["name"] in DETAILS and req["expected"] == 200)


def alternate(origin, token, req, ids, handles):
    if "public" in req:
        path = root(req, ids, REVIEW)
        notes, record = fetch(origin, token, path + "/notes?page=1&per_page=100&activity_filter=only_comments")
        mr, detail = fetch(origin, token, path)
        public = req["public"]
        ok, threads = published(notes, public, ids, handles)
        ok = (ok and personal.parent(mr, REVIEW, ids, origin.base)
              and type(mr.get("user_notes_count")) is int and mr["user_notes_count"] == len(public))
        return ok, threads if public else None, [record, detail]
    op = req["name"]
    kind, feed = DETAILS[op]
    rows, record = fetch(origin, token, root(req, ids, kind) + f"/resource_{feed}_events")
    events = pair(rows, op, ids)
    matched = events is not None and all(ledger.encode(row) == ledger.encode(handles[op, k]) for k, row in events.items())
    return matched, None, record


def project(req, status, media, headers, body, schema_ok, alternate_ok, threads_ok):
    row = common.project(req, status, media, headers, body, schema_ok)
    ledger.require(type(alternate_ok) is bool if cross_check(req) else alternate_ok is None, "invalid cross-check")
    ledger.require(type(threads_ok) is bool if req.get("public") else threads_ok is None, "invalid thread verdict")
    if alternate_ok is False:
        row["differences"].append("alternate")
    if threads_ok is False:
        row["differences"].append("threads")
    return dict(row, alternate_ok=alternate_ok, threads_ok=threads_ok)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    reloaded = bool(handles)
    if not reloaded:
        transitions(origin, credentials, ids, handles)
    rows, snapshots = [], []
    for req in requests(reloaded):
        method, path, payload = target(req, ids, handles)
        token = credentials[req["role"]]
        status, headers, raw = exchange(origin, token, method, path, payload)
        expected = req["expected"]
        save = expected == 201
        ledger.require(not save or status == 201, "missing draft for later requests")
        body, shape = valid(req, raw, ids, handles, save=save)
        query = dict(eventable_id=str(ids["iid"]))
        fields = resource_pagination(dict(req, kind="project", query=query), headers, origin.base, path,
                                     dict(project=parents.project_key(req, ids)))
        media = headers.get("content-type", "").split(";")[0]
        other, threads, detail = (alternate(origin, token, req, ids, handles)
                                  if cross_check(req) else (None, None, None))
        rows.append(project(req, status, media == ("" if expected == 204 else "application/json"),
                            fields, body, shape if status == expected else None, other, threads))
        snapshots.append([status, headers, ledger.digest(raw), detail])
    return rows, snapshots[-len(list(requests(True))):]
