"""Check the two seeded pushes across sorted page boundaries."""

import ledger
import rename_data as data


STAGES = ("before", "moved", "initial.verify", "restart.verify")
CONTROL = "restart.verify.event_pages.asc.2"


def schedule():
    for order, indexes in (("asc", (1, 0, None)), ("desc", (0, 1, None))):
        for page, index in enumerate(indexes, 1):
            yield f"event_pages.{order}.{page}", order, page, index


def matches_page(journey, items, index):
    if index is None:
        return items == []
    if not isinstance(items, list) or len(items) != 1:
        return False
    event_id = journey.tracked.get(f"push{index}")
    start, end = (journey.start, journey.head) if index == 0 else (None, journey.start)
    return (
        data.positive(event_id)
        and data.matches(
            items[0],
            dict(id=event_id, project_id=journey.pid, author_id=journey.ids["owner"]),
        )
        and data.matches(
            items[0].get("push_data"),
            dict(ref="main", ref_type="branch", commit_from=start, commit_to=end),
        )
    )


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


def check(rows, fault):
    probes = [
        r
        for r in rows
        if r["route"] == data.ROUTES["events"] or ".event_pages." in r["selector"]
    ]
    expected = []
    for stage in STAGES:
        expected.append((stage + ".events", None))
        expected.extend((f"{stage}.{label}", page) for label, _, page, _ in schedule())
    ledger.require(len(probes) == len(expected), "incomplete event schedule")
    for row, (selector, page) in zip(probes, expected, strict=True):
        repeat = fault and selector == CONTROL
        fields = dict(
            selector=selector,
            domain="W06",
            role="owner",
            expected_status=200,
            route=data.ROUTES["events"],
        )
        if page is not None:
            fields["requested_page"] = 1 if repeat else page
        ledger.require(data.matches(row, fields), "wrong event binding")
        if fault:
            ledger.require(
                row["status"] == 200
                and row["differences"] == (["event"] if repeat else []),
                "unconfirmed repeated page control",
            )
