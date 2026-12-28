"""Run W01 on two synthetic application users in a disposable local PostgreSQL 17 cluster."""

import argparse
import contextlib
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import ledger
import rest_client
import rest_local
import users

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "db_swap"))
import client


def observe(origin, tokens, role, method, path, payload=None):
    if (method == "PUT" and (path != "/user/preferences" or role != "owner")) or method not in ("GET", "PUT"):
        raise ValueError("outside ordinary W01 actions")
    rest_client.endpoint(origin)
    return client.request(origin.base, tokens[role], method, path, payload, timeout=15)


def actors(origin, tokens):
    ids = {}
    for role, name in users.ACTORS.items():
        status, _, account = observe(origin, tokens, role, "GET", "/user")
        if (status != 200 or not isinstance(account, dict) or account.get("username") != name
                or type(account.get("id")) is not int or account["id"] <= 0 or account["id"] in ids.values()
                or account.get("is_admin", False) is not False):
            raise ValueError("unexpected ordinary fixture")
        ids[role] = account["id"]
    return ids


def execute(stage, request, ids, schemas, records, state):
    """Keep only contract differences and selected status codes. Never serialize account data."""
    if stage not in users.ACTIVE:
        raise ValueError("unsupported phase")
    for row in users.plan():
        if stage not in row["stages"]:
            continue
        name = row["case_id"]
        method, path = users.target(row, ids)
        response = request(row["role"], method, path, row["payload"])
        status, _, body = response
        result = users.assess(row, *response, ids, schemas)
        result["stage"] = stage
        if status == 200 and row["route"] in (users.READ, users.WRITE) and isinstance(body, dict):
            if row["role"] == "peer":
                snapshot = ledger.encode(body)
                if state.setdefault("peer", snapshot) != snapshot:
                    result["differences"].append("peer_changed")
            elif name == "w01.diff.write":
                if type(body.get("id")) is int and body["id"] > 0:
                    state["id"] = body["id"]
                else:
                    result["differences"].append("missing_preference_id")
            elif "id" in state and (type(body.get("id")) is not int or state["id"] != body["id"]):
                result["differences"].append("changed_preference_id")
        if method == "PUT" and row["status"] == 200:
            state[name] = not result["differences"]
        dependencies = {
            "w01.diff.read": ("w01.diff.write",),
            "w01.saved": ("w01.diff.write", "w01.tone.dark"),
            "w01.restart.read": ("w01.restart.write",),
        }
        if name.startswith("w01.tone.") and name.endswith(".read"):
            dependencies[name] = (name.removesuffix(".read"),)
        if any(not state.get(write) for write in dependencies.get(name, ())):
            result["dependency"] = "write_failed"
        if name == "w01.saved" and status == 200 and isinstance(body, dict):
            if stage == "seed":
                state["before"] = ledger.encode(body)
            elif state.get("before") != ledger.encode(body):
                result["differences"].append("restart_changed")
        result["outcome"] = ("blocked" if result.get("dependency") else
                             "difference" if result["differences"] else "local_match")
        records.append(result)


def complete(records):
    expected = [(stage, item["case_id"]) for stage in users.ACTIVE
                for item in users.plan() if stage in item["stages"]]
    if [(item["stage"], item["case_id"]) for item in records] != expected:
        raise ValueError("incomplete W01 run")
    return "local_match" if all(item["outcome"] == "local_match" for item in records) else "difference"


def diagnostic(report, binary, schemas):
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    if not pg.startswith("17."):
        raise ValueError("PostgreSQL 17 required")
    report.update(postgres=pg, stage="postgres")
    with tempfile.TemporaryDirectory(prefix="w01-") as work, contextlib.chdir(work):
        root = Path(work)
        env.update(HOME=work, TMPDIR=work, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with rest_local.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            report["stage"] = "setup"
            setup = rest_local.smoke.run(binary, "create-user", "w01setup", env=env).stdout.decode().strip()
            rest_local.smoke.run(binary, "grant-instance-admin", "w01setup", env=env)
            port, previous, state = 0, None, {}
            for stage in users.ACTIVE:
                report["stage"] = stage
                with rest_local.smoke.application(root, env, with_process=True, binary=binary, port=port) as server:
                    origin = rest_local.Local(*server)
                    port = rest_client.endpoint(origin)
                    if stage == "seed":
                        issued = client.token_set(origin.base, setup)
                        tokens = {"owner": issued["owner"], "peer": issued["reader"], "anonymous": ""}
                        del issued, setup
                        ids = actors(origin, tokens)
                    elif (previous.poll() is None or previous.pid == origin.child.pid
                          or ids != actors(origin, tokens)):
                        raise ValueError("restart or identity unavailable")
                    previous = origin.child

                    def request(role, method, path, payload):
                        return observe(origin, tokens, role, method, path, payload)

                    execute(stage, request, ids, schemas, report["records"], state)
    report.update(stage="finished", outcome=complete(report["records"]))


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
        parser.error("use an isolated process and fresh destination outside both source trees")
    os.umask(0o077)
    args.out.mkdir(mode=0o700)
    report = dict(mode="single_engine", outcome="blocked", stage="pins", paired=False, behavioral_passes=0,
                  blocked_legs=list(ledger.LEGS), ce_sha=ledger.CE, records=[])
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        with binary.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != args.binary_sha256:
                raise ValueError("unexpected binary")
        schemas = users.sources(args.ce_source)
        git = ["git", "-C", ledger.ROOT]
        driver = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output([*git, "status", "--porcelain", "--",
                                         "tests/compat/benchmark", "tests/compat/db_swap", "tests/smoke.py"])
        profile = users.profile()
        list(ledger.plan_steps(profile))
        for name, payload in (("profile.json", ledger.encode(profile)),
                              ("plan.json", ledger.encode(users.plan())),
                              ("review.jsonl", b"".join(ledger.encode(r) for r in users.reviews()))):
            (args.out / name).write_bytes(payload)
        report.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256, schemas=users.PINS,
                      driver_sha=driver, driver_dirty=bool(dirty), profile_sha256=ledger.digest(ledger.encode(profile)),
                      plan_sha256=ledger.digest(ledger.encode(users.plan())))
        diagnostic(report, binary, schemas)
    except Exception as error:
        report["fault"] = type(error).__name__
    (args.out / "status.json").write_bytes(ledger.encode(report))
    print("W01 single-engine", report["stage"], report["outcome"], len(report["records"]))
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
