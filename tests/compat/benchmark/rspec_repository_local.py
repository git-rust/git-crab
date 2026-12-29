"""Translate two pinned T01 repository examples to one disposable GitCrab and real Git."""
import argparse
import http.client
import os
from pathlib import Path
import subprocess
from urllib.parse import quote, urlencode

import admin_local as lab
import fixtures_local
import ledger
import projects_local as projects
import rest_client as client
import rest_local as local
import rspec


PREFIX = "./qa/specs/features/api/3_create/repository/"
BRANCH_ID = PREFIX + "add_list_delete_branches_spec.rb[1:1:1]"
FILE_ID = PREFIX + "files_spec.rb[1:1:1]"
SPECS = {
    BRANCH_ID: ("891428859abbdccd412c135d3c003b16584c90d2", 35, "creates, retrieves and deletes branches"),
    FILE_ID: ("92fef9853af8fb9b56088e7f55b53246c174cc37", 16,
              "user creates a project with a file and deletes them afterwards"),
}
BRANCHES = "project-qa-test"
FILES = "api-basics-0123456789abcdef"
MESSAGE = "Add file.txt"
DATA = b"Test file content"
FILE_PATH = "føo/bã®/føo/bã®"
FILE_RESPONSE = dict(file_path=FILE_PATH, ref="main", file_name="bã®", encoding="base64", content="SGVsbG8gd29ybGQ=")
FILE_STEPS = ("project", "write", "read", "remove", "tree", "schedule")
BRANCH_STEPS = ("project", "seed", "default", "absent", "create", "retrieve", "delete", "clone", "restart")


def source_pins(source, plan):
    def git(*args):
        return rspec.command(["git", "--no-lazy-fetch", "--no-replace-objects", *args], source,
                             {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
                              "GIT_CONFIG_GLOBAL": os.devnull}, "CE").decode().strip()

    ledger.require(git("rev-parse", "HEAD") == ledger.CE, "unexpected revision")
    cases = {}
    for key, (blob, line, title) in SPECS.items():
        name = "qa/" + key[2:].split("[")[0]
        ref = ledger.CE + ":" + name
        ledger.require(git("rev-parse", ref) == plan[key]["ce_blob"] == blob
                       and plan[key]["domain"] == "W03" and plan[key]["suite"] == "T01"
                       and plan[key]["ce_source"] == name + "#L1" and title in git("show", ref), "invalid QA source")
        cases[key] = dict(definition=f"{name}#L{line}", ce_blob=blob, expectation=title, role="owner",
                          client="git_http_rest" if key == BRANCH_ID else "rest", state="empty_project",
                          tags=["requires_admin", "smoke"] if key == BRANCH_ID else [], steps=[])
    return cases


def matches(log, expected):
    return tuple(entry["step"] for entry in log) == expected and all(entry["ok"] is True for entry in log)


def observe(log, step, ok, **fields):
    log.append(dict(step=step, ok=bool(ok), **fields))
    return bool(ok)


def request(origin, token, log, step, method, resource, expected, check, payload=None, *, change=None):
    status, headers, raw = client.resource_exchange(origin, token, method, "/api/v4/projects" + resource, payload)
    body = None
    if expected == 204:
        valid = not raw
    else:
        try:
            body = ledger.decode(raw)
            valid = headers.get("content-type", "").split(";")[0].strip().lower() == "application/json"
        except (ValueError, RecursionError):
            valid = False
    ok = status == expected and valid and check(body)
    injected = ok and (step, change) in (("read", "file"), ("retrieve", "tip"))
    if injected:
        if step == "read":
            body = body | {"content": "SGVsbG8gd29ybGQh"}
        else:
            body = body | {"commit": body["commit"] | {"id": "0"*40}}
        ok = check(body)
    observe(log, step, ok, status=status, expected=expected, changed=injected)
    return body if ok else None


def path(slug):
    return local.OWNER + "/" + slug


def project(origin, token, log, slug):
    def identity(body):
        return (isinstance(body, dict) and type(body.get("id")) is int and body["id"] > 0
                and body.get("path_with_namespace") == path(slug) and body.get("name") == body.get("path") == slug
                and body.get("default_branch") in (None, "", "main"))

    return request(origin, token, log, "project", "POST", "", 201, identity, dict(name=slug, path=slug))


def files(origin, token, log, *, change=None):
    if project(origin, token, log, FILES) is None:
        return
    base = "/" + quote(path(FILES), safe="")
    file = base + "/repository/files/" + quote(FILE_PATH, safe="")
    request(origin, token, log, "write", "POST", file, 201,
            lambda b: isinstance(b, dict) and b.get("file_path") == FILE_PATH and b.get("branch") == "main",
            dict(branch="main", content="Hello world", commit_message="Add README.md"))
    if not log[-1]["ok"]:
        return
    request(origin, token, log, "read", "GET", file + "?ref=main", 200,
            lambda b: isinstance(b, dict) and all(b.get(k) == v for k, v in FILE_RESPONSE.items()), change=change)
    if not log[-1]["ok"]:
        return
    query = urlencode(dict(branch="main", commit_message="Remove README.md"))
    request(origin, token, log, "remove", "DELETE", file + "?" + query, 204, lambda b: b is None)
    if not log[-1]["ok"]:
        return
    request(origin, token, log, "tree", "GET", base + "/repository/tree", 200, lambda b: b == [])
    if log[-1]["ok"]:
        request(origin, token, log, "schedule", "DELETE", base, 202,
                lambda b: isinstance(b, dict) and b.get("message") == "202 Accepted")


def initial_commit(repo, env):
    git = local.git_ops._local
    git(repo, env, "init", "--initial-branch=main")
    (repo / "file.txt").write_bytes(DATA)
    git(repo, env, "add", "file.txt")
    git(repo, env, "commit", "-m", MESSAGE)
    return git(repo, env, "rev-parse", "HEAD").decode("ascii").strip()


def branch_matches(body, branch, sha):
    return (isinstance(body, dict) and body.get("name") == branch and isinstance(body.get("commit"), dict)
            and body["commit"].get("id") == sha and body["commit"].get("title") == MESSAGE)


def heads_match(raw, sha, other):
    return sorted(raw.splitlines()) == sorted(f"{sha}\trefs/heads/{name}" for name in ("main", other))


def checkout_matches(repo, env, name, sha):
    git = local.git_ops._local
    return (git(repo, env, "symbolic-ref", "--short", "HEAD") == (name + "\n").encode()
            and git(repo, env, "rev-parse", "HEAD") == (sha + "\n").encode()
            and git(repo, env, "log", "-1", "--format=%s") == (MESSAGE + "\n").encode()
            and git(repo, env, "show", "HEAD:file.txt") == DATA and (repo / "file.txt").read_bytes() == DATA)


def clone(root, origin, token, log, stage, sha):
    url = local.git_ops._remote(origin.base, path(BRANCHES))
    raw = local.remote(origin, token, root, "ls-remote", "--heads", url)
    if not heads_match(raw, sha, "create-branch"):
        return observe(log, stage, False, refs=False)
    repo = root / stage
    local.remote(origin, token, root, "clone", url, str(repo))
    git = local.git_ops._local
    env = local.git_ops._environment(repo)
    names = git(repo, env, "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin").splitlines()
    refs = b"origin/create-branch" in names and b"origin/delete-branch" not in names
    main = checkout_matches(repo, env, "main", sha)
    if refs and main:
        git(repo, env, "checkout", "create-branch")
    created = refs and main and checkout_matches(repo, env, "create-branch", sha)
    return observe(log, stage, created, refs=refs, main=main, created=created)


def branches(root, origin, token, log, *, change=None):
    record = project(origin, token, log, BRANCHES)
    if record is None:
        return None
    url = local.git_ops._remote(origin.base, path(BRANCHES))
    repo = root / "seed"
    repo.mkdir()
    env = local.git_ops._environment(repo)
    sha = initial_commit(repo, env)
    local.remote(origin, token, repo, "push", url, "main")
    local.git_ops._local(repo, env, "checkout", "-b", "delete-branch")
    local.remote(origin, token, repo, "push", url, "delete-branch")
    raw = local.remote(origin, token, root, "ls-remote", "--heads", url)
    if not observe(log, "seed", heads_match(raw, sha, "delete-branch")):
        return None
    base = f"/{record['id']}/repository/branches"
    for step, method, suffix, status, check, body in (
        ("default", "GET", "/main", 200, lambda b: branch_matches(b, "main", sha), None),
        ("absent", "GET", "/create-branch", 404, lambda b: isinstance(b, dict), None),
        ("create", "POST", "", 201, lambda b: branch_matches(b, "create-branch", sha),
         dict(branch="create-branch", ref="main")),
        ("retrieve", "GET", "/delete-branch", 200, lambda b: branch_matches(b, "delete-branch", sha), None),
        ("delete", "DELETE", "/delete-branch", 204, lambda b: b is None, None),
    ):
        request(origin, token, log, step, method, base + suffix, status, check, body, change=change)
        if not log[-1]["ok"]:
            return None
    return sha if clone(root, origin, token, log, "clone", sha) else None


def run(report, binary):
    branch_log = report["cases"][BRANCH_ID]["steps"]
    file_log = report["cases"][FILE_ID]["steps"]
    with fixtures_local.cluster() as (root, env):
        report["postgres"] = lab.verify_database(root, env)
        token = lab.create(env, binary, local.OWNER)
        ledger.require(bool(token), "missing actor")
        port = 0
        for stage in ("initial", "restart"):
            report["stage"] = stage
            with local.smoke.application(root, env, with_process=True, binary=binary, port=port) as (base, child):
                origin = local.Local(base, child)
                ledger.require(projects.binary_digest(f"/proc/{child.pid}/exe") == report["binary_sha256"],
                               "wrong binary")
                actor = local.api(origin, token, "/user")
                ledger.require(actor.get("username") == local.OWNER and actor.get("is_admin", False) is False
                               and type(actor.get("id")) is int and actor["id"] > 0, "wrong actor")
                if stage == "initial":
                    previous, port, user_id = child.pid, client.endpoint(origin), actor["id"]
                    sha = branches(root, origin, token, branch_log, change=report["control"])
                    files(origin, token, file_log, change=report["control"])
                else:
                    ledger.require(previous != child.pid and client.endpoint(origin) == port
                                   and actor["id"] == user_id, "invalid restart")
                    if sha:
                        clone(root, origin, token, branch_log, stage, sha)
            ledger.require(child.poll() is not None, "receiver still running")
    complete = matches(branch_log, BRANCH_STEPS) and matches(file_log, FILE_STEPS)
    if report["control"]:
        target = "read" if report["control"] == "file" else "retrieve"
        failed = [item["step"] for item in branch_log + file_log if not item["ok"]]
        changed = [item["step"] for item in branch_log + file_log if item.get("changed")]
        expected = ((BRANCH_STEPS, FILE_STEPS[:3]) if target == "read" else (BRANCH_STEPS[:6], FILE_STEPS))
        ledger.require(failed == changed == [target] and all(
            tuple(item["step"] for item in log) == steps for log, steps in zip((branch_log, file_log), expected)
        ), "control was not isolated")
    report.update(stage="done", outcome="local_match" if complete else "difference")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "scope", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256", "scope-receipt"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--change", choices=("file", "tip"))
    args = parser.parse_args()
    if (args.out.is_symlink() or args.out.exists() or any(
            args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.scope, args.ce_source))
            or any(os.environ.get(k) for k in ("DATABASE_URL", "FORGE_REPOS", "BASE_URL"))):
        parser.error("use an isolated process and fresh output outside source trees")
    os.umask(0o077)
    report = dict(stage="pins", mode="translated_cli_http", control=args.change, paired=False, behavioral_passes=0,
                  outcome="blocked", ce_sha=ledger.CE, blocked_legs=list(ledger.LEGS))
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        ledger.hexadecimal(args.scope_receipt)
        ledger.require(projects.binary_digest(binary) == args.binary_sha256, "wrong binary")
        ledger.require(ledger.digest(ledger.read_file(args.scope, "scope.lock.json")) == args.scope_receipt,
                       "wrong scope receipt")
        scope, plan = rspec.read_plan(args.scope)
        report.update(binary_sha256=args.binary_sha256, source_sha=args.source_sha, plan_sha256=scope["plan_sha256"],
                      scope_approved=scope["approved"], scope_gitcrab_sha=scope["gitcrab_sha"],
                      driver_sha256=ledger.digest(Path(__file__).read_bytes()), cases=source_pins(args.ce_source, plan),
                      scope_receipt=args.scope_receipt, git=subprocess.check_output(
                          ["git", "--version"], text=True).strip())
        run(report, binary)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError, http.client.HTTPException) as error:
        report.update(outcome="blocked", failure=type(error).__name__)
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(ledger.encode(report).decode().strip())
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    raise SystemExit(main())
