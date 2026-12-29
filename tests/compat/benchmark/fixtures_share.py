"""F04 preflight for an account whose only project grant comes through a sibling group."""

import fixtures
import ledger


PHASES = ("before", "shared", "blocked", "restored", "revoked")
GROUP = fixtures.LEVELS["developer"]
CAP = fixtures.LEVELS["reporter"]


def expected(phase):
    blocked = phase == "blocked"
    shared = phase in ("shared", "restored")
    visible = 200 if shared else 404
    return dict(account="blocked" if blocked else "active", group_level=None if blocked else GROUP,
                share_level=CAP if shared or blocked else None, user=403 if blocked else 200,
                private=403 if blocked else visible, personal=403 if blocked else 404,
                main=403 if blocked else visible, can_push=False if shared else None,
                effective=None if blocked else visible, effective_level=CAP if shared else None)


def identity(tenant, row):
    uid = tenant.ids["users"]["outsider"]
    fixtures.require(isinstance(row, dict) and fixtures.positive(row.get("id")) and row["id"] == uid
                     and row.get("username") == tenant.graph["users"]["outsider"]
                     and row.get("is_admin", False) is False, "wrong outsider identity")


def branch_access(tenant):
    main, branch = tenant._exchange("outsider", "GET", tenant.project + "/repository/branches/main")
    can_push = None
    if main == 200:
        fixtures.require(isinstance(branch, dict) and branch.get("name") == "main"
                         and isinstance(branch.get("commit"), dict)
                         and branch["commit"].get("id") == tenant.commits[-1], "wrong outsider branch")
        can_push = branch.get("can_push")
    return main, can_push


def observe(tenant, phase):
    want = expected(phase)
    uid = tenant.ids["users"]["outsider"]
    group = tenant.ids["groups"]["empty"]
    account = tenant.request("admin", "GET", f"/users/{uid}")
    identity(tenant, account)
    fixtures.require(account.get("state") == want["account"], "unexpected share account state")
    project = tenant.request("owner", "GET", tenant.project)
    links = project.get("shared_with_groups")
    fixtures.require(fixtures.positive(project.get("id")) and project["id"] == tenant.ids["projects"]["private"]
                     and isinstance(links, list) and len(links) == int(want["share_level"] is not None),
                     "missing or unexpected share")
    if links:
        link = links[0]
        fixtures.require(isinstance(link, dict) and fixtures.positive(link.get("group_id"))
                         and link["group_id"] == group and link.get("group_full_path") == tenant.paths["empty"]
                         and fixtures.positive(link.get("group_access_level")) and link["group_access_level"] == CAP
                         and link.get("expires_at") is None, "invalid project share")
    tenant.check_members("private", inherited=False)
    tenant.check_members("personal", inherited=True)
    effective = level = None
    if phase != "blocked":
        member = tenant.request("owner", "GET", f"/groups/{group}/members/{uid}")
        identity(tenant, member)
        fixtures.require(fixtures.positive(member.get("access_level")) and member["access_level"] == GROUP,
                         "missing sibling membership")
        effective, row = tenant._exchange("owner", "GET", tenant.project + f"/members/all/{uid}")
        if effective == 200:
            identity(tenant, row)
            level = row.get("access_level")

    user, row = tenant._exchange("outsider", "GET", "/user")
    if user == 200:
        identity(tenant, row)
    else:
        fixtures.require(phase == "blocked", "lost share actor")
    projects = tenant.project_access({"outsider": {key: want[key] for key in ("private", "personal")}})
    main, can_push = branch_access(tenant)
    return dict(account=account["state"], group_level=want["group_level"], share_level=want["share_level"],
                effective=effective, effective_level=level, user=user, main=main, can_push=can_push,
                **projects["outsider"])


def cycle(pair, results):
    for tenant in pair:
        phases = results[tenant.side] = {}
        uid = tenant.ids["users"]["outsider"]
        group = tenant.ids["groups"]["empty"]
        members = f"/groups/{group}/members"
        share = tenant.project + "/share"
        tenant.request("owner", "GET", f"{members}/{uid}", status=404)
        tenant.request("owner", "POST", members, dict(user_id=uid, access_level=GROUP), status=201)
        try:
            phases["before"] = observe(tenant, "before")
            tenant.request("owner", "POST", share, dict(group_id=group, group_access=CAP), status=201)
            try:
                phases["shared"] = observe(tenant, "shared")
                tenant.request("admin", "POST", f"/users/{uid}/block", status=201, shape=bool)
                try:
                    phases["blocked"] = observe(tenant, "blocked")
                finally:
                    tenant.request("admin", "POST", f"/users/{uid}/unblock", status=201, shape=bool)
                phases["restored"] = observe(tenant, "restored")
            finally:
                tenant.request("owner", "DELETE", f"{share}/{group}", status=204, shape=None)
            phases["revoked"] = observe(tenant, "revoked")
        finally:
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
            for key in ("account", "share_level", "group_level"):
                ledger.require(ledger.encode(row[key]) == ledger.encode(want[key]), "invalid share precondition")
            for key in ("user", "private", "personal", "main", "effective"):
                status = row[key]
                if want[key] is None:
                    ledger.require(status is None, "unexpected membership probe")
                    continue
                ledger.require(type(status) is int and 200 <= status <= 599, "invalid share status")
            ledger.require(phase == "blocked" or row["user"] == 200, "unverified actor")
            ledger.require(type(row["can_push"]) is bool if row["main"] == 200 else row["can_push"] is None,
                           "invalid branch control")
            level = row["effective_level"]
            ledger.require(fixtures.positive(level) and level <= 50 if row["effective"] == 200 else level is None,
                           "invalid effective membership")
            for key, target in want.items():
                if row[key] != target:
                    changed.append(dict(side=side, phase=phase, role="outsider", probe=key,
                                        observed=row[key], expected=target))
    return changed
