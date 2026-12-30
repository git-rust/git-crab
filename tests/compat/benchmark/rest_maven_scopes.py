"""Diagnostic group and instance reads backed by a private Maven project."""

import ledger
import rest_maven as feed

GROUP, PATH = feed.GROUP, feed.PATH
MODE = "single_engine_maven_scopes"
ROUTES = {"GET " + feed.ROOTS[scope] + feed.WILDCARD: scope for scope in ("group", "instance")}


def queries():
    for scope in ROUTES.values():
        yield from feed.reads(scope)


def seed():
    return [r for r in feed.writes() if r["expected"] == 200 and r["algorithm"] is None]


def controls():
    # Confirm each authorized selection via the project, also after restart.
    seen = set()
    for req in queries():
        slot = (req["role"], req["key"], req["part"], req["algorithm"])
        if req["expected"] == 200 and slot not in seen:
            seen.add(slot)
            yield feed.item(req["role"], "project", req["key"], req["part"], algorithm=req["algorithm"])


def digest():
    plan = [*controls(), *queries()]
    return feed.digest_plan(ROUTES, seed() + plan, plan)


def read(origin, credentials, _commit, _pid, *, ids, handles):
    plan = [] if handles.get("published") else seed()
    required = [*plan, *controls()]
    rows, _ = feed.run(required, origin, credentials, ids)
    ledger.require(required and len(rows) == len(required) and all(not row["differences"] for row in rows),
                   "unconfirmed Maven project files")
    handles["published"] = True
    return feed.run(queries(), origin, credentials, ids)
