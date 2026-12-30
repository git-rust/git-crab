"""Push two private parent pipelines with distinct local, manually blocked children."""

import time

import ledger
import pipelines_contract as ci
import rest_protections as refs

GROUP = "t02-triggers"
PATH = GROUP + "/sample"
USERS = dict(developer="triggerdeveloper", guest="triggerguest")
SHAS = {"one": "59cf1a8c7c688d271e7227099d4af9483ed1a905", "two": "9daa7a9b5a0e6359fe08ed0a71bbc8cb0ce941a6"}
NAMES = {"one": ("alpha",), "two": ("unplayed", "beta", "alpha")}
PIPELINE = "id iid project_id sha ref status source created_at updated_at web_url".split()


def config(revision):
    children = ("alpha", "beta") if revision == "two" else ("alpha",)
    jobs = "regular:\n  script: ':'\n  when: manual\n  allow_failure: false\n"
    jobs += "".join(f"{child}:\n  trigger:\n    include: {child}.yml\n" for child in children)
    if revision == "two":
        jobs += "unplayed:\n  when: manual\n  allow_failure: true\n  trigger:\n    include: alpha.yml\n"
    return {".gitlab-ci.yml": jobs, **{f"{child}.yml": f"verify_{child}:\n  script: ':'\n  when: manual\n  allow_failure: false\n"
                                      for child in children}}


def commit(root, git, revision):
    env = git._environment(root)
    if revision == "one":
        root.mkdir()
        git._local(root, env, "init", "--object-format=sha1", "--template=", "-b", "main")
    files = config(revision)
    for name, value in files.items():
        (root / name).write_text(value)
    git._local(root, env, "add", *files)
    git._local(root, env, "commit", "-m", revision)
    sha = git._local(root, env, "rev-parse", "HEAD").decode().strip()
    ledger.require(sha == SHAS[revision], "wrong parent revision")
    return sha


def actors(api, origin, credentials, users):
    result = dict(users)
    for role, name in USERS.items():
        actor = api(origin, credentials[role], "/user")
        ledger.require(actor["username"] == name and actor.get("is_admin", False) is False
                       and ci.positive(actor["id"]) and actor["id"] not in result.values(), "wrong trigger actor")
        result[role] = actor["id"]
    return result


def seed(api, origin, credentials, users, source, git, remote):
    owner = credentials["owner"]
    group = api(origin, owner, "/groups", dict(name=GROUP, path=GROUP, visibility="private"))
    ids = actors(api, origin, credentials, users)
    gid = group["id"]
    levels = {ids["owner"]: 50}
    for role, level in (("maintainer", 40), ("developer", 30), ("reporter", 20), ("guest", 10)):
        api(origin, owner, f"/groups/{gid}/members", dict(user_id=ids[role], access_level=level))
        levels[ids[role]] = level
    project = api(origin, owner, "/projects", dict(name="sample", path="sample", namespace_id=gid,
                  visibility="private", default_branch="main", public_jobs=False,
                  builds_access_level="enabled", auto_devops_enabled=False))
    pid = project["id"]
    ledger.require(ci.positive(gid) and ci.positive(pid), "invalid trigger project")
    parents = {}
    root = source.parent / "trigger-git"
    for revision in SHAS:
        sha = commit(root, git, revision)
        remote(origin, owner, root, "push", git._remote(origin.base, PATH), sha + ":refs/heads/main")
        path = f"/projects/{pid}/pipelines"
        for _ in range(60):
            rows = [p for p in api(origin, owner, path) if p["sha"] == sha and p["source"] == "push"]
            if rows:
                row, = rows
                number = row["id"]
                jobs = api(origin, owner, f"{path}/{number}/bridges")
                ready = {j["name"] for j in jobs if j["status"] == "success" and j["downstream_pipeline"]}
                if row["status"] == "manual" and ready == set(NAMES[revision]) - {"unplayed"}:
                    parents[revision] = number
                    break
            time.sleep(0.25)
        ledger.require(revision in parents, "missing parent or children")
    ledger.require(parents["two"] > parents["one"], "wrong push order")
    return dict(group=gid, project=pid, actors=ids, levels=levels, parents=parents)


def pipeline(row, base, pid, sha, source):
    if not isinstance(row, dict) or not set(PIPELINE) <= row.keys():
        return False
    created, updated = ci.stamp(row["created_at"]), ci.stamp(row["updated_at"])
    return (ci.positive(row["id"]) and ci.positive(row["iid"])
            and created is not None and updated is not None and created <= updated
            and ci.matches(row, dict(project_id=pid, ref="main", sha=sha, status="manual", source=source,
                                     web_url=f"{base}/{PATH}/-/pipelines/{row['id']}")))


def job(row, base, owner, parent, name):
    manual = name == "unplayed" or name == "regular" or name.startswith("verify_")
    expected = dict(status="manual" if manual else "success", ref="main", tag=False, stage="test",
                    name=name, allow_failure=name == "unplayed", coverage=None, erased_at=None,
                    project=dict(ci_job_token_scope_enabled=False))
    if not ci.matches(row, expected) or not ci.positive(row.get("id")):
        return False
    created = ci.stamp(row["created_at"])
    if not (created and ci.matches(row["user"], dict(id=owner, username="swap-lab"))
            and ci.matches(row["commit"], dict(id=parent["sha"]))
            and ci.matches(row, dict(web_url=f"{base}/{PATH}/-/jobs/{row['id']}", pipeline=parent))):
        return False
    if manual:
        return all(row[key] is None for key in ("started_at", "finished_at", "queued_duration", "duration"))
    start, finish = ci.stamp(row["started_at"]), ci.stamp(row["finished_at"])
    return (start is not None and finish is not None and created <= start <= finish
            and all(type(row[k]) in (int, float) and row[k] >= 0 for k in ("duration", "queued_duration")))


def graph(api, origin, credentials, users, handles, read_refs):
    owner = credentials["owner"]
    pid, gid, parents = (handles[k] for k in ("project", "group", "parents"))
    ledger.require(refs.observe(read_refs, {"refs/heads/main": SHAS["two"]})[0], "changed trigger ref")
    members = api(origin, owner, f"/groups/{gid}/members/all")
    project = api(origin, owner, f"/projects/{pid}")
    ledger.require(handles["actors"] == actors(api, origin, credentials, users)
                   and len(members) == len(handles["levels"])
                   and {m["id"]: m["access_level"] for m in members} == handles["levels"]
                   and ci.matches(project, dict(id=pid, path_with_namespace=PATH, visibility="private",
                                                public_jobs=False, builds_access_level="enabled", default_branch="main"))
                   and project["namespace"]["id"] == gid, "changed trigger permissions")
    path = f"/projects/{pid}/pipelines"
    roots = api(origin, owner, path)
    children = api(origin, owner, path + "?source=parent_pipeline")
    ledger.require([p["id"] for p in roots] == [parents["two"], parents["one"]]
                   and len(children) == 3, "wrong pipeline inventory")
    all_rows = roots + children
    ledger.require(all(len({row[k] for row in all_rows}) == 5 for k in ("id", "iid")), "reused pipeline")
    # Derive each child from its own ordinary job before looking at the bridge relation.
    nodes, jobs, ordinary_jobs = {}, set(), {}
    for row in all_rows:
        number = row["id"]
        revision, = (key for key, sha in SHAS.items() if sha == row["sha"])
        parent = number in parents.values()
        source = "push" if parent else "parent_pipeline"
        ledger.require(pipeline(row, origin.base, pid, SHAS[revision], source), "wrong pipeline metadata")
        node = {k: row[k] for k in PIPELINE}
        ledger.require(ci.matches(api(origin, owner, f"{path}/{number}"), node), "changed pipeline detail")
        ordinary, = api(origin, owner, f"{path}/{number}/jobs")
        name = ordinary["name"]
        ledger.require(job(ordinary, origin.base, users["owner"], node, name) and ordinary["runner"] is None
                       and "downstream_pipeline" not in ordinary and ordinary["id"] not in jobs, "changed manual job")
        jobs.add(ordinary["id"])
        key = revision if parent else revision + "." + name.removeprefix("verify_")
        ledger.require((name == "regular" and number == parents[revision] if parent else
                        name.startswith("verify_") and number > parents[revision]) and key not in nodes,
                       "wrong parent or child job")
        nodes[key] = node
        ordinary_jobs[key] = ordinary
    ledger.require(set(nodes) == {"one", "one.alpha", "two", "two.alpha", "two.beta"}, "wrong downstream set")
    aliases = {}
    for revision, number in parents.items():
        rows = api(origin, owner, f"{path}/{number}/bridges")
        ledger.require(tuple(r["name"] for r in rows) == NAMES[revision]
                       and [r["id"] for r in rows] == sorted((r["id"] for r in rows), reverse=True), "wrong bridge order")
        aliases[revision] = {}
        for row in rows:
            name = row["name"]
            child = None if name == "unplayed" else nodes[revision + "." + name]
            ledger.require(job(row, origin.base, users["owner"], nodes[revision], name)
                           and ci.matches(row, dict(downstream_pipeline=child)) and row["id"] not in jobs,
                           "wrong downstream edge")
            jobs.add(row["id"])
            aliases[revision][name] = row
    return nodes, aliases, ordinary_jobs
