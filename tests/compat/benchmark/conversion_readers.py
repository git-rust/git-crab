"""D05. Bind four imported identities to fresh local tokens across application restarts."""
from contextlib import contextmanager
import re

from fixtures_local import local
import ledger
import rest_local
import snapshot

ROLES = ("owner", "developer", "reporter", "outsider")
ACCOUNTS = """
SELECT json_agg(json_build_array(i.source_instance,i.source_user,i.username,a.api_id)
                ORDER BY i.source_user)
FROM gitlab_account_imports i JOIN accounts a USING (username)
WHERE NOT (i.restricted OR a.blocked OR a.external OR a.instance_admin OR a.resource_bot)
"""


def identities(run, owner, owner_id, mapping, accounts):
    names, ids = {}, {}
    lines = []
    for tenant, source, user, target in accounts:
        match = re.fullmatch(r"[A-Za-z0-9_]*(owner|developer|reporter|outsider)", user)
        ledger.require(tenant == run and match and match[1] not in names and type(source) is int
                       and type(target) is int and target > 0 and target not in ids.values(), "invalid import actor")
        role = match[1]
        if role == "owner":
            ledger.require(source == owner_id and user == owner, "wrong source owner")
        names[role], ids[role] = user, target
        lines.append(f"{source}\t{user}\n")
    ledger.require(names.keys() == set(ROLES) and "".join(lines).encode() == mapping, "wrong account mapping")
    return names, ids


def check_users(app, tokens, names, ids):
    for role in ROLES:
        user = rest_local.api(app, tokens[role], "/user")
        ledger.require(user["username"] == names[role] and user.get("is_admin", False) is False
                       and type(user["id"]) is int and user["id"] == ids[role], "different import reader")


def prepare(home, env, binary, mapping, *, run, owner, owner_id):
    def read():
        local.verify_database(home, env)
        return identities(run, owner, owner_id, mapping, ledger.decode(local.pg(env, ACCOUNTS)))

    names, ids = read()
    # Follow the forward E8 path only on the newly created target accounts.
    tokens = {role: snapshot.invoke(env, str(binary), "rotate-token", names[role]).decode().strip()
              for role in ROLES}
    ledger.require(all(tokens.values()) and len(set(tokens.values())) == len(ROLES), "invalid local credentials")

    @contextmanager
    def start():
        ledger.require(read() == (names, ids), "unstable import actors")
        with rest_local.smoke.application(home, env, binary=binary, with_process=True) as (base, child):
            yield rest_local.Local(base, child), tokens, names, ids

    return start
