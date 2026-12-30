"""Three-phase access evidence from one synthetic nested CE project."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import sys
import tempfile

import ce_access_git as probes
import ce_access_sessions as sessions
from ce_access_expiry import Grant

ROOT = Path(__file__).resolve().parents[1]
ROUTE = probes.ROUTE
CONTRACT = runpy.run_path(ROOT / "scripts/compare-effective-access.py")
PLAN = CONTRACT["plan"]()
PHASES = ("source", "converted", "restored")
ACTORS = ("anonymous", "outsider", "guest", "reporter", "developer", "maintainer", "owner", "blocked")
READS = (("rest", "project"), ("graphql", "project"), ("git_http", "repository"),
         ("rest", "confidential_issue"), ("rest", "internal_note"), ("package", "download"),
         ("artifact", "download"), ("lfs", "download"))
MUTATIONS = ("scoped_read", "scoped_write", "revoked_token", "write", "removed_write", "membership_replay")
CASES = [(actor, *read) for actor in ACTORS for read in READS] + [("developer", "rest", name) for name in MUTATIONS]
CASES += [(actor, "git_http", "protected_branch") for actor in ("developer", "maintainer")]
CASES += [(actor, "rest", "protected_tag") for actor in ("developer", "maintainer")]
CASES += [(actor, "rest", "transferred_project") for actor in ("reporter", "maintainer")]
CASES += [("developer", "lfs", "old_url")]
CASES += [("developer", "web", action) for action in ("session", "old_session")]
CASES += [("maintainer", "ssh", action) for action in ("deploy_read", "write", "revoked_key")]
CASES += [(actor, "browser", "project") for actor in ACTORS] + [("developer", "browser", "old_session")]
CASES += [("guest", "rest", "expired_grant")]
SECRET = "Confidential evidence only"
NOTE = "Private internal discussion"
API = "/api/v4"
INSTANCE = "ce-access"
DIRECT_ROLES = ("guest", "developer", "maintainer")
GRANTS = b"""
SET TIME ZONE 'UTC';
SELECT json_build_object('id',id,'source_id',source_id,'source_type',source_type,'user_id',user_id,
    'access_level',access_level,'state',state,'expires_at',expires_at,
    'created_at',to_char(created_at,'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    'eligible', requested_at IS NULL AND invite_token IS NULL
      AND invite_email IS NULL AND NOT ldap AND NOT override AND member_role_id IS NULL)
FROM members WHERE source_id=:'source_id'::bigint AND source_type=:'kind' ORDER BY id;
"""


def require(ok):
    if not ok:
        raise ValueError("isolated access evidence is incomplete")


def observation(phase, case, status, form, persisted=None):
    allow = form in ("object", "refs", "bytes", "html", "dom")
    result = CONTRACT["expected"](phase, case, PLAN[case])
    result.update(status=status, representation=form, actual=CONTRACT["decision"](allow), observer=None,
                  effect="visible" if allow else "hidden")
    if persisted is not None:
        result.update(observer="owner", effect="persisted" if persisted else "unchanged")
    return result


def document(phase, rows):
    return {"provider": "gitlab-foss-19.6.2" if phase == "source" else "gitcrab", "observations": rows}


class AccessMismatch(ValueError):
    """Only aggregate counts may leave an unsuccessful comparison."""


def review(docs):
    require(set(docs) == set(PHASES) and set(CASES) == set(PLAN) and len(CASES) == len(set(CASES)) == 92)
    full = CONTRACT["compare"](docs)
    failures = full["blockers"]
    summary = {"phases": full["phase_count"], "cases_per_phase": full["cases_per_phase"],
               "missing_per_phase": {phase: sum(row[0] == phase and row[-1] == "missing" for row in failures)
                                     for phase in PHASES},
               "candidate_passed": not failures and full["candidate_passed"] is True,
               "status_differences": len(full["status_differences"]),
               "representation_differences": len(full["representation_differences"]),
               "extra_permissions": sum(row[-1] == "extra_permission" for row in failures),
               "lost_permissions": sum(row[-1] == "lost_permission" for row in failures),
               "blockers": len(failures)}
    if not summary["candidate_passed"]:
        raise AccessMismatch(summary)
    return summary


def report(docs):
    summary = review(docs)
    # Only emit contract-checked enum values, aliases and protocol statuses.
    for phase in PHASES:
        for row in docs[phase]["observations"]:
            print(json.dumps(row, sort_keys=True))
    return summary


def check_grants(rows, kind, source, expected, guest_expiry=None):
    require(len(rows) == len(expected) == len({row["id"] for row in rows})
            and {row["user_id"]: row["access_level"] for row in rows} == expected)
    for row in rows:
        require(row["source_id"] == source and row["source_type"] == kind and row["state"] == 0
                and row["eligible"] is True)
        if row["access_level"] == 10:
            require(guest_expiry and row.get("expires_at") == guest_expiry)
        else:
            require(row.get("expires_at") is None)


def check_guest(grant, identity, expiry):
    require(expiry and grant["id"] == identity and grant["access_level"] == 10 and grant.get("expires_at") == expiry)


def direct_dates(rows, identities, roles=DIRECT_ROLES):
    dates = {}
    for role in roles:
        row, = [r for r in rows if r["user_id"] == identities[role]]
        stamp = row.get("created_at")
        require(isinstance(stamp, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", stamp))
        # Preserve the six-digit source in NDJSON. REST renders milliseconds.
        dates[role] = datetime.fromisoformat(stamp).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return dates


def check_direct(row, role, identity, dates, creator):
    require(row["id"] == identity and row["access_level"] == CONTRACT["ROLES"][role][1]
            and row.get("created_at") == dates[role])
    if creator is None:
        # This export has no grantor mapping. Reading it as Owner cannot create one.
        require("created_by" not in row)
    else:
        require(isinstance(row.get("created_by"), dict) and row["created_by"].get("id") == creator)


def check_reporter(base, owner, outsider, identity, username, created_at):
    profile = base + "/" + username
    for path in ("migration/members", "migration/members/all", "migration%2Fnested/members/all"):
        scope = API + "/groups/" + path
        detail = scope + f"/{identity}"
        member = api(base, owner, detail)
        listed, = api(base, owner, scope + "?query=" + username)
        for row in (member, listed):
            require(row["id"] == identity and row["username"] == username
                    and row["access_level"] == 20 and row.get("web_url") == profile
                    and row.get("created_at") == created_at)
        status, data = request(base, outsider, detail)
        require(status in (403, 404) and profile.encode() not in data)


def check_removed_member(base, owner, token, identity, scope, project):
    status, data = request(base, token, scope)
    require(status in (403, 404) and read_form(status, data, project) == "denied")
    require(request(base, owner, scope + f"/members/{identity}")[0] == 404)


def request(base, token, path, method="GET", body=None):
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and path.startswith("/api/"))
    client = HTTPConnection("127.0.0.1", int(base.rsplit(":", 1)[1]), timeout=45)
    try:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["PRIVATE-TOKEN"] = token
        if isinstance(body, bytes):
            headers["Content-Type"] = "application/octet-stream"
        elif body is not None:
            body = json.dumps(body).encode()
        client.request(method, path, body, headers)
        response = client.getresponse()
        data = response.read(1024 * 1024 + 1)
        require(len(data) <= 1024 * 1024)
        return response.status, data
    finally:
        client.close()


def api(base, token, path, method="GET", body=None, expected=200):
    status, data = request(base, token, path, method, body)
    require(status == expected)
    return json.loads(data) if data else None


def read_form(status, data, fields):
    if status not in (200, 201):
        require(status in (401, 403, 404) and NOTE.encode() not in data and SECRET.encode() not in data
                and ROUTE.encode() not in data)
        return "denied"
    item = json.loads(data)
    require(all(item[key] == value for key, value in fields.items()))
    return "object"


def graph_form(status, data):
    if status != 200:
        return read_form(status, data, {})
    result = json.loads(data)
    require(not result.get("errors") and "project" in result["data"])
    project = result["data"]["project"]
    if project is None:
        return "masked"
    require(project == {"fullPath": ROUTE})
    return "object"


def git_form(reply, sha):
    if reply.returncode == 0:
        require(reply.stdout == f"{sha}\trefs/heads/main\n".encode())
        return "refs"
    require(reply.returncode == 128 and not reply.stdout and any(marker in reply.stderr.lower() for marker in
            (b"authentication failed", b"not found", b"could not read username", b"403", b"not allowed")))
    return "denied"


@dataclass(frozen=True, repr=False)
class Snapshot:
    directory: Path
    history: dict
    archive: bytes
    grant: Grant
    deploy_id: int
    dates: dict[str, str]

    @property
    def project(self):
        return self.history["project_id"]

    @property
    def sha(self):
        return self.history["sha"]


def ref_exists(base, owner, scope, kind, name, sha):
    status, data = request(base, owner, f"{scope}/repository/{kind}/{name}")
    if status == 404:
        return False
    require(status == 200)
    ref = json.loads(data)
    require(ref["name"] == name and ref["commit"]["id"] == sha)
    return True


def protected_writes(phase, base, env, snapshot, scope, users, credentials):
    from run import smoke

    owner = users["owner"]
    for collection, role in (("protected_branches", "push_access_levels"), ("protected_tags", "create_access_levels")):
        rule, = [item for item in api(base, owner, scope + "/" + collection) if item["name"] == probes.PATTERN]
        probes.check_rule(rule, role)
    for actor in ("developer", "maintainer"):
        branch = "locked-branch-" + actor
        require(not ref_exists(base, owner, scope, "branches", branch, snapshot.sha))
        reply = smoke.git(env, "-c", "http.followRedirects=false", "push", base + "/" + ROUTE + ".git",
                          snapshot.sha + ":refs/heads/" + branch, credentials=credentials(actor),
                          cwd=snapshot.directory / "mirror.git", check=False)
        saved = ref_exists(base, owner, scope, "branches", branch, snapshot.sha)
        yield observation(phase, (actor, "git_http", "protected_branch"), reply.returncode, probes.push_form(reply), saved)

        tag = "locked-tag-" + actor
        require(not ref_exists(base, owner, scope, "tags", tag, snapshot.sha))
        status, data = request(base, users[actor], scope + "/repository/tags", "POST", {"tag_name": tag, "ref": "main"})
        saved = ref_exists(base, owner, scope, "tags", tag, snapshot.sha)
        yield observation(phase, (actor, "rest", "protected_tag"), status, probes.tag_form(status, data, tag, snapshot.sha),
                          saved)


def transfer(phase, base, users, scope, project, identities):
    from ci_migration_drain import wait_for

    owner = users["owner"]
    landing = api(base, owner, API + "/groups", "POST", {"name": "Landing", "path": "landing",
                                                        "visibility": "private"}, 201)
    require(landing["visibility"] == "private" and landing["full_path"] == "landing")
    status, _ = request(base, owner, scope + "/transfer", "PUT", {"namespace": landing["id"]})
    require(status in (200, 202))
    moved = project | {"path_with_namespace": "landing/archive"}
    wait_for(lambda: api(base, owner, scope).items() >= moved.items(), "private project transfer")
    for actor in ("reporter", "maintainer"):
        status, data = request(base, users[actor], scope)
        # Losing an inherited grant must leave the account and its token active.
        require(api(base, users[actor], API + "/user")["id"] == identities[actor])
        require(status == 200 or b"landing/archive" not in data)
        yield observation(phase, (actor, "rest", "transferred_project"), status, read_form(status, data, moved))


def deploy_key_decisions(phase, base, scope, snapshot, owner, ssh, key_id):
    grant, = api(base, owner, scope + "/deploy_keys")
    public = (snapshot.directory / "readonly.pub").read_text()
    require(grant["id"] == key_id and grant["can_push"] is False
            and probes.key_material(grant["key"]) == probes.key_material(public))

    def read(action):
        reply = ssh("ls-remote", "refs/heads/main")
        return observation(phase, ("maintainer", "ssh", action), reply.returncode, probes.ssh_form(reply, snapshot.sha))

    yield read("deploy_read")
    name = "deploy-should-fail"
    require(not ref_exists(base, owner, scope, "branches", name, snapshot.sha))
    reply = ssh("push", snapshot.sha + ":refs/heads/" + name)
    saved = ref_exists(base, owner, scope, "branches", name, snapshot.sha)
    yield observation(phase, ("maintainer", "ssh", "write"), reply.returncode,
                      probes.ssh_form(reply, snapshot.sha, writing=True), saved)
    # Check that a rejected push did not simply coincide with a broken transport.
    require(read("deploy_read")["actual"] == "allow")
    api(base, owner, scope + f"/deploy_keys/{grant['id']}", "DELETE", expected=204)
    require(api(base, owner, scope + "/deploy_keys") == [])
    yield read("revoked_key")


def check_revoked_pat(base, developer, actor, revoked):
    # Project visibility alone cannot distinguish a revoked PAT from a lost grant.
    require(api(base, developer, API + "/user")["id"] == actor)
    require(request(base, revoked, API + "/user")[0] == 401)


def observe(phase, base, env, snapshot, admin, users, replay, passwords, blocked_cookie, ssh, key_id, expire):
    from ce_import import stage
    from ci_migration_drain import PACKAGE, PAYLOAD, smoke

    require(phase in PHASES)
    project, sha, guest_expiry = snapshot.project, snapshot.sha, snapshot.grant.expires_at
    require(snapshot.grant.project == project)
    scope = f"{API}/projects/{project}"
    owner = users["owner"]
    developer = users["developer"]
    usernames = {actor: ("access" if phase == "source" else "") + actor for actor in ACTORS[1:]}
    identities = {}
    for actor in ACTORS[1:-1]:
        user = api(base, users[actor], API + "/user")
        require(user["username"] == usernames[actor])
        identities[actor] = user["id"]
    require(len(set(identities.values())) == 6 and users["anonymous"] is None
            and request(base, users["blocked"], API + "/user")[0] in (401, 403))
    guest = identities["guest"]
    member = scope + f"/members/{guest}"

    def direct(name):
        row = api(base, owner, scope + f"/members/{identities[name]}")
        creator = identities["owner"] if phase == "source" else None
        check_direct(row, name, identities[name], snapshot.dates, creator)
        if name == "guest":
            check_guest(row, guest, guest_expiry)

    for name in DIRECT_ROLES:
        direct(name)
    for name in ("owner", "reporter"):
        require(request(base, owner, scope + f"/members/{identities[name]}")[0] == 404)
        inherited = api(base, owner, scope + f"/members/all/{identities[name]}")
        require(inherited["id"] == identities[name] and inherited["access_level"] == CONTRACT["ROLES"][name][1])
        if name == "reporter":
            require(inherited.get("created_at") == snapshot.dates[name])
        if phase != "source":
            require("created_by" not in inherited)
    check_reporter(base, owner, users["outsider"], identities["reporter"], usernames["reporter"],
                   snapshot.dates["reporter"])
    stage(phase + ".direct_grant_dates", len(DIRECT_ROLES))
    notes = scope + "/issues/1/notes"
    note, = [item for item in api(base, owner, notes) if item.get("internal") and item["body"] == NOTE]
    expected_project = {"id": project, "path_with_namespace": ROUTE, "visibility": "private"}
    query = {"query": '{ project(fullPath:"' + ROUTE + '") { fullPath } }'}

    def credentials(actor):
        return smoke.auth(usernames[actor], users[actor]) if users[actor] else None

    job, = snapshot.history["jobs"]
    artifact = scope + f"/jobs/{job['id']}/artifacts"
    # The Developer must download successfully using this exact action before revocation.
    lfs = probes.download_path(base, credentials("developer"), ce=phase == "source")
    rows = []
    for actor in ACTORS:
        token = users[actor]
        for action, path, fields in (
            ("project", scope, expected_project),
            ("confidential_issue", scope + "/issues/2", {"title": SECRET, "iid": 2, "confidential": True}),
            ("internal_note", notes + f"/{note['id']}", {"body": NOTE, "internal": True}),
        ):
            status, data = request(base, token, path)
            rows.append(observation(phase, (actor, "rest", action), status, read_form(status, data, fields)))
        status, data = request(base, token, "/api/graphql", "POST", query)
        rows.append(observation(phase, (actor, "graphql", "project"), status, graph_form(status, data)))
        reply = smoke.git(env, "-c", "http.followRedirects=false", "ls-remote", base + "/" + ROUTE + ".git",
                          "refs/heads/main", credentials=credentials(actor), check=False)
        rows.append(observation(phase, (actor, "git_http", "repository"), reply.returncode, git_form(reply, sha)))
        for transport, path, expected in (("package", scope + PACKAGE, PAYLOAD), ("artifact", artifact, snapshot.archive)):
            status, data = request(base, token, path)
            rows.append(observation(phase, (actor, transport, "download"), status, probes.binary_form(status, data, expected)))
        status, data = probes.lfs_request(base, lfs, credentials(actor))
        rows.append(observation(phase, (actor, "lfs", "download"), status, probes.binary_form(status, data, probes.ASSET)))
    stage(phase + ".reads", len(rows))
    rows.extend(protected_writes(phase, base, env, snapshot, scope, users, credentials))
    rows.extend(deploy_key_decisions(phase, base, scope, snapshot, owner, ssh, key_id))
    stage(phase + ".refs_and_ssh", len(rows))
    cookies = {name: sessions.login(base, usernames[name], passwords[name]) for name in ACTORS[1:-1]}
    cookies.update(anonymous=None, blocked=blocked_cookie)
    cookie = cookies["developer"]
    rows.append(observation(phase, ("developer", "web", "session"), *sessions.tree(base, cookie, project)))

    def read(action, token):
        status, data = request(base, token, scope)
        rows.append(observation(phase, ("developer", "rest", action), status, read_form(status, data, expected_project)))

    def write(action, token):
        def stored():
            return [item for item in api(base, owner, scope + "/issues?scope=all") if item["title"] == action]

        require(not stored())
        status, data = request(base, token, scope + "/issues", "POST", {"title": action})
        form = read_form(status, data, {"title": action, "project_id": project})
        saved = stored()
        if saved:
            require(len(saved) == 1 and saved[0]["author"]["id"] == identities["developer"]
                    and saved[0]["id"] == json.loads(data)["id"])
        rows.append(observation(phase, ("developer", "rest", action), status, form, bool(saved)))

    actor = identities["developer"]
    pat = api(base, admin, f"{API}/users/{actor}/personal_access_tokens", "POST",
              {"name": "Read-only fixture", "scopes": ["read_api"]}, 201)
    require(api(base, pat["token"], API + "/user")["id"] == actor)
    read("scoped_read", pat["token"])
    write("scoped_write", pat["token"])
    api(base, admin, f"{API}/personal_access_tokens/{pat['id']}", "DELETE", expected=204)
    read("revoked_token", pat["token"])
    check_revoked_pat(base, developer, actor, pat["token"])
    stage(phase + ".session_and_token", len(rows))
    with sessions.browser(base, project, usernames, cookies) as render:
        for name in ACTORS:
            rows.append(observation(phase, (name, "browser", "project"), *render(name)))
        write("write", developer)
        api(base, owner, scope + f"/members/{actor}", "DELETE", expected=204)
        write("removed_write", developer)
        replay()
        rows.append(observation(phase, ("developer", "browser", "old_session"), *render("developer")))
    check_revoked_pat(base, developer, actor, pat["token"])
    read("membership_replay", developer)
    rows.append(observation(phase, ("developer", "web", "old_session"), *sessions.tree(base, cookie, project)))
    status, data = probes.lfs_request(base, lfs, credentials("developer"))
    rows.append(observation(phase, ("developer", "lfs", "old_url"), status, probes.binary_form(status, data, probes.ASSET)))
    stage(phase + ".browser_and_revocation", len(rows))
    direct("guest")
    direct("maintainer")
    require(request(base, owner, scope + f"/members/{actor}")[0] == 404)
    require(api(base, users["guest"], scope).items() >= expected_project.items())
    expire(guest)
    require(api(base, users["guest"], API + "/user")["id"] == guest)
    check_removed_member(base, owner, users["guest"], guest, scope, expected_project)
    replay()
    check_revoked_pat(base, developer, actor, pat["token"])
    # The expiry retry includes the Developer grant too. Check it before transfer changes visibility.
    check_removed_member(base, owner, developer, actor, scope, expected_project)
    require(api(base, users["guest"], API + "/user")["id"] == guest)
    status, data = request(base, users["guest"], scope)
    require(status in (200, 403, 404))
    rows.append(observation(phase, ("guest", "rest", "expired_grant"), status, read_form(status, data, expected_project)))
    require(request(base, owner, member)[0] == 404)
    require(api(base, owner, scope)["id"] == project)
    stage(phase + ".expiration", len(rows))
    rows.extend(transfer(phase, base, users, scope, expected_project, identities))
    return document(phase, rows)


def save_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as output:
        for row in rows:
            output.write(json.dumps(row) + "\n")


def capture(directory, env, private, cid):
    from ce_ci_history import capture_project
    from ce_import import HISTORY, stage
    from ce_lab import run
    from ci_migration_drain import PACKAGE, PAYLOAD, capture_package, smoke

    base, admin = private["FORGE_TEST_CE_URL"], private["QA_TOKEN"]
    require(re.fullmatch("[a-f0-9]{64}", cid))
    sql = ["docker", "exec", "-i", cid, "gitlab-psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
           "-d", "gitlabhq_production"]

    def account(actor):
        row = json.loads(run(*sql, "-v", "username=access" + actor,
                             data=(ROOT / "scripts/export-accounts.sql").read_bytes()))
        require(row["id"] == ids[actor] and row["user_type"] == 0 and row["external"] is False
                and row["verified_primary_email"] is None and row["username"] == "access" + actor)
        return row

    users, ids = {"anonymous": None}, {}
    passwords = {name: secrets.token_hex(32) + "Qa!" for name in ACTORS[1:]}
    for actor in ACTORS[1:]:
        username = "access" + actor
        user = api(base, admin, API + "/users", "POST", {
            "username": username, "name": username, "email": username + "@example.invalid",
            "password": passwords[actor],
            "skip_confirmation": True, "can_create_group": actor == "owner",
        }, 201)
        require(user["is_admin"] is False and user["username"] == username)
        ids[actor] = user["id"]
        users[actor] = api(base, admin, f"{API}/users/{user['id']}/personal_access_tokens", "POST",
                           {"name": "Access fixture", "scopes": ["api"]}, 201)["token"]
        require(api(base, users[actor], API + "/user")["id"] == user["id"])
    active = [account(name) for name in ids]
    require(len(set(ids.values())) == 7 and all(row["state"] == "active" for row in active))
    save_rows(directory / "active.ndjson", active)
    (directory / "users.tsv").write_text("".join(f"{number}\t{name}\n" for name, number in ids.items()))
    stage("ce.active", len(active))
    owner = users["owner"]

    def create(path, body):
        return api(base, owner, API + path, "POST", body, 201)

    parent = create("/groups", {"name": "Migration", "path": "migration", "visibility": "private"})
    nested = create("/groups", {"name": "Nested", "path": "nested", "visibility": "private", "parent_id": parent["id"]})
    create(f"/groups/{parent['id']}/members", {"user_id": ids["reporter"], "access_level": 20})
    # CE's public jobs setting otherwise lets a Guest read the fixture archive.
    result = create("/projects", {"namespace_id": nested["id"], "name": "archive", "visibility": "private",
                                  "public_jobs": False, "default_branch": "main", "auto_devops_enabled": False,
                                  "initialize_with_readme": True})
    require(result["path_with_namespace"] == ROUTE and result["visibility"] == "private"
            and result.get("public_jobs") is False)
    project = result["id"]
    scope = f"/projects/{project}"
    guest_expiry = (datetime.now(timezone.utc).date() + timedelta(days=7)).isoformat()
    direct = {ids["guest"]: 10, ids["developer"]: 30, ids["maintainer"]: 40, ids["blocked"]: 30}
    for identity, level in direct.items():
        grant = {"user_id": identity, "access_level": level}
        if identity == ids["guest"]:
            grant["expires_at"] = guest_expiry
        create(scope + "/members", grant)

    def grants(kind, source_id, expected):
        raw = run(*sql, "-v", f"source_id={source_id}", "-v", "kind=" + kind, data=GRANTS)
        entries = [json.loads(line) for line in raw.splitlines()]
        check_grants(entries, kind, source_id, expected, guest_expiry)
        return entries

    tree = directory / "groups"
    save_rows(tree / "_all.ndjson", [parent["id"], nested["id"]])
    dates = {}
    for group in (parent, nested):
        number = group["id"]
        require(type(number) is int and number > 0 and group["visibility"] == "private")
        save_rows(tree / f"{number}.json", [{key: group[key] for key in ("id", "name", "path", "parent_id")}])
        # Groups::CreateService adds the creator as Owner in each group.
        expected = {ids["owner"]: 50, ids["reporter"]: 20} if group is parent else {ids["owner"]: 50}
        entries = grants("Namespace", number, expected)
        if group is parent:
            dates.update(direct_dates(entries, ids, ("reporter",)))
        save_rows(tree / str(number) / "members.ndjson", entries)
    members = directory / "members.ndjson"
    entries = grants("Project", project, direct)
    dates.update(direct_dates(entries, ids))
    guest, = [entry for entry in entries if entry["user_id"] == ids["guest"]]
    temporary = Grant(project, guest["id"], guest["user_id"], guest["expires_at"])
    save_rows(members, entries)
    original = sha256(members.read_bytes()).digest()

    ordinary = create(scope + "/issues", {"title": "Ordinary"})
    note = create(scope + f"/issues/{ordinary['iid']}/notes", {"body": NOTE, "internal": True})
    confidential = create(scope + "/issues", {"title": SECRET, "confidential": True})
    require(ordinary["state"] == confidential["state"] == "opened")
    history = run(*sql, "-v", f"first={project}", "-v", f"second={project}", data=HISTORY)
    public, restricted = [json.loads(line) for line in history.splitlines()]
    require(public["iid"] == 1 and public["id"] == ordinary["id"] and not public["confidential"]
            and public["notes"][0]["id"] == note["id"] and public["notes"][0]["internal"] is True
            and restricted["iid"] == 2 and restricted["id"] == confidential["id"] and restricted["confidential"])
    for row in (public, restricted):
        require(row["author_id"] == ids["owner"] and row["state"] is None
                and not row["closed_at"] and not row["resource_state_events"])
        row.update(state="opened", notes=row["notes"] or [], resource_state_events=[])
    save_rows(directory / "issues.ndjson", [public, restricted])

    require(request(base, owner, API + scope + PACKAGE, "PUT", PAYLOAD)[0] == 201)

    def download(path, raw=False):
        status, body = request(base, owner, API + path)
        require(status == 200)
        return body if raw else json.loads(body)

    capture_package(download, directory, project, ids["owner"])
    require(result["default_branch"] == "main")
    files = probes.seed_lfs(directory, env, base, owner)
    pipeline, archive_id, archive = capture_project(directory, private, cid, env, result, "accessowner", owner,
                                                     ids["owner"], files)
    (directory / "files" / f"{archive_id}.bin").write_bytes(archive)
    run("ssh-keygen", "-q", "-t", "ed25519", "-C", "isolated-access", "-N", "", "-f", directory / "readonly", env=env)
    public = (directory / "readonly.pub").read_text()
    key = api(base, users["maintainer"], API + scope + "/deploy_keys", "POST",
              {"title": "Access fixture", "key": public, "can_push": False}, 201)
    deploy = run(*sql, "-v", f"project_id={project}",
                 data=(ROOT / "scripts/export-project-deploy-keys.sql").read_bytes())
    grant = json.loads(deploy)
    require(grant["id"] == key["id"] and grant["project_id"] == project and grant["user_id"] == ids["maintainer"]
            and grant["can_push"] is False and probes.key_material(grant["key"]) == probes.key_material(public))
    keys = directory / "deploy.ndjson"
    keys.write_text(deploy)
    snapshot = Snapshot(directory, pipeline, archive, temporary, grant["id"], dates)
    repo = directory / "mirror.git"
    require(smoke.git(env, "rev-parse", "refs/heads/main", cwd=repo).stdout.decode().strip() == snapshot.sha)
    require(smoke.git(env, "show", "main:asset.bin", cwd=repo).stdout.decode() == probes.POINTER)
    auth = smoke.auth("accessowner", owner)
    path = probes.download_path(base, auth, ce=True)
    status, data = probes.lfs_request(base, path, auth)
    require(status == 200)
    probes.save_asset(directory, data)

    create(scope + "/protected_branches", {"name": probes.PATTERN, "push_access_level": 40, "merge_access_level": 40})
    create(scope + "/protected_tags", {"name": probes.PATTERN, "create_access_level": 40})
    branches = run(*sql, "-v", f"project_id={project}",
                   data=(ROOT / "scripts/export-project-protected-branches.sql").read_bytes())
    rules = [json.loads(line) for line in branches.splitlines()]
    rule, = [r for r in rules if r["name"] == probes.PATTERN]
    probes.check_rule(rule, "push_access_levels")
    require(all(r["project_id"] == project for r in rules))
    save_rows(directory / "branches.ndjson", rules)
    tag, = api(base, owner, API + scope + "/protected_tags")
    probes.check_rule(tag, "create_access_levels")
    level, = tag["create_access_levels"]
    save_rows(directory / "tags.ndjson", [{"project_id": project, "name": tag["name"],
                                           "create_access_levels": [{"access_level": level["access_level"]}]}])
    stage("ce.access.resources", 5)

    require(api(base, users["blocked"], API + scope)["id"] == project)
    blocked_cookie = sessions.before_block(base, "accessblocked", passwords["blocked"], project)
    require(request(base, admin, f"{API}/users/{ids['blocked']}/block", "POST")[0] in (200, 201))
    blocked = account("blocked")
    require(blocked["state"] == "blocked")
    save_rows(directory / "blocked.ndjson", [blocked])

    def unchanged():
        require(sha256(members.read_bytes()).digest() == original)
        rows = [json.loads(line) for line in members.read_text().splitlines()]
        check_grants(rows, "Project", project, direct, guest_expiry)

    ssh = probes.source_ssh(directory, env, private, cid)
    source = observe("source", base, env, snapshot, admin, users, unchanged, passwords, blocked_cookie,
                     ssh, grant["id"], lambda actor: temporary.source(cid, actor))
    require(keys.read_text() == deploy)
    stage("source", len(source["observations"]))
    return source, parent["id"], snapshot


def target(env, parent, snapshot):
    from ce_ci_history import receipt
    from ce_lab import run as local
    from ce_import import BINARY, stage
    from run import smoke

    def cli(*args):
        return smoke.run(BINARY, *args, env=env).stdout

    directory, project = snapshot.directory, snapshot.project
    users = directory / "users.tsv"
    scope = ["--owner", "migration/nested", "--name", "archive"]
    common = [*scope, "--source-project", str(project), "--users", users]
    members = ["import-project-members", *common, "--source", directory / "members.ndjson"]
    backup = directory / "backup"
    passwords = {name: secrets.token_hex(32) for name in ACTORS[1:]}
    results = {}

    def check_key(action):
        namespace = "landing" if action == "removed" else "migration/nested"
        report = cli("import-deploy-keys", "--owner", namespace, "--name", "archive",
                     "--source-project", str(project), "--source-instance", INSTANCE,
                     "--source", directory / "deploy.ndjson")
        return probes.key_receipt(json.loads(report), snapshot.deploy_id, action)

    def replay():
        # The blocked actor no longer participates in the grant mapping.
        report = cli(*members)
        require(b"Memberships: 0 imported, 3 previously imported," in report and b"1 unmapped" in report)

    for phase in ("converted", "restored"):
        root = directory / phase
        root.mkdir()
        repos = root / "repos"
        history = ["import-ci-history", *scope, "--source-project", str(project), "--source-instance", INSTANCE,
                   "--source", directory / "ci.ndjson", "--files", directory / "files", "--repos", repos,
                   "--preserve-source-ids"]
        with smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            if phase == "converted":
                admin = cli("create-user", "operator").decode().strip()
                cli("grant-instance-admin", "operator")
                tokens = {name: cli("create-user", name).decode().strip() for name in ACTORS[1:]}
                tokens["anonymous"] = None
                accounts = ["import-accounts", "--source-instance", INSTANCE, "--source"]
                cli(*accounts, directory / "active.ndjson", "--existing", users)
                for name, password in passwords.items():
                    local(BINARY, "set-password", name, env=env, data=password.encode())
                cli("import-groups", "--owner", "owner", "--source-root", str(parent),
                    "--source", directory / "groups", "--users", users)
                repo = ["import-repository", *scope, "--source", directory / "project.bundle",
                        "--preserve-source-instance", INSTANCE, "--preserve-source-project-id", str(project),
                        "--repos", repos, "--source-project", str(project),
                        "--protected-branches", directory / "branches.ndjson", "--protected-tags", directory / "tags.ndjson"]
                plan = json.loads(cli(*repo, "--dry-run"))
                cli(*repo, "--expect-snapshot", plan["snapshot_sha256"])
                cli("import-lfs", *scope, "--source", directory / "lfs", "--repos", repos)
                require(b"Memberships: 4 imported," in cli(*members))
                check_key("imported")
                receipt(snapshot.history, json.loads(cli(*history)), "imported")
                cli("import-issues", *common, "--include-confidential", "--source", directory / "issues.ndjson")
                cli("import-generic-packages", *common, "--source-instance", INSTANCE, "--repos", repos,
                    "--source", directory / "sink-packages.ndjson", "--files", directory / "package-files")
                with smoke.application(root, env, binary=BINARY) as base:
                    require(api(base, tokens["blocked"], f"{API}/projects/{project}")["id"] == project)
                    blocked_cookie = sessions.before_block(base, "blocked", passwords["blocked"], project)
                cli(*accounts, directory / "blocked.ndjson")
                # Restore the unmutated baseline. The restored probes cannot
                # inherit writes, revoked grants or a revoked PAT from conversion.
                cli("backup", "--repos", repos, "--destination", backup)
            else:
                cli("restore", "--source", backup, "--repos", repos)
            receipt(snapshot.history, json.loads(cli(*history)), "matched")
            key_id = check_key("matched")
            with smoke.application(root, env, binary=BINARY) as base:
                ssh = probes.target_ssh(directory, root, env)
                results[phase] = observe(phase, base, env, snapshot, admin, tokens, replay, passwords,
                                         blocked_cookie, ssh, key_id, lambda actor: snapshot.grant.local(root, env, actor))
            # Deploy-key imports require exclusive access. Retry against the new path
            # after the server stops, then recheck the revoked key on a fresh listener.
            check_key("removed")
            with smoke.application(root, env, binary=BINARY) as base:
                path = f"{API}/projects/{project}"
                require(api(base, tokens["owner"], path)["path_with_namespace"] == "landing/archive")
                require(api(base, tokens["owner"], path + "/deploy_keys") == [])
                ssh = probes.target_ssh(directory, root, env, "landing/archive")
                require(probes.ssh_form(ssh("ls-remote", "refs/heads/main"), snapshot.sha) == "denied")
            stage(phase, len(results[phase]["observations"]))
    return results


NATIVE_TESTS = (
    ("migration_rehearsal::access::rejects_missing_or_increased_access_and_separates_status_drift", False),
    ("migration_rehearsal::access::compares_converted_and_independently_restored_access", True),
    ("run_migration::verifies_direct_and_inherited_guests_without_repository_access", True),
    ("run_migration::skipped_group_members_need_individual_decisions_on_every_run", True),
)


def baseline(run):
    for case, ignored in NATIVE_TESTS:
        args = ["--ignored"] if ignored else []
        output = run("cargo", "test", "--offline", "--locked", "--package", "forge-server", "--test", "server",
                     "--", *args, "--exact", case, timeout=600)
        summaries = re.findall(r"^test result: .*", output, re.M)
        require(len(summaries) == 1 and summaries[0].startswith(
            "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; "))


def exercise():
    from ce_import import BINARY, digest, stage
    from ce_lab import VERSION, disposable, run

    os.chdir(ROOT)
    revision = run("git", "rev-parse", "HEAD").strip()
    require(__debug__ and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.environ.get("LAB_ENVIRONMENT") == "github-hosted"
            and Path(os.environ["GITHUB_WORKSPACE"]).resolve() == ROOT
            and os.environ.get("GITHUB_SHA") == revision and re.fullmatch("[a-f0-9]{40}", revision)
            and not run("git", "status", "--porcelain"))
    baseline(run)
    stage("gitcrab.local", len(NATIVE_TESTS))
    binary = digest()
    sys.path.insert(0, str(ROOT / "tests/compat"))
    with tempfile.TemporaryDirectory(prefix="access-", dir="/tmp") as work:
        directory = Path(work)
        env = {"HOME": work, "TMPDIR": work, "PATH": os.environ["PATH"], "FORGE_BIN": str(BINARY),
               "NO_PROXY": "*", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8"}
        require(run("git", "lfs", "version", env=env).startswith("git-lfs/"))
        with disposable(project_runner=True, with_container=True, with_ssh=True) as (private, cid):
            source, parent, snapshot = capture(directory, env, private, cid)
        docs = {"source": source, **target(env, parent, snapshot)}
    require(digest() == binary and run("git", "rev-parse", "HEAD").strip() == revision
            and not run("git", "status", "--porcelain"))
    print(json.dumps(dict(report(docs), ce=VERSION[0], ce_revision=VERSION[1], candidate=revision,
                          binary_sha256=binary, guest_grant="expired and replayed",
                          direct_grant_dates_per_phase=len(DIRECT_ROLES), grantors_exported=False)))


if __name__ == "__main__":
    try:
        exercise()
    except AccessMismatch as error:
        sys.exit(json.dumps(error.args[0]))
    except Exception:
        sys.exit("Isolated access check failed. Missing evidence or unverified cleanup blocks completion.")
