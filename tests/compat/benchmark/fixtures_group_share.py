"""F04. Recheck inherited project access when either side of a group invitation changes."""
import fixtures
import fixtures_share as share
import ledger

PHASES = ("before", "shared", "detached", "restored", "revoked")


def expected(phase):
    member = share.GROUP if phase != "detached" else None
    link = share.CAP if phase in ("shared", "detached", "restored") else None
    level = min(member, link) if member and link else None
    visible = 200 if level else 404
    return dict(member=member, share=link, team=visible, team_level=level, private=visible, personal=404,
                effective=visible, effective_level=level, main=visible, can_push=False if level else None)


def check_link(tenant, source, active):
    links = source.get("shared_with_groups")
    fixtures.require(fixtures.positive(source.get("id")) and source["id"] == tenant.ids["groups"]["team"]
                     and source.get("full_path") == tenant.paths["team"] and isinstance(links, list)
                     and len(links) == int(active), "wrong source group or link count")
    if active:
        link, = links
        fixtures.require(isinstance(link, dict) and fixtures.positive(link.get("group_id"))
                         and link["group_id"] == tenant.ids["groups"]["empty"]
                         and link.get("group_full_path") == tenant.paths["empty"]
                         and fixtures.positive(link.get("group_access_level"))
                         and link["group_access_level"] == share.CAP and "expires_at" in link
                         and link["expires_at"] is None, "unexpected group invitation")


def observe(tenant, phase):
    want = expected(phase)
    uid = tenant.ids["users"]["outsider"]
    team, empty = (f"/groups/{tenant.ids['groups'][key]}" for key in ("team", "empty"))
    linked = want["share"] is not None
    check_link(tenant, tenant.request("owner", "GET", team), linked)
    for path, alias in ((team+"/invited_groups", "empty"), (empty+"/groups/shared", "team")):
        rows = tenant.request("owner", "GET", path, shape=list)
        fixtures.require(len(rows) == int(linked) and all(
            isinstance(row, dict) and fixtures.positive(row.get("id")) and row["id"] == tenant.ids["groups"][alias]
            and row.get("full_path") == tenant.paths[alias] for row in rows), "group invitation direction")
    share.identity(tenant, tenant.request("outsider", "GET", "/user"))
    if want["member"]:
        member = tenant.request("owner", "GET", empty+f"/members/{uid}")
        share.identity(tenant, member)
        fixtures.require(fixtures.positive(member.get("access_level")) and member["access_level"] == share.GROUP,
                         "wrong invited role")
    else:
        tenant.request("owner", "GET", empty+f"/members/{uid}", status=404)
    tenant.request("owner", "GET", team+f"/members/{uid}", status=404)
    tenant.check_members("private", inherited=False)
    tenant.check_members("personal", inherited=True)
    project = tenant.request("owner", "GET", tenant.project)
    fixtures.require(project.get("shared_with_groups") == [], "unexpected direct project invitation")

    status, row = tenant._exchange("outsider", "GET", team)
    team_level = None
    if status == 200:
        fixtures.require(isinstance(row, dict) and fixtures.positive(row.get("id"))
                         and row["id"] == tenant.ids["groups"]["team"] and row.get("full_path") == tenant.paths["team"],
                         "wrong inherited group")
        team_level = row.get("access_level")
    effective, row = tenant._exchange("owner", "GET", tenant.project+f"/members/all/{uid}")
    level = None
    if effective == 200:
        share.identity(tenant, row)
        level = row.get("access_level")
    projects = tenant.project_access({"outsider": {key: want[key] for key in ("private", "personal")}})
    main, can_push = share.branch_access(tenant)
    return dict(member=want["member"], share=want["share"], team=status, team_level=team_level,
                effective=effective, effective_level=level, main=main, can_push=can_push, **projects["outsider"])


def cycle(pair, results):
    for tenant in pair:
        phases = results[tenant.side] = {}
        uid = tenant.ids["users"]["outsider"]
        team, empty = (tenant.ids["groups"][key] for key in ("team", "empty"))
        members = f"/groups/{empty}/members"
        path = f"/groups/{team}/share"
        grant = dict(user_id=uid, access_level=share.GROUP)
        tenant.request("owner", "GET", f"{members}/{uid}", status=404)
        tenant.request("owner", "POST", members, grant, status=201)
        attached = True
        try:
            phases["before"] = observe(tenant, "before")
            tenant.request("owner", "POST", path, dict(group_id=empty, group_access=share.CAP), status=201)
            try:
                tenant.request("outsider", "DELETE", f"{path}/{empty}", status=403)
                phases["shared"] = observe(tenant, "shared")
                tenant.request("owner", "DELETE", f"{members}/{uid}", status=204, shape=None)
                attached = False
                phases["detached"] = observe(tenant, "detached")
                tenant.request("owner", "POST", members, grant, status=201)
                attached = True
                phases["restored"] = observe(tenant, "restored")
            finally:
                tenant.request("owner", "DELETE", f"{path}/{empty}", status=204, shape=None)
            phases["revoked"] = observe(tenant, "revoked")
        finally:
            if attached:
                tenant.request("owner", "DELETE", f"{members}/{uid}", status=204, shape=None)
        tenant.request("owner", "GET", f"{members}/{uid}", status=404)


def differences(results):
    ledger.fields(results, fixtures.SIDES)
    changed = []
    for side in fixtures.SIDES:
        ledger.fields(results[side], PHASES)
        for phase in PHASES:
            row = results[side][phase]
            want = expected(phase)
            ledger.fields(row, want)
            for key in ("member", "share"):
                ledger.require(ledger.encode(row[key]) == ledger.encode(want[key]), "invalid group share precondition")
            for key in ("team", "private", "personal", "main", "effective"):
                ledger.require(type(row[key]) is int and 200 <= row[key] <= 599, "invalid group share status")
            for key in ("team", "effective"):
                level = row[key+"_level"]
                ledger.require(fixtures.positive(level) and level <= 50 if row[key] == 200 else level is None,
                               "invalid access level")
            ledger.require(type(row["can_push"]) is bool if row["main"] == 200 else row["can_push"] is None,
                           "invalid branch permission")
            for key, value in want.items():
                if row[key] != value:
                    changed.append(dict(side=side, phase=phase, role="outsider", probe=key,
                                        observed=row[key], expected=value))
    return changed
