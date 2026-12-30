"""Diagnostic-only PyPI group reads, seeded through a private project."""

import ledger
import rest_pypi as feed

GROUP = feed.GROUP
PATH = feed.PATH
MODE = "single_engine_pypi_groups"
ROUTES = {req["id"]: req["name"] for req in feed.reads(group=True)}


def digest():
    queries = list(feed.reads(group=True))
    return feed.digest_plan(ROUTES, [r for r in feed.writes() if r["expected"] == 201] + queries, queries)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    if not handles.get("published"):
        for req in feed.writes():
            if req["expected"] == 201:
                row, _ = feed.observe(req, origin, credentials, ids)
                ledger.require(not row["differences"], "failed to seed PyPI group")
        handles["published"] = True
    return feed.run(feed.reads(group=True), origin, credentials, ids)
