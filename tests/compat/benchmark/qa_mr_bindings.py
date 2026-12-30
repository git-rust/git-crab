"""Rebuild ten local MR pipeline observations and draft the corresponding T01 schedules."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile

import coverage_audit
import ledger
import qa_review
import rspec_ci_settings as settings
import rspec_mr_events as events
import rspec_mr_pipelines as family
import ruby_sources
import ui_bindings

SOURCE = "qa/" + family.SPEC[2:]
STEPS = (("settings", "read"), ("branch", "write"), ("before", "readback"), ("open", "write"),
         ("update", "write"), ("pipelines", "readback"), ("restart", "readback"))


def propose(qa):
    patches, cases, proof = [], [], []
    for key, (profile, skip, _) in events.CASES.items():
        row = qa[key]
        qa_review.unbound(row)
        ledger.require(row["kind"] == "qa" and row["id"] == key and row["suite"] == "T01"
                       and row["domain"] == "W07" and row["ce_blob"] == family.BLOB
                       and row["ce_source"] == SOURCE + "#L1", "wrong MR pipeline selector")
        phase = "enabled" if skip else "default"
        case = dict(case_id=f"qa.mr-push.{phase}.{profile}", driver="qa", domain="W07", role="owner",
                    data_state="private-project", client="translated.git.http", config="qa-mr-push-v1",
                    legs=list(ledger.LEGS), steps=[dict(id=name, kind=kind) for name, kind in STEPS])
        cases.append(case)
        patches.append(ui_bindings.proposal(row, scenario_ids=[case["case_id"]], fixture=case["config"],
                                            roles=["owner"], data_states=[case["data_state"]], clients=[case["client"]]))
        line, inclusion, *_ = family.MAPPING[key]
        proof.append(dict(id=key, case_id=case["case_id"], source=f"{SOURCE}#L{line}", inclusion=inclusion,
                          ce_blob=family.BLOB, skip_branch=skip, workflow=profile))
    return patches, cases, proof


def revisions():
    """Recreate the Git objects locally, independently of all reported commit IDs."""
    git = events.local.git_ops
    commits = {}
    with tempfile.TemporaryDirectory() as root:
        path = Path(root)
        env = git._environment(path)

        def commit(message):
            git._local(path, env, "add", ".")
            git._local(path, env, "commit", "-m", message)
            return git._local(path, env, "rev-parse", "HEAD").decode("ascii").strip()

        git._local(path, env, "init", "--template=", "-b", "main")
        (path / "README.md").write_text("# MR events\n")
        commit("Initial project")
        for key, (profile, skip, _) in events.CASES.items():
            branch = ("enabled-" if skip else "default-") + profile
            git._local(path, env, "switch", "-c", branch, "main")
            (path / ".gitlab-ci.yml").write_bytes(family.config(profile).encode())
            (path / "initial.txt").write_text("initial content")
            base = commit("Initial " + branch)
            (path / "update.txt").write_text("updated content")
            commits[key] = branch, base, commit("Push to existing MR")
    return commits


def reconstruct(row, ids, iids):
    """Rebuild the exact SQL and REST projections, allowing a diagnosed missing invalid MR."""
    invalid = row["profile"] == "invalid"
    count = 0 if invalid else 1
    result = {}
    for phase in ("opening", "initial"):
        opening = phase == "opening"
        sha = row["base"] if opening else row["sha"]
        observation = row[phase]
        decision = observation["decision"]
        expected = list(row["expected"])
        if opening and family.PUSH not in expected and row["profile"] != "mr":
            expected.append(family.PUSH)
        if invalid and decision == "invalid_yaml":
            expected.remove(family.MR)
        ledger.require(sorted(observation["sources"]) == sorted(expected), "unexplained pipeline set")
        runs = []
        mr = None
        for source, number, iid in zip(observation["sources"], observation["pipeline_ids"],
                                       observation["pipeline_iids"], strict=True):
            for value, seen in ((number, ids), (iid, iids)):
                ledger.require(type(value) is int and value > 0 and value not in seen, "reused pipeline")
                seen.add(value)
            ledger.require(not runs or runs[-1]["id"] > number, "pipeline order changed")
            ref = row["branch"]
            if source == family.MR:
                mr = number
                ref = f"refs/merge-requests/{row['iid']}/head"
            run = dict(id=number, iid=iid, project_id=row["pid"], source=source, ref=ref, sha=sha,
                       status="failed" if invalid else "pending", linked=True, valid=not invalid,
                       yaml_error=invalid, jobs=count, job_count=count)
            if invalid:
                run["detail_matches"] = True
            runs.append(run)
        if opening:
            push = [r for r in runs if r["source"] == family.PUSH]
            control = dict(events=1, idle=True, attempts=[], runs=push)
            result["branch_control"] = events.before_mr(row, control, push)
        attempt = dict(finished=True, result=decision, pipeline_id=mr)
        sql = dict(events=1, idle=True, attempts=[attempt], runs=runs)
        result[phase] = events.selected(row | {"sha": sha}, sql, runs, opening=opening)
        ledger.require(decision == result[phase]["expected_decision"] or invalid and decision == "invalid_yaml",
                       "unexplained scheduler result")
    result["restart"] = result["initial"]
    return result


def options(queries):
    result = {}
    for phase in ("default", "enabled", "restart"):
        enabled = phase != "default"
        docs = [("control", settings.CONTROL)]
        if phase == "enabled":
            docs.append(("write", queries[True]))
        docs.append(("read", settings.READ))
        result[phase] = dict(rest=enabled, available=True, rows=[
            dict(mode=mode, status=200, json=True, mentioned=[], differences=[], observed=mode == "control" or enabled,
                 document_sha256=ledger.digest(doc.encode())) for mode, doc in docs])
    return result


def validate(report, pins, commits):
    ledger.fields(report["cases"], events.CASES)
    cases, ids, iids = {}, set(), set()
    ordered = sorted(events.CASES, key=lambda key: events.CASES[key][1])
    pid = report["cases"][ordered[0]]["pid"]
    ledger.require(type(pid) is int and pid > 0, "invalid fixture project")
    for iid, key in enumerate(ordered, start=1):
        observed = report["cases"][key]
        profile, skip, expected = events.CASES[key]
        branch, base, sha = commits[key]
        row = dict(id=key, profile=profile, skip=skip, expected=expected, branch=branch, base=base, sha=sha,
                   yaml_sha256=ledger.digest(family.config(profile).encode()), pid=pid, iid=iid)
        replay = reconstruct(row | {phase: observed[phase] for phase in ("opening", "initial")}, ids, iids)
        cases[key] = row | replay
    checked = dict(pins, cases=cases)
    checked["outcome"] = events.verdict(checked)
    ledger.require(ledger.encode(report) == ledger.encode(checked), "MR pipeline report does not reproduce")
    return [key for key, row in cases.items() if row["outcome"] == "difference"]


def run(args):
    report = coverage_audit.pinned(args.capture.parent, args.capture.name, args.receipt)
    lock, prior, reviews, _, rows = ruby_sources.draft(args, ("qa",))
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    ledger.require(re.fullmatch(r"17\.[0-9]+", report["postgres"]), "expected PostgreSQL 17")
    patches, cases, proof = propose(rows["qa"])
    queries = settings.documents(args.ce_source, rows["qa"])
    pins = dict(stage="done", mode="qa_mr_push_local", scope_gitcrab_sha=lock["gitcrab_sha"],
                driver_sha256=ledger.digest(Path(events.__file__).read_bytes()), postgres=report["postgres"],
                ce_sha=ledger.CE, source_blob=family.BLOB, resource_blob=settings.BLOB, options=options(queries),
                role="owner", scope_approved=False, plan_sha256=lock["plan_sha256"], blocked_legs=list(ledger.LEGS),
                source_sha=args.source_sha, binary_sha256=args.binary_sha256, paired=False, behavioral_passes=0)
    differences = validate(report, pins, revisions())
    profile = ledger.decode(prior) + cases
    for _ in ledger.plan_steps(profile):
        pass
    files = {"reviews.jsonl": ui_bindings.append(reviews, patches), "profile.json": ledger.encode(profile),
             "bindings.jsonl": b"".join(map(ledger.encode, proof))}
    summary = dict(provenance=pins, receipt=args.receipt, scope_receipt=args.scope_receipt,
                   prior_reviews=ledger.digest(reviews), prior_profile=args.profile_receipt, differences=differences,
                   new_cases=len(cases), cases=len(profile), new_steps=len(list(ledger.plan_steps(cases))),
                   approved=False, behavioral_passes=0, component_votes=0, paired=False, blocked_legs=list(ledger.LEGS),
                   files={name: ledger.digest(raw) for name, raw in files.items()})
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("ce-source", "scope", "e8", "reviews", "profile", "capture", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "profile-receipt", "source-sha", "binary-sha256", "receipt"):
        cli.add_argument("--" + name, required=True)
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        result = run(args)
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, subprocess.SubprocessError):
        cli.error("blocked MR pipeline replay, check sources, capture, profile and scope receipts")
    print(ledger.encode({k: result[k] for k in ("new_cases", "new_steps", "differences", "behavioral_passes")})
          .decode().strip())


if __name__ == "__main__":
    os.umask(0o077)
    main()
