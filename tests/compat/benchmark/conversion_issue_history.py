"""D05 native import of the two round A UI issues and their lifecycle events."""

from copy import deepcopy
from dataclasses import dataclass

import conversion_copies as copies
import conversion_issue_counter as counter
from conversion_issues import check, instant, matches
import conversion_readers as readers
from fixtures_local import local
import ledger
import rest_client
import snapshot

READBACK = """
SELECT json_build_object(
  'counts',json_build_array((SELECT count(*) FROM issues), (SELECT count(*) FROM gitlab_issue_imports),
                            (SELECT count(*) FROM issue_state_events)),
  'issues',(SELECT json_agg(json_build_object(
      'id',i.id,'iid',i.iid,'project',p.api_id,'owner',p.owner,'name',p.name,
      'run',r.source_instance,'source',m.source_issue,'origin',m.imported_from,
      'author',i.author,'title',i.title,'description',i.description,'null_description',i.description_is_null,
      'created',i.created_at,'updated',i.updated_at,'closed',i.is_closed,'closed_at',i.closed_at,'by',i.closed_by
    ) ORDER BY i.iid)
    FROM issues i JOIN projects p ON p.id=i.project_id
    JOIN gitlab_issue_imports m ON m.issue_id=i.id AND m.target_project=p.id AND m.source_project=p.api_id
    JOIN gitlab_repository_import_projects r ON r.target_project=p.id AND r.source_id=p.api_id
    WHERE p.ready AND NOT i.confidential),
  'events',(SELECT json_agg(json_build_object(
      'id',id,'issue',issue_id,'source',gitlab_source_id,'author',author,
      'state',state,'created',created_at,'commit',source_commit
    ) ORDER BY id) FROM issue_state_events))
"""

# This change preserves every field in the old flat event export.
MOVE_ONE = """
BEGIN;
UPDATE issue_state_events SET issue_id=(SELECT id FROM issues ORDER BY iid DESC LIMIT 1)
WHERE id=(SELECT min(id) FROM issue_state_events);
""" + READBACK + "; ROLLBACK"


@dataclass(frozen=True)
class Plan:
    run: str
    owner: str
    owner_id: int
    project: int
    deleted: int
    issues: list


def plan(folder, raw, accounts):
    state = raw["rounds"]["A"]["state"]["ce"]
    with copies.directory(folder) as parent:
        data = copies.read(parent, "issues", small=True, required=True)
    ledger.require(ledger.digest(data) == raw["exchange"]["checkpoint"]["sha256"]["ce/issues"],
                   "changed issue export")
    work, marker = map(ledger.decode, data.splitlines())
    run = raw["run_id"]
    (owner_id, owner), = ((uid, name) for tenant, uid, name in accounts["accounts"]
                          if tenant == run and name.endswith("owner"))
    check(data, state, owner_id, run)
    return Plan(run, owner, owner_id, state["projects"]["ui"], state["marker"]["deleted"], [work, marker])


def reconcile(item, observed):
    ledger.require(ledger.encode(observed["counts"]) == ledger.encode([2, 2, 44]), "wrong issue totals")
    issues, events = observed["issues"], observed["events"]
    ledger.require(isinstance(issues, list) and isinstance(events, list), "missing imported history")
    seen = set()
    for row, source in zip(issues, item.issues, strict=True):
        copies.register_id(seen, row["id"])
        matches(row, iid=source["iid"], project=item.project, owner=item.owner, name=f"d05-{item.project}",
                run=item.run, source=source["id"], origin="none", author=item.owner, title=source["title"],
                description=source["description"] or "", null_description=source["description"] is None,
                closed=False, closed_at=None, by=None)
        ledger.require(instant(row["created"]) == instant(source["created_at"])
                       and instant(row["updated"]) == instant(source["updated_at"]), "wrong issue times")
    prior = 0
    for row, source in zip(events, item.issues[0]["resource_state_events"], strict=True):
        matches(row, issue=issues[0]["id"], source=source["id"], author=item.owner, state=source["state"], commit=None)
        ledger.require(type(row["id"]) is int and prior < row["id"] < 2**63
                       and instant(row["created"]) == instant(source["created_at"]), "wrong event order or time")
        prior = row["id"]


def control(home, env, item, before):
    local.verify_database(home, env)
    changed = ledger.decode(local.pg(env, MOVE_ONE))
    expected = deepcopy(before)
    expected["events"][0]["issue"] = expected["issues"][1]["id"]
    ledger.require(ledger.encode(changed) == ledger.encode(expected), "wrong event control")
    try:
        reconcile(item, changed)
    except ValueError:
        return
    raise ValueError("undetected event reassignment")


def after_close(before, observed, closed_at):
    ledger.require(isinstance(observed["issues"], list) and len(observed["issues"]) == 2
                   and isinstance(observed["events"], list) and len(observed["events"]) == 45,
                   "missing local closure")
    expected = deepcopy(before)
    issue = expected["issues"][0]
    updated = observed["issues"][0]
    ledger.require(instant(updated["closed_at"]) == instant(updated["updated"]) == closed_at
                   and closed_at > instant(issue["updated"]), "wrong close time")
    issue.update(closed=True, closed_at=updated["closed_at"], updated=updated["updated"], by=issue["author"])
    event = observed["events"][-1]
    matches(event, issue=issue["id"], source=None, author=issue["author"], state="closed", commit=None)
    ledger.require(type(event["id"]) is int and expected["events"][-1]["id"] < event["id"] < 2**63
                   and instant(event["created"]) >= closed_at, "invalid local closure")
    expected["events"].append(event)
    expected["counts"][2] += 1
    ledger.require(ledger.encode(observed) == ledger.encode(expected), "closure changed imported history")


def observe(app, tokens, names, ids, item, stored, *, close):
    readers.check_users(app, tokens, names, ids)
    root = f"/api/v4/projects/{item.project}/issues/"

    def request(suffix, role="owner", status=200, payload=None):
        method = "GET" if payload is None else "PUT"
        code, headers, raw = rest_client.resource_exchange(app, tokens.get(role, ""), method, root+suffix, payload)
        ledger.require(code == status and headers.get("content-type") == "application/json"
                       and "location" not in headers, "unexpected issue response")
        return ledger.decode(raw)

    def actor(row):
        matches(row, username=item.owner, id=ids["owner"])

    for index, row in enumerate(stored["issues"]):
        iid = str(row["iid"])
        issue = request(iid)
        matches(issue, id=row["id"], project_id=item.project, iid=row["iid"], title=row["title"],
                description=None if row["null_description"] else row["description"], imported=False,
                imported_from="none", state="closed" if row["closed"] else "opened", confidential=False,
                web_url=f"{app.base}/{item.owner}/{row['name']}/-/work_items/{iid}")
        actor(issue["author"])
        ledger.require(instant(issue["created_at"]) == instant(row["created"])
                       and instant(issue["updated_at"]) == instant(row["updated"]), "changed API issue time")
        if row["closed"]:
            actor(issue["closed_by"])
            ledger.require(instant(issue["closed_at"]) == instant(row["closed_at"]), "changed API close time")
        else:
            matches(issue, closed_at=None, closed_by=None)
        events = request(iid+"/resource_state_events?per_page=100")
        ledger.require(isinstance(events, list), "missing event list")
        for event, stored_event in zip(events, stored["events"] if index == 0 else [], strict=True):
            matches(event, id=stored_event["id"], resource_id=row["id"], resource_type="Issue",
                    state=stored_event["state"], source_merge_request_id=None, source_commit=None)
            actor(event["user"])
            ledger.require(instant(event["created_at"]) == instant(stored_event["created"]), "changed API event time")
    ledger.require(request(str(item.deleted), status=404) == {"message": "404 Not found"}, "deleted issue returned")
    work = stored["issues"][0]
    for role in ("developer", "reporter", "outsider", "anonymous"):
        anonymous = role == "anonymous"
        denied = request(str(work["iid"])+"/resource_state_events", role, 401 if anonymous else 404)
        ledger.require(denied == {"message": "Credentials required" if anonymous else "Not found"},
                       "unexpected event visibility")
    if close:
        result = request(str(work["iid"]), payload=dict(state_event="close"))
        matches(result, id=work["id"], iid=work["iid"], project_id=item.project, state="closed")
        actor(result["closed_by"])
        return instant(result["closed_at"])
    return None


def exercise(home, env, binary, folder, raw, accounts, mapping, *, high=None, mode=None):
    item = plan(folder, raw, accounts)
    users = home/"mapped-users.tsv"

    def apply(created):
        local.verify_database(home, env)
        ledger.require(plan(folder, raw, accounts) == item and users.read_bytes() == mapping, "changed issue inputs")
        result = snapshot.invoke(env, str(binary), "import-issues", "--owner", item.owner,
                                 "--name", f"d05-{item.project}", "--source-project", str(item.project),
                                 "--source", folder/"issues", "--users", users)
        expected = (f"{created} issues imported, {2-created} previously imported, 0 notes imported; "
                    "0 foreign issues, 0 restricted or unsupported issues, 0 notes and 0 external relations skipped; "
                    f"{44 if created else 0} state events imported, 0 unverified or unsupported state events skipped\n")
        ledger.require(result == expected.encode(), "incomplete issue import")

    def read():
        local.verify_database(home, env)
        return ledger.decode(local.pg(env, READBACK))

    apply(2)
    original = read()
    reconcile(item, original)
    apply(0)
    ledger.require(ledger.encode(read()) == ledger.encode(original), "issues changed on retry")
    control(home, env, item, original)
    ledger.require(ledger.encode(read()) == ledger.encode(original), "issue control did not roll back")
    if mode:
        before = counter.reserve(home, env, item, high, mode)
    start = readers.prepare(home, env, binary, mapping, run=item.run, owner=item.owner, owner_id=item.owner_id)
    with start() as session:
        closed = observe(*session, item, original, close=True)
    changed = read()
    after_close(original, changed, closed)
    apply(0)
    ledger.require(ledger.encode(read()) == ledger.encode(changed), "import overwrote local edit")
    result = dict(starts=2, imports=3, imported_issues=2, imported_events=44, native_closures=1,
                  wrong_parent_rejected=True, stable_ids=True, deleted_iid_reservation_verified=False)
    with start() as session:
        observe(*session, item, changed, close=False)
        if mode:
            counter.verify(home, env, item, before)
            ledger.require(ledger.encode(read()) == ledger.encode(changed), "issue restart drift")
            fresh = counter.allocation(*session, item, before+1, create=True)
            ledger.require(fresh.created >= closed and all(fresh.id != r["id"] for r in changed["issues"]),
                           "allocation did not create a fresh issue")
    if mode:
        expected = dict(changed, counts=[3, 2, 45])
        counter.readback(home, env, item, fresh)
        ledger.require(ledger.encode(read()) == ledger.encode(expected), "allocation changed imported history")
        with start() as session:
            ledger.require(counter.allocation(*session, item, fresh.iid, create=False) == fresh, "changed local issue")
        counter.readback(home, env, item, fresh)
        result.update(starts=3, **counter.measure(item, high, before, fresh.iid))
    else:
        expected = changed
    ledger.require(ledger.encode(read()) == ledger.encode(expected), "issue restart drift")
    return result
