"""Diagnostic-only NuGet group reads against populated project data."""

import ledger
import rest_nuget as feed

GROUP = feed.GROUP
PATH = feed.PATH
MODE = "single_engine_nuget_groups"
ROUTES = {req["id"]: req["name"] for req in feed.reads(group=True)}


def digest():
    reads = list(feed.reads(group=True))
    return feed.digest_plan(ROUTES, [r for r in feed.writes() if r["expected"] < 400] + reads, reads)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    if "stamps" not in handles:
        handles["stamps"] = {}
        for req in feed.writes():
            if req["expected"] >= 400:
                continue
            ledger.require(feed.observe(req, origin, credentials[req["role"]], ids, handles)
                           and feed.alternate(req, origin, credentials["reporter"], ids, handles),
                           "failed to seed NuGet group")
    reads = list(feed.reads(group=True))
    return feed.run(reads, origin, credentials, ids, handles, len(reads))
