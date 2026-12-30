"""Private group trees, a capped share and an independently checked membership change."""

import ledger
import rest_boards as boards
from pipelines_contract import matches, positive, stamp
from rest_client import resource_exchange as exchange

DEVELOPER = "treedeveloper"
GROUPS = {
    "root": ("t02-hierarchy", "Primary", None),
    "alpha": ("alpha", "West", "root"),
    "leaf": ("leaf", "Nested", "alpha"),
    "zulu": ("zulu", "East", "root"),
    "vault": ("t02-vault", "Separate", None),
}
# Deliberately reuse the same short project path in different namespaces.
PROJECTS = {
    "direct": ("root", "sample"),
    "nested": ("alpha", "sample"),
    "deep": ("leaf", "sample"),
    "sibling": ("zulu", "sample"),
    "other": ("vault", "sample"),
    "loan": ("vault", "borrowed"),
    "extra": ("vault", "second"),
}
MEMBERS = dict(owner=50, developer=30, reporter=20)
SEPARATE = dict(owner=50, maintainer=40)
SHARE = 20
SHARED = ("loan", "extra")


def ancestry(key, *, names=False):
    path, name, parent = GROUPS[key]
    prefix = ancestry(parent, names=names) + (" / " if names else "/") if parent else ""
    return prefix + (name if names else path)


def group(key, ids, base, created, level):
    path, name, parent = GROUPS[key]
    full = ancestry(key)
    return dict(id=ids[key], name=name, path=path, parent_id=ids[parent] if parent else None, full_path=full,
                full_name=ancestry(key, names=True), web_url=f"{base}/groups/{full}", created_at=created,
                visibility="private", description="Tree " + name, lfs_enabled=True, archived=False,
                project_creation_level="maintainer", subgroup_creation_level="owner",
                require_two_factor_authentication=False, two_factor_grace_period=48,
                marked_for_deletion_on=None, kind="group", access_level=level,
                pending_deletion=False, permanent_deletion_date=None)


def project(key, ids, base, created, activity):
    home, name = PROJECTS[key]
    source = group(home, ids, base, None, 50)
    ns = {k: source[k] for k in ("id", "kind", "name", "path", "parent_id", "full_path", "web_url")}
    path = ancestry(home) + "/" + name
    return dict(id=ids[key], name=name, path=name, description="Project " + key, path_with_namespace=path,
                name_with_namespace=ancestry(home, names=True)+" / "+name, namespace=dict(ns, avatar_url=None),
                visibility="private", default_branch="main", created_at=created, last_activity_at=activity,
                web_url=f"{base}/{path}", http_url_to_repo=f"{base}/{path}.git",
                ssh_url_to_repo=f"ssh://git@127.0.0.1:{boards.PUBLIC_SSH}/{path}.git",
                avatar_url=None, readme_url=None, star_count=0, forks_count=0, topics=[], tag_list=[])


def change_membership(api, origin, credentials, user, ids):
    owner = credentials["owner"]
    path = f"/groups/{ids['root']}/members"
    leaf = f"/groups/{ids['leaf']}"

    def inherited(level):
        grant = api(origin, owner, leaf + f"/members/all/{user}")
        group = api(origin, credentials["outsider"], leaf)
        return (matches(grant, dict(id=user, access_level=level))
                and matches(group, dict(id=ids["leaf"], full_path=ancestry("leaf"), access_level=level)))

    api(origin, owner, path, dict(user_id=user, access_level=30))
    ledger.require(inherited(30), "missing inherited Developer")
    member = f"/api/v4{path}/{user}"
    code, _, raw = exchange(origin, owner, "PUT", member, dict(access_level=20))
    ledger.require(code == 200 and matches(ledger.decode(raw), dict(id=user, access_level=20))
                   and inherited(20), "failed downgrade")
    code, _, raw = exchange(origin, owner, "DELETE", member, None)
    ledger.require(code == 204 and not raw, "failed revocation")


def seed(api, origin, credentials, users):
    owner = credentials["owner"]
    developer = api(origin, credentials["developer"], "/user")
    ids = {}
    actors = dict(users, developer=developer["id"])
    ledger.require(all(map(positive, actors.values())) and len(set(actors.values())) == len(actors)
                   and developer["username"] == DEVELOPER and developer.get("is_admin", False) is False, "invalid tree actors")
    for key, (path, name, parent) in GROUPS.items():
        data = dict(path=path, name=name, visibility="private", description="Tree " + name,
                    project_creation_level="maintainer", subgroup_creation_level="owner",
                    lfs_enabled=True, require_two_factor_authentication=False, two_factor_grace_period=48)
        if parent:
            data.update(parent_id=ids[parent])
        number = api(origin, owner, "/groups", data)["id"]
        ledger.require(positive(number) and number > max(ids.values(), default=0), "unexpected group ID")
        ids[key] = number
    for home, levels in (("root", MEMBERS), ("vault", SEPARATE)):
        for role, level in levels.items():
            if role != "owner":
                api(origin, owner, f"/groups/{ids[home]}/members", dict(user_id=actors[role], access_level=level))
    change_membership(api, origin, credentials, actors["outsider"], ids)
    previous = 0
    for key, (home, name) in PROJECTS.items():
        data = dict(name=name, path=name, namespace_id=ids[home], description="Project " + key,
                    visibility="private", default_branch="main", auto_devops_enabled=False,
                    initialize_with_readme=False, builds_access_level="disabled")
        number = api(origin, owner, "/projects", data)["id"]
        ledger.require(positive(number) and number > previous, "unexpected project ID")
        ids[key] = previous = number
    for key in SHARED:
        api(origin, owner, f"/projects/{ids[key]}/share", dict(group_id=ids["root"], group_access=SHARE))
    return ids, actors


def controls(api, origin, credentials, ids, actors):
    owner = credentials["owner"]
    actor = api(origin, credentials["developer"], "/user")
    ledger.require(matches(actor, dict(id=actors["developer"], username=DEVELOPER))
                   and actor.get("is_admin", False) is False, "changed developer")
    result = {}
    for key in GROUPS:
        path = f"/groups/{ids[key]}"
        row = api(origin, owner, path)
        expected = group(key, ids, origin.base, row["created_at"], 50)
        ledger.require(stamp(row["created_at"]) and matches(row, dict(expected, shared_with_groups=[])),
                       "changed group detail")
        levels = SEPARATE if key == "vault" else MEMBERS
        members = api(origin, owner, path + "/members/all")
        pairs = sorted((m["id"], m["access_level"]) for m in members)
        wanted = sorted((actors[role], level) for role, level in levels.items())
        ledger.require(ledger.encode(pairs) == ledger.encode(wanted), "changed effective membership")
        result[key] = expected
    for key in PROJECTS:
        path = f"/projects/{ids[key]}"
        row = api(origin, owner, path)
        created, activity = stamp(row["created_at"]), stamp(row["last_activity_at"])
        expected = project(key, ids, origin.base, row["created_at"], row["last_activity_at"])
        share = dict(group_id=ids["root"], group_name=GROUPS["root"][1], group_full_path=ancestry("root"),
                     group_access_level=SHARE, expires_at=None)
        ledger.require(created and activity and created <= activity
                       and matches(row, dict(expected, shared_with_groups=[share] if key in SHARED else [])),
                       "changed project or share")
        result[key] = expected
    for key in SHARED:
        effective = api(origin, owner, f"/projects/{ids[key]}/members/all/{actors['developer']}")
        ledger.require(matches(effective, dict(id=actors["developer"], access_level=SHARE)), "wrong share cap")
    return result
