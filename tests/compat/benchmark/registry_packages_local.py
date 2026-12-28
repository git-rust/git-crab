"""W08 curl client on an isolated local PostgreSQL 17 project. No external URL accepted."""

import argparse
import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import clients
import clients_git as t05
import ledger
import registry_packages as registry


def curl_version(curl, version):
    probe = subprocess.run([curl, "-q", "--version"], env={"LC_ALL": "C"}, stdin=subprocess.DEVNULL,
                           capture_output=True, check=True, text=True, timeout=5)
    if probe.stdout.split()[:2] != ["curl", version]:
        raise ValueError("unexpected curl version")
    return dict(version=version, sha256=clients.digest(curl))


def decode(data):
    head, sep, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin1").split("\r\n")
    status = lines[0].split()
    if not sep or len(status) < 2 or status[0] != "HTTP/1.1" or not status[1].isdigit():
        raise ValueError("invalid HTTP response")
    headers = {}
    keep = {"content-type", "content-length", "x-page", "x-total", "x-checksum-sha256"}
    for header in lines[1:]:
        key, sep, value = header.partition(":")
        if not sep:
            raise ValueError("invalid response header")
        if key.lower() in keep:
            if key.lower() in headers:
                raise ValueError("ambiguous response header")
            headers[key.lower()] = value.strip()
    return int(status[1]), headers, body


def exchange(curl, root, proc, port, pid, token, method, path, payload):
    if (proc.poll() is not None or not 1024 <= port <= 65535 or not registry.number(pid)
            or method not in ("GET", "PUT", "DELETE") or not path.startswith(("/", "?"))
            or "\r" in token or "\n" in token):
        raise ValueError("invalid local fixture")
    command = [curl, "-q", "--silent", "--noproxy", "*", "--proto", "=http", "--http1.1", "--globoff",
               "--max-time", "12", "--max-filesize", "1048576", "--include", "--request", method,
               "--header", "Expect:", "--header", "@-"]
    if method == "PUT":
        if payload not in registry.PAYLOADS.values():
            raise ValueError("unexpected upload")
        fixture = root / registry.FILENAME
        fixture.write_bytes(payload)
        command += ["--header", "Content-Type: application/octet-stream", "--upload-file", str(fixture)]
    command.append(f"http://127.0.0.1:{port}/api/v4/projects/{pid}/packages" + path)
    result = subprocess.run(command, input=("PRIVATE-TOKEN: " + token + "\n").encode() if token else b"",
                            env={"HOME": str(root), "LC_ALL": "C"}, cwd=root, capture_output=True,
                            timeout=15, check=True)
    return decode(result.stdout)


def setup(proc, port, tokens):
    users = {role: t05.api(proc, port, token, "/user") for role, token in tokens.items() if token}
    if (any(not registry.number(user.get("id")) or user.get("is_admin", False) is not False for user in users.values())
            or len({user["id"] for user in users.values()}) != 3):
        raise ValueError("unexpected identities")
    project = t05.api(proc, port, tokens["owner"], "/projects", dict(
        name="w08-project", path="w08-project", visibility="private", auto_devops_enabled=False,
        builds_access_level="disabled", initialize_with_readme=False))
    pid = project["id"]
    if project["visibility"] != "private" or not registry.number(pid):
        raise ValueError("unexpected project")
    for role, level in (("developer", 30), ("reporter", 20)):
        grant = dict(user_id=users[role]["id"], access_level=level)
        member = t05.api(proc, port, tokens["owner"], f"/projects/{pid}/members", grant)
        if member.get("id") != grant["user_id"] or member.get("access_level") != level:
            raise ValueError("unexpected membership")
    return pid


def run(report, binary, curl):
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    if not pg.startswith("17."):
        raise ValueError("PostgreSQL 17 required")
    report.update(postgres=pg, stage="postgres")
    with tempfile.TemporaryDirectory(prefix="w08-") as work, contextlib.chdir(work):
        root = Path(work)
        env.update(HOME=work, TMPDIR=work, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with t05.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            report["stage"] = "accounts"
            names = t05.ROLES | {"developer": "benchdev"}
            tokens = {role: t05.smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                      for role, name in names.items()}
            tokens["anonymous"] = ""
            previous, ports, store = None, (0, 0), registry.Registry()
            for stage in ("initial", "restarted", "deleted"):
                report["stage"] = stage
                with t05.serve(binary, root, env, ports) as (proc, ports, _):
                    if previous is None:
                        pid = setup(proc, ports[0], tokens)
                    elif proc.pid == previous.pid or previous.poll() is None:
                        raise RuntimeError("unverified restart")
                    previous = proc

                    def request(role, method, path, payload):
                        return exchange(curl, root, proc, ports[0], pid, tokens[role], method, path, payload)

                    registry.execute(stage, store, request, report["records"])
    report.update(stage="finished", outcome=registry.complete(report["records"]))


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
                  blocked_legs=list(ledger.LEGS), ce_sha=ledger.CE, matrix_sha256=clients.PIN, records=[])
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        if clients.digest(binary) != args.binary_sha256:
            raise ValueError("unexpected binary")
        matrix = clients.compile_matrix(args.ce_source)
        curl = Path(shutil.which("curl")).resolve(strict=True)
        report["client"] = curl_version(curl, matrix["clients"]["packages.generic"]["tools"]["curl"])
        repo = ["git", "-C", ledger.ROOT]
        driver = subprocess.check_output([*repo, "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output([*repo, "status", "--porcelain", "--",
                                         "tests/compat/benchmark", "tests/compat/db_swap", "tests/smoke.py"])
        profile = list(registry.profile())
        list(ledger.plan_steps(profile))
        cases = registry.catalog(args.ce_source)
        report.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                      driver_sha=driver, driver_dirty=bool(dirty), contracts=cases, plan=registry.plan(),
                      profile=profile, profile_sha256=ledger.digest(ledger.encode(profile)),
                      review=list(registry.mappings(cases)),
                      fixture_sha256={k: ledger.digest(v) for k, v in registry.PAYLOADS.items()})
        run(report, binary, curl)
    except Exception as error:
        report["fault"] = type(error).__name__
    with args.out.open("xb") as file:
        file.write(ledger.encode(report))
    print("W08 single-engine", report["stage"], report["outcome"], len(report["records"]))
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
