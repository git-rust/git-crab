"""Loopback-only Git operations for disposable DB swap projects."""

import base64
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.parse import quote

GUIDE = "docs/guide.txt"
MAIN = b"Getting started\n"
TOPIC = MAIN + b"Review the changes.\n"
REPLAY = TOPIC + b"Read back the new branch.\n"


def _remote(base, path):
    origin = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", base)
    if (not origin or int(origin[1]) > 65535 or "/" not in path
            or not all(re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]*", p) for p in path.split("/"))):
        raise ValueError("Expected disposable loopback origin and project path")
    return f"{base}/{path}.git"


def _environment(root):
    # Rebuild the fixture independently after a swap, including exact commit IDs.
    env = {
        "PATH": os.environ["PATH"], "HOME": str(root), "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "http:ssh",
        "GIT_CEILING_DIRECTORIES": str(root.parent),
    }
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "Swap owner"
        env[f"GIT_{role}_EMAIL"] = "swapowner@example.invalid"
        env[f"GIT_{role}_DATE"] = "2024-01-01T00:00:00Z"
    return env


def _auth(user, token):
    # Git reads the header from the process environment, never argv or a remote URL.
    encoded = base64.b64encode(f"{user}:{token}".encode()).decode("ascii")
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": "Authorization: Basic " + encoded}


def _git(cwd, env, *args):
    return subprocess.run(
        ["git", "-c", "http.followRedirects=false", *args], cwd=cwd, env=env,
        stdin=subprocess.DEVNULL, capture_output=True, timeout=45,
    )


def _local(cwd, env, *args):
    result = _git(cwd, env, *args)
    if result.returncode:
        raise RuntimeError("Local fixture operation failed")
    return result.stdout


def _commit(repo, env, branch, content):
    (repo / GUIDE).write_bytes(content)
    _local(repo, env, "add", ".")
    _local(repo, env, "commit", "-m", f"Update guide on {branch} [skip ci]")
    return _local(repo, env, "rev-parse", "HEAD").decode("ascii").strip()


def _fixture(repo, env):
    repo.mkdir()
    _local(repo, env, "init", "--template=", "-b", "main")
    (repo / "docs").mkdir()
    (repo / "README.md").write_bytes(b"# DB swap\n")
    main = _commit(repo, env, "main", MAIN)
    _local(repo, env, "tag", "v1.0")
    _local(repo, env, "switch", "-c", "topic")
    return main, _commit(repo, env, "topic", TOPIC)


def _transport(client, case, cwd, env, *args, denied=False):
    started = time.monotonic()
    try:
        result = _git(cwd, env, *args)
    except (OSError, subprocess.TimeoutExpired):
        result = None
    ok = result is not None and result.returncode == 0
    if denied:
        ok = (result is not None and result.returncode != 0
              and (b"error: 403" in result.stderr or b"[remote rejected]" in result.stderr))
    client.git("git." + case, ok, (time.monotonic() - started) * 1000)
    return result.stdout if ok else None


def _matches(repo, env, ref, oid, content):
    head = _git(repo, env, "rev-parse", "--verify", ref)
    file = _git(repo, env, "show", f"{ref}:{GUIDE}")
    return (head.returncode == file.returncode == 0
            and head.stdout.strip() == oid.encode("ascii") and file.stdout == content)


def _api(client, path, main, topic):
    prefix = f"/projects/{quote(path, safe='')}/repository/"

    def get(case, route):
        _, data = client.api("git.api." + case, "GET", prefix + route)
        return data if isinstance(data, dict) else {}

    topic_ok = False
    for name, route, oid in (("main", "branches/main", main), ("topic", "branches/topic", topic),
                             ("tag", "tags/v1.0", main)):
        data = get(name, route)
        commit = data.get("commit")
        matches = (data.get("name") == route.split("/")[1]
                   and isinstance(commit, dict) and commit.get("id") == oid)
        client.check(f"git.api.{name}_id", matches)
        if name == "topic":
            topic_ok = matches

    file = get("file", "files/docs%2Fguide.txt?ref=topic")
    client.check("git.api.file_bytes", file.get("commit_id") == topic
                 and file.get("encoding") == "base64" and isinstance(file.get("content"), str)
                 and "".join(file["content"].split()) == base64.b64encode(TOPIC).decode("ascii"))
    compare = get("compare", "compare?from=main&to=topic")
    diffs = compare.get("diffs")
    client.check("git.api.diff", isinstance(diffs, list) and len(diffs) == 1
                 and isinstance(diffs[0], dict) and diffs[0].get("new_path") == GUIDE
                 and isinstance(diffs[0].get("diff"), str)
                 and "+Review the changes." in diffs[0]["diff"].splitlines())
    return topic_ok


def _exercise(client, root, path, phase):
    remote = _remote(client.base, path)
    env = _environment(root)
    owner = env | _auth(client.user, client.token)
    reader = env | _auth(client.reader, client.reader_token)
    repo = root / "source"
    main, topic = _fixture(repo, env)
    if phase == "seed":
        refs = _transport(client, "http.initial_refs", repo, owner, "ls-remote", "--refs", remote)
        client.check("git.http.initially_empty", refs == b"")
        if refs != b"":
            return False
        for name, ref in (("main", "refs/heads/main"), ("topic", "refs/heads/topic"),
                          ("tag", "refs/tags/v1.0")):
            _transport(client, f"http.push_{name}", repo, owner, "push", remote, ref)

    clone = root / "reader"
    cloned = _transport(client, "http.reader_clone", root, reader, "clone", "--no-checkout", remote, clone)
    topic_present = _api(client, path, main, topic)
    if cloned is None:
        client.skip("git.ssh", "Reader clone failed")
        return topic_present
    main_ok = _matches(clone, env, "refs/remotes/origin/main", main, MAIN)
    topic_ok = _matches(clone, env, "refs/remotes/origin/topic", topic, TOPIC)
    tag_ok = _matches(clone, env, "refs/tags/v1.0", main, MAIN)
    client.check("git.http.default_branch", _matches(clone, env, "HEAD", main, MAIN))
    client.check("git.http.main", main_ok)
    client.check("git.http.topic", topic_ok)
    client.check("git.http.tag", tag_ok)
    if not (main_ok and topic_ok and tag_ok):
        client.skip("git.ssh", "Seeded repository did not match")
        return topic_ok
    if phase == "replay":
        # A previous run's up-to-date push would give a false positive for writes.
        prior = _git(clone, env, "show-ref", "--verify", "--quiet", "refs/remotes/origin/replay")
        client.check("git.http.new_branch", prior.returncode == 1)
        if prior.returncode != 1:
            client.skip("git.ssh", "Repository replay already attempted or refs unreadable")
            return topic_ok

    rejected = f"refs/heads/reader-{phase}"
    _transport(client, "http.reader_push_denied", repo, reader, "push", remote,
               "topic:" + rejected, denied=True)
    after = _transport(client, "http.verify_denied", repo, owner, "ls-remote", remote, rejected)
    client.check("git.http.denied_ref_absent", after == b"")

    if phase == "replay":
        _local(repo, env, "switch", "-c", "replay")
        oid = _commit(repo, env, "replay", REPLAY)
        _transport(client, "http.push_replay", repo, owner, "push", remote, "refs/heads/replay")
        fetched = _transport(client, "http.fetch_replay", clone, reader, "fetch", "origin", "replay")
        client.check("git.http.replay", fetched is not None and
                     _matches(clone, env, "FETCH_HEAD", oid, REPLAY))

    try:
        _ssh(client, root, path, phase, env, main, topic)
    except (OSError, subprocess.SubprocessError):
        client.check("git.ssh.fixture", False)
    return topic_ok


def exercise(client, workdir, full_path, phase) -> bool:
    if phase not in ("seed", "replay"):
        raise ValueError("Unknown Git workload phase")
    try:
        with TemporaryDirectory(dir=workdir) as directory:
            return _exercise(client, Path(directory).resolve(), full_path, phase)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        client.check("git.local_fixture", False)
        return False


def _ssh(client, root, path, phase, env, main, topic):
    port = getattr(client, "ssh_port", None)
    if not port:
        client.skip("git.ssh", "No loopback SSH port configured")
        return
    if type(port) is not int or not 1 <= port <= 65535:
        client.check("git.ssh.port", False)
        return
    if not (shutil.which("ssh-keygen") and shutil.which("ssh")):
        client.skip("git.ssh", "OpenSSH client tools unavailable")
        return
    key = root / "identity"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-C", "swap", "-N", "", "-f", key],
                   env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=True)
    public = key.with_suffix(".pub").read_text().strip()
    status, data = client.api("git.ssh.register", "POST", "/user/keys", expect=(201, 404, 405),
                              body={"title": "DB swap " + phase, "key": public})
    if status in (404, 405):
        client.skip("git.ssh", "Public key registration unavailable")
        return
    key_id = data.get("id") if isinstance(data, dict) else None
    if (status != 201 or type(key_id) is not int or key_id <= 0
            or str(data.get("key")).split()[:2] != public.split()[:2]):
        client.check("git.ssh.key_id", False)
        return
    try:
        # Trust first use only for this disposable listener, pin for the rest of the phase.
        command = shlex.join([
            "ssh", "-F", os.devnull, "-i", str(key), "-o", "IdentitiesOnly=yes",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "GlobalKnownHostsFile=" + os.devnull, "-o", f"UserKnownHostsFile={root}/known_hosts",
        ])
        ssh = env | {"GIT_SSH_VARIANT": "ssh", "GIT_SSH_COMMAND": command}
        remote = f"ssh://git@127.0.0.1:{port}/{path}.git"
        clone = root / "ssh"
        if _transport(client, "ssh.clone", root, ssh, "clone", "--no-checkout", remote, clone) is None:
            return
        main_ok = _matches(clone, env, "refs/remotes/origin/main", main, MAIN)
        topic_ok = _matches(clone, env, "refs/remotes/origin/topic", topic, TOPIC)
        client.check("git.ssh.main", main_ok)
        client.check("git.ssh.topic", topic_ok)
        if not (main_ok and topic_ok):
            return
        if phase == "replay":
            seed_ok = _matches(clone, env, "refs/remotes/origin/ssh-seed", topic, TOPIC)
            client.check("git.ssh.preserved", seed_ok)
            if not seed_ok:
                return
        branch = "refs/heads/ssh-" + phase
        _transport(client, "ssh.push", clone, ssh, "push", "origin", f"{topic}:{branch}")
        refs = _transport(client, "ssh.read_back", clone, ssh, "ls-remote", "origin", branch)
        client.check("git.ssh.branch", refs == f"{topic}\t{branch}\n".encode())
    finally:
        client.api("git.ssh.revoke", "DELETE", f"/user/keys/{key_id}", expect=(204,))
