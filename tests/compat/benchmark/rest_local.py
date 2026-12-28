"""Single GitCrab diagnostic for T02. Requires a fresh PostgreSQL 17 cluster."""

import argparse
from contextlib import chdir
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import ledger
import oracle
import rest
import rest_branches as adapter
import rest_client as client

TESTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(TESTS / "compat/db_swap"))
import git_ops
import smoke

OWNER = "swap-lab"
NAMES = {"owner": OWNER, "reporter": "reporter", "outsider": "outsider", "maintainer": "labmaint"}
KNOWN_ERRORS = [adapter.DENIED, *({"error": message} for _, message in adapter.INVALID.values()),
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
    client.validate_tokens({k: credentials[k] for k in adapter.ROLES})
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


def seed(origin, credentials, root):
    ids = check_actors(origin, credentials)
    owner = credentials["owner"]
    project = api(origin, owner, "/projects",
                  dict(name="sample", path="sample", visibility="private", default_branch="main",
                       auto_devops_enabled=False, builds_access_level="disabled", initialize_with_readme=False))
    pid = project["id"]
    require(type(pid) is int and pid > 0 and project["visibility"] == "private"
            and project["path_with_namespace"] == adapter.PROJECT.lstrip("/"))
    api(origin, owner, f"/projects/{pid}/members", dict(user_id=ids["reporter"], access_level=20))
    api(origin, owner, f"/projects/{pid}/members", dict(user_id=ids["maintainer"], access_level=40))
    env = git_ops._environment(root)
    git_ops._local(root, env, "init", "--initial-branch=main")
    git_ops._local(root, env, "commit", "--allow-empty", "-m", "T02 branch fixture [skip ci]")
    git_ops._local(root, env, "branch", "zulu")
    commit = git_ops._local(root, env, "rev-parse", "HEAD").decode("ascii").strip()
    ledger.hexadecimal(commit, 40)
    remote(origin, owner, root, "push", "--atomic", origin.base + adapter.PROJECT + ".git", "main", "zulu")
    return ids, pid, commit


def check_fixture(origin, credentials, root, fixture):
    ids, pid, commit = fixture
    require(check_actors(origin, credentials) == ids)
    owner = credentials["owner"]
    info = api(origin, owner, f"/projects/{pid}")
    require(info["visibility"] == "private" and info["default_branch"] == "main"
            and info["path_with_namespace"] == adapter.PROJECT.lstrip("/") and info["id"] == pid)
    members = api(origin, owner, f"/projects/{pid}/members/all")
    levels = {m["id"]: m["access_level"] for m in members}
    require(levels.get(ids["reporter"]) == 20 and levels.get(ids["maintainer"]) == 40
            and ids["outsider"] not in levels)
    heads = remote(origin, owner, root, "ls-remote", "--refs", "--heads", origin.base + adapter.PROJECT + ".git")
    require(sorted(heads.splitlines()) == [commit + "\trefs/heads/" + name for name in ("main", "zulu")])


def inspect(response, step, base, target):
    """Check individual assertions without manufacturing a CE side or a side-effect trace."""
    raw = dict(response, request=target)
    _, data = adapter.project(({"side": "candidate", "state": "observed"}, raw), {"candidate": base})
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
           "schema_valid": data["schema_valid"] if step["id"] in adapter.PAGES else None}
    if data["status"] >= 400:
        row["observed_error"] = next((error for error in KNOWN_ERRORS if data["body"] == error), "other")
    return row


def requests(commit, pid):
    for case in adapter.profile():
        role = case["role"]
        targets = adapter.targets(role)
        for step in adapter.policy(case, commit)["steps"]:
            target = targets[step["id"]]
            yield role, target, step, "path"
            # CE's explicit error examples use a numeric ID, a Maintainer and an anonymous visitor.
            if step["id"] == "malformed":
                extra_role = "maintainer"
                yield extra_role, target, step, "path"
            elif role == "anonymous":
                extra_role = role
            else:
                continue
            numeric = target.replace("swap-lab%2Fsample", str(pid))
            fields = dict(step["fields"])
            fields["/request"] = {"op": "expect", "value": numeric}
            yield extra_role, numeric, dict(step, fields=fields), "id"


def read(origin, credentials, commit, pid):
    rows, responses = [], []
    for role, target, step, route in requests(commit, pid):
        response = client.exchange(origin, credentials[role], target)
        rows.append(dict(role=role, route=route, **inspect(response, step, origin.base, target)))
        responses.append(response)
    return rows, responses


def diagnostic(output, binary):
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
        with smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            output["stage"] = "accounts"
            credentials = {role: smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                           for role, name in NAMES.items()}
            credentials["anonymous"] = ""
            output["stage"] = "first_start"
            with smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                origin = Local(base, child)
                port = client.endpoint(origin)
                output["stage"] = "seed"
                fixture = seed(origin, credentials, source)
                output.update(stage="initial_read", commit=fixture[2])
                check_fixture(origin, credentials, source, fixture)
                output["initial"], before = read(origin, credentials, fixture[2], fixture[1])
                check_fixture(origin, credentials, source, fixture)
            require(child.poll() is not None)
            output["stage"] = "restart"
            with smoke.application(root, env, with_process=True, binary=binary, port=port) as (base, restarted):
                require(restarted.pid != child.pid and base == origin.base)
                other = Local(base, restarted)
                output["stage"] = "restart_read"
                check_fixture(other, credentials, source, fixture)
                output["reloaded"], after = read(other, credentials, fixture[2], fixture[1])
                check_fixture(other, credentials, source, fixture)
                output["unchanged"] = ledger.encode(before) == ledger.encode(after)
    failed = any(row["differences"] for row in output["initial"] + output["reloaded"])
    output.update(stage="finished", outcome="difference" if failed or not output["unchanged"] else "local_match")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("binary", "ce-source", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--binary-sha256", required=True)
    args = parser.parse_args()
    if (args.out.is_symlink() or args.out.exists() or not args.out.parent.is_dir()
            or any(args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.ce_source))
            or any(os.environ.get(k) for k in ("DATABASE_URL", "BASE_URL", "FORGE_REPOS"))):
        parser.error("use an isolated process and fresh output outside both source trees")
    os.umask(0o077)
    output = dict(mode="single_engine", stage="pins", outcome="blocked", route=adapter.ROUTE,
                  ce_sha=ledger.CE, paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS))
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
        diagnostic(output, binary)
    except Exception as error:
        # Keep command lines, server logs, URLs and HTTP bodies in the disposable workspace.
        output["fault"] = type(error).__name__
    with args.out.open("xb") as file:
        file.write(ledger.encode(output))
    print("T02 single-engine", output["stage"], output["outcome"])
    return {"local_match": 0, "difference": 1, "blocked": 2}[output["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
