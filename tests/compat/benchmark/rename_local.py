"""Private R00 smoke run on one synthetic GitCrab and its own temporary database."""

import argparse
from contextlib import chdir
from collections import Counter
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import ce_sources as ce
import clients
import ledger
import pipelines_local as lab
import rename as p
import rename_access
import rename_clients as transport
import rename_data as c
import rename_events
import rename_files
import rename_issues
import rename_pending
import rename_reclaim
import rename_wiki
import rest
import rest_client as client
import rest_local as local


def lfs_control(rows, *, require_clean=False):
    """Require the complete schedule even if both processes missed the same probe."""
    probes = [row for row in rows if row["selector"].endswith((".clone", ".lfs.client"))]
    expected = [
        f"{stage}.{label}"
        for stage in ("before", "moved", "initial.verify", "restart.verify")
        for label in ("clone", "project.lfs.client", "fork.clone", "fork.lfs.client")
    ]
    ledger.require([row["selector"] for row in probes] == expected, "incomplete LFS schedule")
    ledger.require(
        all(
            row["role"] == "owner" and row["domain"] == "W03" and row["route"] is None
            for row in probes
        ),
        "unbound LFS owner",
    )
    failures = [(row["selector"], row["differences"]) for row in probes if row["differences"]]
    complete = all(row["status"] == "observed" for row in probes)
    if require_clean:
        ledger.require(complete and not failures, "unconfirmed LFS reads before the claim")
    return (
        complete
        and failures == [("restart.verify.fork.lfs.client", ["repository"])]
        and probes[-1]["repository"] == c.FINAL
    )


def register(repo, directory):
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
    for rule, (path, line, token) in c.RULES.items():
        raw = rest.git_blob(repo, ce.PIN, path)
        ledger.require(token in raw.decode().splitlines()[line - 1], "changed CE spec")
        rules[rule] = dict(path=path, line=line, blob=tree[path])
    capture = (ledger.ROOT / rest.CAPTURE).read_bytes()
    ledger.require(ledger.digest(capture) == rest.CAPTURE_SHA, "changed REST fixture")
    routes = {" ".join(pair) for pair in ledger.decode(capture)["routes"]}
    ids = {}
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
            if kind != "rest":
                continue
            ledger.require(
                key not in ids
                and key in routes
                and row["suite"] == "T02"
                and row["disposition"] == "required"
                and row["required_legs"] == list(ledger.LEGS),
                "invalid REST binding",
            )
            ids[key] = row["domain"]
    ledger.require(
        dict(counts) == scope["counts"]
        and checksum.hexdigest() == scope["plan_sha256"]
        and routes == ids.keys()
        and set(c.ROUTES.values()) <= routes,
        "incomplete R00 plan",
    )
    ledger.require(all(ids[c.ROUTES[key]] == domain for key, domain in rename_pending.DOMAINS.items()),
                   "changed pending route owner")
    ledger.require(ids[c.ROUTES["file"]] == "W03", "changed repository file owner")
    return dict(
        borrowed={route: ids[route] for route in sorted(c.ROUTES.values())},
        rules=rules,
        scope_approved=scope["approved"],
        scope_gitcrab_sha=scope["gitcrab_sha"],
        plan_sha256=checksum.hexdigest(),
    )


def handoff(journey, output):
    if not output["disconnect_transfer"]:
        journey.transfer()
        return True
    output["stage"] = "transfer_disconnect"
    recovered = journey.transfer(disconnect=True, wrong_readback=output["control"] == "wrong-transfer-readback")
    output["recovered"] = recovered
    output["stage"] = "initial" if recovered else "unconfirmed_transfer"
    if output["control"] == "wrong-transfer-readback":
        ledger.require(not recovered and journey.rows[-1]["status"] == 200
                       and "project" in journey.rows[-1]["differences"], "wrong transfer control")
        output["recovery_control_matched"] = True
    return recovered


def summarize(output):
    rows = output["steps"]
    unknown = [row for row in rows if row["status"] == "unobserved"]
    if output["disconnect_transfer"]:
        ledger.require(len(unknown) == 1 and unknown[0]["selector"] == "handoff.transfer"
                       and unknown[0]["route"] == c.ROUTES["transfer"]
                       and "expected_status" not in unknown[0] and not unknown[0]["differences"]
                       and sum(r["route"] == c.ROUTES["transfer"] for r in rows) == 1,
                       "missing or repeated transfer")
    else:
        ledger.require(not unknown, "unexpected unobserved request")
    summary = lab.summarize([r for r in rows if r["status"] != "unobserved"])
    if unknown:
        summary["unobserved"] = len(unknown)
    return summary


def verify_stage(journey, output, prefix, index):
    journey.verify(prefix, index)
    if output.get("pending_ci"):
        rename_pending.observe(journey, output["control"] == "wrong-pending-job")
    if output.get("fork_wiki"):
        rename_wiki.observe(journey, output["control"] == "wrong-fork-image",
                            wrong_search=output["control"] == "wrong-wiki-search")
    if output.get("fork_issues"):
        rename_issues.observe(journey, output["control"] == "wrong-fork-issue")
    if output.get("event_pages"):
        rename_events.observe(journey, output["control"] == "repeat-event-page")
    if output["git_access"]:
        rename_access.observe(journey, output["control"] == "wrong-git-actor")
    if output.get("reclaim_path"):
        rename_reclaim.retained(journey)


def run(output, binary):
    wrong_claim_search = output["control"] == "wrong-reclaimed-search"
    wrong_claim_image = output["control"] == "wrong-reclaimed-image"
    wrong_claim_file = output["control"] == "wrong-reclaimed-file"
    wrong_claim_event = output["control"] == "wrong-reclaimed-event"
    wrong_claim_jobs = output["control"] == "wrong-reclaimed-jobs"
    reclaim = dict(with_lfs=output["reclaim_lfs"], wrong_lfs=output["control"] == "wrong-reclaimed-lfs")
    env = {k: os.environ[k] for k in ("PATH", "PGSHAREDIR", "LD_LIBRARY_PATH") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    ledger.require(pg.startswith("17."), "PostgreSQL 17 required")
    output.update(stage="postgres", postgres=pg)
    with tempfile.TemporaryDirectory(prefix="r00-") as work, chdir(work):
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
            stages = ["initial", "restart"]
            if output["reclaim_path"]:
                stages.append("reclaimed")
            processes = set()
            for stage in stages:
                output["stage"] = stage
                with local.smoke.application(
                    root, env, with_process=True, binary=binary, port=port
                ) as (base, child):
                    origin = local.Local(base, child)
                    ledger.require(
                        lab.binary_digest(f"/proc/{child.pid}/exe") == output["binary_sha256"],
                        "wrong server",
                    )
                    ids = local.check_actors(origin, tokens)
                    if stage == "initial":
                        port = client.endpoint(origin)
                        journey = p.Journey(
                            transport.Client(origin, tokens, root),
                            ids,
                            with_lfs=output["with_lfs"],
                            with_fork_wiki=output["fork_wiki"],
                            fault="wrong-fork-lfs" if output["control"] == "wrong-fork-lfs" else "none",
                        )
                        output["steps"] = journey.rows
                        journey.seed()
                        if output["pending_ci"]:
                            rename_pending.seed(journey)
                        if output["fork_wiki"]:
                            rename_wiki.seed(journey)
                        if output["fork_issues"]:
                            rename_issues.seed(journey)
                        verify_stage(journey, output, "before", 0)
                        if not handoff(journey, output):
                            output["summary"] = summarize(output)
                            return
                        verify_stage(journey, output, "moved", 1)
                        journey.rename()
                    else:
                        ledger.require(
                            port == client.endpoint(origin)
                            and child.pid not in processes
                            and ids == journey.ids,
                            "wrong restart",
                        )
                        journey.client = transport.Client(origin, tokens, root)
                    processes.add(child.pid)
                    if stage != "reclaimed":
                        verify_stage(journey, output, stage + ".verify", 2)
                    if stage == "restart" and output["reclaim_path"]:
                        output["stage"] = "reclaim_path"
                        rename_reclaim.create(journey, with_lfs=output["reclaim_lfs"])
                        if output["reclaim_issues"]:
                            rename_issues.claim(journey)
                        if output["reclaim_wiki"]:
                            rename_wiki.claim(journey)
                    if stage in ("restart", "reclaimed") and output["reclaim_path"]:
                        phase = "reclaimed.initial" if stage == "restart" else "reclaimed.restart"
                        rename_reclaim.observe(journey, phase, output["control"] == "wrong-retained-fetch", **reclaim)
                        if output["reclaim_files"]:
                            rename_files.observe(journey, wrong_claim_file, access=output["reclaim_file_access"])
                        if output["reclaim_issues"]:
                            rename_issues.observe_claim(journey, wrong_claim_search)
                        if output["reclaim_wiki"]:
                            rename_wiki.observe_claim(journey, wrong_claim_image)
                        if output["reclaim_events"]:
                            rename_events.observe_claim(journey, wrong_claim_event, access=output["reclaim_event_access"])
                        if output["reclaim_ci"]:
                            rename_pending.observe_claim(journey, wrong_claim_jobs)
                ledger.require(child.poll() is not None, "child alive")
    drift = lab.drift(output["steps"])
    if output["reclaim_path"]:
        output["stage"] = "reclaim_check"
        fault = output["control"] == "wrong-retained-fetch"
        drift.extend(rename_reclaim.check(output["steps"], fault, **reclaim))
        output["server_starts"] = len(processes)
        if fault:
            output["reclaim_control_matched"] = True
    if output["reclaim_files"]:
        output["stage"] = "reclaim_files_check"
        drift.extend(rename_files.check(output["steps"], wrong_claim_file, access=output["reclaim_file_access"]))
        if wrong_claim_file:
            output["reclaim_files_control_matched"] = True
    if output["pending_ci"]:
        output["stage"] = "pending_check"
        fault = output["control"] == "wrong-pending-job"
        drift.extend(rename_pending.check(output["steps"], fault, reclaimed=output["reclaim_ci"],
                                          wrong_jobs=wrong_claim_jobs))
        if wrong_claim_jobs:
            output["reclaim_ci_control_matched"] = True
        if fault:
            output["pending_control_matched"] = True
    if output["fork_wiki"]:
        output["stage"] = "fork_wiki_check"
        fault = output["control"] == "wrong-fork-image"
        wrong_search = output["control"] == "wrong-wiki-search"
        drift.extend(rename_wiki.check(output["steps"], fault, wrong_search=wrong_search,
                                       reclaimed=output["reclaim_wiki"], wrong_image=wrong_claim_image))
        if wrong_claim_image:
            output["reclaim_wiki_control_matched"] = True
        if fault:
            output["fork_wiki_control_matched"] = True
        if wrong_search:
            output["wiki_search_control_matched"] = True
    if output["fork_issues"]:
        output["stage"] = "fork_issues_check"
        fault = output["control"] == "wrong-fork-issue"
        drift.extend(rename_issues.check(output["steps"], fault, reclaimed=output["reclaim_issues"],
                                         wrong_search=wrong_claim_search))
        if wrong_claim_search:
            output["reclaim_issues_control_matched"] = True
        if fault:
            output["fork_issues_control_matched"] = True
    if output["event_pages"]:
        output["stage"] = "event_pages_check"
        fault = output["control"] == "repeat-event-page"
        drift.extend(rename_events.check(output["steps"], fault, reclaimed=output["reclaim_events"],
                                         wrong_event=wrong_claim_event, access=output["reclaim_event_access"]))
        if wrong_claim_event:
            output["reclaim_events_control_matched"] = True
        if fault:
            output["event_pages_control_matched"] = True
    if output["git_access"]:
        output["stage"] = "git_access_check"
        fault = output["control"] == "wrong-git-actor"
        rename_access.check(output["steps"], fault)
        if fault:
            output["git_access_control_matched"] = True
    if output["with_lfs"]:
        output["stage"] = "lfs_check"
        detected = lfs_control(output["steps"], require_clean=reclaim["wrong_lfs"])
        if reclaim["wrong_lfs"]:
            output["reclaim_lfs_control_matched"] = True
        if output["control"] == "wrong-fork-lfs":
            output["lfs_control_matched"] = detected
            ledger.require(detected, "requested LFS control was not isolated")
    output.update(
        stage="finished",
        summary=summarize(output),
        restart_drift=drift,
        requested_routes=sorted(
            {
                step["route"]
                for step in output["steps"]
                if step["route"] and step["status"] != "blocked"
            }
        ),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "scope", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument(
        "--lfs", action="store_true", help="fetch the source and fork objects with Git LFS"
    )
    parser.add_argument("--reclaim-path", action="store_true", help="reuse the old path and fetch across two restarts")
    parser.add_argument("--reclaim-files", action="store_true", help="bind path and commit file reads after reuse")
    parser.add_argument("--reclaim-file-access", action="store_true", help="check denied file reads after reuse")
    parser.add_argument("--reclaim-lfs", action="store_true", help="verify three cold LFS reads after path reuse and restart")
    parser.add_argument("--reclaim-issues", action="store_true", help="write and verify a third issue at the reused path")
    parser.add_argument("--reclaim-wiki", action="store_true", help="check Wiki uploads and old links after path reuse")
    parser.add_argument("--reclaim-events", action="store_true", help="check push histories by ID and path after reuse")
    parser.add_argument("--reclaim-event-access", action="store_true", help="check denied push history responses")
    parser.add_argument("--pending-ci", action="store_true", help="follow separate source and fork jobs")
    parser.add_argument("--reclaim-ci", action="store_true", help="check project pipelines and jobs after path reuse")
    parser.add_argument("--fork-wiki", action="store_true", help="compare source and fork Wiki images and search hits")
    parser.add_argument("--fork-issues", action="store_true", help="check overlapping issue numbers in the fork")
    parser.add_argument("--event-pages", action="store_true", help="check push event pagination in both orders")
    parser.add_argument("--git-access", action="store_true", help="read each Git alias with the inherited roles")
    parser.add_argument("--disconnect-transfer", action="store_true", help="close the socket before reading status")
    parser.add_argument(
        "--fault",
        choices=("none", "wrong-fork-lfs", "wrong-retained-fetch", "wrong-reclaimed-lfs",
                 "wrong-transfer-readback", "wrong-git-actor", "wrong-reclaimed-search", "wrong-reclaimed-image",
                 "wrong-reclaimed-event", "wrong-reclaimed-jobs", "wrong-reclaimed-file",
                 "repeat-event-page", "wrong-fork-issue", "wrong-pending-job", "wrong-fork-image", "wrong-wiki-search"),
        default="none",
    )
    args = parser.parse_args()
    if args.reclaim_files and not args.reclaim_path:
        parser.error("--reclaim-files requires --reclaim-path")
    if args.reclaim_file_access and not args.reclaim_files:
        parser.error("--reclaim-file-access requires --reclaim-files")
    if args.fault == "wrong-reclaimed-file" and not args.reclaim_files:
        parser.error("--fault wrong-reclaimed-file requires --reclaim-files")
    if args.reclaim_ci and not (args.reclaim_path and args.pending_ci):
        parser.error("--reclaim-ci requires --reclaim-path and --pending-ci")
    if args.fault == "wrong-reclaimed-jobs" and not args.reclaim_ci:
        parser.error("--fault wrong-reclaimed-jobs requires --reclaim-ci")
    if args.reclaim_events and not (args.reclaim_path and args.event_pages):
        parser.error("--reclaim-events requires --reclaim-path and --event-pages")
    if args.reclaim_event_access and not args.reclaim_events:
        parser.error("--reclaim-event-access requires --reclaim-events")
    if args.fault == "wrong-reclaimed-event" and not args.reclaim_events:
        parser.error("--fault wrong-reclaimed-event requires --reclaim-events")
    if args.reclaim_wiki and not (args.reclaim_path and args.fork_wiki):
        parser.error("--reclaim-wiki requires --reclaim-path and --fork-wiki")
    if args.fault == "wrong-reclaimed-image" and not args.reclaim_wiki:
        parser.error("--fault wrong-reclaimed-image requires --reclaim-wiki")
    if args.reclaim_issues and not (args.reclaim_path and args.fork_issues):
        parser.error("--reclaim-issues requires --reclaim-path and --fork-issues")
    if args.fault == "wrong-reclaimed-search" and not args.reclaim_issues:
        parser.error("--fault wrong-reclaimed-search requires --reclaim-issues")
    if args.reclaim_lfs and not (args.reclaim_path and args.lfs):
        parser.error("--reclaim-lfs requires --reclaim-path and --lfs")
    if args.fault == "wrong-reclaimed-lfs" and not args.reclaim_lfs:
        parser.error("--fault wrong-reclaimed-lfs requires --reclaim-lfs")
    if args.fault == "wrong-retained-fetch" and not args.reclaim_path:
        parser.error("--fault wrong-retained-fetch requires --reclaim-path")
    if args.fault == "wrong-pending-job" and not args.pending_ci:
        parser.error("--fault wrong-pending-job requires --pending-ci")
    if args.fault in ("wrong-fork-image", "wrong-wiki-search") and not args.fork_wiki:
        parser.error(f"--fault {args.fault} requires --fork-wiki")
    if args.fault == "wrong-fork-issue" and not args.fork_issues:
        parser.error("--fault wrong-fork-issue requires --fork-issues")
    if args.fault == "repeat-event-page" and not args.event_pages:
        parser.error("--fault repeat-event-page requires --event-pages")
    if args.fault == "wrong-transfer-readback" and not args.disconnect_transfer:
        parser.error("--fault wrong-transfer-readback requires --disconnect-transfer")
    if args.fault == "wrong-git-actor" and not args.git_access:
        parser.error("--fault wrong-git-actor requires --git-access")
    if args.fault == "wrong-fork-lfs" and not args.lfs:
        parser.error("--fault wrong-fork-lfs requires --lfs")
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
        component_votes=0,
        with_lfs=args.lfs,
        git_access=args.git_access,
        reclaim_path=args.reclaim_path,
        reclaim_files=args.reclaim_files,
        reclaim_file_access=args.reclaim_file_access,
        reclaim_wiki=args.reclaim_wiki,
        reclaim_lfs=args.reclaim_lfs,
        reclaim_issues=args.reclaim_issues,
        reclaim_events=args.reclaim_events,
        reclaim_event_access=args.reclaim_event_access,
        event_pages=args.event_pages,
        fork_wiki=args.fork_wiki,
        fork_issues=args.fork_issues,
        pending_ci=args.pending_ci,
        reclaim_ci=args.reclaim_ci,
        disconnect_transfer=args.disconnect_transfer,
        control=args.fault,
        blocked_legs=list(ledger.LEGS),
        stage="pins",
    )
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        ledger.require(lab.binary_digest(binary) == args.binary_sha256, "wrong binary")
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
        output.update(register(args.ce_source, args.scope))
        if args.lfs or args.git_access or args.reclaim_path:
            matrix = clients.compile_matrix(args.ce_source)
            for name, version in matrix["clients"]["git.lfs" if args.lfs else "git.http"]["tools"].items():
                tool = matrix["tools"][name]
                ledger.require(tool and tool["version"] == version, "unapproved Git client")
            output["client"] = matrix["tools"]["git"]
            if args.lfs:
                output["lfs_client"] = matrix["tools"]["git-lfs"]
        run(output, binary)
    except Exception as exc:
        output["fault"] = type(exc).__name__
    with args.out.open("xb") as file:
        file.write(ledger.encode(output))
    print("R00 single-engine", output["stage"], output.get("summary", "incomplete"))
    if "fault" in output:
        return 2
    if output["stage"] == "unconfirmed_transfer":
        return 1
    return int(
        bool(
            output["summary"]["difference"]
            or output["summary"]["blocked"]
            or output["restart_drift"]
        )
    )


if __name__ == "__main__":
    sys.exit(main())
