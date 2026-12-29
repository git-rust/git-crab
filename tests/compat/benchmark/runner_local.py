"""Private W07R smoke run on one synthetic GitCrab and its own temporary database."""

import argparse
from contextlib import chdir
from collections import Counter
import hashlib
import http.client
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import ce_sources as ce
import ledger
import pipelines_local as base_lab
import runner_data as d
import runner_protocol as p
import runner_retention as retention
import pipelines_contract as c
import rest
import rest_client as client
import rest_local as local


def exchange(origin, tokens):
    def send(role, method, path, data, headers):
        ledger.require(
            role in tokens
            and method in ("GET", "POST", "PUT", "PATCH", "DELETE")
            and path.startswith("/api/v4/")
            and "#" not in path
            and ".." not in path,
            "unexpected W07R call",
        )
        headers = dict(headers)
        if role != "anonymous":
            headers["PRIVATE-TOKEN"] = tokens[role]
        if isinstance(data, dict):
            headers["Content-Type"] = "application/json"
            data = ledger.encode(data)
        conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=12)
        try:
            conn.request(method, path, data, headers)
            reply = conn.getresponse()
            raw = reply.read(client.BOUND + 1)
            ledger.require(len(raw) <= client.BOUND, "oversized reply")
            fields = {
                k: reply.getheader(k)
                for k in (
                    "content-type",
                    "range",
                    "content-range",
                    "job-status",
                    "x-gitlab-trace-update-interval",
                )
            }
            return reply.status, fields, raw
        finally:
            conn.close()

    return send


def register(repo, directory, *, lifecycle=False):
    scope = ledger.decode(ledger.read_file(directory, "scope.lock.json"))
    ledger.require(
        scope["ce_sha"] == ce.PIN
        and scope["ce_version"] == ce.VERSION
        and type(scope["format_version"]) is int
        and scope["approved"] is (not scope["blockers"])
        and scope["inputs"][rest.CAPTURE] == rest.CAPTURE_SHA
        and scope["format_version"] == 1,
        "wrong CE scope",
    )
    ledger.hexadecimal(scope["gitcrab_sha"], 40)
    tree = ce.tree(repo)
    rules = {}
    anchors = d.RULES | retention.RULES if lifecycle else d.RULES
    for rule, (path, line, token) in anchors.items():
        raw = rest.git_blob(repo, ce.PIN, path)
        ledger.require(token in raw.decode().splitlines()[line - 1], "changed CE spec")
        # Workhorse is a supplementary source outside the F01 Rails inventory.
        if rule == "range":
            blob = subprocess.check_output(
                [*ce.git(repo), "rev-parse", ce.PIN + ":" + path], text=True
            ).strip()
            ledger.hexadecimal(blob, 40)
        else:
            blob = tree[path]
        rules[rule] = dict(path=path, line=line, blob=blob)
    capture = (ledger.ROOT / rest.CAPTURE).read_bytes()
    ledger.require(ledger.digest(capture) == rest.CAPTURE_SHA, "changed REST fixture")
    routes = {" ".join(pair) for pair in ledger.decode(capture)["routes"]}
    ids = {}
    borrowed = {}
    counts = Counter()
    checksum = hashlib.sha256()
    path = directory / "inventory.jsonl"
    ledger.require(path.is_file() and not path.is_symlink(), "missing scope")
    with path.open("rb") as stream:
        for raw in stream:
            checksum.update(raw)
            row = ledger.decode(raw)
            kind = row["kind"]
            counts[kind] += 1
            key = row["id"]
            if kind == "rest" and key == d.ROUTES["pipeline"]:
                ledger.require(row["domain"] == "W07", "lost W07 read dependency")
                group = borrowed
            elif row["domain"] == "W07R":
                group = ids.setdefault(kind, {})
            else:
                continue
            ledger.require(key not in group, "duplicate W07R identity")
            if kind == "rest":
                ledger.require(
                    key in routes
                    and row["suite"] == "T02"
                    and row["disposition"] == "required"
                    and row["required_legs"] == list(ledger.LEGS),
                    "invalid W07R REST binding",
                )
            group[key] = row["required_legs"]
    ledger.require(
        dict(counts) == scope["counts"]
        and checksum.hexdigest() == scope["plan_sha256"]
        and set(d.ROUTES.values()) <= ids["rest"].keys() | borrowed.keys(),
        "incomplete F01 plan",
    )
    return dict(
        assigned=ids,
        supplemental_w07=borrowed,
        rules=rules,
        scope_approved=scope["approved"],
        scope_gitcrab_sha=scope["gitcrab_sha"],
        plan_sha256=checksum.hexdigest(),
    )


def setup(origin, tokens, ids, root, *, lifecycle=False):
    name = "runner-qa"

    def post(path, data):
        return local.api(origin, tokens["owner"], path, data)

    result = post(
        "/projects",
        dict(
            name=name,
            visibility="private",
            auto_devops_enabled=False,
            initialize_with_readme=False,
            default_branch="main",
        ),
    )
    ledger.require(
        c.matches(result, dict(visibility="private", path_with_namespace=local.OWNER + "/" + name))
        and c.positive(result.get("id")),
        "invalid private fixture",
    )
    pid = result["id"]
    path = f"/projects/{pid}"
    membership = dict(user_id=ids["reporter"], access_level=20)
    ledger.require(
        c.matches(post(path + "/members", membership), dict(id=ids["reporter"], access_level=20)),
        "wrong role",
    )
    if lifecycle:
        code, _, raw = client.resource_exchange(
            origin, tokens["owner"], "PUT", "/api/v4" + path, dict(keep_latest_artifact=False)
        )
        expected = dict(id=pid, visibility="private", keep_latest_artifact=False)
        ledger.require(code == 200 and c.matches(ledger.decode(raw), expected)
                       and c.matches(local.api(origin, tokens["owner"], path), expected), "project retention")
    cwd = root / "push"
    cwd.mkdir()
    git = local.git_ops
    env = git._environment(cwd)
    git._local(cwd, env, "init", "--template=", "-b", "main")
    (cwd / ".gitlab-ci.yml").write_text(d.RETENTION_CONFIG if lifecycle else d.CONFIG)
    git._local(cwd, env, "add", ".gitlab-ci.yml")
    git._local(cwd, env, "commit", "-m", "Inert tasks")
    commit = git._local(cwd, env, "rev-parse", "HEAD").decode("ascii").strip()
    ledger.hexadecimal(commit, 40)
    url = git._remote(origin.base, local.OWNER + "/" + name)
    local.remote(origin, tokens["owner"], cwd, "push", url, "main")
    return pid, commit


def run(output, binary, *, lifecycle=False):
    env = {k: os.environ[k] for k in ("PATH", "PGSHAREDIR", "LD_LIBRARY_PATH") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    ledger.require(pg.startswith("17."), "PostgreSQL 17 required")
    output.update(stage="postgres", postgres=pg)
    with tempfile.TemporaryDirectory(prefix="w7r-") as work, chdir(work):
        root = Path(work)
        env.update(
            HOME=work,
            TMPDIR=work,
            TZ="UTC",
            LC_ALL="C",
            FORGE_GRAVATAR_ENABLED="false",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
        )
        with local.smoke.cluster(root, env) as db:
            env["DATABASE_URL"] = db
            output["stage"] = "accounts"
            tokens = {
                role: local.smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                for role, name in local.NAMES.items()
            }
            tokens["anonymous"] = ""
            port = 0
            processes = set()
            stages = ["assignment", "initial", "restart"]
            if lifecycle:
                stages.append("erased")
            for stage in stages:
                output["stage"] = stage
                with local.smoke.application(
                    root, env, with_process=True, binary=binary, port=port
                ) as (base, child):
                    origin = local.Local(base, child)
                    ledger.require(
                        base_lab.binary_digest(f"/proc/{child.pid}/exe") == output["binary_sha256"],
                        "wrong server",
                    )
                    ids = local.check_actors(origin, tokens)
                    if stage == "assignment":
                        port = client.endpoint(origin)
                        actors = ids
                        pid, commit = setup(origin, tokens, ids, root, lifecycle=lifecycle)
                        journey = p.Lab(exchange(origin, tokens), pid, commit)
                        output["steps"] = journey.rows
                        artifacts = retention.Lifecycle(journey) if lifecycle else None
                        journey.seed()
                    else:
                        ledger.require(
                            port == client.endpoint(origin)
                            and child.pid not in processes
                            and ids == actors,
                            "wrong restart",
                        )
                        journey.http = exchange(origin, tokens)
                        if stage == "initial":
                            (artifacts or journey).resume()
                        if stage != "erased":
                            journey.verify(stage + ".verify")
                            if artifacts is not None:
                                artifacts.verify(stage + ".verify")
                        if artifacts is not None and stage == "restart":
                            artifacts.erase()
                            artifacts.verify("erase.verify", erased=True)
                        if stage == "erased":
                            artifacts.verify("reopen.verify", erased=True)
                        if stage == stages[-1]:
                            journey.cleanup()
                    processes.add(child.pid)
                ledger.require(child.poll() is not None, "child alive")
    output.update(
        stage="finished",
        summary=base_lab.summarize(output["steps"]),
        restart_drift=base_lab.drift(output["steps"]),
        requested_routes=sorted(
            {step["route"] for step in output["steps"] if step["status"] != "blocked"}
        ),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "scope", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--artifact-lifecycle", action="store_true", help="exercise keep, expiry and job erasure")
    args = parser.parse_args()
    if (
        args.out.exists()
        or args.out.is_symlink()
        or any(
            args.out.resolve().is_relative_to(root.resolve())
            for root in (ledger.ROOT, args.ce_source, args.scope)
        )
        or any(os.environ.get(k) for k in ("DATABASE_URL", "FORGE_REPOS", "BASE_URL"))
    ):
        parser.error("use an isolated process and fresh output outside source trees")
    os.umask(0o077)
    output = dict(
        ce_sha=ce.PIN,
        ce_version=ce.VERSION,
        paired=False,
        executor="none",
        runner="protocol-only",
        skipped=["official-runner", "execution", "worker-recovery", "conversion", "rollback"],
        behavioral_passes=0,
        blocked_legs=list(ledger.LEGS),
        stage="pins",
    )
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        ledger.require(base_lab.binary_digest(binary) == args.binary_sha256, "wrong binary")
        driver = subprocess.check_output(
            ["git", "-C", ledger.ROOT, "rev-parse", "HEAD"], text=True
        ).strip()
        dirty = subprocess.check_output(
            ["git", "-C", ledger.ROOT, "status", "--porcelain", "--", "tests"]
        )
        output.update(
            source_sha_declared=args.source_sha,
            binary_sha256=args.binary_sha256,
            driver_sha=driver,
            driver_dirty=bool(dirty),
        )
        if args.artifact_lifecycle:
            output["mode"] = "artifact_lifecycle"
        output.update(register(args.ce_source, args.scope, lifecycle=args.artifact_lifecycle))
        run(output, binary, lifecycle=args.artifact_lifecycle)
    except Exception as exc:
        output["fault"] = type(exc).__name__
    with args.out.open("xb") as file:
        file.write(ledger.encode(output))
    print("W07R single-engine", output["stage"], output.get("summary", "incomplete"))
    if "fault" in output:
        return 2
    return int(
        bool(
            output["summary"]["difference"]
            or output["summary"]["blocked"]
            or output["restart_drift"]
        )
    )


if __name__ == "__main__":
    sys.exit(main())
