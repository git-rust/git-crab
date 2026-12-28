"""T05 client diagnostics on a new local GitCrab and PostgreSQL 17. No existing URL accepted."""

import argparse
import contextlib
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

import clients
import ledger

TESTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(TESTS / "compat/db_swap"))
import client
import git_ops
import smoke

OWNER = "benchowner"
READER = "benchreader"
ROLES = {"owner": OWNER, "reporter": READER}


class Difference(Exception):
    """Fixed diagnostic codes only. Do not copy client stderr into evidence."""


def check(ok, code):
    if not ok:
        raise Difference(code)


@contextlib.contextmanager
def serve(binary, root, env, ports=(0, 0)):
    """Reserve new ports on initial start. Rebind the same two on restart, or fail."""
    log = root / "serve.log"
    command = [binary, "serve", "--listen", f"127.0.0.1:{ports[0]}",
               "--ssh-listen", f"127.0.0.1:{ports[1]}", "--repos", root / "repos"]

    def listeners():
        text = log.read_text()
        http = re.search(r"^Listening on 127\.0\.0\.1:(\d+)$", text, re.M)
        ssh = re.search(r"^SSH listening on 127\.0\.0\.1:(\d+) \(SHA256:([a-zA-Z0-9+/]+)\)$", text, re.M)
        return (int(http[1]), int(ssh[1]), ssh[2]) if http and ssh else None

    with smoke.process(command, env, log) as proc:
        smoke.wait_for(listeners, proc, log)
        http, ssh, key = listeners()
        if (http == ssh or not all(1024 <= p <= 65535 for p in (http, ssh))
                or ports not in ((0, 0), (http, ssh))):
            raise ValueError("unexpected listener")
        yield proc, (http, ssh), key


def api(proc, port, token, path, body=None):
    if proc.poll() is not None:
        raise RuntimeError("lost application")
    code, _, data = client.request(f"http://127.0.0.1:{port}", token, "GET" if body is None else "POST",
                                   path, body, timeout=12)
    if code != (200 if body is None else 201) or not isinstance(data, dict):
        raise RuntimeError("fixture request failed")
    return data


def register(root, proc, ports, credentials):
    env = git_ops._environment(root)
    for role, name in ROLES.items():
        key = root / name
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-C", "T05", "-N", "", "-f", key],
                       stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15, env=env)
        public = key.with_suffix(".pub").read_text().strip()
        created = api(proc, ports[0], credentials[role], "/user/keys", {"title": "T05", "key": public})
        if (type(created.get("id")) is not int or created["id"] <= 0
                or str(created.get("key")).split()[:2] != public.split()[:2]):
            raise RuntimeError("key setup failed")


def setup(root, proc, ports, credentials, scheme):
    owner = credentials["owner"]
    for role, name in ROLES.items():
        actor = api(proc, ports[0], credentials[role], "/user")
        if actor.get("username") != name or actor.get("is_admin", False) is not False:
            raise RuntimeError("unexpected role")
    uid = api(proc, ports[0], credentials["reporter"], "/user")["id"]
    name = "probe-" + scheme
    project = api(proc, ports[0], owner, "/projects",
                  dict(name=name, path=name, visibility="private", default_branch="main",
                       auto_devops_enabled=False, builds_access_level="disabled", initialize_with_readme=False))
    pid = project["id"]
    if type(pid) is not int or pid <= 0 or type(uid) is not int or uid <= 0:
        raise RuntimeError("invalid fixture identity")
    member = api(proc, ports[0], owner, f"/projects/{pid}/members", dict(user_id=uid, access_level=20))
    if member.get("id") != uid or member.get("access_level") != 20:
        raise RuntimeError("unexpected membership")
    main, topic = git_ops._fixture(root / "source", git_ops._environment(root))
    return pid, main, topic


def discover(proc, ports, token, scheme, pid):
    path = f"{OWNER}/probe-{scheme}"
    remote = (git_ops._remote(f"http://127.0.0.1:{ports[0]}", path) if scheme == "http" else
              f"ssh://git@127.0.0.1:{ports[1]}/{path}.git")
    project = api(proc, ports[0], token, f"/projects/{pid}")
    check(project.get("id") == pid and project.get("visibility") == "private"
          and project.get("path_with_namespace") == path, "replaced_project")
    check(project.get(scheme + "_url_to_repo") == remote, "advertised_remote")
    return remote


def environment(root, scheme, role, credentials, initial=False):
    env = git_ops._environment(root)
    env["GIT_ALLOW_PROTOCOL"] = scheme
    if scheme == "http":
        return env | git_ops._auth(ROLES[role], credentials[role])
    known_hosts = root / "known_hosts"
    if not initial and not known_hosts.is_file():
        raise RuntimeError("missing host pin")
    command = shlex.join([
        "ssh", "-F", os.devnull, "-i", str(root.parent / ROLES[role]), "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "GlobalKnownHostsFile=" + os.devnull,
        "-o", "StrictHostKeyChecking=" + ("accept-new" if initial else "yes"),
        "-o", "UserKnownHostsFile=" + str(known_hosts),
    ])
    return env | {"GIT_SSH_VARIANT": "ssh", "GIT_SSH_COMMAND": command}


def pinned_host(root, key):
    output = subprocess.run(["ssh-keygen", "-l", "-E", "sha256", "-f", root / "known_hosts"],
                            env=git_ops._environment(root), check=True, timeout=10, capture_output=True)
    lines = output.stdout.decode().splitlines()
    check(len(lines) == 1 and lines[0].split()[1] == "SHA256:" + key, "host_pin")


def check_origin(repo, env, remote):
    expected = remote.encode() + b"\n"
    for args in (("config", "--local", "--get-all", "remote.origin.url"),
                 ("remote", "get-url", "--all", "origin"), ("remote", "get-url", "--push", "--all", "origin")):
        result = git_ops._git(repo, env, *args)
        check(result.returncode == 0 and result.stdout == expected, "origin_changed")


def content(repo, env, main, topic, replay=None):
    base = "refs/remotes/origin/"
    for ref, oid, data in (("HEAD", main, git_ops.MAIN), (base + "main", main, git_ops.MAIN),
                           (base + "topic", topic, git_ops.TOPIC), ("refs/tags/v1.0", main, git_ops.MAIN)):
        check(git_ops._matches(repo, env, ref, oid, data), "seed_object")
    if replay:
        for ref in (base + "replay", "FETCH_HEAD"):
            check(git_ops._matches(repo, env, ref, replay, git_ops.REPLAY), "stale_fetch")


def denial(result, scheme):
    # A connection or user authentication failure cannot demonstrate a rejected write.
    expected = b"error: 403" if scheme == "http" else b"exec request failed on channel"
    return result.returncode > 0 and expected in result.stderr


def exercise(row, proc, root, ports, key, credentials, fixture):
    scheme = row["id"].split(".")[1]
    fresh = row["data_state"] == "fresh"
    pid, main, topic = fixture
    source, repo = root / "source", root / "clone"
    row["step"] = "discover"
    remote = discover(proc, ports, credentials["reporter"], scheme, pid)
    env = git_ops._environment(root)

    def invoke(step, role, cwd, *args, denied=False, initial=False):
        row["step"] = step
        if proc.poll() is not None:
            raise RuntimeError("lost application")
        settings = environment(root, scheme, role, credentials, initial=initial)
        result = git_ops._git(cwd, settings, *args)
        row["calls"].append(dict(step=step, role=role, exit=result.returncode))
        check(denial(result, scheme) if denied else result.returncode == 0,
              "unconfirmed_denial" if denied else "protocol_exit")
        return result.stdout

    replay = None
    if fresh:
        empty = invoke("discover", "owner", root, "ls-remote", "--refs", remote, initial=True)
        check(empty == b"", "nonempty_project")
        if scheme == "ssh":
            pinned_host(root, key)
        invoke("push", "owner", source, "push", "--atomic", remote, "main", "topic", "refs/tags/v1.0")
        invoke("clone", "reporter", root, "clone", "--no-checkout", remote, str(repo))
    else:
        check_origin(repo, env, remote)
        if scheme == "ssh":
            pinned_host(root, key)
        content(repo, env, main, topic)
        git_ops._local(source, env, "switch", "-c", "replay")
        replay = git_ops._commit(source, env, "replay", git_ops.REPLAY)
        check(git_ops._git(repo, env, "cat-file", "-e", replay).returncode > 0, "preexisting_object")
        invoke("push", "owner", source, "push", remote, "refs/heads/replay")
        invoke("fetch", "reporter", repo, "fetch", "origin", "refs/heads/replay:refs/remotes/origin/replay")
    row["step"] = "content"
    check_origin(repo, env, remote)
    content(repo, env, main, topic, replay)
    denied_ref = "refs/heads/denied-" + row["data_state"]
    invoke("denied", "reporter", repo, "push", "origin", "HEAD:" + denied_ref, denied=True)
    expected = {"refs/heads/main": main, "refs/heads/topic": topic, "refs/tags/v1.0": main}
    if replay:
        expected["refs/heads/replay"] = replay
    actual = invoke("refs", "reporter", repo, "ls-remote", "--refs", "origin")
    check(sorted(actual.splitlines()) == sorted(f"{v}\t{k}".encode() for k, v in expected.items()), "ref_mismatch")
    row.update(status="local_match", refs=expected, guide_sha256=ledger.digest(git_ops.REPLAY if replay else git_ops.TOPIC))


def planned(matrix):
    rows = []
    for state in clients.STATES:
        for name in clients.GIT:
            entry = matrix["clients"][name]
            readiness = entry["state"]
            rows.append(dict(id=name, roles=entry["roles"], data_state=state, phase="local_restart",
                             calls=[], status="blocked" if readiness == "local_driver" else readiness))
    return rows


def run(report, binary):
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    if not pg.startswith("17."):
        raise ValueError("expected PostgreSQL 17")
    report.update(postgres=pg, stage="postgres")
    with tempfile.TemporaryDirectory(prefix="t05-") as work, contextlib.chdir(work):
        root = Path(work)
        env.update(HOME=work, TMPDIR=work, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            report["stage"] = "accounts"
            credentials = {role: smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                           for role, name in ROLES.items()}
            previous = None
            ports = (0, 0)
            fixtures = {}
            for state in clients.STATES:
                report["stage"] = state
                with serve(binary, root, env, ports) as (proc, ports, key):
                    if previous is not None and (previous.pid == proc.pid or previous.poll() is None):
                        raise RuntimeError("unverified restart")
                    previous = proc
                    for row in report["results"]:
                        if row["data_state"] != state or row["status"] != "blocked":
                            continue
                        name = row["id"]
                        directory = root / name
                        try:
                            if state == "fresh":
                                directory.mkdir(mode=0o700)
                                if name == "git.ssh":
                                    register(root, proc, ports, credentials)
                                fixtures[name] = setup(directory, proc, ports, credentials, name.split(".")[1])
                            if name not in fixtures:
                                continue
                            exercise(row, proc, directory, ports, key, credentials, fixtures[name])
                        except Difference as error:
                            row.update(status="protocol_failure", reason=str(error))
                            fixtures.pop(name, None)
                        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
                            row.update(status="lab_error", reason=type(error).__name__)
                            fixtures.pop(name, None)
    report["stage"] = "finished"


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
    report = dict(mode="single_engine", stage="pins", paired=False, behavioral_passes=0,
                  blocked_legs=list(ledger.LEGS), ce_sha=ledger.CE, matrix_sha256=clients.PIN)
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        if clients.digest(binary) != args.binary_sha256:
            raise ValueError("unexpected binary")
        git = ["git", "-C", ledger.ROOT]
        driver = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output([*git, "status", "--porcelain", "--",
                                         "tests/compat/benchmark", "tests/compat/db_swap", "tests/smoke.py"])
        matrix = clients.compile_matrix(args.ce_source)
        report.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                      driver_sha=driver, driver_dirty=bool(dirty), results=planned(matrix),
                      tools={k: matrix["tools"][k] for k in ("git", "ssh", "ssh-keygen")})
        if any(row["status"] == "blocked" for row in report["results"]):
            run(report, binary)
    except Exception as error:
        report["fault"] = type(error).__name__
    with args.out.open("xb") as file:
        file.write(ledger.encode(report))
    statuses = [row["status"] for row in report.get("results", [])]
    print("T05 single-engine", report["stage"], statuses)
    if report["stage"] != "finished":
        return 2
    if "protocol_failure" in statuses:
        return 1
    return 0 if statuses == ["local_match"] * 4 else 2


if __name__ == "__main__":
    sys.exit(main())
