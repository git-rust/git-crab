"""Private W07 smoke run on one synthetic GitCrab and its own temporary database."""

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
import pipelines as p
import pipelines_schedule as schedule
import pipelines_contract as c
import rest
import rest_client as client
import rest_local as local


def exchange(origin, tokens):
    def send(role, method, path, data):
        ledger.require(
            role in tokens
            and method in ("GET", "POST", "PUT", "DELETE")
            and path.startswith("/api/v4/")
            and "#" not in path
            and ".." not in path,
            "unexpected W07 call",
        )
        if method in ("GET", "POST"):
            ledger.require((method == "GET") == (data is None), "wrong request body")
            return client.exchange(origin, tokens[role], path, data)
        if method == "PUT":
            ledger.require(isinstance(data, dict) and "/pipeline_schedules/" in path, "unexpected update")
            code, headers, raw = client.resource_exchange(origin, tokens[role], method, path, data)
            return dict(status=code, headers=headers, body=ledger.decode(raw), transport=True)
        ledger.require(role == "owner" and data is None, "missing body or actor")
        conn = http.client.HTTPConnection("127.0.0.1", client.endpoint(origin), timeout=12)
        try:
            conn.request(
                method,
                path,
                None,
                {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "PRIVATE-TOKEN": tokens[role],
                },
            )
            response = conn.getresponse()
            raw = response.read(client.BOUND + 1)
            ledger.require(len(raw) <= client.BOUND, "oversized body")
            try:
                body = ledger.decode(raw)
            except ValueError:
                body = None
            return dict(
                status=response.status,
                headers={"content-type": response.getheader("content-type")},
                body=body,
                empty=not raw,
                transport=True,
            )
        finally:
            conn.close()

    return send


def register(repo, directory, *, schedule_state=False):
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
    anchors = schedule.RULES if schedule_state else c.RULES
    for rule, (path, line, token) in anchors.items():
        raw = rest.git_blob(repo, ce.PIN, path)
        ledger.require(token in raw.decode().splitlines()[line - 1], "changed CE spec")
        rules[rule] = dict(path=path, line=line, blob=tree[path])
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
            if kind == "rest" and key == c.ROUTES["jobs"]:
                ledger.require(row["domain"] == "W07R", "lost W07R read dependency")
                group = borrowed
            elif row["domain"] == "W07":
                group = ids.setdefault(kind, {})
            else:
                continue
            ledger.require(key not in group, "duplicate W07 identity")
            if kind == "rest":
                ledger.require(
                    key in routes
                    and row["suite"] == "T02"
                    and row["disposition"] == "required"
                    and row["required_legs"] == list(ledger.LEGS),
                    "invalid W07 REST binding",
                )
            group[key] = row["required_legs"]
    ledger.require(
        dict(counts) == scope["counts"]
        and checksum.hexdigest() == scope["plan_sha256"]
        and set(c.ROUTES.values()) <= ids["rest"].keys() | borrowed.keys(),
        "incomplete F01 plan",
    )
    return dict(
        assigned=ids,
        supplemental_w07r=borrowed,
        rules=rules,
        scope_approved=scope["approved"],
        scope_gitcrab_sha=scope["gitcrab_sha"],
        plan_sha256=checksum.hexdigest(),
    )


def binary_digest(binary):
    with open(binary, "rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def setup(origin, tokens, ids, *, schedule_state=False):
    name = "pipeline-qa"

    def post(path, data):
        return local.api(origin, tokens["owner"], path, data)

    result = post(
        "/projects",
        dict(
            name=name,
            visibility="private",
            auto_devops_enabled=False,
            initialize_with_readme=True,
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
    if schedule_state:
        membership = dict(user_id=ids["maintainer"], access_level=40)
        ledger.require(
            c.matches(post(path + "/members", membership), dict(id=ids["maintainer"], access_level=40)),
            "wrong maintainer role",
        )
        return pid, None
    actions = [
        dict(action="create", file_path=path, content=src)
        for path, src in ((".gitlab-ci.yml", c.ROOT), ("ci/check.yml", c.INCLUDE))
    ]
    commit = post(
        path + "/repository/commits",
        dict(branch="main", commit_message="Define inert graph", actions=actions),
    )
    ledger.hexadecimal(commit["id"], 40)
    return pid, commit["id"]


def run(output, binary, *, schedule_state=False):
    env = {k: os.environ[k] for k in ("PATH", "PGSHAREDIR", "LD_LIBRARY_PATH") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    ledger.require(pg.startswith("17."), "PostgreSQL 17 required")
    output.update(stage="postgres", postgres=pg)
    with tempfile.TemporaryDirectory(prefix="w07-") as work, chdir(work):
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
            for stage in ("initial", "restart"):
                output["stage"] = stage
                with local.smoke.application(
                    root, env, with_process=True, binary=binary, port=port
                ) as (base, child):
                    origin = local.Local(base, child)
                    ledger.require(
                        binary_digest(f"/proc/{child.pid}/exe") == output["binary_sha256"],
                        "wrong server",
                    )
                    ids = local.check_actors(origin, tokens)
                    if stage == "initial":
                        port = client.endpoint(origin)
                        previous = child.pid
                        pid, commit = setup(origin, tokens, ids, schedule_state=schedule_state)
                        http = exchange(origin, tokens)
                        if schedule_state:
                            journey = schedule.Schedule(http, ids, pid, local.NAMES)
                        else:
                            journey = p.Journey(http, ids, pid, commit)
                        output["steps"] = journey.rows
                        journey.seed()
                    else:
                        ledger.require(
                            port == client.endpoint(origin)
                            and previous != child.pid
                            and ids == journey.ids,
                            "wrong restart",
                        )
                        journey.http = exchange(origin, tokens)
                    journey.verify(stage + ".verify")
                    if schedule_state:
                        check_storage(output, root, env, journey, stage)
                        if stage == "restart":
                            journey.resume()
                            check_storage(output, root, env, journey, "final")
                ledger.require(child.poll() is not None, "child alive")
    output.update(
        stage="finished",
        summary=summarize(output["steps"]),
        restart_drift=drift(output["steps"]),
        requested_routes=sorted(
            {step["route"] for step in output["steps"] if step["status"] != "blocked"}
        ),
    )


def check_storage(output, root, env, journey, stage):
    import admin_local

    pg = dict(env, PGHOST=str(root/"socket"), PGDATABASE="postgres", PGCONNECT_TIMEOUT="2")
    admin_local.verify_database(root, pg)
    witness = admin_local.pg(pg, """
        SELECT json_build_object('schedules', (SELECT json_agg(json_build_object(
            'id', id, 'owner', owner, 'active', active, 'cron', cron, 'cron_timezone', cron_timezone,
            'description', description, 'ref', reference, 'next_run_at', next_run_at,
            'created_at', created_at, 'updated_at', updated_at
        )) FROM ci_pipeline_schedules),
        'plays', (SELECT count(*) FROM ci_pipeline_schedule_plays),
        'pipelines', (SELECT count(*) FROM ci_pipelines), 'jobs', (SELECT count(*) FROM ci_jobs))
    """)
    valid = journey.storage_matches(ledger.decode(witness))
    output.setdefault("storage", {})[stage] = valid
    journey.ready = journey.ready and valid


def summarize(rows):
    return Counter(
        "blocked"
        if row["status"] == "blocked"
        else "difference"
        if row["differences"]
        else "observed"
        for row in rows
    )


def drift(rows):
    # Compare the same checks, including stable known differences, on both processes.
    def select(prefix):
        return {
            r["selector"].removeprefix(prefix): {k: v for k, v in r.items() if k != "selector"}
            for r in rows
            if r["selector"].startswith(prefix)
        }

    before = select("initial.verify.")
    after = select("restart.verify.")
    ledger.require(before and before.keys() == after.keys(), "incomplete restart")
    return sorted(key for key in before if ledger.encode(before[key]) != ledger.encode(after[key]))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "scope", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--schedule-state", action="store_true", help="check inactive schedules and ownership")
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
        behavioral_passes=0,
        blocked_legs=list(ledger.LEGS),
        stage="pins",
    )
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        ledger.require(binary_digest(binary) == args.binary_sha256, "wrong binary")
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
        if args.schedule_state:
            output["mode"] = "schedule_state"
        output.update(register(args.ce_source, args.scope, schedule_state=args.schedule_state))
        run(output, binary, schedule_state=args.schedule_state)
    except Exception as exc:
        output["fault"] = type(exc).__name__
    with args.out.open("xb") as file:
        file.write(ledger.encode(output))
    print("W07 single-engine", output["stage"], output.get("summary", "incomplete"))
    if "fault" in output:
        return 2
    return int(
        bool(
            output["summary"]["difference"]
            or output["summary"]["blocked"]
            or output["restart_drift"]
            or (args.schedule_state and output.get("storage") != dict(initial=True, restart=True, final=True))
        )
    )


if __name__ == "__main__":
    sys.exit(main())
