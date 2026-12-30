"""Draft four T01 schedules from the native Users and repository file controls."""
import argparse
import os
from pathlib import Path
import re
import subprocess

import coverage_audit
import ledger
import qa_review
import rspec
import rspec_file_bridge as bridge
import rspec_modules
import rspec_repository_local as repo
import rspec_users as users
import rspec_users_native as native
import ruby_sources
import ui_bindings

REPORTS = ("users", "users_altered", "file", "altered")
FILE_SPEC = repo.FILE_ID[2:].split("[")[0]
FILE_BLOB, FILE_LINE, FILE_TITLE = repo.SPECS[repo.FILE_ID]
STATUSES = (201, 201, 200, 204, 200, 202)
METHODS = ("POST", "POST", "GET", "DELETE", "GET", "DELETE")


def provenance(args, lock, reference):
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    ruby, pg = reference["ruby"], reference["postgres"]
    ledger.require(re.fullmatch(r"3\.4\.[0-9]+", ruby) and re.fullmatch(r"17[0-9]{4}", pg), "unexpected runtime")

    def git(*args_git):
        return rspec.command(["git", "--no-lazy-fetch", "--no-replace-objects", *args_git],
                             args.ce_source, None, "CE source")

    deps = git("cat-file", "blob", ledger.CE + ":qa/Gemfile.lock")
    ledger.require(ledger.digest(deps) == rspec.GEMS, "changed dependency lock")
    packages = rspec_modules.pins(deps.decode().split("\nCHECKSUMS\n", 1)[1].splitlines(), native.NAMES)
    for path, blob in {**native.RUNTIME, FILE_SPEC: FILE_BLOB, users.SOURCE[2:]: native.USERS_BLOB}.items():
        ledger.require(git("rev-parse", ledger.CE + ":qa/" + path).decode().strip() == blob, "changed CE source")
    return dict(ce_sha=ledger.CE, stage="done", paired=False, qa_bundle_loaded=False, behavioral_passes=0,
                scope_approved=False, plan_sha256=lock["plan_sha256"], scope_receipt=args.scope_receipt,
                blocked_legs=list(ledger.LEGS), source_sha=args.source_sha, binary_sha256=args.binary_sha256,
                postgres=pg, ruby=ruby, packages=packages, harness_sha256=ledger.digest(native.HARNESS.read_bytes()),
                driver_sha256=ledger.digest(Path(native.__file__).read_bytes()))


def validate(reports, common):
    ledger.fields(reports, REPORTS)
    for name, observed in reports.items():
        altered = name in ("altered", "users_altered")
        expected = dict(common, change=altered, outcome="difference" if altered else "local_match")
        if name.startswith("users"):
            requests, examples = [], []
            for key, (action, line, _) in users.MAPPING.items():
                changed = altered and action == "known"
                requests.append(dict(id=key, line=line, changed=changed, status=200))
                examples.append(dict(id=key, line=line, result="failed" if changed else "passed"))
            expected.update(mode="native_users_with_local_transport", role="non_admin",
                            source_blobs={**native.RUNTIME, users.SOURCE[2:]: native.USERS_BLOB},
                            requests=requests, examples=examples)
        else:
            steps = zip(repo.FILE_STEPS, METHODS, STATUSES, strict=True)
            requests = [dict(step=step, method=method, status=status, matched=True, changed=altered and step == "read")
                        for step, method, status in steps]
            expected.update(mode="native_file_with_local_transport", role="non_admin_owner", state="fresh_account",
                            selected=repo.FILE_ID, expected=FILE_TITLE, source_blobs={**native.RUNTIME, FILE_SPEC: FILE_BLOB},
                            bridge_sha256=ledger.digest(Path(bridge.__file__).read_bytes()),
                            requests=requests[:3] if altered else requests,
                            examples=[dict(id=repo.FILE_ID, line=FILE_LINE, result="failed" if altered else "passed")])
        ledger.require(ledger.encode(observed) == ledger.encode(expected), "unverified native QA control")


def propose(qa):
    patches, cases, proof = [], [], []
    for key in (*users.MAPPING, repo.FILE_ID):
        row = qa[key]
        qa_review.unbound(row)
        source = "qa/" + key[2:].split("[")[0]
        if key == repo.FILE_ID:
            action, domain, blob, line = "lifecycle", "W03", FILE_BLOB, FILE_LINE
            role = "non-admin-owner"
            steps = [dict(id=step, kind="readback" if method == "GET" else "write")
                     for step, method in zip(repo.FILE_STEPS, METHODS, strict=True)]
            regular, control = "file", "altered"
        else:
            action, line, _ = users.MAPPING[key]
            domain, blob, role = "W01", native.USERS_BLOB, "non-admin"
            steps = [dict(id=action, kind="read")]
            regular, control = "users", "users_altered"
        ledger.require(row["kind"] == "qa" and row["id"] == key and row["suite"] == "T01"
                       and row["domain"] == domain and row["ce_blob"] == blob and row["ce_source"] == source+"#L1",
                       "wrong QA declaration")
        case = dict(case_id=f"qa.native.{regular}.{action}", driver="qa", domain=domain, client="rspec.local.v4",
                    config="qa-native-v1", data_state="fresh-account", role=role, legs=list(ledger.LEGS), steps=steps)
        patch = ui_bindings.proposal(row, scenario_ids=[case["case_id"]], fixture=case["config"],
                                     roles=[role], data_states=[case["data_state"]], clients=[case["client"]])
        patches.append(patch)
        cases.append(case)
        proof.append(dict(id=key, source=f"{source}#L{line}", ce_blob=blob, case_id=case["case_id"],
                          report=regular, control=control, changed=action in ("known", "lifecycle")))
    return patches, cases, proof


def run(args):
    ledger.require(not args.out.resolve().is_relative_to(args.captures.resolve()), "output overlaps captures")
    receipts = {name: getattr(args, name+"_receipt") for name in REPORTS}
    reports = {name: coverage_audit.pinned(args.captures, name+".json", receipt) for name, receipt in receipts.items()}
    lock, prior, reviews, _, rows = ruby_sources.draft(args, ("qa",))
    common = provenance(args, lock, reports["users"])
    validate(reports, common)
    patches, cases, proof = propose(rows["qa"])
    profile = ledger.decode(prior) + cases
    for _ in ledger.plan_steps(profile):
        pass
    files = {"reviews.jsonl": ui_bindings.append(reviews, patches), "profile.json": ledger.encode(profile),
             "bindings.jsonl": b"".join(map(ledger.encode, proof))}
    summary = dict(provenance=common, receipts=receipts, prior_reviews=ledger.digest(reviews),
                   prior_profile=args.profile_receipt, new_cases=len(cases), cases=len(profile),
                   new_steps=len(list(ledger.plan_steps(cases))), approved=False, behavioral_passes=0,
                   component_votes=0, paired=False, blocked_legs=list(ledger.LEGS),
                   files={name: ledger.digest(value) for name, value in files.items()})
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("ce-source", "scope", "reviews", "profile", "e8", "out", "captures"):
        cli.add_argument("--"+name, type=Path, required=True)
    for name in ("profile", "scope", *REPORTS):
        cli.add_argument("--"+name.replace("_", "-")+"-receipt", required=True)
    cli.add_argument("--binary-sha256", required=True)
    cli.add_argument("--source-sha", required=True)
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        summary = run(args)
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, subprocess.SubprocessError):
        cli.error("blocked native QA replay, check sources, scope, profile and original control receipts")
    print(ledger.encode({k: summary[k] for k in ("cases", "new_cases", "new_steps", "behavioral_passes")}).decode().strip())


if __name__ == "__main__":
    os.umask(0o077)
    main()
