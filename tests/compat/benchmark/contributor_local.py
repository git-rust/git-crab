#!/usr/bin/env python3
"""R00. One local GitCrab contribution. No deployment, CI executor or external endpoint."""
import argparse
from contextlib import chdir
import http.client
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

import clients
import clients_git as t05
import contributor as c
import contributor_ci as protocol
import inventory
import ledger
import reviews
import snapshot

git = t05.git_ops


def check_jobs(env, *, enabled=False):
    raw = snapshot.invoke(env, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c",
                          "SELECT (SELECT count(*) FROM ci_pipelines), (SELECT count(*) FROM ci_jobs)")
    c.check(raw.strip() == (b"1|1" if enabled else b"0|0"), "W07", "unexpected_ci")


ARTIFACT = b"R00 synthetic attachment\n"*128


def pointer():
    return (f"version https://git-lfs.github.com/spec/v1\noid sha256:{ledger.digest(ARTIFACT)}"
            f"\nsize {len(ARTIFACT)}\n").encode()


def lfs_env(remote, actor, tokens):
    url = urlsplit(remote)
    if remote != git._remote(f"http://127.0.0.1:{url.port}", c.PATH):
        raise ValueError("unapproved LFS endpoint")
    # Match the E8 fixture helper, scoped to only this disposable listener.
    helper = ('!f() { if [ "$1" = get ]; then printf "username=%s\\npassword=%s\\n" '
              '"$LFS_USER" "$LFS_TOKEN"; fi; }; f')
    return dict(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"credential.http://{url.netloc}.helper",
                GIT_CONFIG_VALUE_0=helper, LFS_USER=c.NAMES[actor], LFS_TOKEN=tokens[actor])


def denied_push(response, remote):
    if t05.denial(response, "http"):
        return True
    quoted = re.escape(remote.encode())
    return response.returncode == 128 and bool(
        re.search(rb"fatal: repository '" + quoted + rb"/?' not found(?:\r?\n|$)", response.stderr))


def advertisement(remote, actor, tokens):
    url = urlsplit(remote)
    if remote != git._remote(f"http://127.0.0.1:{url.port}", c.PATH):
        raise ValueError("unapproved Git endpoint")
    conn = http.client.HTTPConnection("127.0.0.1", url.port, timeout=10)
    try:
        authorization = t05.smoke.auth(c.NAMES[actor], tokens[actor])
        conn.request("GET", url.path+"/info/refs?service=git-receive-pack",
                     headers={"Authorization": authorization})
        response = conn.getresponse()
        return response.status
    finally:
        conn.close()


def transport(root, proc, remote, tokens, result, actor, name, cwd, *args, denied=False):
    if proc.poll() is not None:
        raise RuntimeError("lost application")
    local = git._environment(root)
    if cwd != root and actor == c.DEV:
        t05.check_origin(cwd, local, remote)
    credentials = lfs_env(remote, actor, tokens) if args[0] == "lfs" else git._auth(c.NAMES[actor], tokens[actor])
    settings = local | credentials | {"GIT_ALLOW_PROTOCOL": "http"}
    response = git._git(cwd, settings, *args)
    result["git"].append(dict(owner="W03", selector=result["stage"]+"."+name, role=actor,
                              exit=response.returncode, expected_denial=denied))
    if denied:
        c.check(denied_push(response, remote), "W03", "unconfirmed_"+name)
        member = advertisement(remote, actor, tokens)
        positive = advertisement(remote, c.OWNER, tokens)
        c.check(member in (403, 404) and positive == 200, "W03", "private_git_control")
        result["git"][-1].update(removed_member=member, owner_status=positive)
    else:
        c.check(response.returncode == 0, "W03", name)
    return response.stdout


def validate(root, journey, remote, invoke, step):
    journey.private(c.OWNER, remote)
    journey.readback()
    journey.thread()
    journey.branch("main", journey.merged)
    journey.branch(journey.values["branch"], journey.topic)
    validate_git(root, journey, remote, invoke, step)


def validate_git(root, journey, remote, invoke, step):
    local = git._environment(root)
    refs = invoke(c.OWNER, step+"_refs", root, "ls-remote", "--refs", remote)
    wanted = {b"refs/heads/main": journey.merged.encode(),
              ("refs/heads/"+journey.values["branch"]).encode(): journey.topic.encode()}
    if "publication" in journey.result:
        wanted[b"refs/tags/r00"] = journey.merged.encode()
    c.check(sorted(refs.splitlines()) == sorted(v+b"\t"+k for k, v in wanted.items()), "W03", "advertised_refs")
    repo = root/step
    invoke(c.OWNER, step+"_clone", root, "clone", "--no-checkout", remote, str(repo))
    t05.check_origin(repo, local, remote)
    if "publication" in journey.result:
        c.check(git._matches(repo, local, "refs/tags/r00", journey.merged, journey.content), "W09", "cloned_tag")
    source = "refs/remotes/origin/"+journey.values["branch"]
    c.check(git._matches(repo, local, source, journey.topic, journey.content)
            and git._matches(repo, local, "HEAD", journey.merged, journey.content)
            and git._matches(repo, local, journey.base, journey.base, git.MAIN), "W03", "clone_readback")
    parents = git._local(repo, local, "show", "-s", "--format=%P", journey.merged).decode().split()
    merged_tree = git._local(repo, local, "rev-parse", journey.merged+"^{tree}")
    source_tree = git._local(repo, local, "rev-parse", journey.topic+"^{tree}")
    c.merge_graph(journey.base, journey.topic, journey.merged, parents, merged_tree == source_tree)
    if journey.result["with_lfs"]:
        git._local(repo, local, "checkout", "main")
        c.check((repo/"guide.bin").read_bytes() == pointer(), "W03", "pointer_before_pull")
        git._local(repo, local, "lfs", "install", "--local", "--skip-repo")
        invoke(c.OWNER, step+"_lfs_pull", repo, "lfs", "pull")
        c.check((repo/"guide.bin").read_bytes() == ARTIFACT, "W03", "missing_lfs_bytes")
        git._local(repo, local, "lfs", "fsck")
    if "ci" in journey.result:
        c.check(git._local(repo, local, "show", "HEAD:.gitlab-ci.yml") == protocol.config(journey.values["branch"]),
                "W07", "merged_ci_config")
    journey.result["verified"].append(step)


def exercise(root, env, binary, result, *, observer=None, lifecycle=None):
    tokens = {actor: snapshot.invoke(env, str(binary), "create-user", name).decode().strip()
              for actor, name in c.NAMES.items()}
    if not all(tokens.values()) or len(set(tokens.values())) != 2:
        raise RuntimeError("invalid actors")
    journey = c.Journey(result, set(inventory.catalogs({})[0]["rest"]))
    ci = protocol.Coordinator(result["ci"]) if "ci" in result else None
    local = git._environment(root)
    previous, ports = None, (0, 0)
    repo = root/"contributor"
    phases = ["initial", "restart", "revoked"]
    if lifecycle is not None:
        ledger.require(ci is not None and observer is not None, "artifact lifecycle requires a publication job")
        phases.append("retained")
    for phase in phases:
        result["stage"] = phase
        with t05.serve(binary, root, env, ports) as (proc, ports, _):
            if previous is not None and (previous.pid == proc.pid or previous.poll() is None):
                raise RuntimeError("missing restart")
            if clients.digest(f"/proc/{proc.pid}/exe") != result["binary_sha256"]:
                raise RuntimeError("wrong binary")
            previous = proc
            origin = f"http://127.0.0.1:{ports[0]}"
            remote = git._remote(origin, c.PATH)

            def request(actor, method, path, body):
                if proc.poll() is not None:
                    raise RuntimeError("lost application")
                return t05.client.request(origin, tokens[actor], method, path, body, timeout=12)

            def invoke(*args, **kwargs):
                return transport(root, proc, remote, tokens, result, *args, **kwargs)

            def observe_artifact(checkpoint):
                lifecycle.observe(checkpoint, ci, result["publication"], journey.routes, origin,
                                  protocol.transport(origin, tokens, proc))

            if phase == "retained":
                validate_git(root, journey, remote, invoke, "retained")
                observe_artifact("restarted")
                check_jobs(env, enabled=True)
                continue
            journey.phase(phase, request)
            if phase == "initial":
                journey.setup()
                journey.private(c.OWNER, remote)
                source = root/"source"
                base, _ = git._fixture(source, local)
                invoke(c.OWNER, "initial_push", source, "push", remote, "main")
                journey.private(c.DEV, remote)
                invoke(c.DEV, "clone", root, "clone", remote, str(repo))
                t05.check_origin(repo, local, remote)
                c.check(git._matches(repo, local, "HEAD", base, git.MAIN), "W03", "clone_tip")
                journey.issues()
                branch = journey.values["branch"]
                git._local(repo, local, "switch", "-c", branch)
                journey.content = git.MAIN+f"Review issue #{journey.issue['iid']}.\n".encode()
                author = local | {"GIT_AUTHOR_NAME": "Contributor", "GIT_AUTHOR_EMAIL": "contributor@example.invalid"}
                if result["with_lfs"]:
                    git._local(repo, local, "lfs", "install", "--local", "--skip-repo")
                    git._local(repo, local, "lfs", "track", "*.bin")
                    (repo/"guide.bin").write_bytes(ARTIFACT)
                if ci:
                    check_jobs(env)
                    (repo/".gitlab-ci.yml").write_bytes(protocol.config(branch))
                    (repo/git.GUIDE).write_bytes(journey.content)
                    git._local(repo, author, "add", ".")
                    git._local(repo, author, "commit", "-m", "Submit contribution for review")
                    topic = git._local(repo, author, "rev-parse", "HEAD").decode("ascii").strip()
                else:
                    topic = git._commit(repo, author, branch, journey.content)
                if result["with_lfs"]:
                    c.check(git._local(repo, local, "show", "HEAD:guide.bin") == pointer(), "W03", "source_pointer")
                    invoke(c.DEV, "upload", repo, "lfs", "push", "origin", "HEAD")
                    result["attachment_sha256"] = ledger.digest(ARTIFACT)
                invoke(c.DEV, "push", repo, "push", "origin", "HEAD:refs/heads/"+branch)
                result["commits"] = dict(base=base, topic=topic)
                if not ci:
                    check_jobs(env)
                journey.open(base, topic)
                journey.discuss()
                result["graph_sha256"] = ledger.digest(ledger.encode(dict(
                    project=journey.values["id"], target=journey.issue, decoy=journey.decoy,
                    mr=journey.mr, thread=journey.values["discussion_id"],
                    notes=[note["id"] for note in journey.notes], head=topic)))
                if ci:
                    artifact = (repo/"guide.bin").read_bytes() if result["with_lfs"] else (repo/git.GUIDE).read_bytes()
                    if result["hooks"]["fault"] == "wrong-ci":
                        artifact = git._local(repo, local, "show", base+":"+git.GUIDE)
                    ci.submit(journey, origin, tokens, proc, artifact)
                    if "commit_reads" in result:
                        journey.values["pipeline_id"] = ci.pipeline
                journey.merge()
                result["commits"]["merged"] = journey.merged
                validate(root, journey, remote, invoke, "merged")
                if ci:
                    ci.verify("merged", origin, tokens, proc)
                if observer is not None:
                    observer("merged", journey, origin, tokens, proc, root)
            else:
                if phase == "restart":
                    journey.private(c.DEV, remote)
                    validate(root, journey, remote, invoke, "reloaded")
                    if ci:
                        ci.verify("reloaded", origin, tokens, proc)
                    if lifecycle is not None:
                        observe_artifact("member")
                    if observer is not None:
                        observer("reloaded", journey, origin, tokens, proc, root)
                journey.deny(revoke=phase == "restart")
                invoke(c.DEV, "push_after_removal", repo, "push", "origin", "HEAD:refs/heads/denied", denied=True)
                validate(root, journey, remote, invoke, "after_"+phase)
                if ci:
                    ci.verify("after_"+phase, origin, tokens, proc)
                if observer is not None:
                    observer("after_"+phase, journey, origin, tokens, proc, root)
                if phase == "revoked" and lifecycle is not None:
                    observe_artifact("revoked")
            check_jobs(env, enabled=bool(ci))
            if ci:
                result["ci"]["checked"].append(phase)
            else:
                result["no_ci"].append(phase)


def run(args, result, *, observer=None):
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    binary = args.binary.resolve(strict=True)
    if clients.digest(binary) != args.binary_sha256:
        raise ValueError("binary mismatch")
    git_cli = ["git", "-C", ledger.ROOT]
    driver = subprocess.check_output([*git_cli, "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output([*git_cli, "status", "--porcelain", "--", "tests/compat/benchmark",
                                     "tests/compat/db_swap", "tests/smoke.py", "tests/scenarios.tsv"])
    matrix = clients.compile_matrix(args.ce_source)
    if matrix["clients"]["git.http"]["state"] != "local_driver":
        raise RuntimeError("unsupported Git client")
    result["with_lfs"] = args.lfs
    if args.lfs:
        tool = matrix["tools"]["git-lfs"]
        if not tool or tool["version"] != matrix["clients"]["git.lfs"]["tools"]["git-lfs"]:
            raise RuntimeError("unsupported Git LFS client")
        result["lfs_client"] = tool
        result["remaining"].remove("LFS")
        result["remaining"].append("isolated_transfer_LFS")
    specs = reviews.catalog(args.ce_source)
    anchors = {key: specs[key]["selector"] for key in ("create", "detail", "comment", "reply", "resolve", "merge")}
    result.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                  driver_sha=driver, driver_dirty=bool(dirty), review_sources=anchors,
                  client=matrix["tools"]["git"], verified=[], no_ci=[])
    result["stage"] = "scratch"
    if shutil.disk_usage(tempfile.gettempdir()).free < 655*1024**2:
        raise ValueError("insufficient scratch")
    result["stage"] = "database"
    with tempfile.TemporaryDirectory(prefix="r00-") as raw, chdir(raw):
        root = Path(raw)
        env = {k: os.environ[k] for k in ("PATH", "PGSHAREDIR") if k in os.environ}
        env.update(HOME=raw, TMPDIR=raw, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   PGHOST=str(root/"socket"), PGDATABASE="postgres", PGCONNECT_TIMEOUT="2",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        with t05.smoke.cluster(root, env) as dsn:
            query = "SELECT current_setting('data_directory'), current_setting('listen_addresses'), current_setting('server_version_num')"
            metadata = snapshot.invoke(env, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", query).decode().strip()
            data, listener, version = metadata.split("|")
            if data != str(root/"pg") or listener or not 170000 <= int(version) < 180000:
                raise ValueError("unexpected PostgreSQL")
            result["postgres"] = version
            env["DATABASE_URL"] = dsn
            exercise(root, env, binary, result, observer=observer)
    c.finish(result)


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("binary", "ce-source", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--lfs", action="store_true", help="Include an inert attachment via the pinned git-lfs.")
    parser.add_argument("--fault", choices=("none", "wrong-issue"), default="none")
    args = parser.parse_args()
    if (args.out.resolve().is_relative_to(ledger.ROOT) or args.out.resolve().is_relative_to(args.ce_source.resolve())
            or args.out.exists() or args.out.is_symlink()
            or any(name in os.environ for name in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS"))):
        parser.error("use an isolated process and fresh output outside both source trees")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    result = c.start(args.fault)
    result["outcome"] = "blocked"
    with args.out.open("xb") as output:
        try:
            run(args, result)
        except c.Handoff as exc:
            result.update(outcome="difference", failure=dict(owner=exc.owner, step=exc.step))
        except t05.Difference as exc:
            result.update(outcome="difference", failure=dict(owner="W03", step=str(exc)))
        except (Exception, KeyboardInterrupt) as exc:
            result["lab_error"] = type(exc).__name__
        result["requested_routes"] = sorted({row["route"] for row in result["steps"]})
        output.write(ledger.encode(result))
    print("R00 contributor", result["stage"], result["outcome"], "paired legs blocked")
    return {"local_match": 0, "difference": 1, "blocked": 2}[result["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
