"""W09 local release and environment metadata lifecycle without deployments."""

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
import ledger
import releases_contracts as releases

git = t05.git_ops
LIMIT = 1024 * 1024


def exchange(proc, port, token, method, path, payload):
    if proc.poll() is not None or not 1024 <= port <= 65535 or not path.startswith("/api/v4/projects/"):
        raise ValueError("invalid loopback fixture")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        headers = {"PRIVATE-TOKEN": token}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, ledger.encode(payload) if payload is not None else None, headers)
        reply = conn.getresponse()
        data = reply.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("unexpected response size")
        if reply.status in (200, 201):
            try:
                mime = reply.getheader("Content-Type", "").split(";")[0].strip().lower()
                data = ledger.decode(data) if mime == "application/json" else None
            except ValueError:
                data = None
        return reply.status, reply.getheader("Location"), data
    finally:
        conn.close()


def setup(root, proc, ports, tokens):
    pid, first, second = t05.setup(root, proc, ports, tokens, "http")
    remote = t05.discover(proc, ports, tokens["reporter"], "http", pid)
    source = root / "source"
    git._local(source, git._environment(root), "tag", releases.V2, "topic")
    owner = t05.environment(root, "http", "owner", tokens)
    refs = {"refs/heads/main": first, "refs/heads/topic": second,
            "refs/tags/" + releases.V1: first, "refs/tags/" + releases.V2: second}
    git._local(source, owner, "push", "--atomic", remote, *refs)
    return pid, releases.Fixture(pid, ports[0], first, second), refs


def run(report, binary):
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    if not pg.startswith("17."):
        raise ValueError("PostgreSQL 17 required")
    report.update(postgres=pg, stage="postgres")
    with tempfile.TemporaryDirectory(prefix="w09-") as work, contextlib.chdir(work):
        root = Path(work)
        env.update(HOME=work, TMPDIR=work, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with t05.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            report["stage"] = "accounts"
            tokens = {role: t05.smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                      for role, name in t05.ROLES.items()}
            previous, ports = None, (0, 0)
            for stage in releases.STAGES:
                report["stage"] = stage
                with t05.serve(binary, root, env, ports) as (proc, ports, _):
                    if previous is None:
                        pid, fixture, refs = setup(root, proc, ports, tokens)
                    elif proc.pid == previous.pid or previous.poll() is None:
                        raise RuntimeError("unverified restart")
                    previous = proc
                    remote = t05.discover(proc, ports, tokens["reporter"], "http", pid)

                    def request(role, method, path, payload):
                        return exchange(proc, ports[0], tokens[role], method, path, payload)

                    releases.execute(stage, fixture, request, report["records"])
                    reader = t05.environment(root, "http", "reporter", tokens)
                    actual = git._local(root, reader, "ls-remote", "--refs", remote)
                    expected = sorted(f"{v}\t{k}".encode() for k, v in refs.items())
                    report["refs"][stage] = sorted(actual.splitlines()) == expected
    report.update(stage="finished", outcome=releases.complete(report["records"], report["refs"]))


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
    report = dict(mode="single_engine", outcome="blocked", stage="pins", paired=False, behavioral_passes=0,
                  blocked_legs=list(ledger.LEGS), ce_sha=ledger.CE, matrix_sha256=clients.PIN, records=[], refs={})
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
        profile = list(releases.profile())
        list(ledger.plan_steps(profile))
        cases = releases.catalog(args.ce_source)
        report.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                      driver_sha=driver, driver_dirty=bool(dirty), contracts=cases, profile=profile, plan=releases.plan(),
                      profile_sha256=ledger.digest(ledger.encode(profile)), review=list(releases.mappings(cases)),
                      tools={k: matrix["tools"][k] for k in ("git",)})
        run(report, binary)
    except t05.Difference as error:
        report.update(outcome="difference", reason=str(error))
    except Exception as error:
        report["fault"] = type(error).__name__
    with args.out.open("xb") as file:
        file.write(ledger.encode(report))
    print("W09 single-engine", report["stage"], report["outcome"])
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
