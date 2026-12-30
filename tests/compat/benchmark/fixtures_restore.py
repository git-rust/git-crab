"""F04 / D01 single-shard recovery on independent local GitCrab installations."""
import argparse
from contextlib import contextmanager
from copy import copy
from datetime import datetime, timezone
from hashlib import file_digest
from itertools import combinations
import os
from pathlib import Path
import shutil
import signal
import stat
import sys
import tempfile
from urllib.parse import quote

import admin_local
import fixtures
import fixtures_local as local
import fixtures_repeat as repeat
import fixtures_restore_git as cycle
import ledger
import snapshot

TARGET = "0.candidate"
BRANCH = "fixture-after-checkpoint"
RESTORED = "fixture-on-restored-copy"


class HistoricalReport(ValueError):
    """Earlier captures have no observation of an unavailable source."""


class ProjectViewMismatch(ValueError):
    """Only fixed fixture aliases and lookup kinds may reach stderr."""


def owned_directory(path):
    return (path.is_dir() and path.absolute() == path.resolve(strict=True)
            and path.stat().st_uid == os.getuid())


def tree(path):
    ledger.require(owned_directory(path), "bad repository root")
    files = {}
    pending = list(path.iterdir())
    while pending:
        item = pending.pop()
        info = item.lstat()
        ledger.require(info.st_uid == os.getuid(), "foreign repository entry")
        relative = item.relative_to(path)
        name = str(relative)
        if stat.S_ISDIR(info.st_mode):
            files[name] = None
            pending.extend(item.iterdir())
        else:
            ledger.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "indirect or shared file")
            if relative.parts[-3:-1] == ("objects", "info") and item.name in ("alternates", "http-alternates"):
                ledger.require(info.st_size == 0, "external Git object store")
            ledger.require(item.name != "commondir" or not (item.parent/"HEAD").exists(), "shared Git directory")
            with item.open("rb") as stream:
                ledger.require(os.path.samestat(info, os.fstat(stream.fileno())), "changed repository file")
                files[name] = file_digest(stream, "sha256").hexdigest()
    ledger.require(files and any(name.endswith("/HEAD") for name in files), "empty repositories")
    return fixtures.checksum(files)


def layers(archive):
    ledger.require(owned_directory(archive) and {p.name for p in archive.iterdir()} == {"source.dump", "repos"},
                   "unexpected checkpoint layers")
    return dict(database=snapshot.layer(archive/"source.dump"), repositories=tree(archive/"repos"))


def storage(root, env):
    admin_local.verify_database(root, env)
    system = admin_local.pg(env, "SELECT system_identifier FROM pg_control_system()")
    ledger.require(system.isdigit() and int(system) > 0, "missing cluster identity")
    return dict(system=ledger.digest(system), owner=local.identity(root), database=local.identity(root/"pg"),
                repositories=local.identity(root/"repos"))


def check_origin(origin, root, env, system):
    actual = storage(root, env)
    lease = origin.lease
    ledger.require(actual == dict(system=system, owner=lease.owner, database=lease.database,
                                  repositories=lease.repositories), "changed source volume")
    ledger.require(admin_local.pg(env, "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                                        "AND pid != pg_backend_pid() AND backend_type='client backend'") == b"0",
                   "source still serving")
    return actual


def save(root, env, archive, origin, sample):
    ledger.require(owned_directory(archive) and not any(archive.iterdir()), "fresh checkpoint directory required")
    volume = check_origin(origin, root, env, sample["system"])
    digest = tree(root/"repos")
    dump = archive/"source.dump"
    snapshot.invoke(env, "pg_dump", "--format=custom", "--no-owner", "-f", dump)
    dump.chmod(0o400)
    shutil.copytree(root/"repos", archive/"repos", symlinks=True)
    saved = layers(archive)
    ledger.require(check_origin(origin, root, env, sample["system"]) == volume and
                   saved["repositories"] == digest == tree(root/"repos"), "unstable checkpoint")
    return dict(volume=volume, layers=saved, sample=fixtures.checksum(sample))


@contextmanager
def offline_source(root, env, volume):
    """Make both original addresses unavailable while the receiver loads and restarts."""
    repos, parked = root/"repos", root/"parked-repos"
    ledger.require(env["PGDATABASE"] == "postgres" and storage(root, env) == volume
                   and owned_directory(repos) and not os.path.lexists(parked), "wrong source before isolation")
    control = dict(env, PGDATABASE="template1")
    state = """SELECT datallowconn, (SELECT count(*) FROM pg_stat_activity WHERE datname='postgres'
               AND backend_type='client backend') FROM pg_database WHERE datname='postgres'"""

    def observe():
        system = ledger.digest(admin_local.pg(control, "SELECT system_identifier FROM pg_control_system()"))
        ledger.require(system == volume["system"] and admin_local.pg(control, state) == b"f|0",
                       "source database still available")
        denied = snapshot.invoke(env, "psql", "-XAtq", "-c", "SELECT 1", success=False)
        ledger.require(denied.returncode == 2 and b"is not currently accepting connections" in denied.stderr,
                       "source connection denial unverified")
        ledger.require(not os.path.lexists(repos) and owned_directory(parked)
                       and local.identity(parked) == volume["repositories"], "source repository still available")
        return dict(system=system, clients=0, login="denied", repositories="parked")

    ledger.require(admin_local.pg(control, state) == b"t|0", "source unavailable or busy")
    try:
        admin_local.pg(control, "ALTER DATABASE postgres ALLOW_CONNECTIONS false")
        try:
            repos.rename(parked)
            proof = dict(before_restore=observe())
            yield proof
            proof["after_restart"] = observe()
        finally:
            if os.path.lexists(parked):
                ledger.require(not os.path.lexists(repos) and owned_directory(parked)
                               and local.identity(parked) == volume["repositories"], "cannot reopen source store")
                parked.rename(repos)
    finally:
        admin_local.pg(control, "ALTER DATABASE postgres ALLOW_CONNECTIONS true")


def load(root, env, archive, receipt, sample, systems):
    admin_local.verify_database(root, env)
    ledger.require(receipt["sample"] == fixtures.checksum(sample) and receipt["layers"] == layers(archive)
                   and receipt["volume"]["system"] == sample["system"], "checkpoint changed")
    ledger.require(admin_local.pg(env, "SELECT count(*) FROM pg_stat_user_tables") == b"0", "nonempty destination")
    (root/"repos").mkdir(mode=0o700)
    target = storage(root, env)
    ledger.require(target["system"] not in systems and set(target.values()).isdisjoint(receipt["volume"].values()),
                   "shared restore volume")
    shutil.copytree(archive/"repos", root/"repos", dirs_exist_ok=True, symlinks=True)
    ledger.require(tree(root/"repos") == receipt["layers"]["repositories"], "repository copy changed")
    snapshot.invoke(env, "pg_restore", "--single-transaction", "--no-owner", "--exit-on-error",
                    "--dbname=postgres", archive/"source.dump")
    ledger.require(target == storage(root, env) and layers(archive) == receipt["layers"], "restore changed")
    return target["system"]


def seed(left, right, graph):
    tenants = []
    try:
        fixtures.provision(left, right, seed=graph["seed"], profile=graph["profile"], shard=graph["shard"],
                           after_access=tenants.extend)
    except fixtures.AccessMismatch as exc:
        ledger.require(exc.graph == graph and len(tenants) == 2 and
                       all(t.project_access() == exc.access[t.side] for t in tenants), "unstable access")
    # Personal namespace and user IDs belong to separate sequences.
    for tenant in tenants:
        owner = tenant.request("owner", "GET", "/namespaces/"+tenant.paths["owner"])
        tenant.ids["namespaces"] = {}
        tenant.assign("namespaces", "owner", owner)
    return {str(graph["shard"])+"."+t.side: t for t in tenants}


def account_check(tenant):
    admin = tenant.request("admin", "GET", "/user")
    ledger.require(fixtures.positive(admin.get("id")) and admin["id"] == tenant.origin.lease.admin_id
                   and admin["id"] not in tenant.ids["users"].values() and admin.get("is_admin") is True
                   and admin.get("username") == "operator", "swapped operator")
    admins = admin_local.pg(tenant.origin.env, "SELECT api_id FROM accounts WHERE instance_admin")
    ledger.require(admins == str(tenant.origin.lease.admin_id).encode(), "unexpected administrator")
    for role, name in tenant.graph["users"].items():
        user = tenant.request(role, "GET", "/user")
        ledger.require(fixtures.positive(user.get("id")) and user["id"] == tenant.ids["users"][role]
                       and user.get("username") == name and user.get("is_admin", False) is False, "swapped identity")


def inventory(tenant, family):
    """Join the complete owner-visible collection to the original per-installation aliases."""
    ids = tenant.ids[family]
    rows = tenant.request("owner", "GET", f"/{family}?per_page=100", shape=list)
    ledger.require(ids.keys() == tenant.graph[family].keys() and len(rows) == len(ids) == tenant.graph["counts"][family]
                   and all(isinstance(row, dict) and fixtures.positive(row.get("id")) for row in rows),
                   "unexpected checkpoint inventory")
    index = {row["id"]: row for row in rows}
    ledger.require(len(index) == len(ids) and index.keys() == set(ids.values()), "changed checkpoint identities")
    for alias, ident in ids.items():
        yield alias, index[ident], tenant.request("owner", "GET", f"/{family}/{ident}")


def repository(tenant, alias, detail, marker, history):
    """Bind project metadata to all owner-visible heads, including the two untouched stores."""
    seeded = alias in ("private", "personal")
    ledger.require(detail.get("empty_repo") is (not seeded) and detail.get("default_branch") == "main",
                   "wrong checkpoint repository state")
    root = f"/projects/{tenant.ids['projects'][alias]}/repository"
    tags = tenant.request("owner", "GET", root+"/tags?per_page=100", shape=list)
    ledger.require(tags == [], "unexpected checkpoint tags")
    expected = {}
    if seeded:
        expected = {name: tenant.commits[index] for name, index in tenant.graph["git"]["tips"].items()}
        if alias == "private" and marker is not None:
            expected = cycle.private_heads(expected, marker, history or {})
    heads = tenant.request("owner", "GET", root+"/branches?per_page=100", shape=list)
    ledger.require(len(heads) == len(expected) < 100, "unexpected checkpoint branches")
    for row in heads:
        ledger.require(isinstance(row, dict) and isinstance(row.get("name"), str)
                       and row["name"] in expected and row.get("default") is (row["name"] == "main")
                       and isinstance(row.get("commit"), dict) and row["commit"].get("id") == expected[row["name"]],
                       "wrong checkpoint branches")
        del expected[row["name"]]


def topology(tenant, *, marker=None, history=None):
    """Read the namespace and fork edges independently of the repository contents."""
    def check(row, expected, label):
        ledger.require(isinstance(row, dict) and all(key in row and ledger.encode(row[key]) == ledger.encode(value)
                       for key, value in expected.items()), label)

    groups = tenant.ids["groups"]
    owner = tenant.graph["users"]["owner"]
    namespaces = dict(owner=dict(id=tenant.ids["namespaces"]["owner"], name=owner, path=owner, full_path=owner,
                                 kind="user", parent_id=None))
    check(tenant.request("owner", "GET", "/namespaces/"+owner), namespaces["owner"], "changed owner namespace")
    for alias, listed, detail in inventory(tenant, "groups"):
        plan = tenant.graph["groups"][alias]
        namespace = dict(id=groups[alias], name=plan["path"], path=plan["path"], full_path=tenant.paths[alias],
                         kind="group", parent_id=groups[plan["parent"]] if plan["parent"] else None)
        for row in (listed, detail):
            check(row, dict(namespace, visibility=plan["visibility"]), "changed checkpoint group")
        namespaces[alias] = namespace

    def project(alias):
        return dict(id=tenant.ids["projects"][alias], name=alias, path=alias, path_with_namespace=tenant.paths[alias])

    for alias, listed, detail in inventory(tenant, "projects"):
        plan = tenant.graph["projects"][alias]
        views = [listed, detail]
        if "fork_of" in plan:
            parent = project(plan["fork_of"])
            check(detail.get("forked_from_project"), parent, "wrong checkpoint fork parent")
            ledger.require(detail.get("import_status") == "finished", "unfinished checkpoint fork")
            forks = tenant.request("owner", "GET", f"/projects/{parent['id']}/forks?per_page=100", shape=list)
            ledger.require(len(forks) == 1, "unexpected checkpoint forks")
            views.extend(forks)
        else:
            ledger.require(detail.get("forked_from_project") is None, "unexpected checkpoint fork parent")
        for row in views:
            check(row, dict(project(alias), visibility=plan["visibility"]), "changed checkpoint project")
            check(row.get("namespace"), namespaces[plan["namespace"]], "wrong checkpoint project namespace")
        if alias != "private":
            issues = f"/projects/{detail['id']}/issues?scope=all&state=all&per_page=1"
            ledger.require(tenant.request("owner", "GET", issues, shape=list) == [],
                           "unexpected checkpoint issue outside private project")
        repository(tenant, alias, detail, marker, history)


def check_project_views(tenant, roles, *, recheck_ids):
    """Admin and outsider never participate in the checkpoint grant changes."""
    for role in ("admin", "outsider"):
        for alias, plan in tenant.graph["projects"].items():
            ident = tenant.ids["projects"][alias]
            path = tenant.paths[alias]
            routes = {"path": quote(path, safe="")}
            if recheck_ids:
                routes["id"] = str(ident)
            for kind, key in routes.items():
                status, row = access_read(tenant, role, "/projects/"+key)
                if type(status) is not int or status != roles[role][alias]:
                    raise ProjectViewMismatch(f"{role} {alias} status changed by {kind}")
                if status == 200 and not (isinstance(row, dict) and fixtures.positive(row.get("id"))
                                          and row["id"] == ident and row.get("path_with_namespace") == path
                                          and row.get("visibility") == plan["visibility"]):
                    raise ProjectViewMismatch(f"{role} {alias} wrong project by {kind}")


def sample(tenant):
    account_check(tenant)
    topology(tenant)
    ledger.require(memberships(tenant) == expected_memberships(True, True), "wrong grants on sampled shard")
    reading = tenant.readback()
    roles = tenant.project_access()
    check_project_views(tenant, roles, recheck_ids=False)
    return dict(shard=tenant.graph["shard"], side=tenant.side, plan=fixtures.checksum(tenant.graph),
                system=repeat.database(tenant.origin), aliases=fixtures.checksum(tenant.ids),
                graph=repeat.summarize(tenant.graph, reading["issue_order"], reading["git"]),
                roles=roles)


def independent(tenants):
    for a, b in combinations(tenants.values(), 2):
        fixtures.validate_pair((a.origin, b.origin))
        ledger.require(set(a.tokens.values()).intersection(b.tokens.values()) == {""}, "shared credential")
    ledger.require(len({repeat.database(t.origin) for t in tenants.values()}) == 4, "shared cluster")


def compare(before, after, seed_value, profile):
    keys = {f"{index}.{side}" for index in (0, 1) for side in fixtures.SIDES}
    ledger.fields(before, keys)
    ledger.fields(after, keys)
    systems = set()
    differences = []
    for index in (0, 1):
        graph = fixtures.plan(seed_value, profile, index)
        access = {}
        for side in fixtures.SIDES:
            key = f"{index}.{side}"
            old, new = before[key], after[key]
            ledger.fields(old, ("system", "plan", "side", "shard", "aliases", "graph", "roles"))
            for value in (old["system"], new["system"], old["aliases"]):
                ledger.hexadecimal(value)
            ledger.require(old["plan"] == fixtures.checksum(graph) and old["side"] == side
                           and type(old["shard"]) is int and old["shard"] == index
                           and old["graph"] == repeat.expected(graph, old["graph"]["issue_order"]),
                           "wrong checkpoint witness")
            expected = dict(old, system=new["system"]) if key == TARGET else old
            ledger.require(ledger.encode(expected) == ledger.encode(new), "unexpected shard change")
            systems.add(old["system"])
            access[side] = old["roles"]
        ledger.require(before[f"{index}.reference"]["graph"] == before[f"{index}.candidate"]["graph"],
                       "unequal fixture")
        differences.extend(dict(row, shard=index) for row in fixtures.access_differences(graph, access))
    ledger.require(len(systems | {after[TARGET]["system"]}) == 5, "reused installation")
    return differences


def member_lists(tenant, resource):
    """Resolve both member lists against the original per-installation actor IDs."""
    users = tenant.ids["users"]
    aliases = {uid: role for role, uid in users.items()}
    ledger.require(len(aliases) == len(users) and users.keys() == tenant.graph["users"].keys(),
                   "ambiguous checkpoint actors")
    views = {}
    for key, path in (("direct", "/members"), ("effective", "/members/all")):
        rows = tenant.request("owner", "GET", resource + path, shape=list)
        levels = {}
        for row in rows:
            ledger.require(isinstance(row, dict) and fixtures.positive(row.get("id")) and row["id"] in aliases,
                           "unknown checkpoint member")
            role = aliases[row["id"]]
            ledger.require(role not in levels and row.get("username") == tenant.graph["users"][role]
                           and fixtures.positive(row.get("access_level")) and row.get("expires_at", False) is None,
                           "invalid checkpoint membership")
            levels[role] = row["access_level"]
        views[key] = levels
    return views


def memberships(tenant):
    """Check all grant sources before returning the phase-specific private project lists."""
    private = member_lists(tenant, tenant.project)
    owner = {"owner": fixtures.LEVELS["owner"]}
    for alias in ("root", "empty", "division", "team"):
        group = owner
        if alias == "team" and "developer" in private["effective"]:
            group = dict(owner, developer=fixtures.LEVELS["developer"])
        path = f"/groups/{tenant.ids['groups'][alias]}"
        ledger.require(member_lists(tenant, path) == dict(direct=group, effective=group),
                       "wrong group checkpoint grants")
    for alias in ("open", "company", "personal"):
        direct = owner if alias == "personal" else {}
        path = f"/projects/{tenant.ids['projects'][alias]}"
        ledger.require(member_lists(tenant, path) == dict(direct=direct, effective=owner),
                       "wrong project checkpoint grants")
    return private


def expected_memberships(reporter, developer):
    direct = {role: fixtures.LEVELS[role] for role in ("guest", "maintainer")}
    if reporter:
        direct["reporter"] = fixtures.LEVELS["reporter"]
    effective = dict(direct, owner=fixtures.LEVELS["owner"])
    if developer:
        effective["developer"] = fixtures.LEVELS["developer"]
    return dict(direct=direct, effective=effective)


def change(tenant, name):
    ledger.require(memberships(tenant) == expected_memberships(True, True), "wrong grants before marker write")
    # The source and restored tenants are shallow copies of the same checkpoint.
    index = len(tenant.graph["issues"])
    tenant.graph = dict(tenant.graph, issues=[*tenant.graph["issues"], name],
                        counts=dict(tenant.graph["counts"], issues=index+1))
    tenant.ids = dict(tenant.ids, issues=tenant.ids["issues"].copy())
    tenant.issue_records = tenant.issue_records.copy()
    tenant.window = fixtures.ProvisionWindow(lambda: datetime.now(timezone.utc))
    try:
        tenant.create_issue(index, {row[0] for row in tenant.issue_records.values()})
    finally:
        tenant.window = None
    path = tenant.project+"/repository/branches"
    tenant.request("owner", "POST", path, dict(branch=name, ref="main"), status=201)
    return tenant.issue_records[index][0]


def missing(tenant, iid):
    for role in ("owner", "reporter", "developer"):
        for path in (f"/issues/{iid}", "/repository/branches/"+BRANCH):
            code, _ = access_read(tenant, role, tenant.project + path)
            ledger.require(code == 404, "post-checkpoint object survived")


def grant_path(tenant, role):
    root = f"/groups/{tenant.ids['groups']['team']}" if role == "developer" else tenant.project
    return root + f"/members/{tenant.ids['users'][role]}"


def access_read(tenant, role, path):
    status, row = tenant._exchange(role, "GET", path)
    if status == 404:
        ledger.require(isinstance(row, dict) and row.keys() == {"message"}
                       and isinstance(row["message"], str) and row["message"].strip(),
                       "expected a hidden resource")
    return status, row


def role_access(tenant, role, iid, name):
    uid = tenant.ids["users"][role]
    result = {}
    for key, path in (("grant", grant_path(tenant, role)), ("effective", tenant.project+f"/members/all/{uid}")):
        code, member = access_read(tenant, "owner", path)
        level = None
        if code == 200:
            ledger.require(isinstance(member, dict) and fixtures.positive(member.get("id"))
                           and member["id"] == uid and member.get("username") == tenant.graph["users"][role]
                           and fixtures.positive(member.get("access_level")), "wrong grant identity")
            level = member["access_level"]
        result[key] = dict(status=code, level=level)
    issue_code, issue = access_read(tenant, role, tenant.project+f"/issues/{iid}")
    branch_code, branch = access_read(tenant, role, tenant.project+"/repository/branches/"+name)
    if issue_code == 200:
        ledger.require(isinstance(issue, dict) and fixtures.positive(issue.get("iid")) and issue["iid"] == iid
                       and issue.get("title") == name, "wrong issue on checkpoint branch")
    push = None
    if branch_code == 200:
        ledger.require(isinstance(branch, dict) and branch.get("name") == name and isinstance(branch.get("commit"), dict)
                       and branch["commit"].get("id") == tenant.commits[-1], "wrong branch on checkpoint")
        push = branch.get("can_push")
    return dict(result, issue=issue_code, branch=branch_code, can_push=push)


def observe(tenant, iid, name, *, baseline_roles, history=None):
    account_check(tenant)
    topology(tenant, marker=name, history=history)
    check_project_views(tenant, baseline_roles, recheck_ids=True)
    index = len(tenant.graph["issues"])-1
    ledger.require(tenant.graph["issues"][index] == name and tenant.issue_records[index][0] == iid,
                   "wrong marker issue")
    tenant.issue_readback()
    branch = tenant.request("owner", "GET", tenant.project+"/repository/branches/"+name)
    ledger.require(branch.get("name") == name and branch.get("commit", {}).get("id") == tenant.commits[-1],
                   "missing owner witness")
    other = RESTORED if name == BRANCH else BRANCH
    code, _ = access_read(tenant, "owner", tenant.project+"/repository/branches/"+other)
    ledger.require(code == 404, "branch crossed restore boundary")
    return dict(system=repeat.database(tenant.origin), marker=name, memberships=memberships(tenant),
                maintainer=role_access(tenant, "maintainer", iid, name),
                reporter=role_access(tenant, "reporter", iid, name),
                developer=role_access(tenant, "developer", iid, name))


def transitions(source, restored):
    def expected(role, active):
        code = 200 if active else 404
        level = fixtures.LEVELS[role] if active else None
        return dict(grant=dict(status=code, level=level), effective=dict(status=code, level=level),
                    issue=code, branch=code, can_push=role in ("developer", "maintainer") if active else None)

    def phase(copy, direct, inherited):
        return dict(system=restored if copy else source, marker=RESTORED if copy else BRANCH,
                    memberships=expected_memberships(direct, inherited), maintainer=expected("maintainer", True),
                    reporter=expected("reporter", direct), developer=expected("developer", inherited))

    return dict(written=phase(False, True, True), direct_removed=phase(False, False, True),
                both_removed=phase(False, False, False), restored=phase(True, True, True),
                restored_restart=phase(True, True, True), source_restart=phase(False, False, False))


def exercise(binary, seed_value, profile, binary_sha256, *, git_cycle=False):
    observations = {}
    restored_system = None
    measurements = {} if git_cycle else None
    histories = {BRANCH: {}, RESTORED: {}}

    def record(phase, tenant, iid, marker):
        observations[phase] = observe(tenant, iid, marker, baseline_roles=before[TARGET]["roles"],
                                      history=histories[marker])
        expected = transitions(before[TARGET]["system"], restored_system)[phase]
        ledger.require(ledger.encode(observations[phase]) == ledger.encode(expected),
                       "unexpected checkpoint access before Git cycle")
        if measurements is not None:
            measurements[phase] = cycle.probe(tenant, phase, marker, histories[marker])

    graphs = [fixtures.plan(seed_value, profile, i) for i in (0, 1)]
    with (local.installation(binary) as sibling_left, local.installation(binary) as sibling_right,
          local.installation(binary) as reference, local.cluster() as (root, env),
          tempfile.TemporaryDirectory(prefix="f04-check-") as directory):
        archive = Path(directory)
        admin = local.operator(env, binary)
        tenants = seed(sibling_left, sibling_right, graphs[1])
        with local.application(root, env, binary, admin) as source:
            tenants.update(seed(reference, source, graphs[0]))
            independent(tenants)
            before = {k: sample(t) for k, t in tenants.items()}
        original = tenants[TARGET]
        receipt = save(root, env, archive, source, before[TARGET])
        with local.application(root, env, binary, admin) as changing:
            changed = copy(original)
            changed.origin = changing
            ledger.require(storage(root, env) == receipt["volume"], "switched source before mutation")
            ledger.require(sample(changed) == before[TARGET], "wrong source before mutation")
            iid = change(changed, BRANCH)
            record("written", changed, iid, BRANCH)
            for role, phase in (("reporter", "direct_removed"), ("developer", "both_removed")):
                changed.request("owner", "DELETE", grant_path(changed, role), status=204, shape=None)
                record(phase, changed, iid, BRANCH)
            ledger.require(all(sample(t) == before[k] for k, t in tenants.items() if k != TARGET),
                           "mutation escaped its shard")
        ledger.require(check_origin(changing, root, env, before[TARGET]["system"]) == receipt["volume"],
                       "switched source after mutation")
        ledger.require(tree(root/"repos") != receipt["layers"]["repositories"], "Git mutation absent")
        with offline_source(root, env, receipt["volume"]) as isolation, local.cluster() as (fresh, destination):
            restored_system = load(fresh, destination, archive, receipt, before[TARGET],
                                   {r["system"] for r in before.values()})
            restored_storage = storage(fresh, destination)
            with local.application(fresh, destination, binary, admin) as restored:
                tenants[TARGET] = copy(original)
                tenants[TARGET].origin = restored
                independent(tenants)
                missing(tenants[TARGET], iid)
                after = {k: sample(t) for k, t in tenants.items()}
                ledger.require(after[TARGET]["system"] == restored_system, "wrong restored database")
                compare(before, after, seed_value, profile)
                restored_iid = change(tenants[TARGET], RESTORED)
                record("restored", tenants[TARGET], restored_iid, RESTORED)
            with local.application(fresh, destination, binary, admin) as restarted:
                tenants[TARGET].origin = restarted
                independent(tenants)
                record("restored_restart", tenants[TARGET], restored_iid, RESTORED)
            ledger.require(check_origin(restarted, fresh, destination, restored_system) == restored_storage,
                           "restored volume changed")
        ledger.require(storage(root, env) == receipt["volume"], "source replaced during recovery")
        with local.application(root, env, binary, admin) as prior:
            changed.origin = prior
            record("source_restart", changed, iid, BRANCH)
            ledger.require(all(sample(t) == before[k] for k, t in tenants.items() if k != TARGET),
                           "restore write escaped its shard")
        ledger.require(layers(archive) == receipt["layers"], "checkpoint modified during verification")
    return report(seed_value, profile, binary_sha256, fixtures.checksum(receipt), before, after, observations,
                  isolation=isolation, git_cycle=measurements)


def report(seed_value, profile, binary_sha256, checkpoint, before, after, observations, *, isolation, git_cycle=None):
    ledger.hexadecimal(checkpoint)
    ledger.hexadecimal(binary_sha256)
    differences = compare(before, after, seed_value, profile)
    offline = dict(system=before[TARGET]["system"], clients=0, login="denied", repositories="parked")
    ledger.require(ledger.encode(isolation) == ledger.encode(dict(before_restore=offline, after_restart=offline)),
                   "source isolation unverified")
    expected = transitions(before[TARGET]["system"], after[TARGET]["system"])
    ledger.require(ledger.encode(observations) == ledger.encode(expected), "unexpected checkpoint access transition")
    extra = {}
    if git_cycle is not None:
        planned = cycle.expected(fixtures.plan(seed_value, profile, 0), expected)
        ledger.require(ledger.encode(git_cycle) == ledger.encode(planned), "unexpected checkpoint Git transition")
        extra["git_cycle"] = git_cycle
    return dict(engine="gitcrab", seed=seed_value, profile=profile, checkpoint=checkpoint,
                format_version=7 if extra else 6, binary_sha256=binary_sha256, transitions=observations,
                source_isolation=isolation,
                before=before, after=after, differences=differences, paired=False, behavioral_passes=0,
                outcome="difference" if differences else "local_match", **extra)


def replay(raw, seed_value, profile, binary_sha256, *, git_cycle=False):
    if raw.get("format_version") in (2, 3, 4, 5):
        raise HistoricalReport("collect a new report to verify source isolation")
    ledger.require(not git_cycle or isinstance(raw.get("git_cycle"), dict), "missing checkpoint Git cycle")
    result = report(seed_value, profile, binary_sha256, raw["checkpoint"], raw["before"], raw["after"],
                    raw["transitions"], isolation=raw.get("source_isolation"),
                    git_cycle=raw["git_cycle"] if git_cycle else None)
    ledger.require(ledger.encode(result) == ledger.encode(raw), "changed restore decision")
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--binary", type=Path)
    mode.add_argument("--verify", type=Path)
    cli.add_argument("--git-cycle", action="store_true", help="require Git reads and writes across recovery")
    cli.add_argument("--sha256")
    cli.add_argument("--binary-sha256", required=True)
    cli.add_argument("--profile", choices=tuple(fixtures.PROFILES), required=True)
    cli.add_argument("--seed", type=int, required=True)
    args = cli.parse_args()
    if bool(args.verify) != (args.sha256 is not None):
        cli.error("supply --sha256 only with --verify")
    if args.binary and any(os.environ.get(k) for k in ("DATABASE_URL", "BASE_URL", "FORGE_REPOS")):
        cli.error("use an isolated environment")
    signal.signal(signal.SIGTERM, admin_local.interrupt)
    try:
        if args.verify:
            raw = ledger.read_file(args.verify.parent, args.verify.name)
            ledger.require(ledger.digest(raw) == args.sha256, "wrong report checksum")
            result = replay(ledger.decode(raw), args.seed, args.profile, args.binary_sha256, git_cycle=args.git_cycle)
            print("F04", result["outcome"], "access differences", len(result["differences"]))
        else:
            binary = args.binary.resolve(strict=True)
            with binary.open("rb") as stream:
                ledger.require(file_digest(stream, "sha256").hexdigest() == args.binary_sha256, "different binary")
            result = exercise(binary, args.seed, args.profile, args.binary_sha256, git_cycle=args.git_cycle)
            sys.stdout.buffer.write(ledger.encode(result))
        return int(bool(result["differences"]))
    except HistoricalReport as exc:
        print("F04 historical report,", exc, file=sys.stderr)
        return 2
    except ProjectViewMismatch as exc:
        print("F04 restore blocked", exc, file=sys.stderr)
        return 2
    except (Exception, KeyboardInterrupt) as exc:
        print("F04 restore blocked", type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
