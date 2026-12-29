"""F04 instance service accounts on disposable, supervisor-owned tenants."""
import fixtures
import ledger

PATH = "/service_accounts"
INITIAL = dict(anonymous=401, owner=403, admin=200, create=201)
PHASES = {
    "before": dict(user=200, private=404, personal=404, company=404),
    "granted": dict(user=200, private=200, personal=404, company=404),
    "removed": dict(user=200, private=404, personal=404, company=404),
    "revoked": dict(user=401, private=401, personal=401, company=401),
}


def match(row, expected):
    return isinstance(row, dict) and all(ledger.encode(row.get(k)) == ledger.encode(v) for k, v in expected.items())


def probe(tenant, identity):
    status, user = tenant._exchange("service", "GET", "/user")
    if status == 200:
        fixtures.require(match(user, identity) and user.get("is_admin", False) is False, "wrong service principal")
    observed = dict(user=status)
    for alias in ("private", "personal", "company"):
        pid = tenant.ids["projects"][alias]
        code, project = tenant._exchange("service", "GET", f"/projects/{pid}")
        fixtures.require(code != 200 or match(project, dict(id=pid)), "wrong service project")
        observed[alias] = code
    return observed


def exercise(tenant, identity, credentials, results):
    uid = identity["id"]
    grant = dict(name="lab-service", scopes=["read_api"], expires_at=tenant.expiry)
    pat = tenant.request("admin", "POST", f"/users/{uid}/personal_access_tokens", grant, status=201)
    token = pat.get("token")
    fixtures.require(match(pat, dict(scopes=grant["scopes"], expires_at=tenant.expiry, user_id=uid,
                                     active=True, revoked=False)) and fixtures.positive(pat.get("id"))
                     and isinstance(token, str) and token and token.isascii() and token.isprintable()
                     and token.strip() == token and token not in credentials and "service" not in tenant.tokens,
                     "wrong service credential")
    credentials.add(token)
    tenant.tokens["service"] = token
    try:
        try:
            results["before"] = probe(tenant, identity)
            path = tenant.project + "/members"
            member = tenant.request("owner", "POST", path, dict(user_id=uid, access_level=20), status=201)
            try:
                fixtures.require(match(member, dict(id=uid, access_level=20)), "wrong service grant")
                results["granted"] = probe(tenant, identity)
            finally:
                tenant.request("owner", "DELETE", f"{path}/{uid}", status=204, shape=None)
            results["removed"] = probe(tenant, identity)
        finally:
            tenant.request("admin", "DELETE", "/personal_access_tokens/" + str(pat["id"]), status=204, shape=None)
        results["revoked"] = probe(tenant, identity)
    finally:
        del tenant.tokens["service"]


def cycle(pair, results):
    fixtures.require([t.side for t in pair] == list(fixtures.SIDES) and not results, "wrong service origins")
    credentials = {value for tenant in pair for value in tenant.tokens.values()}
    for tenant in pair:
        row = results[tenant.side] = {}
        for role in ("anonymous", "owner", "admin"):
            row[role], data = tenant._exchange(role, "GET", PATH)
            fixtures.require(row[role] != 200 or data == [], "expected empty service directory")
        username = tenant.graph["groups"]["root"]["path"] + "service"
        row["create"], account = tenant._exchange("admin", "POST", PATH, dict(username=username))
        if row["create"] != 201:
            continue  # Retain the status difference. No synthetic user or substitute bot.
        fixtures.require(match(account, dict(username=username, external=True)) and "token" not in account,
                         "unexpected service account")
        uid = account.get("id")
        fixtures.require(fixtures.positive(uid) and uid not in tenant.ids["users"].values()
                         and uid != tenant.origin.lease.admin_id, "reused service identity")
        identity = dict(id=uid, username=username, external=True)
        readback = tenant.request("admin", "GET", PATH, shape=list)
        fixtures.require(len(readback) == 1 and match(readback[0], identity) and "token" not in readback[0],
                         "wrong service directory")
        exercise(tenant, identity, credentials, row)


def differences(results):
    ledger.fields(results, fixtures.SIDES)
    changed = []
    for side in fixtures.SIDES:
        row = results[side]
        ledger.require(isinstance(row, dict), "missing service record")
        phases = PHASES if row.get("create") == 201 else {}
        ledger.fields(row, (*INITIAL, *phases))
        for phase, expected in {"directory": INITIAL, **phases}.items():
            observed = row if phase == "directory" else row[phase]
            if phase != "directory":
                ledger.fields(observed, expected)
            for key, target in expected.items():
                status = observed[key]
                ledger.require(type(status) is int and 200 <= status <= 599, "invalid service status")
                if status != target:
                    changed.append(dict(side=side, role="service", phase=phase, probe=key,
                                        observed=status, expected=target))
    return changed
