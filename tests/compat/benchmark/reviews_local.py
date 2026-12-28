"""W05 local-only merge request, discussion history and resulting Git state."""

import argparse
import contextlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import clients
import clients_git as t05
import ledger
import reviews

git = t05.git_ops


def verify_graph(repo, env, base, topic, tip, merged=None):
    target = merged or base
    t05.check(git._matches(repo, env, "HEAD", target, git.REPLAY if merged else git.MAIN), "merge_content")
    t05.check(git._matches(repo, env, "refs/remotes/origin/topic", tip, git.TOPIC if tip == topic else git.REPLAY),
              "source_content")
    t05.check(git._matches(repo, env, "refs/tags/v1.0", base, git.MAIN), "moved_tag")
    t05.check(git._matches(repo, env, topic, topic, git.TOPIC), "lost_original")
    if merged:
        t05.check(git._local(repo, env, "show", "-s", "--format=%P", target).decode().strip().split() == [base, tip],
                  "merge_parents")
        t05.check(git._local(repo, env, "rev-parse", target + "^{tree}") ==
                  git._local(repo, env, "rev-parse", tip + "^{tree}"), "merge_tree")


def exercise(report, binary, root, env, tokens):
    ports, previous = (0, 0), None
    local = git._environment(root)
    owner = t05.environment(root, "http", "owner", tokens)
    reader = t05.environment(root, "http", "reporter", tokens)
    src = root / "source"

    for phase in ("open", "restarted", "merged"):
        report["stage"] = phase
        with t05.serve(binary, root, env, ports) as (proc, ports, _):
            if previous is not None and (proc.pid == previous.pid or previous.poll() is None):
                raise RuntimeError("unverified restart")
            previous = proc

            def request(role, method, path, body):
                if proc.poll() is not None:
                    raise RuntimeError("lost application")
                return t05.client.request(f"http://127.0.0.1:{ports[0]}", tokens[role], method, path, body, timeout=8)

            def invoke(cwd, settings, *args):
                if proc.poll() is not None:
                    raise RuntimeError("lost application")
                result = git._git(cwd, settings, *args)
                t05.check(result.returncode == 0, "git_" + args[0])
                return result.stdout

            def confirm(step):
                merged = review.merged["merge_commit_sha"] if review.merged else None
                tip = review.heads[0]
                wanted = {"refs/heads/main": merged or base, "refs/heads/topic": tip, "refs/tags/v1.0": base}
                refs = invoke(root, reader, "ls-remote", "--refs", remote, "refs/heads/*", "refs/tags/*")
                t05.check(sorted(refs.splitlines()) == sorted(f"{v}\t{k}".encode() for k, v in wanted.items()),
                          "unexpected_refs")
                repo = root / step
                invoke(root, reader, "clone", "--no-checkout", remote, str(repo))
                t05.check_origin(repo, local, remote)
                verify_graph(repo, local, base, topic, tip, merged)
                report["git"].append(dict(step=step, target="merge" if merged else "main", source=tip,
                                          graph="local_match"))

            if phase == "open":
                pid, base, topic = t05.setup(root, proc, ports, tokens, "http")
                remote = t05.discover(proc, ports, tokens["reporter"], "http", pid)
                actors = {role: t05.api(proc, ports[0], token, "/user")["id"] for role, token in tokens.items()}
                if not all(reviews.number(i) for i in actors.values()) or len(set(actors.values())) != 2:
                    raise RuntimeError("invalid actor fixture")
                invoke(src, owner, "push", "--atomic", remote, "main", "topic", "refs/tags/v1.0")
                review = reviews.Review(base, topic, pid, actors)
                report.update(base=base, topic=topic, records=review.rows)
            elif t05.discover(proc, ports, tokens["reporter"], "http", pid) != remote:
                raise RuntimeError("replaced endpoint")
            review.start(phase, request)
            if phase == "open":
                confirm("initial")
                review.open()
                review.history()
                review.comment()
                review.reply("I will add a third line")
                review.discussion()
                for action in ("resolve", "unresolve"):
                    review.discussion(action)
                    review.discussion()
                    if action == "resolve":
                        review.reject("resolve")
                report["stage"] = "push"
                updated = git._commit(src, local, "topic", git.REPLAY)
                invoke(src, owner, "push", remote, "refs/heads/topic")
                review.heads.insert(0, updated)
                review.start("push", request)
                confirm("updated")
                review.history()
            elif phase == "restarted":
                confirm("before_merge")
                review.history()
                review.reply("The third line is present")
                review.discussion("resolve")
                review.discussion()
                for case in ("denied", "stale"):
                    review.accept(case)
                    confirm(case)
                    review.history()
                review.accept("merge")
                confirm("after_merge")
                review.detail()
            else:
                confirm("persisted")
                review.history()


def complete(report):
    expected = [("w05." + case, f"{stage}.{n}") for stage, cases in reviews.STAGES.items()
                for n, case in enumerate(cases)]
    actual = [(row["case_id"], row["step"]) for row in report["records"]]
    if expected != actual:
        raise ValueError("incomplete W05 timeline")
    if [r["step"] for r in report["git"]] != [
            "initial", "updated", "before_merge", "denied", "stale", "after_merge", "persisted"]:
        raise ValueError("incomplete Git evidence")
    initial, updated, *rest = report["git"]
    t05.check(initial["source"] == report["topic"] and initial["source"] != updated["source"]
              and all(r["source"] == updated["source"] for r in rest), "source_changed")
    t05.check([r["target"] for r in report["git"]] == ["main"] * 5 + ["merge"] * 2
              and all(r["graph"] == "local_match" for r in report["git"]), "git_mismatch")
    if any(row["differences"] or row["status"] != reviews.CASES[row["case_id"].removeprefix("w05.")][2]
           for row in report["records"]):
        return "difference"
    return "local_match"


def run(report, binary):
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    if not pg.startswith("17."):
        raise ValueError("PostgreSQL 17 required")
    report.update(postgres=pg, stage="postgres")
    with tempfile.TemporaryDirectory(prefix="w05-") as work, contextlib.chdir(work):
        root = Path(work)
        env.update(HOME=work, TMPDIR=work, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with t05.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            report["stage"] = "accounts"
            tokens = {role: t05.smoke.run(binary, "create-user", name, env=env).stdout.decode().strip()
                      for role, name in t05.ROLES.items()}
            exercise(report, binary, root, env, tokens)
    report["outcome"] = complete(report)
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
    report = dict(mode="single_engine", outcome="blocked", stage="pins", paired=False, behavioral_passes=0,
                  blocked_legs=list(ledger.LEGS), ce_sha=ledger.CE, matrix_sha256=clients.PIN, records=[], git=[])
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        if clients.digest(binary) != args.binary_sha256:
            raise ValueError("unexpected binary")
        matrix = clients.compile_matrix(args.ce_source)
        if matrix["clients"]["git.http"]["state"] != "local_driver":
            raise ValueError("unsupported Git client")
        repo = ["git", "-C", ledger.ROOT]
        driver = subprocess.check_output([*repo, "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output([*repo, "status", "--porcelain", "--",
                                         "tests/compat/benchmark", "tests/compat/db_swap", "tests/smoke.py"])
        profile = list(reviews.profile())
        list(ledger.plan_steps(profile))
        cases = reviews.catalog(args.ce_source)
        report.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                      driver_sha=driver, driver_dirty=bool(dirty), cases={"w05." + k: v for k, v in cases.items()},
                      profile=profile, profile_sha256=ledger.digest(ledger.encode(profile)),
                      review=list(reviews.mappings(cases)), client=matrix["tools"]["git"])
        run(report, binary)
    except t05.Difference as error:
        report.update(outcome="difference", reason=str(error))
    except Exception as error:
        report["fault"] = type(error).__name__
    with args.out.open("xb") as file:
        file.write(ledger.encode(report))
    print("W05 single-engine", report["stage"], report["outcome"], len(report["records"]))
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
