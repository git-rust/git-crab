"""F04. Exercise GitCrab's UTC expiry boundary through the project membership API."""
from datetime import date, timedelta

import fixtures
import fixtures_share
import ledger

PHASES = ("before", "active", "expired", "renewed", "revoked")
LEVEL = fixtures.LEVELS["reporter"]


def parse_expiry(value):
    fixtures.require(isinstance(value, str), "invalid expiry date")
    try:
        expiry = date.fromisoformat(value)
    except ValueError:
        raise fixtures.FixtureError("invalid expiry date") from None
    fixtures.require(expiry.isoformat() == value, "invalid expiry date")
    return expiry


def expected(phase):
    active = phase in ("active", "renewed")
    status = 200 if active else 404
    row = dict(private=status, personal=404, main=status, can_push=False if active else None)
    for name in ("direct", "effective"):
        row[name] = status
        row[name + "_level"] = LEVEL if active else None
        row[name + "_days"] = 2 if active else None
    return row


def observe(tenant, phase):
    uid = tenant.ids["users"]["outsider"]
    fixtures_share.identity(tenant, tenant.request("outsider", "GET", "/user"))
    want = expected(phase)
    row = tenant.project_access({"outsider": {key: want[key] for key in ("private", "personal")}})["outsider"]
    for name, url in (("direct", "/members/"), ("effective", "/members/all/")):
        status, member = tenant._exchange("owner", "GET", tenant.project + url + str(uid))
        level = days = None
        if status == 200:
            fixtures_share.identity(tenant, member)
            level = member.get("access_level")
            if member["expires_at"] is not None:
                days = (parse_expiry(member["expires_at"]) - tenant.start.date()).days
        row.update({name: status, name + "_level": level, name + "_days": days})
    main, can_push = fixtures_share.branch_access(tenant)
    return dict(row, main=main, can_push=can_push)


def grant(tenant, days, *, edit=False):
    uid = tenant.ids["users"]["outsider"]
    end = str(tenant.start.date() + timedelta(days=days))
    values = dict(access_level=LEVEL, expires_at=end)
    members = tenant.project + "/members"
    if edit:
        member = tenant.request("owner", "PUT", f"{members}/{uid}", values)
    else:
        member = tenant.request("owner", "POST", members, dict(values, user_id=uid), status=201)
    fixtures_share.identity(tenant, member)
    fixtures.require(type(member.get("access_level")) is int and member["access_level"] == LEVEL
                     and member.get("expires_at") == end, "grant did not retain the requested expiry")


def cycle(pair, results):
    for tenant in pair:
        tenant.window.same_day = True
        phases = results[tenant.side] = {}
        uid = tenant.ids["users"]["outsider"]
        phases["before"] = observe(tenant, "before")
        grant(tenant, 2)
        phases["active"] = observe(tenant, "active")
        grant(tenant, 0, edit=True)
        phases["expired"] = observe(tenant, "expired")
        grant(tenant, 2)
        try:
            phases["renewed"] = observe(tenant, "renewed")
        finally:
            tenant.request("owner", "DELETE", tenant.project + f"/members/{uid}", status=204, shape=None)
        phases["revoked"] = observe(tenant, "revoked")


def differences(results):
    ledger.fields(results, fixtures.SIDES)
    changed = []
    for side in fixtures.SIDES:
        ledger.fields(results[side], PHASES)
        for phase in PHASES:
            row = results[side][phase]
            want = expected(phase)
            ledger.fields(row, want)
            for key in ("private", "personal", "main", "direct", "effective"):
                ledger.require(type(row[key]) is int and 200 <= row[key] <= 599, "invalid expiry status")
            ledger.require(type(row["can_push"]) is bool if row["main"] == 200 else row["can_push"] is None,
                           "invalid expiry branch control")
            for name in ("direct", "effective"):
                level, days = row[name + "_level"], row[name + "_days"]
                if row[name] == 200:
                    ledger.require(fixtures.positive(level) and level <= 50 and (days is None or type(days) is int),
                                   "invalid membership")
                else:
                    ledger.require(level is None and days is None, "unexpected membership details")
            for key, target in want.items():
                if row[key] != target:
                    changed.append(dict(side=side, phase=phase, role="outsider", probe=key,
                                        observed=row[key], expected=target))
    return changed
