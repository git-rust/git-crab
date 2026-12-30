"""One sequential, synthetic REST and Git workload per database origin."""

import json
from pathlib import Path
from urllib.parse import quote

from git_ops import exercise


GROUP = "swap-lab"
PROJECT = "sample"
FULL_PATH = f"{GROUP}/{PROJECT}"
LABEL = "swap-review"
DESCRIPTION = "Temporary private project for the database exchange"


def positive(value):
    return type(value) is int and value > 0


def record(client, case, method, path, **options):
    """Keep attempting independent cases even on a failed or malformed response."""
    status, data = client.api(case, method, path, **options)
    if status in options.get("expect", (200,)) and isinstance(data, dict):
        return data
    return {}


def rows(data):
    return data if isinstance(data, list) and all(isinstance(row, dict) for row in data) else []


def identity(client, ids, phase, key, value):
    """Pin only numeric IDs, never credential or response data."""
    if phase == "seed" and positive(value):
        ids[key] = value
    client.check(key + ".stable", positive(value) and ids.get(key) == value)


def accounts(client, ids, phase):
    for actor in ("guest", "invalid"):
        client.api("auth." + actor, "GET", "/user", actor=actor, expect=(401,))
    for actor, name in (("owner", client.user), ("reader", client.reader)):
        case = "auth." + actor
        user = record(client, case, "GET", "/user", actor=actor)
        uid = user.get("id")
        identity(client, ids, phase, case, uid)
        client.check(case + ".username", user.get("username") == name)
        token = record(client, case + ".self", "GET", "/personal_access_tokens/self", actor=actor)
        identity(client, ids, phase, case + ".token", token.get("id"))
        client.check(case + ".active", positive(uid) and token.get("user_id") == uid
                     and token.get("active") is True and token.get("revoked") is False
                     and isinstance(token.get("scopes"), list) and "api" in token["scopes"])
        _, found = client.api("users." + actor, "GET", "/users?username=" + quote(name.upper()))
        directory = rows(found)
        client.check("users." + actor + ".match", positive(uid) and len(directory) == 1
                     and directory[0].get("username") == name and directory[0].get("id") == uid
                     and "email" not in directory[0])
    client.check("users.distinct", positive(ids.get("auth.owner")) and positive(ids.get("auth.reader"))
                 and ids["auth.owner"] != ids["auth.reader"])
    _, missing = client.api("users.missing", "GET", "/users?username=swap-never-created")
    client.check("users.empty", missing == [])

    # Never revoke the credentials used for either participant's other requests.
    if not client.temporary_token or client.temporary_token in (client.token, client.reader_token):
        client.skip("auth.revoke", "No separate disposable token")
        return
    path = "/personal_access_tokens/self"
    if phase == "seed":
        temporary = record(client, "auth.temporary", "GET", path, actor="temporary")
        tid = temporary.get("id")
        if not (positive(tid) and positive(ids.get("auth.owner"))
                and temporary.get("user_id") == ids["auth.owner"]
                and tid not in (ids.get("auth.owner.token"), ids.get("auth.reader.token"))):
            client.skip("auth.revoke", "Disposable owner token identity unverified")
            return
        ids["auth.revoked"] = tid
        client.api("auth.revoke", "DELETE", path, actor="temporary", expect=(204,))
    client.api("auth.revoked.denied", "GET", path, actor="temporary", expect=(401,))
    if "auth.revoked" in ids:
        token = record(client, "auth.revoked.read", "GET", f"/personal_access_tokens/{ids['auth.revoked']}")
        client.check("auth.revoked.flags", token.get("id") == ids["auth.revoked"]
                     and token.get("revoked") is True and token.get("active") is False)
    else:
        client.skip("auth.revoked.read", "Missing original revoked token ID")


def project(client, ids, phase):
    def ci_disabled(row):
        return row.get("builds_access_level") == "disabled" and row.get("jobs_enabled") is False

    creation_ok = True
    if phase == "seed":
        created = record(client, "groups.create", "POST", "/groups", expect=(201,),
                         body={"name": GROUP, "path": GROUP, "visibility": "private"})
        if not positive(created.get("id")):
            client.skip("projects.create", "Private group creation failed")
            return None
        identity(client, ids, phase, "groups.id", created["id"])
    group = record(client, "groups.read", "GET", f"/groups/{GROUP}")
    gid = group.get("id")
    expected_group = (group.get("full_path") == GROUP and group.get("visibility") == "private"
                      and positive(gid) and gid == ids.get("groups.id"))
    client.check("groups.private", expected_group)
    _, members = client.api("groups.members", "GET", f"/groups/{GROUP}/members")
    client.check("groups.owner", any(m.get("id") == ids.get("auth.owner") and m.get("access_level") == 50
                                     for m in rows(members)))
    if phase == "seed":
        client.api("groups.outsider", "GET", f"/groups/{GROUP}", actor="reader", expect=(404,))
        if not expected_group:
            client.skip("projects.create", "Private group identity unverified")
            return None
        created = record(client, "projects.create", "POST", "/projects", expect=(201,), body={
            "name": PROJECT, "path": PROJECT, "namespace_id": gid, "description": DESCRIPTION,
            "visibility": "private", "default_branch": "main", "initialize_with_readme": False,
            "auto_devops_enabled": False, "builds_access_level": "disabled",
        })
        identity(client, ids, phase, "projects.id", created.get("id"))
        creation_ok = ci_disabled(created)
    path = "/projects/" + quote(FULL_PATH, safe="")
    detail = record(client, "projects.read", "GET", path)
    pid = detail.get("id")
    valid = (positive(pid) and pid == ids.get("projects.id") and detail.get("visibility") == "private"
             and detail.get("path_with_namespace") == FULL_PATH)
    client.check("projects.private", valid)
    disabled = creation_ok and ci_disabled(detail)
    client.api("projects.anonymous", "GET", path, actor="guest", expect=(404,))
    if not valid or not disabled:
        client.check("projects.ci.disabled", disabled)
        return None
    root = f"/projects/{pid}"
    uid, owner = ids.get("auth.reader"), ids.get("auth.owner")

    def granted_by_owner(member):
        creator = member.get("created_by")
        return (positive(owner) and positive(uid) and uid != owner
                and member.get("id") == uid and member.get("access_level") == 20
                and isinstance(creator, dict) and positive(creator.get("id")) and creator["id"] == owner
                and creator.get("username") == client.user and "email" not in creator and "is_admin" not in creator)

    if phase == "seed":
        client.api("projects.outsider", "GET", root, actor="reader", expect=(404,))
        client.api("issues.outsider", "POST", root + "/issues", actor="reader",
                   body={"title": "Denied"}, expect=(404,))
        if positive(uid) and uid != owner:
            granted = record(client, "projects.grant", "POST", root + "/members", expect=(201,),
                             body={"user_id": uid, "access_level": 20})
            client.check("projects.grant.creator", granted_by_owner(granted))
        else:
            client.skip("projects.grant", "Missing distinct reader ID")
    _, members = client.api("projects.members", "GET", root + "/members/all")
    reporters = [m for m in rows(members) if m.get("id") == uid]
    inherited = [m for m in rows(members) if m.get("id") == owner]
    client.check("projects.reporter", positive(uid) and len(reporters) == 1 and reporters[0].get("access_level") == 20)
    client.check("projects.reporter.creator", len(reporters) == 1 and granted_by_owner(reporters[0]))
    client.check("projects.owner.inherited", positive(owner) and len(inherited) == 1
                 and inherited[0].get("access_level") == 50 and "created_by" not in inherited[0])
    reader = record(client, "projects.allowed", "GET", root, actor="reader")
    client.check("projects.reader.id", reader.get("id") == pid)
    client.api("projects.denied", "PUT", root, actor="reader", expect=(403,),
               body={"description": "Denied"})
    repeated = record(client, "projects.repeat", "GET", root)
    client.check("projects.unchanged", repeated.get("id") == pid
                 and repeated.get("description") == detail.get("description") == DESCRIPTION)
    disabled = ci_disabled(reader) and ci_disabled(repeated)
    client.check("projects.ci.disabled", disabled)
    return root if disabled else None


def notes(client, ids, phase, key, path):
    key += ".note"
    path += "/notes"
    if phase == "replay":
        _, old = client.api(key + ".inherited", "GET", path)
        client.check(key + ".preserved", positive(ids.get(key)) and any(
            row.get("body") == "Confirmed before exchange" and row.get("id") == ids[key]
            and isinstance(row.get("author"), dict) and row["author"].get("username") == client.reader
            for row in rows(old)))
    body = "Confirmed before exchange" if phase == "seed" else "Confirmed after exchange"
    note = record(client, key + ".add", "POST", path, body={"body": body}, actor="reader", expect=(201,))
    nid = note.get("id")
    if phase == "seed" and positive(nid):
        ids[key] = nid
    if phase == "replay":
        client.check(key + ".new", positive(nid) and positive(ids.get(key)) and nid > ids[key])
    _, saved = client.api(key + ".list", "GET", path)
    client.check(key + ".visible", positive(nid) and any(
        row.get("body") == body and row.get("id") == nid and isinstance(row.get("author"), dict)
        and row["author"].get("username") == client.reader for row in rows(saved)))


def discussion(client, ids, phase, key, path, fields):
    if phase == "seed":
        created = record(client, key + ".create", "POST", path, body=fields, expect=(201,))
        identity(client, ids, phase, key + ".iid", created.get("iid"))
        identity(client, ids, phase, key + ".id", created.get("id"))
    iid = ids.get(key + ".iid")
    if not positive(iid):
        client.skip(key + ".read", "Missing seeded IID")
        return
    path += f"/{iid}"
    current = record(client, key + ".read", "GET", path, actor="reader")
    owner_matches = True
    if key == "mr":
        # The Reporter reads the MR created by the group owner in both phases.
        author = current.get("author")
        owner_matches = (isinstance(author, dict) and positive(author.get("id"))
                         and author["id"] == ids.get("auth.owner") and author.get("username") == client.user)
    client.check(key + ".inherited", current.get("iid") == iid and current.get("id") == ids.get(key + ".id")
                 and current.get("state") == "opened" and current.get("title") == fields["title"]
                 and current.get("project_id") == ids["projects.id"] and owner_matches)
    if key == "mr":
        client.check("mr.branches", current.get("source_branch") == "topic"
                     and current.get("target_branch") == "main")
    else:
        client.check("issues.label", current.get("labels") == [LABEL])
    client.api(key + ".anonymous", "GET", path, actor="guest", expect=(404,))
    notes(client, ids, phase, key, path)
    for event, expected in (("close", "closed"), ("reopen", "opened")):
        changed = record(client, key + "." + event, "PUT", path, body={"state_event": event})
        client.check(key + "." + event + ".state", changed.get("state") == expected)
    repeated = record(client, key + ".repeat", "GET", path)
    client.check(key + ".persisted", repeated.get("id") == ids.get(key + ".id")
                 and repeated.get("state") == "opened" and repeated.get("title") == fields["title"])


def issues(client, ids, phase, root):
    labels = root + "/labels"
    if phase == "seed":
        label = record(client, "labels.create", "POST", labels, expect=(201,),
                       body={"name": LABEL, "color": "#336699"})
        identity(client, ids, phase, "labels.id", label.get("id"))
    label = record(client, "labels.read", "GET", labels + "/" + LABEL)
    client.check("labels.saved", label.get("name") == LABEL and label.get("color") == "#336699"
                 and positive(label.get("id")) and label.get("id") == ids.get("labels.id"))
    path = root + "/issues"
    client.api("issues.invalid", "GET", path + "?state=unknown", expect=(400,))
    client.api("issues.missing", "GET", path + "/999999", expect=(404,))
    discussion(client, ids, phase, "issues", path, {"title": "Verify guide", "labels": LABEL})
    new = record(client, "issues.next", "POST", path, expect=(201,),
                 body={"title": "Check permissions" if phase == "seed" else "Retest permissions"})
    iid = new.get("iid")
    if phase == "seed":
        identity(client, ids, phase, "issues.second", iid)
        if positive(new.get("id")):
            ids["issues.second.id"] = new["id"]
    else:
        client.check("issues.sequence", positive(iid) and positive(ids.get("issues.second"))
                     and iid > ids["issues.second"])
    expected = [ids.get("issues.iid"), ids.get("issues.second")]
    if phase == "replay":
        expected.append(iid)
    for page, number in enumerate(expected + [None], 1):
        case = f"issues.page.{page}"
        _, result = client.api(case, "GET", path + f"?order_by=created_at&sort=asc&per_page=1&page={page}")
        if page > len(expected):
            client.check(case + ".empty", result == [])
        else:
            same = positive(number) and len(rows(result)) == 1 and result[0].get("iid") == number
            if page == 2:
                # The original issue must retain its database ID as well as its project IID.
                same = (same and positive(result[0].get("id"))
                        and result[0]["id"] == ids.get("issues.second.id"))
            client.check(case + ".iid", same)


def run(client, workdir, phase, *, replay_blocks=None):
    if phase not in ("seed", "replay"):
        raise ValueError("Expected seed or replay")
    if replay_blocks is not None and (phase != "replay" or "fixture" not in replay_blocks):
        raise ValueError("Only replay can select blocks and it requires the saved fixture")

    def selected(block):
        return replay_blocks is None or block in replay_blocks

    manifest = Path(workdir) / "fixture-ids.json"
    ids = {}
    if phase == "replay":
        try:
            stored = json.loads(manifest.read_text())
        except (OSError, ValueError):
            stored = None
        if isinstance(stored, dict) and all(positive(value) for value in stored.values()):
            ids = stored
        client.check("fixture.ids", bool(ids))
        if replay_blocks is not None and (not ids or not selected("accounts")):
            return
    accounts(client, ids, phase)
    if not selected("project"):
        return
    root = project(client, ids, phase)
    if root:
        ready = selected("git") and exercise(client, workdir, FULL_PATH, phase)
        if selected("issues"):
            issues(client, ids, phase, root)
        if selected("mr"):
            if ready or phase == "replay":
                discussion(client, ids, phase, "mr", root + "/merge_requests",
                           {"title": "Review guide", "source_branch": "topic", "target_branch": "main"})
            else:
                client.skip("mr.create", "No topic branch")
    else:
        for case in ("git", "issues", "mr"):
            if selected(case):
                client.skip(case, "Private project with CI disabled unavailable")
    if phase == "seed":
        manifest.write_text(json.dumps(ids, sort_keys=True) + "\n")
