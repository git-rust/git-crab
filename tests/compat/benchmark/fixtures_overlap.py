"""F04. Direct project and inherited team grants for the same actor."""
from contextlib import ExitStack

import fixtures
import fixtures_protected
import fixtures_push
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


def expected(phase, *, writes=False, push=False, protected=False):
    direct, inherited = PHASES[phase]
    level = max(direct or 0, inherited or 0) or None
    visible = 200 if level else 404
    row = dict(direct=direct, inherited=inherited, effective=visible, level=level,
               listed=level, private=visible, personal=404, main=visible,
               main_protected=True if level else None, main_push=level >= MAINTAINER if level else None,
               point=visible, point_protected=False if level else None, can_push=level >= DEVELOPER if level else None)
    if writes or push or protected:
        if level and level >= DEVELOPER:
            row.update(create=201, after_create=200, delete=204, after_delete=404)
        else:
            denied = 403 if level else 404
            row.update(create=denied, after_create=404, delete=denied, after_delete=200)
    if push:
        allowed = bool(level and level >= DEVELOPER)
        row.update(git_push="created" if allowed else "forbidden" if level else "hidden",
                   git_ref=allowed, fork_push="hidden", fork_ref=False)
    if protected:
        row.update(fixtures_protected.expected(level))
    return row


def member(tenant, row):
    share.identity(tenant, row)
    level = row.get("access_level")
    fixtures.require(level in fixtures.LEVELS.values() and type(level) is int and row.get("expires_at") is None,
                     "invalid overlap membership")
    return level


def check_denial(row):
    fixtures.require(isinstance(row, dict) and row.keys() == {"message"}
                     and isinstance(row["message"], str) and row["message"].strip(), "invalid branch denial")


def branch(tenant, name):
    status, row = tenant._exchange("outsider", "GET", tenant.project+"/repository/branches/"+name)
    if status != 200:
        if status == 404:
            check_denial(row)
        return status, None, None
    index = tenant.graph["git"]["tips"][name]
    fixtures.require(isinstance(row, dict) and row.get("name") == name and isinstance(row.get("commit"), dict)
                     and row["commit"].get("id") == tenant.commits[index], "wrong overlapping branch")
    return status, row.get("protected"), row.get("can_push")


def write_probe(tenant, phase):
    """Try both operations on a new unprotected ref and read each effect as the owner."""
    name = "f04-access-" + phase
    tip = tenant.commits[0]
    branches = tenant.project + "/repository/branches"
    path = branches + "/" + name
    fork = f"/projects/{tenant.ids['projects']['personal']}/repository/branches/{name}"

    def check_ref(row):
        fixtures.require(isinstance(row, dict) and row.get("name") == name and row.get("protected") is False
                         and isinstance(row.get("commit"), dict) and row["commit"].get("id") == tip,
                         "unexpected temporary branch")

    def read(target):
        code, row = tenant._exchange("owner", "GET", target)
        if code == 200:
            check_ref(row)
        else:
            fixtures.require(code == 404, "owner failed to check branch")
            check_denial(row)
        return code

    def create(role):
        code, row = tenant._exchange(role, "POST", branches, dict(branch=name, ref=tip))
        if code == 201:
            check_ref(row)
        else:
            check_denial(row)
        return code

    def delete(role):
        code, row = tenant._exchange(role, "DELETE", path)
        if code == 204:
            fixtures.require(row is None, "unexpected deletion payload")
        else:
            check_denial(row)
        return code

    fixtures.require(read(path) == read(fork) == 404, "existing temporary branch")
    post = create("outsider")
    created = read(path)
    # Even a denied creator must attempt deletion against a branch that exists.
    if created == 404:
        fixtures.require(create("owner") == 201 and read(path) == 200, "missing deletion control")
    fixtures.require(read(fork) == 404, "temporary branch crossed into fork")
    removal = delete("outsider")
    remaining = read(path)
    if remaining == 200:
        fixtures.require(delete("owner") == 204 and read(path) == 404, "temporary branch cleanup failed")
    fixtures.require(read(fork) == 404, "unexpected fork mutation")
    return dict(create=post, after_create=created, delete=removal, after_delete=remaining)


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


def cycle(pair, results, *, writes=False, push=False, protected=False):
    for tenant in pair:
        uid = tenant.ids["users"]["outsider"]
        project = tenant.project+"/members"
        team = f"/groups/{tenant.ids['groups']['team']}/members"
        phases = results[tenant.side] = {}
        current = {}

        def remove(path):
            suffix = "?skip_subresources=true" if path == team else ""
            tenant.request("owner", "DELETE", f"{path}/{uid}"+suffix, status=204, shape=None)

        def restore():
            with ExitStack() as cleanup:
                for path in current:
                    cleanup.callback(remove, path)

        with ExitStack() as session:
            if protected:
                probe = session.enter_context(fixtures_protected.handoff(tenant))
            session.callback(restore)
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
                if writes or push or protected:
                    phases[phase].update(write_probe(tenant, phase))
                if push:
                    phases[phase].update(fixtures_push.probe(tenant, phase))
                if protected:
                    phases[phase].update(probe(phase))
        tenant.check_members("private", inherited=False)
        tenant.check_members("private", inherited=True)


def differences(results, *, writes=False, push=False, protected=False):
    ledger.fields(results, fixtures.SIDES)
    changed = []
    for side in fixtures.SIDES:
        ledger.fields(results[side], PHASES)
        for phase in PHASES:
            row = results[side][phase]
            want = expected(phase, writes=writes, push=push, protected=protected)
            ledger.fields(row, want)
            for key in ("direct", "inherited"):
                ledger.require(ledger.encode(row[key]) == ledger.encode(want[key]), "wrong grant history")
            for key in ("private", "personal", "main", "point", "effective"):
                ledger.require(type(row[key]) is int and 200 <= row[key] <= 599, "invalid access status")
            if writes or push or protected:
                for key in ("create", "delete"):
                    ledger.require(type(row[key]) is int and 200 <= row[key] <= 599, "invalid branch write status")
                for key in ("after_create", "after_delete"):
                    ledger.require(type(row[key]) is int and row[key] in (200, 404), "incomplete owner read")
            if push:
                for key in ("git_push", "fork_push"):
                    ledger.require(row[key] in ("created", "forbidden", "hidden"), "invalid Git push outcome")
                for key in ("git_ref", "fork_ref"):
                    ledger.require(type(row[key]) is bool, "missing Git readback")
            if protected:
                fixtures_protected.validate(row)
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
