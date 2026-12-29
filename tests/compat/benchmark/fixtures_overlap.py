"""F04. Direct project and inherited team grants for the same actor."""
from contextlib import ExitStack

import fixtures
import fixtures_share as share
import ledger

REPORTER = fixtures.LEVELS["reporter"]
DEVELOPER = fixtures.LEVELS["developer"]
MAINTAINER = fixtures.LEVELS["maintainer"]
PHASES = {
    "before": (None, None),
    "direct": (REPORTER, None),
    "stronger_team": (REPORTER, DEVELOPER),
    "direct_fallback": (REPORTER, None),
    "promoted": (MAINTAINER, None),
    "stronger_direct": (MAINTAINER, DEVELOPER),
    "team_fallback": (None, DEVELOPER),
    "revoked": (None, None),
    "regranted": (REPORTER, DEVELOPER),
    "cascade": (None, None),
}


def expected(phase):
    direct, inherited = PHASES[phase]
    level = max(direct or 0, inherited or 0) or None
    visible = 200 if level else 404
    return dict(direct=direct, inherited=inherited, effective=visible, level=level,
                listed=level, private=visible, personal=404, main=visible,
                main_protected=True if level else None, main_push=level >= MAINTAINER if level else None,
                point=visible, point_protected=False if level else None, can_push=level >= DEVELOPER if level else None)


def member(tenant, row):
    share.identity(tenant, row)
    level = row.get("access_level")
    fixtures.require(level in fixtures.LEVELS.values() and type(level) is int and row.get("expires_at") is None,
                     "invalid overlap membership")
    return level


def branch(tenant, name):
    status, row = tenant._exchange("outsider", "GET", tenant.project+"/repository/branches/"+name)
    if status != 200:
        if status == 404:
            fixtures.require(isinstance(row, dict) and row.keys() == {"message"}
                             and isinstance(row["message"], str) and row["message"].strip(), "invalid hidden branch")
        return status, None, None
    index = tenant.graph["git"]["tips"][name]
    fixtures.require(isinstance(row, dict) and row.get("name") == name and isinstance(row.get("commit"), dict)
                     and row["commit"].get("id") == tenant.commits[index], "wrong overlapping branch")
    return status, row.get("protected"), row.get("can_push")


def observe(tenant, phase, project, team, uid):
    want = expected(phase)
    share.identity(tenant, tenant.request("outsider", "GET", "/user"))
    for name, path in (("direct", project), ("inherited", team)):
        if want[name] is None:
            tenant.request("owner", "GET", f"{path}/{uid}", status=404)
        else:
            row = tenant.request("owner", "GET", f"{path}/{uid}")
            fixtures.require(member(tenant, row) == want[name], "wrong direct grant")
    info = tenant.request("owner", "GET", tenant.project)
    fixtures.require(info.get("shared_with_groups") == [], "unexpected invitation")
    tenant.check_members("personal", inherited=True)
    status, row = tenant._exchange("owner", "GET", f"{project}/all/{uid}")
    level = member(tenant, row) if status == 200 else None
    rows = tenant.request("owner", "GET", project+"/all", shape=list)
    listed = [member(tenant, r) for r in rows if r.get("id") == uid]
    fixtures.require(len(listed) <= 1, "duplicate effective member")
    projects = tenant.project_access({"outsider": {key: want[key] for key in ("private", "personal")}})
    main, protected, main_push = branch(tenant, "main")
    point, protected_point, can_push = branch(tenant, "point-000")
    return dict(direct=want["direct"], inherited=want["inherited"], effective=status, level=level,
                listed=listed[0] if listed else None, main=main, main_protected=protected, main_push=main_push,
                point=point, point_protected=protected_point, can_push=can_push, **projects["outsider"])


def cycle(pair, results):
    for tenant in pair:
        uid = tenant.ids["users"]["outsider"]
        project = tenant.project+"/members"
        team = f"/groups/{tenant.ids['groups']['team']}/members"
        phases = results[tenant.side] = {}
        current = {}

        def remove(path):
            suffix = "?skip_subresources=true" if path == team else ""
            tenant.request("owner", "DELETE", f"{path}/{uid}"+suffix, status=204, shape=None)

        try:
            for phase, levels in PHASES.items():
                if phase == "cascade":
                    # CE lib/api/members.rb:209 removes direct project grants by default.
                    tenant.request("owner", "DELETE", f"{team}/{uid}", status=204, shape=None)
                    current.clear()
                for path, level in zip((project, team), levels, strict=True):
                    if current.get(path) == level:
                        continue
                    if level is None:
                        remove(path)
                        del current[path]
                    elif path in current:
                        tenant.request("owner", "PUT", f"{path}/{uid}", dict(access_level=level))
                        current[path] = level
                    else:
                        tenant.request("owner", "POST", path, dict(user_id=uid, access_level=level), status=201)
                        current[path] = level
                phases[phase] = observe(tenant, phase, project, team, uid)
        finally:
            with ExitStack() as cleanup:
                for path in current:
                    cleanup.callback(remove, path)
        tenant.check_members("private", inherited=False)
        tenant.check_members("private", inherited=True)


def differences(results):
    ledger.fields(results, fixtures.SIDES)
    changed = []
    for side in fixtures.SIDES:
        ledger.fields(results[side], PHASES)
        for phase in PHASES:
            row = results[side][phase]
            want = expected(phase)
            ledger.fields(row, want)
            for key in ("direct", "inherited"):
                ledger.require(ledger.encode(row[key]) == ledger.encode(want[key]), "wrong grant history")
            for key in ("private", "personal", "main", "point", "effective"):
                ledger.require(type(row[key]) is int and 200 <= row[key] <= 599, "invalid access status")
            for key in ("level", "listed"):
                value = row[key]
                ledger.require(value is None or (type(value) is int and value in fixtures.LEVELS.values()),
                               "invalid effective level")
            ledger.require((row["level"] is not None) == (row["effective"] == 200), "missing member evidence")
            for ref, key in (("main", "main_push"), ("point", "can_push")):
                for value in (row[key], row[ref+"_protected"]):
                    ledger.require(type(value) is bool if row[ref] == 200 else value is None, "missing branch permission")
            for key, value in want.items():
                if row[key] != value:
                    changed.append(dict(side=side, phase=phase, role="outsider", probe=key,
                                        observed=row[key], expected=value))
    return changed
