"""Translate two upstream inherited-Developer pushes to a disposable GitCrab over HTTP."""
import argparse
import base64
from contextlib import chdir
import http.client
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile

import ledger
import projects_local as projects
import rest_client as client
import rest_local as local
import rspec
import rspec_inherited_local as fixture
import rspec_push as upstream

DENIAL = b"You are not allowed to push code to this project"
WIRE_BODY = DENIAL + b"."
DISCOVERY = "/" + fixture.GROUPS["parent"] + "/sample.git/info/refs?service=git-receive-pack"
PROJECT_NAMES = {"parent": "parent-group-project-to-test-user-access",
                 "subgroup": "sub-groupd-project-to-test-user-access"}
MESSAGE = "Add test.txt"


def content(group):
    return ("# This is a test project named " + PROJECT_NAMES[group]).encode()


def classify(result, remote=None):
    if result.returncode == 0:
        return "accepted"
    if result.returncode not in (1, 128):
        return "unknown"
    if DENIAL in result.stderr:
        return "denied"
    if result.returncode == 128 and remote is not None:
        # Git can render HTTP 404 as "repository '...' not found". Bind this
        # spelling to the exact fixture origin and corroborate it separately.
        lines = result.stderr.splitlines()
        if lines and lines[-1] in (f"fatal: repository '{remote}{suffix}' not found".encode()
                                   for suffix in ("", "/")):
            return "missing_repository"
    for status in (401, 403, 404):
        if f"returned error: {status}".encode() in result.stderr:
            return f"http_{status}"
    if b"[remote rejected]" in result.stderr:
        return "remote_rejected"
    return "unknown"


def receive_read(origin, token):
    """Observe the public parent's receive-pack advertisement as the subgroup Developer."""
    port = client.endpoint(origin)
    auth = local.git_ops._auth(fixture.NAMES["subgroup"], token)
    header, value = auth["GIT_CONFIG_VALUE_0"].split(": ", 1)
    ledger.require(header == "Authorization" and value.startswith("Basic "), "wrong transport")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=12)
    try:
        conn.request("GET", DISCOVERY, headers={header: value, "Accept": "*/*", "User-Agent": "git/2"})
        response = conn.getresponse()
        mime = (response.getheader("Content-Type") or "").partition(";")[0].strip().lower()
        body = response.read(4097)
        media = {"text/plain", "application/json", "application/x-git-receive-pack-advertisement"}
        labels = {WIRE_BODY: "ce_exact", DENIAL: "missing_period", b"Not found": "not_found",
                  b"Insufficient project permissions": "permission", b"Forbidden": "forbidden"}
        return dict(status=response.status, media=mime if mime in media else "other", body=labels.get(body, "other"))
    except http.client.HTTPException:
        raise OSError("incomplete Git advertisement") from None
    finally:
        conn.close()


def git_env(root, actor, token):
    env = local.git_ops._environment(root)
    env.update(GIT_ALLOW_PROTOCOL="http", GIT_DEFAULT_HASH="sha1")
    for role in ("AUTHOR", "COMMITTER"):
        env["GIT_" + role + "_NAME"] = fixture.NAMES[actor]
        env["GIT_" + role + "_EMAIL"] = fixture.NAMES[actor] + "@example.invalid"
    return env, env | local.git_ops._auth(fixture.NAMES[actor], token)


def clone(root, origin, tokens, actor, stage, base):
    client.endpoint(origin)
    group = fixture.target(actor)
    remote = local.git_ops._remote(origin.base, fixture.GROUPS[group] + "/sample")
    repo = root / (actor + "-" + stage)
    env, authenticated = git_env(root, actor, tokens[actor])
    local.git_ops._local(root, authenticated, "clone", "--template=", "--branch", "main", remote, str(repo))
    ledger.require(local.git_ops._local(repo, env, "remote", "get-url", "origin").strip() == remote.encode()
                   and local.git_ops._local(repo, env, "rev-parse", "HEAD").strip() == base.encode()
                   and (repo / "README.md").is_file(), "wrong clone")
    return repo, remote, env, authenticated


def push(root, origin, tokens, actor, base):
    repo, remote, env, authenticated = clone(root, origin, tokens, actor, "before", base)
    branch = "new_branch_" + secrets.token_hex(8)
    git = local.git_ops._local
    git(repo, env, "checkout", "-b", branch)
    (repo / "test.txt").write_bytes(content(fixture.target(actor)))
    git(repo, env, "add", "test.txt")
    git(repo, env, "commit", "-m", MESSAGE)
    tip = git(repo, env, "rev-parse", "HEAD").decode("ascii").strip()
    ledger.hexadecimal(tip, 40)
    ledger.require(git(repo, env, "rev-parse", "HEAD^").strip() == base.encode() and tip != base, "wrong parent")
    client.endpoint(origin)
    result = local.git_ops._git(repo, authenticated, "push", remote, branch + ":" + branch)
    return dict(branch=branch, base=base, tip=tip), dict(exit=result.returncode, decision=classify(result, remote))


def perform(root, origin, tokens, project_ids, before, report):
    proposals = {}
    for key, (line, actor) in upstream.MAPPING.items():
        group = fixture.target(actor)
        base = before[group]["main"]
        entry = report["cases"][key] = dict(line=line, membership=actor, operation="push")
        entry["reads"] = fixture.reads(origin, tokens[actor], group, project_ids[group], base)
        ledger.require(fixture.check_reads(entry["reads"]), "cannot establish project visibility")
        if actor == "subgroup":
            entry["receive_get"] = {"before": receive_read(origin, tokens[actor])}
        proposals[key], entry["push"] = push(root, origin, tokens, actor, base)
    return proposals


def file_matches(answer, branch, tip, group):
    row = answer["body"]
    return (answer["status"] == 200 and isinstance(row, dict) and row.get("file_path") == "test.txt"
            and row.get("ref") == branch and row.get("encoding") == "base64" and row.get("commit_id") == tip
            and isinstance(row.get("content"), str)
            and "".join(row["content"].split()) == base64.b64encode(content(group)).decode())


def readback(root, origin, tokens, project_ids, proposals, report, stage):
    heads = fixture.refs(root, origin, tokens)
    git = local.git_ops._local
    for key, (_, actor) in upstream.MAPPING.items():
        group = fixture.target(actor)
        proposal = proposals[key]
        branch, tip, base = proposal["branch"], proposal["tip"], proposal["base"]
        want = {"main": base}
        if actor == "parent":
            want[branch] = tip
        observation = report["cases"][key][stage] = dict(owner_heads=heads[group] == want)
        observation["reads"] = fixture.reads(origin, tokens[actor], group, project_ids[group], base)
        repo, _, env, _ = clone(root, origin, tokens, actor, stage, base)
        refs = git(repo, env, "for-each-ref", "--format=%(objectname) %(refname)", "refs/remotes/origin/")
        branches = {}
        for pair in refs.decode("ascii").splitlines():
            sha, ref = pair.split()
            if ref != "refs/remotes/origin/HEAD":
                branches[ref.removeprefix("refs/remotes/origin/")] = sha
        observation["actor_heads"] = branches == want
        ref = "refs/remotes/origin/" + branch
        if actor == "parent":
            observation["git_content"] = (branches.get(branch) == tip
                                          and git(repo, env, "rev-parse", ref + "^").strip() == base.encode()
                                          and git(repo, env, "log", "-1", "--format=%s", ref).strip() == MESSAGE.encode()
                                          and git(repo, env, "show", ref + ":test.txt") == content(group))
            path = f"/api/v4/projects/{project_ids[group]}/repository/files/test.txt?ref={branch}"
            answer = client.exchange(origin, tokens[actor], path)
            observation["api_content"] = file_matches(answer, branch, tip, group)
        else:
            observation["no_new_branch"] = branch not in heads[group] and branch not in branches
            if stage == "restart":
                report["cases"][key]["receive_get"]["restart"] = receive_read(origin, tokens[actor])
    return heads


def verdict(report):
    ledger.require(report["cases"].keys() == upstream.MAPPING.keys(), "missing inherited pushes")
    matched = fixture.flags(report, "stable_refs")
    for key, (line, actor) in upstream.MAPPING.items():
        row = report["cases"][key]
        result = row["push"]
        known = ("accepted", "denied", "http_401", "http_403", "http_404", "remote_rejected")
        if actor == "subgroup":
            readings = row["receive_get"]
            ledger.require(readings.keys() == {"before", "restart"} and all(
                isinstance(item, dict) and item.keys() == {"status", "media", "body"}
                and type(item["status"]) is int and item["status"] in (200, 403, 404)
                and isinstance(item["media"], str) and isinstance(item["body"], str)
                for item in readings.values()),
                "incomplete Git discovery")
            matched &= all(item == dict(status=403, media="text/plain", body="ce_exact") for item in readings.values())
            if result["exit"] == 128 and all(item["status"] == 404 for item in readings.values()):
                known += ("missing_repository",)
        ledger.require(type(result["exit"]) is int and result["decision"] in known,
                       "unknown transport outcome")
        expected = (result["exit"] == 0 and result["decision"] == "accepted" if actor == "parent"
                    else result["exit"] in (1, 128) and result["decision"] == "denied")
        ledger.require(type(row["line"]) is int
                       and (row["line"], row["membership"], row["operation"]) == (line, actor, "push")
                       and fixture.check_reads(row["reads"]), "unverified actor or scenario")
        matched &= expected
        for stage in ("initial", "restart"):
            state = row[stage]
            fields = ("git_content", "api_content") if actor == "parent" else ("no_new_branch",)
            matched &= fixture.check_reads(state["reads"])
            matched &= fixture.flags(state, "owner_heads", "actor_heads", *fields)
    return "local_match" if matched else "difference"


def run(report, binary):
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    ledger.require(pg.startswith("17."), "PostgreSQL 17 required")
    report.update(stage="postgres", postgres=pg, git=subprocess.check_output(
        ["git", "--version"], env=env, text=True).strip())
    with tempfile.TemporaryDirectory(prefix="t01git-") as work, chdir(work):
        root = Path(work)
        ledger.require(shutil.disk_usage(root).free >= 750 << 20, "insufficient space")
        env.update(HOME=work, TMPDIR=work, LC_ALL="C", TZ="UTC", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with local.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            report["stage"] = "accounts"
            tokens = {role: local.smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                      for role, name in fixture.NAMES.items()}
            port = 0
            for stage in ("initial", "restart"):
                report["stage"] = stage
                with local.smoke.application(root, env, with_process=True, binary=binary, port=port) as (base, child):
                    origin = local.Local(base, child)
                    ledger.require(projects.binary_digest(f"/proc/{child.pid}/exe") == report["binary_sha256"],
                                   "wrong binary")
                    if stage == "initial":
                        report["stage"] = "groups"
                        port = client.endpoint(origin)
                        previous = child.pid
                        ids = fixture.actors(origin, tokens)
                        groups, project_ids = fixture.seed(origin, tokens, ids)
                    else:
                        ledger.require(previous != child.pid and client.endpoint(origin) == port, "invalid restart")
                    report["stage"] = stage + "_membership"
                    fixture.verify(origin, tokens, ids, groups, project_ids)
                    if stage == "initial":
                        report["stage"] = "before"
                        before = fixture.refs(root, origin, tokens)
                        ledger.require(all(set(r) == {"main"} for r in before.values()), "unverified baseline")
                        report["stage"] = "push"
                        proposals = perform(root, origin, tokens, project_ids, before, report)
                    report["stage"] = stage + "_readback"
                    heads = readback(root, origin, tokens, project_ids, proposals, report, stage)
                    if stage == "initial":
                        after = heads
                    else:
                        report["stable_refs"] = after == heads
                ledger.require(child.poll() is not None, "receiver still running")
    report.update(stage="done", outcome=verdict(report))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    if (args.out.is_symlink() or args.out.exists() or any(
            args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.scope))
            or any(os.environ.get(k) for k in ("DATABASE_URL", "FORGE_REPOS", "BASE_URL"))):
        parser.error("use an isolated process and fresh output outside source trees")
    os.umask(0o077)
    report = dict(stage="pins", mode="translated_cli_http", paired=False, behavioral_passes=0, cases={},
                  outcome="blocked", ce_sha=ledger.CE, source_blob=upstream.inherited.BLOB, blocked_legs=list(ledger.LEGS))
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        ledger.require(projects.binary_digest(binary) == args.binary_sha256, "wrong binary")
        scope, plan = rspec.read_plan(args.scope)
        ledger.require(all(plan[name]["ce_blob"] == upstream.inherited.BLOB for name in upstream.MAPPING),
                       "changed QA source")
        report.update(binary_sha256=args.binary_sha256, source_sha=args.source_sha, plan_sha256=scope["plan_sha256"],
                      scope_approved=scope["approved"], scope_gitcrab_sha=scope["gitcrab_sha"],
                      driver_sha256=ledger.digest(Path(__file__).read_bytes()),
                      fixture_sha256=ledger.digest(Path(fixture.__file__).read_bytes()))
        run(report, binary)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        report["outcome"] = "blocked"
        report["failure"] = type(error).__name__
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(ledger.encode(report).decode().strip())
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    raise SystemExit(main())
