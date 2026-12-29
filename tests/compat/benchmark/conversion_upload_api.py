"""D05. Native attachment aliases and replay on a disposable import."""
import re

from fixtures_local import local
import ledger
import rest_local
import rest_uploads
import snapshot

ROLES = ("owner", "developer", "reporter", "outsider")
ACCOUNTS = """
SELECT json_agg(json_build_array(i.source_instance,i.source_user,i.username,a.api_id)
                ORDER BY i.source_user)
FROM gitlab_account_imports i JOIN accounts a USING (username)
WHERE NOT (i.restricted OR a.blocked OR a.external OR a.instance_admin OR a.resource_bot)
"""


def identities(item, mapping, accounts):
    names, ids = {}, {}
    lines = []
    for tenant, source, user, target in accounts:
        match = re.fullmatch(r"[A-Za-z0-9_]*(owner|developer|reporter|outsider)", user)
        ledger.require(tenant == item.run and match and match[1] not in names and type(source) is int
                       and type(target) is int and target > 0 and target not in ids.values(), "invalid upload actor")
        role = match[1]
        if role == "owner":
            ledger.require(source == item.metadata["uploaded_by"] and user == item.owner, "wrong source uploader")
        names[role], ids[role] = user, target
        lines.append(f"{source}\t{user}\n")
    ledger.require(names.keys() == set(ROLES) and "".join(lines).encode() == mapping, "wrong upload mapping")
    return names, ids


def check(app, tokens, names, ids, item, target, *, removed, delete):
    reads = set()
    denials = set()
    for role in ROLES:
        user = rest_local.api(app, tokens[role], "/user")
        ledger.require(user["username"] == names[role] and user.get("is_admin", False) is False
                       and type(user["id"]) is int and user["id"] == ids[role], "different attachment reader")
    row = item.metadata
    prefix = f"/api/v4/projects/{row['project_id']}/uploads"
    source = f"/{row['id']}"
    named = f"/{row['secret']}/{row['filename']}"
    actor = dict(id=ids["owner"], username=item.owner, name=item.owner, public_email=None)
    listing = [] if removed else [dict(id=row["id"], size=len(item.data), filename=row["filename"],
                                       created_at=row["created_at"], uploaded_by=actor)]

    def request(role, method, suffix, expected):
        status, media, raw = rest_uploads.exchange(app, tokens.get(role, ""), method, prefix+suffix, None)
        ledger.require(status == expected, "different attachment status")
        if method == "GET":
            reads.add((role, suffix))
        elif status != 204:
            denials.add(role)
        if status == 204:
            ledger.require(not raw, "nonempty removal")
        elif status != 200:
            ledger.require(media == "application/json" and item.data not in raw, "unexpected error response")
        elif suffix:
            ledger.require(media == "application/octet-stream" and raw == item.data, "different attachment bytes")
        else:
            ledger.require(media == "application/json" and ledger.encode(ledger.decode(raw)) == ledger.encode(listing),
                           "different attachment listing")

    for role in (*ROLES, "anonymous"):
        private = role in ("outsider", "anonymous")
        restricted = 404 if private else 403
        request(role, "GET", "", 200 if role == "owner" else restricted)
        for suffix in (source, f"/{target}", named):
            allowed = role == "owner" or (suffix == named and not private)
            request(role, "GET", suffix, (404 if removed else 200) if allowed else restricted)
    if delete:
        for role, status in (("developer", 403), ("reporter", 403), ("outsider", 404), ("anonymous", 401)):
            request(role, "DELETE", source, status)
        request("owner", "DELETE", source, 204)
    ledger.require(len(reads) == 20 and len(denials) == (4 if delete else 0), "incomplete attachment coverage")
    return len(reads), len(denials)


def rehearse(home, env, binary, item, target, mapping):
    local.verify_database(home, env)
    names, ids = identities(item, mapping, ledger.decode(local.pg(env, ACCOUNTS)))
    # Follow the forward E8 path only on the newly created target accounts.
    tokens = {role: snapshot.invoke(env, str(binary), "rotate-token", names[role]).decode().strip()
              for role in ROLES}
    ledger.require(all(tokens.values()) and len(set(tokens.values())) == len(ROLES), "invalid local credentials")

    totals = dict(starts=0, roles=len(tokens)+1, reads=0, denied_deletes=0, deleted_by_source_id=False)

    def observe(*, removed=False, delete=False):
        local.verify_database(home, env)
        ledger.require(identities(item, mapping, ledger.decode(local.pg(env, ACCOUNTS))) == (names, ids),
                       "unstable attachment actors")
        with rest_local.smoke.application(home, env, binary=binary, with_process=True) as (base, child):
            app = rest_local.Local(base, child)
            reads, denied = check(app, tokens, names, ids, item, target, removed=removed, delete=delete)
        totals["starts"] += 1
        totals["reads"] += reads
        totals["denied_deletes"] += denied
        if delete:
            totals["deleted_by_source_id"] = True
        return dict(totals)

    observe()
    observe(delete=True)
    return observe
