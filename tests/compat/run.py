"""Validate REST responses against the pinned GitLab CE schemas."""
import argparse
import contextlib
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid
from urllib import request, error

PIN = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
HERE = Path(__file__).resolve().parent
REST_SCHEMAS = tuple(f"public_api/v4/{name}.json" for name in (
    "projects", "branches", "branch", "commits", "commit/detail", "commits_with_stats", "tags", "tag",
    "issues", "issue", "milestones", "milestone", "releases", "release",
))
sys.path.insert(0, str(HERE.parent))
import ce_tools
import smoke


def git(tree, *args):
    return subprocess.check_output(["git", "-C", tree, *args], text=True).strip()


@contextlib.contextmanager
def server(root, env, base):
    if base:
        yield base.rstrip("/"), env["QA_USERNAME"], env["QA_TOKEN"]
    else:
        with smoke.cluster(root, env) as db:
            env["DATABASE_URL"] = db
            token = smoke.run(smoke.BINARY, "create-user", "tester", env=env).stdout.decode().strip()
            with smoke.application(root, env) as url:
                yield url, "tester", token


@contextlib.contextmanager
def disposable_server(base, *, prefix):
    """Provide an isolated workspace and a local or explicitly supplied test server."""
    with tempfile.TemporaryDirectory(prefix=prefix) as directory:
        root, env = Path(directory), os.environ.copy()
        with server(root, env, base) as (url, username, token):
            yield root, env, url, username, token


def api(base, token, path, method="GET", payload=None):
    req = request.Request(base + "/api/v4" + path, method=method,
                          headers={"PRIVATE-TOKEN":token, "Content-Type":"application/json"},
                          data=json.dumps(payload).encode() if payload is not None else None)
    try:
        with request.urlopen(req, timeout=30) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except error.HTTPError as exc:
        return exc.code, None


def valid_run_id(value):
    return isinstance(value, str) and re.fullmatch("[a-z0-9]{1,48}", value) is not None


def run(args):
    if args.label == "ce" and not args.base:
        raise SystemExit("--label ce requires --base")
    if (args.run_id is None) != (args.round is None):
        raise SystemExit("Supply --run-id and --round together")
    if args.run_id is not None and (not valid_run_id(args.run_id) or args.label != ("ce" if args.base else "forge")):
        raise SystemExit("Invalid paired run ID or target")
    env = os.environ.copy()
    forge = args.forge.resolve()
    upstream = args.upstream.resolve()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    schemas = upstream / "spec/fixtures/api/schemas"
    if git(upstream, "rev-parse", "HEAD") != PIN or git(upstream, "diff", "HEAD", "--", schemas):
        raise ValueError("Expected unchanged GitLab CE 19.6.2 REST schemas")
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        with server(root, env, args.base) as (base, username, token):
            suffix = uuid.uuid4().hex[:10]
            project_name = "contracts-" + suffix
            status, project = api(base, token, "/projects", "POST", {"name":project_name, "initialize_with_readme":False})
            assert status == 201, ("POST /projects", status)
            prefix = "/projects/" + str(project["id"])
            repo = root / "client"
            smoke.git(env, "init", "-b", "main", str(repo))
            smoke.git(env, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-m", "First", cwd=repo)
            smoke.git(env, "push", base + "/" + project["path_with_namespace"] + ".git", "HEAD:refs/heads/main",
                      cwd=repo, credentials=smoke.auth(username, token))
            fixtures = [("/repository/tags", {"tag_name":"v1","ref":"main"}), ("/issues", {"title":"Example"}),
                        ("/milestones", {"title":"First"}), ("/releases", {"tag_name":"v1","name":"First","description":"Release"})]
            created = {}
            for path, payload in fixtures:
                status, data = api(base, token, prefix + path, "POST", payload)
                assert status == 201, ("POST", path, status)
                created[path] = data
            # projects.json is used by upstream for GET /projects?simple=true.
            # It describes a different representation from the authenticated project detail.
            endpoints = [("/projects?simple=true&search=" + project_name, "projects")]
            endpoints += [(prefix + path, schema) for path, schema in [
                ("/repository/branches","branches"), ("/repository/branches/main","branch"),
                ("/repository/commits","commits"), ("/repository/commits/main","commit/detail"),
                ("/repository/commits?with_stats=true","commits_with_stats"),
                ("/repository/tags","tags"), ("/repository/tags/v1","tag"), ("/issues","issues"),
                ("/issues/"+str(created["/issues"]["iid"]),"issue"), ("/milestones","milestones"),
                ("/milestones/"+str(created["/milestones"]["id"]),"milestone"), ("/releases","releases"), ("/releases/v1","release")]]
            cases = []
            for route, schema in endpoints:
                status, data = api(base, token, route)
                cases.append({"route":route, "schema":"public_api/v4/"+schema+".json", "http":status, "body":data})
            checks = ce_tools.validate_schemas(schemas, cases, env)
            report = {"target":args.label, "gitlab_ce":PIN, "checks":checks}
            if args.run_id is not None:
                report.update(run_id=args.run_id, round=args.round)
            if not args.base:
                with open(smoke.BINARY, "rb") as binary:
                    report.update(forge=git(forge, "rev-parse", "HEAD"), source_dirty=bool(git(forge, "status","--porcelain")),
                                  binary_sha256=hashlib.file_digest(binary,"sha256").hexdigest())
            (output/"report.json").write_text(json.dumps(report, indent=2)+"\n")
            for case in checks:
                print(case["schema"], case["http"], len(case["errors"]))
            return int(tuple(sorted(case["schema"] for case in checks)) != tuple(sorted(REST_SCHEMAS))
                       or any(case["errors"] or case["http"] != 200 for case in checks))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("forge", type=Path)
    parser.add_argument("upstream", type=ce_tools.schema_checkout)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--label", default="forge")
    parser.add_argument("--run-id", help="Paired candidate run ID")
    parser.add_argument("--round", choices=("A", "B"), help="Paired candidate round")
    parser.add_argument("--base", help="Existing disposable server; uses QA_USERNAME and QA_TOKEN")
    sys.exit(run(parser.parse_args()))
