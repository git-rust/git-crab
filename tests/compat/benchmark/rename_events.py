"""Check push pages across handoff, restart and reuse of the original path."""

from urllib.parse import quote

import ledger
import rename_data as data
from rename_reclaim import POST
from rest_requests import DENIED


STAGES = ("before", "moved", "initial.verify", "restart.verify")
CONTROL = "restart.verify.event_pages.asc.2"
CLAIM_CONTROL = "reclaimed.restart.claim_events.replacement.path.owner.1"
PATHS = {"source": data.FINAL, "fork": data.FORK, "replacement": data.OLD}


def schedule():
    for order, indexes in (("asc", (1, 0, None)), ("desc", (0, 1, None))):
        for page, index in enumerate(indexes, 1):
            yield f"event_pages.{order}.{page}", order, page, index


def matches_page(journey, items, index, *, pin=False):
    if index is None:
        return items == []
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    if index == "replacement":
        project = journey.tracked["replacement"]
        start, end = None, journey.tracked["replacement_tip"]
        event_id = items[0].get("id") if pin else journey.tracked.get("replacement_push")
        original = (journey.tracked.get("push0"), journey.tracked.get("push1"))
        if not all(map(data.positive, original)) or event_id in original:
            return False
    else:
        project = journey.pid
        event_id = journey.tracked.get(f"push{index}")
        start, end = (journey.start, journey.head) if index == 0 else (None, journey.start)
    valid = (
        data.positive(event_id)
        and data.matches(
            items[0],
            dict(id=event_id, project_id=project, author_id=journey.ids["owner"]),
        )
        and data.matches(
            items[0].get("push_data"),
            dict(ref="main", ref_type="branch", commit_from=start, commit_to=end),
        )
    )
    if valid and pin:
        journey.tracked["replacement_push"] = event_id
    return valid


def observe(journey, fault):
    first = None
    for label, order, page, index in schedule():
        repeat = fault and f"{journey.prefix}.{label}" == CONTROL
        requested = 1 if repeat else page
        items = journey.api(
            label,
            "W06",
            "events",
            journey.pid,
            query=f"?action=pushed&sort={order}&per_page=1&page={requested}",
        )
        journey.rows[-1]["requested_page"] = requested
        journey.check(event=matches_page(journey, items, index))
        if page == 1:
            first = items
        if repeat:
            ledger.require(
                matches_page(journey, items, 1)
                and ledger.encode(items) == ledger.encode(first),
                "wrong repeated event",
            )


def claim_schedule(access):
    # Each reader must reach the first empty page. A fork copies Git history
    # without receiving either of the source's push events.
    for project, indexes, inherited in (
        ("source", (1, 0, None), "maintainer"),
        ("fork", (None,), None),
        ("replacement", ("replacement", None), "reporter"),
    ):
        for lookup, actor in (("id", "owner"), ("path", "owner"), ("path", "reporter"),
                              ("path", "maintainer"), ("path", "outsider")):
            allowed = actor in ("owner", inherited)
            if allowed or access:
                for page, index in enumerate(indexes if allowed else (None,), 1):
                    label = f"claim_events.{project}.{lookup}.{actor}.{page}"
                    yield label, project, lookup, actor, page, index, 200 if allowed else 404


def observe_claim(journey, wrong_event, *, access=False):
    ids = dict(source=journey.pid, fork=journey.copy, replacement=journey.tracked["replacement"])
    ledger.require(journey.prefix in POST and all(data.positive(n) for n in ids.values())
                   and len(set(ids.values())) == 3, "unbound push history")
    for label, project, lookup, actor, page, index, status in claim_schedule(access):
        switched = wrong_event and f"{journey.prefix}.{label}" == CLAIM_CONTROL
        requested = "source" if switched else project
        key = str(ids[requested]) if lookup == "id" else quote(PATHS[requested], safe="")
        url = f"/api/v4/projects/{key}/events?action=pushed&sort=asc&per_page=1&page={page}"
        reply = journey.client.request("GET", url, actor)
        journey.record(label, "W06", reply["status"], data.ROUTES["events"], status, actor)
        journey.rows[-1].update(requested_page=page, requested_project=requested)
        direct = reply["location"] is None
        journey.check(direct=direct)
        items = reply["body"]
        if status == 404:
            shape = "generic" if items == {"message": "Not found"} else "unexpected"
            journey.rows[-1]["denial_shape"] = "project" if items == DENIED else shape
            journey.check(hidden=items == DENIED)
            continue
        if switched:
            ledger.require(reply["status"] == 200 and direct and matches_page(journey, items, 1),
                           "control did not read the original first push")
        pin = (journey.prefix == POST[0] and lookup == "id" and index == "replacement"
               and reply["status"] == 200 and direct)
        journey.check(event=matches_page(journey, items, index, pin=pin))


def bindings(fault, reclaimed, wrong_event, access):
    for stage in STAGES:
        yield dict(selector=stage + ".events", role="owner", expected_status=200)
        for label, _, page, _ in schedule():
            selector = f"{stage}.{label}"
            yield dict(selector=selector, role="owner", expected_status=200,
                       requested_page=1 if fault and selector == CONTROL else page)
    if reclaimed:
        for stage in POST:
            for label, project, _, actor, page, _, status in claim_schedule(access):
                selector = f"{stage}.{label}"
                requested = "source" if wrong_event and selector == CLAIM_CONTROL else project
                yield dict(selector=selector, role=actor, expected_status=status,
                           requested_page=page, requested_project=requested)


def check(rows, fault, *, reclaimed=False, wrong_event=False, access=False):
    ledger.require((not wrong_event or (reclaimed and not fault)) and (not access or reclaimed),
                   "unbound event control")
    probes = [
        r
        for r in rows
        if r["route"] == data.ROUTES["events"] or ".event_pages." in r["selector"] or ".claim_events." in r["selector"]
    ]
    expected = list(bindings(fault, reclaimed, wrong_event, access))
    ledger.require(len(probes) == len(expected), "incomplete event schedule")
    initial = {}
    drift = []
    for row, fields in zip(probes, expected, strict=True):
        fields.update(domain="W06", route=data.ROUTES["events"])
        status = fields["expected_status"]
        selector = fields["selector"]
        ledger.fields(row, [*fields, "status", "differences"] + (["denial_shape"] if status == 404 else []))
        ledger.require(data.matches(row, fields) and type(row["status"]) is int and 100 <= row["status"] <= 599
                       and isinstance(row["differences"], list)
                       and ("status" in row["differences"]) == (row["status"] != status), "wrong event binding")
        if status == 404:
            shape = row["denial_shape"]
            ledger.require(shape in ("project", "generic", "unexpected")
                           and ("hidden" in row["differences"]) == (shape != "project"), "wrong event denial")
        if "requested_project" in fields:
            _, stage, label = selector.split(".", 2)
            observation = ledger.encode({k: v for k, v in row.items() if k != "selector"})
            if stage == "initial":
                initial[label] = observation
            elif initial[label] != observation:
                drift.append(label)
        if fault or wrong_event:
            changed = selector == (CONTROL if fault else CLAIM_CONTROL)
            ledger.require(row["status"] == status and row["differences"] == (["event"] if changed else []),
                           "unconfirmed event control")
    return drift
