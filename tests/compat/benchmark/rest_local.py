"""Single GitCrab diagnostic for T02. Requires a fresh PostgreSQL 17 cluster."""

import argparse
from contextlib import chdir
from dataclasses import dataclass
from functools import partial
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import ledger
import oracle
import rest
import rest_trigger_jobs as triggers
import rest_badges as badges
import rest_labels as labels
import rest_milestones as milestones
import rest_boards as boards
import rest_group_members as group_members
import rest_transfer_locations as locations
import rest_hierarchy as hierarchy
import rest_integrations as integrations
import rest_variables as variables
import rest_snippet_notes as conversations
import rest_templates as templates
import rest_work_items as items
import rest_deployment_windows as delivery
import rest_merge_actions as actions
import rest_merge_cancellations as cancellations
import rest_commit_actions as writes
import rest_nuget as nuget
import rest_nuget_groups as group_feed
import rest_terraform as modules
import rest_pypi as pypi
import rest_pypi_groups as group_pypi
import rest_helm as helm
import rest_composer as composer
import rest_conan as conan
import rest_archive as archive
import rest_artifacts as artifacts
import rest_pipeline_reports as reports
import rest_resource_groups as queues
import rest_job_transitions as attempts
import rest_artifact_cleanup as cleanup
import rest_maven as maven
import rest_maven_scopes as maven_scopes
import rest_npm as npm
import rest_approvals as approvals
import rest_protections as protections
import rest_drafts as drafts
import rest_group_issues as indexes
import rest_subscriptions as subscriptions
import rest_discussions as threads
import rest_issuable_awards as reactions
import rest_issuable_time as times
import rest_feature_audiences as audiences
import rest_registry_rules as rules
import rest_integration_validation as validation
import rest_snippets as snippets
import rest_schedules as schedules
import rest_branches as adapter
import rest_client as client
import rest_file_head as files
import rest_requests as plan
import rest_signatures as refs
import rest_statuses as statuses
import rest_tags as tags
import rest_uploads as uploads

TESTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(TESTS / "compat/db_swap"))
import git_ops
import smoke

OWNER = "swap-lab"
NAMES = {"owner": OWNER, "reporter": "reporter", "outsider": "outsider", "maintainer": "labmaint"}
KNOWN_ERRORS = [plan.DENIED, {"message": "404 Branch Not Found"}, {"message": "404 Commit Not Found"},
                {"message": "The branch refname is invalid"}, *({"error": message} for _, message in plan.INVALID.values()),
                {"message": "Not found"}, {"message": "Invalid per_page"},
                {"message": "page must be positive; per_page must be between 1 and 100"}]


@dataclass(frozen=True)
class Local:
    base: str
    child: subprocess.Popen

    @property
    def lease(self):
        return self

    def verify(self):
        return self if self.child.poll() is None else None


def require(value):
    if not value:
        raise ValueError("fixture precondition")


def api(origin, token, target, payload=None):
    data = client.exchange(origin, token, "/api/v4" + target, payload)
    require(data["status"] == (201 if payload else 200))
    return data["body"]


def check_actors(origin, credentials):
    client.validate_tokens({k: credentials[k] for k in plan.ROLES})
    ids = {}
    for role, name in NAMES.items():
        user = api(origin, credentials[role], "/user")
        require(user["username"] == name and user.get("is_admin", False) is False
                and type(user["id"]) is int and user["id"] > 0 and user["id"] not in ids.values())
        ids[role] = user["id"]
    return ids


def remote(origin, token, root, *args):
    client.endpoint(origin)
    env = git_ops._environment(root) | git_ops._auth(OWNER, token)
    result = git_ops._git(root, env, *args)
    require(result.returncode == 0)
    return result.stdout.decode("ascii")


def seed(origin, credentials, root, *, file_head=False):
    ids = check_actors(origin, credentials)
    owner = credentials["owner"]
    project = api(origin, owner, "/projects",
                  dict(name="sample", path="sample", visibility="private", default_branch="main",
                       auto_devops_enabled=False, builds_access_level="disabled", initialize_with_readme=False))
    pid = project["id"]
    require(type(pid) is int and pid > 0 and project["visibility"] == "private"
            and project["path_with_namespace"] == plan.PROJECT.lstrip("/"))
    api(origin, owner, f"/projects/{pid}/members", dict(user_id=ids["reporter"], access_level=20))
    api(origin, owner, f"/projects/{pid}/members", dict(user_id=ids["maintainer"], access_level=40))
    env = git_ops._environment(root)
    git_ops._local(root, env, "init", "--initial-branch=main")
    if file_head:
        path = root / files.PATH
        path.parent.mkdir()
        path.write_bytes(files.CONTENT)
        git_ops._local(root, env, "add", "--", files.PATH)
        git_ops._local(root, env, "commit", "-m", "T02 nested file [skip ci]")
        listing = git_ops._local(root, env, "ls-tree", "-r", "HEAD")
        require(listing == f"100644 blob {files.BLOB}\t{files.PATH}\n".encode())
    else:
        git_ops._local(root, env, "commit", "--allow-empty", "-m", "T02 branch fixture [skip ci]")
    git_ops._local(root, env, "branch", "zulu")
    commit = git_ops._local(root, env, "rev-parse", "HEAD").decode("ascii").strip()
    ledger.hexadecimal(commit, 40)
    remote(origin, owner, root, "push", "--atomic", origin.base + plan.PROJECT + ".git", "main", "zulu")
    return ids, pid, commit


def check_fixture(origin, credentials, root, fixture, *, tag_pages=False):
    ids, pid, commit = fixture
    require(check_actors(origin, credentials) == ids)
    owner = credentials["owner"]
    info = api(origin, owner, f"/projects/{pid}")
    require(info["visibility"] == "private" and info["default_branch"] == "main"
            and info["path_with_namespace"] == plan.PROJECT.lstrip("/") and info["id"] == pid)
    members = api(origin, owner, f"/projects/{pid}/members/all")
    levels = {m["id"]: m["access_level"] for m in members}
    require(levels.get(ids["reporter"]) == 20 and levels.get(ids["maintainer"]) == 40
            and ids["outsider"] not in levels)
    heads = remote(origin, owner, root, "ls-remote", "--refs", "--heads", origin.base + plan.PROJECT + ".git")
    require(sorted(heads.splitlines()) == [commit + "\trefs/heads/" + name for name in ("main", "zulu")])
    if tag_pages:
        tag_refs = remote(origin, owner, root, "ls-remote", "--refs", "--tags", origin.base + plan.PROJECT + ".git")
        tags.check_refs(tag_refs, commit)


def inspect(response, step, base, target, case_id):
    """Check individual assertions without manufacturing a CE side or a side-effect trace."""
    route, _ = plan.CASES[case_id]
    raw = dict(response, request=target, method=route.split()[0])
    event = {"side": "candidate", "state": "observed", "case_id": case_id}
    _, data = adapter.project((event, raw), {"candidate": base})
    differences = []
    headers = data["headers"]
    data["headers"] = {name.lower(): value for name, value in headers.items()}
    if len(headers) != len(data["headers"]):
        differences.append("/headers")
    if data["status"] != step["status"]:
        differences.append("/status")
    projection = oracle.Projection(base, "candidate")
    for path, rule in step["fields"].items():
        try:
            projection.field(oracle.locate(data, path)[2], rule, path)
        except oracle.Failure:
            differences.append(path)
    row = {"step": step["id"], "status": data["status"], "differences": differences,
           "schema_valid": data["schema_valid"] if "/schema_valid" in step["fields"] else None}
    if data["status"] >= 400:
        row["observed_error"] = next((error for error in KNOWN_ERRORS if data["body"] == error), "other")
    return row


def requests(commit, pid):
    for case in plan.profile():
        name = case["case_id"]
        route, role = plan.CASES[name]
        targets = plan.targets(role, route)
        for step in adapter.policy(case, commit)["steps"]:
            target = targets[step["id"]]
            if "/body/project_id" in step["fields"]:
                step["fields"]["/body/project_id"] = {"op": "expect", "value": pid}
            yield name, role, target, step, "path"
            if route != plan.ROUTE:
                continue
            # CE's explicit error examples use a numeric ID, a Maintainer and an anonymous visitor.
            if step["id"] == "malformed":
                extra_role = "maintainer"
                yield name, extra_role, target, step, "path"
            elif role == "anonymous":
                extra_role = role
            else:
                continue
            numeric = target.replace("swap-lab%2Fsample", str(pid))
            fields = dict(step["fields"])
            fields["/request"] = {"op": "expect", "value": numeric}
            yield name, extra_role, numeric, dict(step, fields=fields), "id"


def request_plan_sha256():
    """Bind the ordered target and assertion plan independently of fixture IDs."""
    return ledger.digest(ledger.encode(list(requests("1" * 40, 1))))


def read(origin, credentials, commit, pid):
    rows, responses = [], []
    for name, role, target, step, addressing in requests(commit, pid):
        route, _ = plan.CASES[name]
        response = client.exchange(origin, credentials[role], target, head=route == plan.HEAD)
        rows.append(dict(role=role, route=addressing, id=route, **inspect(response, step, origin.base, target, name)))
        responses.append(response)
    return rows, responses


def group_reader(origin, credentials, users):
    """Use two private groups with the same grants to isolate upload ownership."""
    owner = credentials["owner"]
    groups = {}
    for name in ("t02-files", "t02-empty"):
        row = api(origin, owner, "/groups", dict(name=name, path=name, visibility="private"))
        gid = row["id"]
        require(type(gid) is int and gid > 0 and gid not in groups)
        groups[gid] = name
        for role, level in (("maintainer", 40), ("reporter", 20)):
            api(origin, owner, f"/groups/{gid}/members", dict(user_id=users[role], access_level=level))

    def verify_groups(app):
        for gid, name in groups.items():
            row = api(app, owner, f"/groups/{gid}")
            require(row["id"] == gid and row["full_path"] == name and row["visibility"] == "private")
            members = api(app, owner, f"/groups/{gid}/members/all")
            levels = {item["id"]: item["access_level"] for item in members}
            require(len(members) == len(levels) and levels == {
                users["reporter"]: 20, users["maintainer"]: 40, users["owner"]: 50})

    handles = {}

    def read_groups(app, tokens, commit, pid):
        verify_groups(app)
        result = uploads.read(app, tokens, commit, pid, actor=users["reporter"], files=handles, groups=tuple(groups))
        verify_groups(app)
        return result

    return read_groups


def repository_refs(origin, token, source, timeout, *, path):
    client.endpoint(origin)
    env = git_ops._environment(source) | git_ops._auth(OWNER, token)
    result = subprocess.run(
        ["git", "-c", "http.followRedirects=false", "ls-remote", "--refs", "--heads", "--tags",
         git_ops._remote(origin.base, path)],
        cwd=source, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    require(result.returncode == 0)
    return result.stdout.decode("ascii")


def resource_reader(origin, credentials, users, contract, *, template_catalog=None, source=None, registry_schemas=None):
    owner = credentials["owner"]
    group = api(origin, owner, "/groups", dict(name=contract.GROUP, path=contract.GROUP, visibility="private"))
    gid = group["id"]
    levels = {users["owner"]: 50, users["reporter"]: 20}
    api(origin, owner, f"/groups/{gid}/members", dict(user_id=users["reporter"], access_level=20))
    if contract in (audiences, delivery, protections, writes, nuget, group_feed, modules, pypi, group_pypi, helm, composer, conan, maven, maven_scopes, archive, artifacts, reports, queues, attempts, cleanup, npm, subscriptions, approvals, drafts, indexes, actions, cancellations):
        api(origin, owner, f"/groups/{gid}/members", dict(user_id=users["maintainer"], access_level=40))
        levels[users["maintainer"]] = 40
    if contract in (npm, nuget, group_feed, modules, pypi, group_pypi, helm, composer, conan, maven, maven_scopes, archive, artifacts, reports, queues, attempts, cleanup):
        developer = api(origin, credentials["developer"], "/user")
        require(developer["username"] == npm.DEVELOPER and developer.get("is_admin", False) is False
                and type(developer["id"]) is int and developer["id"] > 0 and developer["id"] not in users.values())
        api(origin, owner, f"/groups/{gid}/members", dict(user_id=developer["id"], access_level=30))
        levels[developer["id"]] = 30
    if contract is audiences:
        # Advance global list IDs in another project before exercising project-local IIDs.
        other = api(origin, owner, "/projects", dict(name="separate", path="separate", namespace_id=gid,
                    visibility="private", auto_devops_enabled=False))
        api(origin, owner, f"/projects/{other['id']}/feature_flags_user_lists", dict(name="Separate", user_xids="x"))
    if contract in (labels, milestones, boards, templates, times, delivery, indexes, archive, artifacts, reports, queues, attempts, cleanup):
        guest = api(origin, credentials["guest"], "/user")
        require(guest["username"] == contract.GUEST and not guest.get("is_admin") and type(guest["id"]) is int
                and guest["id"] > 0 and guest["id"] not in users.values())
        api(origin, owner, f"/groups/{gid}/members", dict(user_id=guest["id"], access_level=10))
        levels[guest["id"]] = 10
    options = dict(builds_access_level="disabled", default_branch="main") if contract is milestones else {}
    if contract in (reports, queues, attempts, cleanup):
        options = dict(default_branch="main", public_jobs=True, builds_access_level="enabled")
    if contract in (schedules, delivery, artifacts):
        options = dict(default_branch="main")
    if contract in (times, protections, writes, nuget, group_feed, modules, pypi, group_pypi, helm, composer, conan, maven, maven_scopes, archive, npm):
        options = dict(default_branch="main", builds_access_level="disabled")
    project = api(origin, owner, "/projects", dict(name="sample", path="sample", namespace_id=gid,
                  visibility="private", initialize_with_readme=contract in (milestones, schedules, times, delivery), auto_devops_enabled=False, **options))
    ids = dict(group=gid, project=project["id"])
    if contract is indexes:
        ids["guest"] = guest["id"]
    if contract in (delivery, subscriptions, approvals, drafts, indexes, actions, cancellations):
        ids["maintainer"] = users["maintainer"]
    if contract in (reactions, threads, subscriptions, approvals, drafts, cancellations):
        reactions.seed(api, origin, owner, ids)
    if contract in (subscriptions, drafts):
        contract.seed(api, origin, owner, ids)
    if contract is times:
        ids.update(times.seed(api, origin, owner, ids["project"]))
    if contract in (snippets, conversations, reactions, threads, subscriptions, approvals, drafts, indexes, actions, cancellations):
        ids.update({role: users[role] for role in snippets.USERS})
    if contract is attempts:
        ids.update(maintainer=users["maintainer"], developer=developer["id"])
    if contract in (schedules, reports, queues, attempts, cleanup):
        ids["owner"] = users["owner"]
    require(all(type(value) is int and value > 0 for value in ids.values()))
    handles = dict(catalog=template_catalog) if contract is templates else {}
    if contract in (nuget, group_feed, modules, composer):
        handles["schemas"] = registry_schemas
    if contract in (protections, approvals):
        contract.seed(api, origin, owner, ids, handles)
    if contract is indexes:
        indexes.seed(api, origin, credentials, ids, handles)
    if contract is actions:
        actions.seed(api, origin, owner, ids, handles, source, git_ops)
    if contract in (artifacts, reports, queues, attempts, cleanup):
        contract.fixture.seed(api, origin, owner, ids["project"], handles, source, git_ops, remote)
    if contract in (writes, composer, archive):
        contract.seed(origin, owner, handles, source, git_ops, remote)

    def check(app):
        if contract in (variables, indexes):
            actor = api(app, credentials["admin"], "/user")
            require(actor["username"] == contract.OPERATOR and actor["is_admin"] is True
                    and type(actor["id"]) is int and actor["id"] > 0 and actor["id"] not in users.values())
        g = api(app, owner, f"/groups/{gid}")
        p = api(app, owner, f"/projects/{ids['project']}")
        require(g["id"] == gid and p["id"] == ids["project"] and p["namespace"]["id"] == gid
                and g["full_path"] == contract.GROUP and p["path_with_namespace"] == contract.PATH
                and g["visibility"] == p["visibility"] == "private")
        if contract in (reports, queues, attempts, cleanup):
            require(p["public_jobs"] is True and p["builds_access_level"] == "enabled" and p["default_branch"] == "main")
        if contract is composer:
            require(p["ssh_url_to_repo"] == composer.SSH)
        members = api(app, owner, f"/groups/{gid}/members/all")
        require(len(members) == len(levels) and {m["id"]: m["access_level"] for m in members} == levels)
        if contract in (npm, nuget, group_feed, modules, pypi, group_pypi, helm, composer, conan, maven, maven_scopes, archive, artifacts, reports, queues, attempts, cleanup):
            actor = api(app, credentials["developer"], "/user")
            require(actor["username"] == npm.DEVELOPER and actor.get("is_admin", False) is False
                    and actor["id"] == developer["id"] and levels[actor["id"]] == 30)
        if contract in (labels, milestones, boards, templates, times, delivery, indexes, archive, artifacts, reports, queues, attempts, cleanup):
            actor = api(app, credentials["guest"], "/user")
            require(actor["username"] == contract.GUEST and not actor.get("is_admin") and levels[actor["id"]] == 10)

    def read_resources(app, tokens, commit, pid):
        check(app)
        kwargs = dict(ids=ids, handles=handles)
        if contract in (protections, approvals, actions, writes, composer, archive, artifacts, reports, queues, attempts, cleanup):
            kwargs.update(read_refs=partial(repository_refs, app, owner, source, path=contract.PATH))
        result = contract.read(app, tokens, commit, pid, **kwargs)
        check(app)
        return result

    return read_resources


def diagnostic(output, binary, *, tag_pages=False, unsigned=False, file_head=False,
               commit_statuses=False, markdown_uploads=False, group_uploads=False, trigger_scope=False, badge_scope=False, label_scope=False,
               milestone_scope=False, board_scope=False, schedule_scope=False, integration_scope=False,
               hierarchy_scope=False, member_scope=False, location_scope=False,
               variable_scope=False, snippet_scope=False, note_scope=False, template_catalog=None, work_scope=False, validation_scope=False,
               rule_scope=False, audience_scope=False, time_scope=False, delivery_scope=False, award_scope=False, thread_scope=False, protection_scope=False, subscription_scope=False, nuget_scope=False, nuget_group_scope=False, terraform_scope=False, pypi_scope=False, pypi_group_scope=False, helm_scope=False, composer_scope=False, conan_scope=False, maven_scope=False, maven_secondary=False, archive_scope=False, artifact_scope=False, report_scope=False, queue_scope=False, attempt_scope=False, cleanup_scope=False, registry_schemas=None, npm_scope=False, approval_scope=False, write_scope=False, action_scope=False, cancellation_scope=False, draft_scope=False, index_scope=False):
    require(sum((tag_pages, unsigned, file_head, commit_statuses, markdown_uploads, group_uploads, badge_scope,
                 trigger_scope,
                 label_scope, milestone_scope, board_scope, schedule_scope, integration_scope, variable_scope, snippet_scope,
                 hierarchy_scope, member_scope, location_scope,
                 note_scope, template_catalog is not None, work_scope, validation_scope, rule_scope, audience_scope, time_scope, delivery_scope, award_scope, thread_scope, protection_scope, subscription_scope, nuget_scope, nuget_group_scope, terraform_scope, pypi_scope, pypi_group_scope, helm_scope, composer_scope, conan_scope, maven_scope, maven_secondary, archive_scope, artifact_scope, report_scope, queue_scope, attempt_scope, cleanup_scope, npm_scope, approval_scope, write_scope, action_scope, cancellation_scope, draft_scope, index_scope)) <= 1)
    reader = files.read if file_head else refs.read if unsigned else tags.read if tag_pages else read
    tag_pages = tag_pages or unsigned
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    require(pg.startswith("17."))
    output.update(postgres=pg, stage="postgres")
    with tempfile.TemporaryDirectory(prefix="t02-") as work, chdir(work):
        root = Path(work)
        source = root / "git"
        source.mkdir(mode=0o700)
        env.update(HOME=work, TMPDIR=work, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        if rule_scope:
            # Only management routes are used. No external registry or real credentials.
            key, cert = root/"issuer.key", root/"issuer.crt"
            smoke.run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-noenc",
                      "-keyout", key, "-out", cert, "-subj", "/CN=t02-rules", "-days", "1", env=env)
            env.update(FORGE_REGISTRY_KEY_FILE=str(key), FORGE_REGISTRY_CERT_FILE=str(cert),
                       FORGE_REGISTRY_ISSUER="t02-rules")
        if board_scope or hierarchy_scope or snippet_scope or composer_scope:
            # Keep advertised clone URLs stable. The actual loopback SSH listener still uses port 0.
            env["FORGE_SSH_PUBLIC_PORT"] = (composer.PUBLIC_SSH if composer_scope else
                                            snippets.PUBLIC_SSH if snippet_scope else boards.PUBLIC_SSH)
        with smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            output["stage"] = "accounts"
            credentials = {role: smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                           for role, name in NAMES.items()}
            if npm_scope or nuget_scope or nuget_group_scope or terraform_scope or pypi_scope or pypi_group_scope or helm_scope or composer_scope or conan_scope or maven_scope or maven_secondary or archive_scope or artifact_scope or report_scope or queue_scope or attempt_scope or cleanup_scope:
                token = smoke.run(binary, "create-user", npm.DEVELOPER, env=env).stdout.decode().strip()
                require(token and token not in credentials.values())
                credentials["developer"] = token
            if trigger_scope:
                for role, name in triggers.fixture.USERS.items():
                    token = smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                    require(token and token not in credentials.values())
                    credentials[role] = token
            if variable_scope or index_scope:
                token = smoke.run(binary, "create-user", variables.OPERATOR, env=env).stdout.decode().strip()
                require(token and token not in credentials.values())
                smoke.run(binary, "grant-instance-admin", variables.OPERATOR, env=env)
                credentials["admin"] = token
            choices = ((delivery_scope, delivery), (time_scope, times), (audience_scope, audiences), (rule_scope, rules), (validation_scope, validation), (work_scope, items), (template_catalog is not None, templates),
                       (note_scope, conversations), (snippet_scope, snippets), (variable_scope, variables), (integration_scope, integrations),
                       (schedule_scope, schedules), (award_scope, reactions), (thread_scope, threads), (subscription_scope, subscriptions), (nuget_scope, nuget), (nuget_group_scope, group_feed), (terraform_scope, modules), (pypi_scope, pypi), (pypi_group_scope, group_pypi), (helm_scope, helm), (composer_scope, composer), (conan_scope, conan), (maven_scope, maven), (maven_secondary, maven_scopes), (archive_scope, archive), (artifact_scope, artifacts), (report_scope, reports), (queue_scope, queues), (attempt_scope, attempts), (cleanup_scope, cleanup), (npm_scope, npm), (approval_scope, approvals), (write_scope, writes), (action_scope, actions), (cancellation_scope, cancellations), (draft_scope, drafts), (index_scope, indexes), (protection_scope, protections),
                       (board_scope, boards), (milestone_scope, milestones), (label_scope, labels), (badge_scope, badges))
            resource = next((module for selected, module in choices if selected), None)
            if resource in (labels, milestones, boards, templates, times, delivery, indexes, archive, artifacts, reports, queues, attempts, cleanup):
                token = smoke.run(binary, "create-user", resource.GUEST, env=env).stdout.decode().strip()
                require(token and token not in credentials.values())
                credentials["guest"] = token
            if hierarchy_scope or location_scope:
                token = smoke.run(binary, "create-user", hierarchy.fixture.DEVELOPER, env=env).stdout.decode().strip()
                require(token and token not in credentials.values())
                credentials["developer"] = token
            credentials["anonymous"] = ""
            output["stage"] = "first_start"
            with smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                origin = Local(base, child)
                port = client.endpoint(origin)
                output["stage"] = "seed"
                fixture = seed(origin, credentials, source, file_head=file_head)
                if resource is not None:
                    reader = resource_reader(origin, credentials, fixture[0], resource, template_catalog=template_catalog, source=source, registry_schemas=registry_schemas)
                if trigger_scope:
                    handles = triggers.fixture.seed(api, origin, credentials, fixture[0], source, git_ops, remote)
                    reader = partial(triggers.read, api=api, users=fixture[0], handles=handles,
                                     repository_refs=partial(repository_refs, source=source))
                if group_uploads:
                    reader = group_reader(origin, credentials, fixture[0])
                if markdown_uploads:
                    reader = partial(uploads.read, actor=fixture[0]["reporter"], files={})
                if location_scope:
                    ids, actors = locations.seed(api, origin, credentials, fixture[0])
                    reader = partial(locations.read, api=api, ids=ids, actors=actors)
                if member_scope:
                    handles = group_members.seed(api, origin, credentials, fixture[0])
                    reader = partial(group_members.read, api=api, actors=fixture[0], handles=handles)
                if hierarchy_scope:
                    ids, actors = hierarchy.fixture.seed(api, origin, credentials, fixture[0])
                    reader = partial(hierarchy.read, api=api, ids=ids, actors=actors)
                if commit_statuses:
                    seeded = statuses.seed(origin, credentials["owner"], fixture[2], fixture[1], fixture[0]["owner"])
                    reader = partial(statuses.read, seeded=seeded)
                if unsigned:
                    raw = git_ops._local(source, git_ops._environment(source), "cat-file", "commit", fixture[2])
                    require(not any(line.startswith(b"gpgsig") for line in raw.split(b"\n\n", 1)[0].splitlines()))
                if tag_pages:
                    remote(origin, credentials["owner"], source, "push", "--atomic", origin.base + plan.PROJECT + ".git",
                           *(fixture[2] + ":refs/tags/" + name for name in tags.TAGS))
                output.update(stage="initial_read", commit=fixture[2])
                check_fixture(origin, credentials, source, fixture, tag_pages=tag_pages)
                output["initial"], before = reader(origin, credentials, fixture[2], fixture[1])
                check_fixture(origin, credentials, source, fixture, tag_pages=tag_pages)
            require(child.poll() is not None)
            output["stage"] = "restart"
            with smoke.application(root, env, with_process=True, binary=binary, port=port) as (base, restarted):
                require(restarted.pid != child.pid and base == origin.base)
                other = Local(base, restarted)
                output["stage"] = "restart_read"
                check_fixture(other, credentials, source, fixture, tag_pages=tag_pages)
                output["reloaded"], after = reader(other, credentials, fixture[2], fixture[1])
                check_fixture(other, credentials, source, fixture, tag_pages=tag_pages)
                output["unchanged"] = ledger.encode(before) == ledger.encode(after)
    failed = any(row["differences"] for row in output["initial"] + output["reloaded"])
    output.update(stage="finished", outcome="difference" if failed or not output["unchanged"] else "local_match")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("binary", "ce-source", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--binary-sha256", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--deployment-windows", action="store_true", help="check deployments and freeze periods")
    mode.add_argument("--merge-actions", action="store_true", help="check merge previews, raw diffs, rebases and detached pipelines")
    mode.add_argument("--merge-cancellations", action="store_true", help="probe inactive auto-merge cancellation only")
    mode.add_argument("--commit-actions", action="store_true", help="check private repository mutations against Git objects")
    mode.add_argument("--nuget-groups", action="store_true", help="probe populated group feeds without bindings")
    mode.add_argument("--nuget", action="store_true", help="check NuGet project publication, metadata and archives")
    mode.add_argument("--terraform", action="store_true", help="check project and namespace Terraform modules")
    mode.add_argument("--pypi", action="store_true", help="check PyPI publication, simple indexes and wheels")
    mode.add_argument("--pypi-groups", action="store_true", help="probe populated group PyPI feeds without bindings")
    mode.add_argument("--helm", action="store_true", help="check Helm chart publication, indexes and archives")
    mode.add_argument("--composer", action="store_true", help="check Composer publication, metadata and Git archives")
    mode.add_argument("--conan", action="store_true", help="check Conan project recipes, files and revisions")
    mode.add_argument("--artifact-cleanup", action="store_true", help="check archive retention and log erasure")
    mode.add_argument("--job-transitions", action="store_true", help="check manual jobs and pipeline retry histories")
    mode.add_argument("--resource-groups", action="store_true", help="check resource queue ordering and handoff")
    mode.add_argument("--pipeline-reports", action="store_true", help="check pipeline selection and JUnit reports")
    mode.add_argument("--job-artifacts", action="store_true", help="check job archives and raw entries by ref")
    mode.add_argument("--archive", action="store_true", help="check private repository archives against Git")
    mode.add_argument("--maven", action="store_true", help="check project Maven releases and snapshots")
    mode.add_argument("--maven-scopes", action="store_true", help="diagnose group and instance Maven reads")
    mode.add_argument("--npm", action="store_true", help="check npm publication, archives and tags in three scopes")
    mode.add_argument("--approvals", action="store_true", help="check review decisions, commits and merge request changes")
    mode.add_argument("--protections", action="store_true", help="check branch and tag writes and protections")
    mode.add_argument("--drafts", action="store_true", help="check private draft reviews and resource events")
    mode.add_argument("--group-issues", action="store_true", help="check issue and merge request indexes across groups")
    mode.add_argument("--subscriptions", action="store_true", help="check issue links, subscriptions and personal queues")
    mode.add_argument("--discussions", action="store_true", help="check commit, issue and merge request threads")
    mode.add_argument("--issuable-awards", action="store_true", help="check issue and merge request notes and reactions")
    mode.add_argument("--issuable-time", action="store_true", help="check issue and merge request time tracking")
    mode.add_argument("--feature-audiences", action="store_true", help="check feature flag audiences and settings")
    mode.add_argument("--registry-rules", action="store_true", help="check package and registry protection rules")
    mode.add_argument("--integration-validation", action="store_true", help="probe rejected integration writes")
    mode.add_argument("--work-items", action="store_true", help="check the default CE work item flag and live lists")
    mode.add_argument("--template-catalog", action="store_true", help="check global and private project templates")
    mode.add_argument("--snippet-notes", action="store_true", help="check snippet discussions and awards")
    mode.add_argument("--snippet-files", action="store_true", help="check personal and project snippets")
    mode.add_argument("--ci-variables", action="store_true", help="check scoped CI variable lifecycles")
    mode.add_argument("--task-integrations", action="store_true", help="check task integrations and legacy service aliases")
    mode.add_argument("--schedules", action="store_true", help="check inactive pipeline schedules")
    mode.add_argument("--transfer-locations", action="store_true", help="check group and project transfer destinations")
    mode.add_argument("--group-members", action="store_true", help="check direct and inherited group memberships")
    mode.add_argument("--group-hierarchy", action="store_true", help="check group trees and shared projects")
    mode.add_argument("--boards", action="store_true", help="check group and project boards and list ordering")
    mode.add_argument("--milestones", action="store_true", help="check group and project milestones")
    mode.add_argument("--labels", action="store_true", help="exercise group and project label lifecycles")
    mode.add_argument("--trigger-jobs", action="store_true", help="check parent and child pipeline links")
    mode.add_argument("--badges", action="store_true", help="bind private group and project badges")
    mode.add_argument("--group-uploads", action="store_true", help="exercise Markdown uploads in two groups")
    mode.add_argument("--markdown-uploads", action="store_true", help="upload, retrieve and delete private files")
    mode.add_argument("--commit-statuses", action="store_true", help="read external status retries")
    mode.add_argument("--file-head", action="store_true", help="compare private file and blame metadata")
    mode.add_argument("--unsigned-refs", action="store_true", help="compare missing and unsigned refs")
    mode.add_argument("--tag-pages", action="store_true", help="use the separate private tag fixture")
    args = parser.parse_args()
    if (args.out.is_symlink() or args.out.exists() or not args.out.parent.is_dir()
            or any(args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.ce_source))
            or any(os.environ.get(k) for k in ("DATABASE_URL", "BASE_URL", "FORGE_REPOS"))):
        parser.error("use an isolated process and fresh output outside both source trees")
    os.umask(0o077)
    output = dict(format_version=1, request_plan_sha256=request_plan_sha256(),
                  mode="single_engine", stage="pins", outcome="blocked", routes=list(plan.ROUTES),
                  ce_sha=ledger.CE, paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS))
    if args.deployment_windows:
        output.update(request_plan_sha256=delivery.digest(), mode=delivery.MODE, routes=list(delivery.ROUTES))
    elif args.merge_actions:
        output.update(request_plan_sha256=actions.digest(), mode=actions.MODE, routes=list(actions.ROUTES))
    elif args.merge_cancellations:
        output.update(request_plan_sha256=cancellations.digest(), mode=cancellations.MODE, routes=list(cancellations.ROUTES))
    elif args.commit_actions:
        output.update(request_plan_sha256=writes.digest(), mode=writes.MODE, routes=list(writes.ROUTES))
    elif args.nuget_groups:
        output.update(request_plan_sha256=group_feed.digest(), mode=group_feed.MODE, routes=list(group_feed.ROUTES))
    elif args.nuget:
        output.update(request_plan_sha256=nuget.digest(), mode=nuget.MODE, routes=list(nuget.ROUTES))
    elif args.terraform:
        output.update(request_plan_sha256=modules.digest(), mode=modules.MODE, routes=list(modules.ROUTES))
    elif args.pypi or args.pypi_groups:
        feed = group_pypi if args.pypi_groups else pypi
        output.update(request_plan_sha256=feed.digest(), mode=feed.MODE, routes=list(feed.ROUTES))
    elif args.helm:
        output.update(request_plan_sha256=helm.digest(), mode=helm.MODE, routes=list(helm.ROUTES))
    elif args.composer:
        output.update(request_plan_sha256=composer.digest(), mode=composer.MODE, routes=list(composer.ROUTES))
    elif args.conan:
        output.update(request_plan_sha256=conan.digest(), mode=conan.MODE, routes=list(conan.ROUTES))
    elif args.artifact_cleanup:
        output.update(request_plan_sha256=cleanup.digest(), mode=cleanup.MODE, routes=list(cleanup.ROUTES))
    elif args.job_transitions:
        output.update(request_plan_sha256=attempts.digest(), mode=attempts.MODE, routes=list(attempts.ROUTES))
    elif args.resource_groups:
        output.update(request_plan_sha256=queues.digest(), mode=queues.MODE, routes=list(queues.ROUTES))
    elif args.pipeline_reports:
        output.update(request_plan_sha256=reports.digest(), mode=reports.MODE, routes=list(reports.ROUTES))
    elif args.job_artifacts:
        output.update(request_plan_sha256=artifacts.digest(), mode=artifacts.MODE, routes=list(artifacts.ROUTES))
    elif args.archive:
        output.update(request_plan_sha256=archive.digest(), mode=archive.MODE, routes=list(archive.ROUTES))
    elif args.maven or args.maven_scopes:
        feed = maven_scopes if args.maven_scopes else maven
        output.update(request_plan_sha256=feed.digest(), mode=feed.MODE, routes=list(feed.ROUTES))
    elif args.npm:
        output.update(request_plan_sha256=npm.digest(), mode=npm.MODE, routes=list(npm.ROUTES))
    elif args.approvals:
        output.update(request_plan_sha256=approvals.digest(), mode=approvals.MODE, routes=list(approvals.ROUTES))
    elif args.protections:
        output.update(request_plan_sha256=protections.digest(), mode=protections.MODE, routes=list(protections.ROUTES))
    elif args.drafts:
        output.update(request_plan_sha256=drafts.digest(), mode=drafts.MODE, routes=list(drafts.ROUTES))
    elif args.group_issues:
        output.update(request_plan_sha256=indexes.digest(), mode=indexes.MODE, routes=list(indexes.ROUTES))
    elif args.subscriptions:
        output.update(request_plan_sha256=subscriptions.digest(), mode=subscriptions.MODE, routes=list(subscriptions.ROUTES))
    elif args.discussions:
        output.update(request_plan_sha256=threads.digest(), mode=threads.MODE, routes=list(threads.ROUTES))
    elif args.issuable_awards:
        output.update(request_plan_sha256=reactions.digest(), mode=reactions.MODE, routes=list(reactions.ROUTES))
    elif args.issuable_time:
        output.update(request_plan_sha256=times.digest(), mode=times.MODE, routes=list(times.ROUTES))
    elif args.feature_audiences:
        output.update(request_plan_sha256=audiences.digest(), mode=audiences.MODE, routes=list(audiences.ROUTES))
    elif args.registry_rules:
        output.update(request_plan_sha256=rules.digest(), mode=rules.MODE, routes=list(rules.ROUTES))
    elif args.integration_validation:
        output.update(request_plan_sha256=validation.digest(), mode=validation.MODE, routes=list(validation.ROUTES))
    elif args.work_items:
        output.update(request_plan_sha256=items.digest(), mode=items.MODE, routes=list(items.ROUTES))
    elif args.template_catalog:
        output.update(request_plan_sha256=templates.digest(), mode=templates.MODE, routes=list(templates.ROUTES))
    elif args.snippet_notes:
        output.update(request_plan_sha256=conversations.digest(), mode=conversations.MODE, routes=list(conversations.ROUTES))
    elif args.snippet_files:
        output.update(request_plan_sha256=snippets.digest(), mode=snippets.MODE, routes=list(snippets.ROUTES))
    elif args.ci_variables:
        output.update(request_plan_sha256=variables.digest(), mode=variables.MODE, routes=list(variables.ROUTES))
    elif args.task_integrations:
        output.update(request_plan_sha256=integrations.digest(), mode=integrations.MODE, routes=list(integrations.ROUTES))
    elif args.schedules:
        output.update(request_plan_sha256=schedules.digest(), mode=schedules.MODE, routes=list(schedules.ROUTES))
    elif args.transfer_locations:
        output.update(request_plan_sha256=locations.digest(), mode=locations.MODE, routes=list(locations.ROUTES))
    elif args.group_members:
        output.update(request_plan_sha256=group_members.digest(), mode=group_members.MODE, routes=list(group_members.ROUTES))
    elif args.group_hierarchy:
        output.update(request_plan_sha256=hierarchy.digest(), mode=hierarchy.MODE, routes=list(hierarchy.ROUTES))
    elif args.boards:
        output.update(request_plan_sha256=boards.digest(), mode=boards.MODE, routes=list(boards.ROUTES))
    elif args.milestones:
        output.update(request_plan_sha256=milestones.digest(), mode=milestones.MODE, routes=list(milestones.ROUTES))
    elif args.labels:
        output.update(request_plan_sha256=labels.digest(), mode=labels.MODE, routes=list(labels.ROUTES))
    elif args.trigger_jobs:
        output.update(request_plan_sha256=triggers.digest(), mode=triggers.MODE, routes=list(triggers.ROUTES))
    elif args.badges:
        output.update(request_plan_sha256=badges.digest(), mode=badges.MODE, routes=list(badges.ROUTES))
    elif args.group_uploads:
        output.update(request_plan_sha256=uploads.digest(group=True), mode=uploads.GROUP_MODE,
                      routes=list(uploads.GROUP_ROUTES))
    elif args.markdown_uploads:
        output.update(request_plan_sha256=uploads.digest(), mode=uploads.MODE, routes=list(uploads.ROUTES))
    elif args.commit_statuses:
        output.update(request_plan_sha256=statuses.digest(), mode=statuses.MODE, routes=[statuses.ROUTE])
    elif args.file_head:
        output.update(request_plan_sha256=files.digest(), mode=files.MODE, routes=list(files.ROUTES))
    elif args.unsigned_refs:
        output.update(request_plan_sha256=refs.digest(), mode=refs.MODE, routes=list(refs.ROUTES))
    elif args.tag_pages:
        output.update(request_plan_sha256=tags.digest(), mode="single_engine_tag_pages", routes=[tags.ROUTE])
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        with binary.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == args.binary_sha256)
        driver = subprocess.check_output(["git", "-C", ledger.ROOT, "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output(["git", "-C", ledger.ROOT, "status", "--porcelain", "--",
                                         "tests/compat/benchmark", "tests/compat/db_swap/git_ops.py", "tests/smoke.py"])
        output.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                      driver_sha=driver, driver_dirty=bool(dirty))
        rest.check_ce(args.ce_source)
        if args.tag_pages:
            tags.check_ce(args.ce_source)
        if args.unsigned_refs:
            refs.check_ce(args.ce_source)
        if args.file_head:
            files.check_ce(args.ce_source)
        if args.commit_statuses:
            statuses.check_ce(args.ce_source)
        registry_schemas = None
        template_catalog = None
        if args.deployment_windows:
            delivery.check_ce(args.ce_source)
        elif args.merge_actions:
            actions.check_ce(args.ce_source)
        elif args.merge_cancellations:
            cancellations.check_ce(args.ce_source)
        elif args.commit_actions:
            writes.check_ce(args.ce_source)
        elif args.nuget or args.nuget_groups:
            registry_schemas = nuget.check_ce(args.ce_source)
        elif args.terraform:
            registry_schemas = modules.check_ce(args.ce_source)
        elif args.pypi or args.pypi_groups:
            pypi.check_ce(args.ce_source)
        elif args.helm:
            helm.check_ce(args.ce_source)
        elif args.composer:
            registry_schemas = composer.check_ce(args.ce_source)
        elif args.conan:
            conan.check_ce(args.ce_source)
        elif args.artifact_cleanup:
            cleanup.check_ce(args.ce_source)
        elif args.job_transitions:
            attempts.check_ce(args.ce_source)
        elif args.resource_groups:
            queues.check_ce(args.ce_source)
        elif args.pipeline_reports:
            reports.check_ce(args.ce_source)
        elif args.job_artifacts:
            artifacts.check_ce(args.ce_source)
        elif args.archive:
            archive.check_ce(args.ce_source)
        elif args.maven or args.maven_scopes:
            maven.check_ce(args.ce_source)
        elif args.npm:
            npm.check_ce(args.ce_source)
        elif args.approvals:
            approvals.check_ce(args.ce_source)
        elif args.protections:
            protections.check_ce(args.ce_source)
        elif args.drafts:
            drafts.check_ce(args.ce_source)
        elif args.group_issues:
            indexes.check_ce(args.ce_source)
        elif args.subscriptions:
            subscriptions.check_ce(args.ce_source)
        elif args.discussions:
            threads.check_ce(args.ce_source)
        elif args.issuable_awards:
            reactions.check_ce(args.ce_source)
        elif args.issuable_time:
            times.check_ce(args.ce_source)
        elif args.feature_audiences:
            audiences.check_ce(args.ce_source)
        elif args.registry_rules:
            rules.check_ce(args.ce_source)
        elif args.integration_validation:
            validation.check_ce(args.ce_source)
        elif args.work_items:
            items.check_ce(args.ce_source)
        elif args.template_catalog:
            template_catalog = templates.check_ce(args.ce_source)
        elif args.snippet_notes:
            conversations.check_ce(args.ce_source)
        elif args.snippet_files:
            snippets.check_ce(args.ce_source)
        elif args.ci_variables:
            variables.check_ce(args.ce_source)
        elif args.task_integrations:
            integrations.check_ce(args.ce_source)
        elif args.schedules:
            schedules.check_ce(args.ce_source)
        if args.transfer_locations:
            locations.check_ce(args.ce_source)
        if args.group_members:
            group_members.check_ce(args.ce_source)
        if args.group_hierarchy:
            hierarchy.check_ce(args.ce_source)
        if args.boards:
            boards.check_ce(args.ce_source)
        if args.milestones:
            milestones.check_ce(args.ce_source)
        if args.labels:
            labels.check_ce(args.ce_source)
        if args.trigger_jobs:
            triggers.check_ce(args.ce_source)
        if args.badges:
            badges.check_ce(args.ce_source)
        if args.markdown_uploads or args.group_uploads:
            uploads.check_ce(args.ce_source, group=args.group_uploads)
        diagnostic(output, binary, tag_pages=args.tag_pages, unsigned=args.unsigned_refs,
                   file_head=args.file_head, commit_statuses=args.commit_statuses,
                   markdown_uploads=args.markdown_uploads, group_uploads=args.group_uploads, trigger_scope=args.trigger_jobs, badge_scope=args.badges,
                   label_scope=args.labels, milestone_scope=args.milestones, board_scope=args.boards,
                   hierarchy_scope=args.group_hierarchy, member_scope=args.group_members, location_scope=args.transfer_locations,
                   schedule_scope=args.schedules, integration_scope=args.task_integrations,
                   variable_scope=args.ci_variables, snippet_scope=args.snippet_files, note_scope=args.snippet_notes,
                   template_catalog=template_catalog, work_scope=args.work_items, validation_scope=args.integration_validation,
                   rule_scope=args.registry_rules, audience_scope=args.feature_audiences, time_scope=args.issuable_time,
                   delivery_scope=args.deployment_windows, award_scope=args.issuable_awards,
                   thread_scope=args.discussions, protection_scope=args.protections, subscription_scope=args.subscriptions, nuget_scope=args.nuget, nuget_group_scope=args.nuget_groups, terraform_scope=args.terraform, pypi_scope=args.pypi, pypi_group_scope=args.pypi_groups, helm_scope=args.helm, composer_scope=args.composer, conan_scope=args.conan, maven_scope=args.maven, maven_secondary=args.maven_scopes, archive_scope=args.archive, artifact_scope=args.job_artifacts, report_scope=args.pipeline_reports, queue_scope=args.resource_groups, attempt_scope=args.job_transitions, cleanup_scope=args.artifact_cleanup, registry_schemas=registry_schemas, npm_scope=args.npm, approval_scope=args.approvals, write_scope=args.commit_actions, action_scope=args.merge_actions, cancellation_scope=args.merge_cancellations, draft_scope=args.drafts, index_scope=args.group_issues)
    except Exception as error:
        # Keep command lines, server logs, URLs and HTTP bodies in the disposable workspace.
        output["fault"] = type(error).__name__
    with args.out.open("xb") as file:
        file.write(ledger.encode(output))
    print("T02 single-engine", output["stage"], output["outcome"])
    return {"local_match": 0, "difference": 1, "blocked": 2}[output["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
