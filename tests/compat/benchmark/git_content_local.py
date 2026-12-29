"""W03 single-engine Git HTTP push, pinned SSH clone and REST readback on loopback."""

import argparse
import contextlib
import http.client
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import clients
import clients_git as t05
import git_content as content
import ledger
import protected_refs as policy

git = t05.git_ops
LIMIT = 1024 * 1024


def get(proc, port, token, project, path, raw):
    if proc.poll() is not None or not 1024 <= port <= 65535:
        raise RuntimeError("lost application")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request("GET", f"/api/v4/projects/{project}/repository/{path}", headers={"PRIVATE-TOKEN": token})
        reply = conn.getresponse()
        headers = {k.lower(): v for k, v in reply.getheaders()}
        headers["content-type"] = headers.get("content-type", "").split(";")[0]
        body = reply.read(LIMIT + 1)
        if len(body) > LIMIT:
            raise ValueError("unexpected response size")
        if not raw and reply.status == 200:
            try:
                body = ledger.decode(body)
            except ValueError:
                body = None
        return reply.status, headers, body
    finally:
        conn.close()


def exercise(row, directory, proc, ports, key, tokens, pid):
    stage = row["stage"]
    src = directory / "source"
    clone = directory / ("clone-" + stage)
    owner = t05.environment(directory, "http", "owner", tokens)
    reporter = tokens["reporter"]
    http_remote = t05.discover(proc, ports, reporter, "http", pid)
    ssh_remote = f"ssh://git@127.0.0.1:{ports[1]}/{t05.OWNER}/probe-http.git"
    project = t05.api(proc, ports[0], reporter, f"/projects/{pid}")
    t05.check(project["ssh_url_to_repo"] == ssh_remote, "ssh_endpoint")
    env = git._environment(directory)

    def invoke(phase, cwd, config, *args, denied=False):
        if proc.poll() is not None:
            raise RuntimeError("lost application")
        result = git._git(cwd, config, *args)
        row["calls"].append(dict(phase=phase, exit=result.returncode))
        t05.check(t05.denial(result, "http") if denied else result.returncode == 0, "git_" + phase)
        return result.stdout

    if stage == "seed":
        initial = t05.environment(directory, "ssh", "reporter", tokens, initial=True)
        empty = invoke("empty", directory, initial, "ls-remote", "--refs", ssh_remote)
        t05.check(empty == b"", "nonempty_project")
    t05.pinned_host(directory, key)
    reader = t05.environment(directory, "ssh", "reporter", tokens)
    if stage != "restarted":
        content.commit(src, env, stage == "advanced")
    expected = content.graph(src, env, advanced=stage == "advanced")
    row["graph"] = expected
    if stage != "restarted":
        refs = sorted(expected["refs"]) if stage == "seed" else ["refs/heads/" + content.BRANCH]
        invoke("push", src, owner, "push", "--atomic", http_remote, *refs)
    invoke("clone", directory, reader, "clone", "--no-checkout", ssh_remote, str(clone))
    t05.check_origin(clone, env, ssh_remote)
    try:
        actual = content.graph(clone, env, advanced=stage == "advanced", clone=True)
    except RuntimeError as error:
        raise t05.Difference("unreadable_clone") from error
    t05.check(actual == expected, "clone_graph")
    restricted = t05.environment(directory, "http", "reporter", tokens)
    invoke("denied", clone, restricted, "push", http_remote, "HEAD:refs/heads/denied-" + stage, denied=True)
    remote = invoke("refs", clone, reader, "ls-remote", "--refs", "origin")
    wanted = sorted(f"{v}\t{k}".encode() for k, v in expected["refs"].items())
    t05.check(sorted(remote.splitlines()) == wanted, "changed_refs")
    row["git"] = "local_match"
    for name, path, contract in content.plan(expected):
        response = get(proc, ports[0], reporter, pid, path, isinstance(contract, bytes))
        differences = content.assess(name, contract, *response)
        row["api"].append(dict(case_id="w03." + name, status=response[0], differences=differences))


def run(report, binary, *, protected=False, fault=None):
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    if not pg.startswith("17."):
        raise ValueError("PostgreSQL 17 required")
    report.update(postgres=pg, stage="postgres")
    with tempfile.TemporaryDirectory(prefix="w03-") as work, contextlib.chdir(work):
        root = Path(work)
        directory = root / "content"
        directory.mkdir(mode=0o700)
        env.update(HOME=work, TMPDIR=work, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with t05.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            report["stage"] = "accounts"
            tokens = {role: t05.smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                      for role, name in t05.ROLES.items()}
            previous, ports = None, (0, 0)
            batches = policy.BATCHES if protected else (("seed",), ("restarted", "advanced"))
            for batch in batches:
                report["stage"] = batch[0]
                with t05.serve(binary, root, env, ports) as (proc, ports, key):
                    if previous is None:
                        t05.register(root, proc, ports, tokens)
                        fixture = t05.setup(directory, proc, ports, tokens, "http")
                        if protected:
                            report["commits"] = dict(main=fixture[1], topic=fixture[2])
                            actor = t05.api(proc, ports[0], tokens["reporter"], "/user")
                            fixture = (*fixture, actor["id"])
                    elif previous.poll() is None or proc.pid == previous.pid:
                        raise RuntimeError("unverified restart")
                    previous = proc
                    for stage in batch:
                        report["stage"] = stage
                        row = dict(stage=stage, calls=[], api=[], git="blocked")
                        report["results"].append(row)
                        if protected:
                            policy.exercise(row, directory, proc, ports, key, tokens, fixture, fault)
                        else:
                            exercise(row, directory, proc, ports, key, tokens, fixture[0])
    report["outcome"] = (policy.complete(report["results"], report["commits"]) if protected
                         else complete(report["results"]))
    report["stage"] = "finished"


def complete(rows):
    if [r["stage"] for r in rows] != list(content.STAGES):
        raise ValueError("incomplete W03 timeline")
    for row in rows:
        if row["git"] != "local_match" or [r["case_id"] for r in row["api"]] != ["w03." + k for k in content.CASES]:
            raise ValueError("incomplete W03 coverage")
        phases = ["clone", "denied", "refs"]
        if row["stage"] != "restarted":
            phases.insert(0, "push")
        if row["stage"] == "seed":
            phases.insert(0, "empty")
        if [r["phase"] for r in row["calls"]] != phases:
            raise ValueError("incomplete Git operations")
        t05.check(all(type(r["exit"]) is int and (r["exit"] > 0 if r["phase"] == "denied" else r["exit"] == 0)
                      for r in row["calls"]), "operation_status")
    t05.check(rows[0]["graph"] == rows[1]["graph"], "restart_changed")
    before, after = rows[1]["graph"], rows[2]["graph"]
    t05.check(before["seed"] == after["seed"] and before["tip"] != after["tip"], "unchanged_tip")
    t05.check(before["refs"] | {"refs/heads/" + content.BRANCH: after["tip"]} == after["refs"]
              and before["blobs"][before["seed"]] == after["blobs"][after["seed"]], "lost_history")
    difference = any(r["status"] != 200 or r["differences"] for row in rows for r in row["api"])
    return "difference" if difference else "local_match"


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("binary", "ce-source", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--protected-refs", action="store_true")
    parser.add_argument("--fault", choices=["moved-ref"])
    args = parser.parse_args()
    if args.fault and not args.protected_refs:
        parser.error("--fault requires --protected-refs")
    if (args.out.is_symlink() or args.out.exists() or not args.out.parent.is_dir()
            or any(args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.ce_source))
            or any(os.environ.get(k) for k in ("DATABASE_URL", "BASE_URL", "FORGE_REPOS"))):
        parser.error("use an isolated process and fresh output outside both source trees")
    os.umask(0o077)
    report = dict(mode="single_engine", outcome="blocked", stage="pins", paired=False, behavioral_passes=0,
                  blocked_legs=list(ledger.LEGS), ce_sha=ledger.CE, matrix_sha256=clients.PIN, results=[])
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        if clients.digest(binary) != args.binary_sha256:
            raise ValueError("unexpected binary")
        matrix = clients.compile_matrix(args.ce_source)
        if any(matrix["clients"][name]["state"] != "local_driver" for name in clients.GIT):
            raise ValueError("unsupported Git client")
        repo = ["git", "-C", ledger.ROOT]
        driver = subprocess.check_output([*repo, "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output([*repo, "status", "--porcelain", "--",
                                         "tests/compat/benchmark", "tests/compat/db_swap", "tests/smoke.py"])
        suite = policy if args.protected_refs else content
        profile = suite.profile()
        list(ledger.plan_steps(profile))
        cases = {"w03." + name: v for name, v in suite.catalog(args.ce_source).items()}
        if args.protected_refs:
            report.update(fault_injected=args.fault, suite="protected-refs", component_votes=0,
                          cases_sha256=ledger.digest(ledger.encode(cases)))
        report.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                      driver_sha=driver, driver_dirty=bool(dirty), cases=cases, profile=profile,
                      profile_sha256=ledger.digest(ledger.encode(profile)),
                      review=[] if args.protected_refs else list(content.reviews()),
                      tools={k: matrix["tools"][k] for k in ("git", "ssh", "ssh-keygen")})
        run(report, binary, protected=args.protected_refs, fault=args.fault)
    except t05.Difference as error:
        report.update(outcome="difference", reason=str(error))
    except Exception as error:
        report["fault"] = type(error).__name__
    if args.protected_refs:
        report["blocked_cases"] = policy.blocked_cases(report["results"])
    with args.out.open("xb") as file:
        file.write(ledger.encode(report))
    print("W03 single-engine", report["stage"], report["outcome"])
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
