"""Private W02 smoke run on one synthetic GitCrab and its own temporary database."""

import argparse
from contextlib import chdir
from collections import Counter
import hashlib
import http.client
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile

import ce_sources as ce
import ledger
import projects as p
import projects_access as access
import projects_shares as share
import projects_policy as policy
import rest
import rest_client as client
import rest_local as local


def exchange(origin, tokens, *, member_id=None, requests=None, shares=None):
    def send(role, method, path, data):
        ledger.require(
            role in tokens
            and method in ("GET", "POST", "PUT", "DELETE")
            and path.startswith("/api/v4/")
            and "#" not in path
            and ".." not in path,
            "unexpected W02 call",
        )
        if method in ("GET", "POST"):
            ledger.require((method == "GET") == (data is None), "wrong request body")
            return client.exchange(origin, tokens[role], path, data)
        if method == "DELETE":
            ledger.require(
                tokens[role] and data is None and (
                    role == "owner" and (
                        p.identifier(member_id)
                        and re.fullmatch(rf"/api/v4/(groups|projects)/[1-9][0-9]*/members/{member_id}", path)
                        or requests is not None and requests.can_decline(path)
                    )
                    or shares is not None and shares.allowed(role, path)
                ),
                "only remove the fixture membership, request or share",
            )
        else:
            ledger.require(tokens[role] and data, "missing PUT body or actor")
        conn = http.client.HTTPConnection(
            "127.0.0.1", client.endpoint(origin), timeout=12
        )
        try:
            conn.request(
                method,
                path,
                None if data is None else ledger.encode(data),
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
                empty=not raw,
                headers={"content-type": response.getheader("content-type")},
                body=body,
                transport=True,
            )
        finally:
            conn.close()

    return send


def register(repo, directory, *, membership=False, access_requests=False, shares=False, runner_policy=False):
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
    anchors = p.RULES | p.MEMBER_RULES if membership or access_requests or shares else p.RULES
    if access_requests:
        anchors = anchors | access.RULES
    if shares:
        anchors = anchors | share.RULES
    if runner_policy:
        anchors = anchors | policy.RULES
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
            if runner_policy and kind == "rest" and key in p.RUNNER_ROUTES:
                ledger.require(row["domain"] == "W07R", "lost W07R dependency")
                group = borrowed
            elif row["domain"] == "W02":
                group = ids.setdefault(kind, {})
            else:
                continue
            ledger.require(key not in group, "duplicate W02 identity")
            if kind == "rest":
                ledger.require(
                    key in routes
                    and row["suite"] == "T02"
                    and row["disposition"] == "required"
                    and row["required_legs"] == list(ledger.LEGS),
                    "invalid W02 REST binding",
                )
            group[key] = row["required_legs"]
    ledger.require(
        dict(counts) == scope["counts"]
        and checksum.hexdigest() == scope["plan_sha256"]
        and p.ROUTES <= ids["rest"].keys()
        and (not runner_policy or p.RUNNER_ROUTES == borrowed.keys()),
        "incomplete F01 plan",
    )
    return dict(
        assigned=ids,
        rules=rules,
        **({"supplemental_w07r": borrowed} if runner_policy else {}),
        scope_approved=scope["approved"],
        scope_gitcrab_sha=scope["gitcrab_sha"],
        plan_sha256=checksum.hexdigest(),
    )


def binary_digest(binary):
    with open(binary, "rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def run(output, binary, *, membership=False, access_requests=False, shares=False, runner_policy=False):
    membership = membership or access_requests or shares
    env = {
        k: os.environ[k]
        for k in ("PATH", "PGSHAREDIR", "LD_LIBRARY_PATH")
        if k in os.environ
    }
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[
        2
    ]
    ledger.require(pg.startswith("17."), "PostgreSQL 17 required")
    output.update(stage="postgres", postgres=pg)
    with tempfile.TemporaryDirectory(prefix="w02-") as work, chdir(work):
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
                role: local.smoke.run(binary, "create-user", name, env=env)
                .stdout.decode()
                .strip()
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
                        binary_digest(f"/proc/{child.pid}/exe")
                        == output["binary_sha256"],
                        "wrong server",
                    )
                    ids = local.check_actors(origin, tokens)
                    if stage == "initial":
                        port = client.endpoint(origin)
                        previous = child.pid
                        journey = p.Journey(exchange(origin, tokens), ids)
                        output["steps"] = journey.rows
                        journey.seed()
                        if membership:
                            lifecycle = p.Membership(journey, local.NAMES["maintainer"])
                            journey.http = exchange(origin, tokens, member_id=lifecycle.uid)
                            lifecycle.seed()
                        if access_requests:
                            queues = access.Requests(journey, local.NAMES)
                            journey.http = exchange(origin, tokens, requests=queues)
                            queues.seed()
                        if shares:
                            links = share.Shares(journey, local.NAMES["maintainer"])
                            journey.http = exchange(origin, tokens, shares=links)
                            links.seed()
                        if runner_policy:
                            runner = policy.Policy(journey)
                            runner.seed()
                    else:
                        ledger.require(
                            port == client.endpoint(origin)
                            and previous != child.pid
                            and ids == journey.ids,
                            "wrong restart",
                        )
                        journey.http = exchange(origin, tokens)
                    journey.verify(stage + ".verify")
                    if membership:
                        lifecycle.verify(stage + ".verify")
                    if access_requests:
                        queues.verify(stage + ".verify")
                    if shares:
                        links.verify(stage + ".verify")
                    if runner_policy:
                        runner.verify(stage + ".verify")
                ledger.require(child.poll() is not None, "child alive")
    if membership:
        rows = [r for r in output["steps"] if "membership" in r["selector"].split(".")]
        output["membership"] = summarize(rows)
    if access_requests:
        rows = [r for r in output["steps"] if "requests" in r["selector"].split(".")]
        output["access_requests"] = summarize(rows)
    if shares:
        rows = [r for r in output["steps"] if "shares" in r["selector"].split(".")]
        output["shares"] = summarize(rows)
    if runner_policy:
        rows = [r for r in output["steps"] if "policy" in r["selector"].split(".")]
        output["runner_policy"] = summarize(rows)
        output["instance_assignment"] = "unverified"
    output.update(
        stage="finished",
        summary=summarize(output["steps"]),
        restart_drift=drift(output["steps"]),
        requested_routes=sorted(
            {step["route"] for step in output["steps"] if step["status"] != "blocked"}
        ),
    )


def summarize(rows):
    return Counter(
        "blocked"
        if row["status"] == "blocked"
        else "difference"
        if row["differences"]
        else "review"
        if "review" in row
        else "observed"
        for row in rows
    )


def drift(rows):
    # Compare the same checks, including stable known differences, on both processes.
    def select(prefix):
        return {
            r["selector"].removeprefix(prefix): {
                k: v for k, v in r.items() if k != "selector"
            }
            for r in rows
            if r["selector"].startswith(prefix)
        }

    before = select("initial.verify.")
    after = select("restart.verify.")
    ledger.require(before and before.keys() == after.keys(), "incomplete restart")
    return sorted(
        key for key in before if ledger.encode(before[key]) != ledger.encode(after[key])
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "scope", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--membership", action="store_true", help="extend W02 with direct and inherited role changes")
    parser.add_argument("--access-requests", action="store_true", help="include --membership and access-request decisions")
    parser.add_argument("--shares", action="store_true", help="include --membership and shared group and project access")
    parser.add_argument("--runner-policy", action="store_true", help="probe disabled builds and runner type filters")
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
        options = dict(membership=args.membership, access_requests=args.access_requests,
                       shares=args.shares, runner_policy=args.runner_policy)
        output.update(register(args.ce_source, args.scope, **options))
        run(output, binary, **options)
    except Exception as exc:
        output["fault"] = type(exc).__name__
    with args.out.open("xb") as file:
        file.write(ledger.encode(output))
    print("W02 single-engine", output["stage"], output.get("summary", "incomplete"))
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
