"""F04 effective read access for direct project bots and inherited group bots."""

import fixtures
import ledger

SCOPES = {"project": "private", "group": "team"}
PHASES = ("issued", "replaced", "rotated", "revoked")
ACTIVE = ("issued", "rotated")


def expected(phase):
    if phase in ACTIVE:
        return dict(user=200, private=200, personal=404, main=200, can_push=False)
    return dict(user=401, private=401, personal=401, main=401, can_push=None)


def issue(tenant, scope, credentials, users, previous=None):
    kind = scope + "s"
    resource = tenant.ids[kind][SCOPES[scope]]
    path = f"/{kind}/{resource}/access_tokens"
    grant = dict(name="fixture-" + scope, scopes=["read_api"], expires_at=tenant.expiry,
                 access_level=fixtures.LEVELS["reporter"])
    if previous is None:
        data = tenant.request("owner", "POST", path, grant, status=201)
    else:
        data = tenant.request("owner", "POST", previous["path"] + "/rotate", dict(expires_at=tenant.expiry))
    ident, uid, secret = data.get("id"), data.get("user_id"), data.get("token")
    fixtures.require(fixtures.positive(ident) and fixtures.positive(uid) and isinstance(secret, str)
                     and secret.isascii() and secret.isprintable() and secret.strip() == secret
                     and secret and secret not in credentials, "invalid bot credentials")
    if previous is None:
        fixtures.require(uid not in users, "overlapping bot identity")
        users.add(uid)
    else:
        fixtures.require(uid == previous["uid"] and ident != previous["id"], "wrong rotation identity")
    credentials.add(secret)
    target = path + "/" + str(ident)
    recorded = tenant.request("owner", "GET", target)
    fixtures.require("token" not in recorded, "unexpected secret in bot metadata")
    required = dict(grant, id=ident, user_id=uid, resource_id=resource, resource_type=scope, revoked=False, active=True)
    for row in (data, recorded):
        fixtures.require(all(ledger.encode(row.get(k)) == ledger.encode(v) for k, v in required.items()),
                         "wrong bot grant")
    return dict(id=ident, uid=uid, secret=secret, path=target)


def probe(tenant, account):
    fixtures.require("bot" not in tenant.tokens, "existing bot session")
    tenant.tokens["bot"] = account["secret"]
    try:
        user, data = tenant._exchange("bot", "GET", "/user")
        if user == 200:
            fixtures.require(isinstance(data, dict) and fixtures.positive(data.get("id"))
                             and data["id"] == account["uid"] and data.get("bot") is True
                             and data.get("is_admin", False) is False, "unexpected bot identity")
        result = dict(user=user)
        for alias in ("private", "personal"):
            pid = tenant.ids["projects"][alias]
            status, data = tenant._exchange("bot", "GET", f"/projects/{pid}")
            if status == 200:
                fixtures.require(isinstance(data, dict) and fixtures.positive(data.get("id")) and data["id"] == pid,
                                 "unexpected bot project")
            result[alias] = status
        main, data = tenant._exchange("bot", "GET", tenant.project + "/repository/branches/main")
        if main == 200:
            fixtures.require(isinstance(data, dict) and data.get("name") == "main"
                             and isinstance(data.get("commit"), dict) and data["commit"].get("id") == tenant.commits[-1]
                             and type(data.get("can_push")) is bool, "unexpected bot branch")
        return dict(result, main=main, can_push=data["can_push"] if main == 200 else None)
    finally:
        del tenant.tokens["bot"]


def cycle(pair, results):
    fixtures.require([t.side for t in pair] == list(fixtures.SIDES) and not results, "wrong bot origins")
    credentials = {token for tenant in pair for token in tenant.tokens.values()}
    for tenant in pair:
        users = set(tenant.ids["users"].values()) | {tenant.origin.lease.admin_id}
        results[tenant.side] = {}
        for scope in SCOPES:
            first = issue(tenant, scope, credentials, users)
            readings = dict(issued=probe(tenant, first))
            current = issue(tenant, scope, credentials, users, first)
            readings.update(replaced=probe(tenant, first), rotated=probe(tenant, current))
            tenant.request("owner", "DELETE", current["path"], status=204, shape=None)
            readings["revoked"] = probe(tenant, current)
            results[tenant.side][scope] = readings


def differences(results):
    ledger.fields(results, fixtures.SIDES)
    changed = []
    for side in fixtures.SIDES:
        ledger.fields(results[side], SCOPES)
        for scope in SCOPES:
            ledger.fields(results[side][scope], PHASES)
            for phase in PHASES:
                row = results[side][scope][phase]
                want = expected(phase)
                ledger.fields(row, want)
                for key in ("user", "private", "personal", "main"):
                    ledger.require(type(row[key]) is int and 200 <= row[key] <= 599, "invalid bot status")
                ledger.require(phase not in ACTIVE or row["user"] == 200, "unverified bot")
                ledger.require(type(row["can_push"]) is bool if row["main"] == 200 else row["can_push"] is None,
                               "invalid branch control")
                for key, target in want.items():
                    if row[key] != target:
                        changed.append(dict(side=side, role=scope + "_bot", phase=phase, probe=key,
                                            observed=row[key], expected=target))
    return changed
