"""Draft F01 bindings for the translated inherited Developer examples, offline."""
import argparse
from collections import Counter
import os
from pathlib import Path
import re

import case_links
import coverage_audit
import inventory
import ledger
import publication
import rest_requests as rest
import rspec
import rspec_inherited as api
import rspec_inherited_local as api_local
import rspec_push as git
import rspec_push_local as git_local

SPEC = "qa/" + api.SPEC[2:]
PUSH = {key: (*pair, "push") for key, pair in git.MAPPING.items()}
MAPPING = api.MAPPING | PUSH
READS = {label: dict(project_status=200, branch_status=200, public=True, main=True)
         for label in ("id", "path")}


def check_ce(source):
    def read(*args):
        return rspec.command(["git", "--no-lazy-fetch", "--no-replace-objects", *args], source, None, "git")

    ledger.require(read("rev-parse", "HEAD").decode().strip() == ledger.CE
            and read("rev-parse", ledger.CE + ":" + SPEC).decode().strip() == api.BLOB, "wrong CE revision or spec")
    lines = read("cat-file", "blob", api.BLOB).splitlines()
    ledger.require(not api.MAPPING.keys() & PUSH.keys()
            and all(0 < line <= len(lines) and lines[line - 1].strip() == b") do" for line, _, _ in MAPPING.values()),
            "invalid RSpec declarations")


def unbound(row):
    ledger.require(row["disposition"] == "required" and row["exclusion"] is None
            and row["required_legs"] == list(ledger.LEGS) and row["fixture"] is None
            and all(row[k] == [] for k in ("scenario_ids", "roles", "clients", "data_states")),
            "conflicting or non-executable inventory row")


def scope_rows(args):
    lock = coverage_audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    path = args.scope / "inventory.jsonl"
    ledger.require(path.is_file() and not path.is_symlink() and lock["approved"] is False
            and isinstance(lock["blockers"], dict) and lock["blockers"], "need an unapproved F01 scope")
    ledger.require(ledger.encode(lock["behavioral_passes"]) == ledger.encode(0), "invalid scope credit")
    qa, routes, seen, bound, counts = {}, {}, set(), set(), Counter()
    for row in inventory.previous(args.scope):
        kind, key = inventory.key(row)
        ledger.require((kind, key) not in seen, "duplicate inventory key")
        seen.add((kind, key))
        counts[kind] += 1
        bound.update(row["scenario_ids"])
        if kind == "qa":
            ledger.require(row["disposition"] == "required" and row["exclusion"] is None
                    and row["ce_source"] == "qa/" + key[2:].split("[")[0] + "#L1", "invalid QA contract")
            qa[key] = row
        elif kind == "rest":
            routes[key] = row
    ledger.require(ledger.encode(dict(counts)) == ledger.encode(lock["counts"]) and qa.keys() == rspec.pinned()
            and {key for key in qa if key.startswith(api.SPEC + "[")} == MAPPING.keys(), "changed QA set")
    for key in MAPPING:
        row = qa[key]
        unbound(row)
        ledger.require(row["ce_blob"] == api.BLOB and row["domain"] == "W01" and row["suite"] == "T01",
                "unexpected QA source or owner")
    return lock, qa, routes, bound


def observation(entry, line, actor, operation):
    """Accept only complete controls and the reviewed local response classes."""
    parent = actor == "parent"
    expected = dict(line=line, membership=actor, operation=operation, reads=READS)
    if operation != "push":
        missing = not parent and entry.get("status") == 404
        status = 201 if parent else 403
        label = "created" if parent else ("branch_denied" if operation == "commit" else "forbidden")
        if missing:
            status, label = 404, "not_found"
        expected.update(expected=201 if parent else 403, status=status, reason=label,
                        expectation=not missing, initial=True, restart=True)
    else:
        if parent:
            status, label, code = None, "accepted", 0
            facts = dict(git_content=True, api_content=True)
        else:
            missing = entry["push"]["decision"] == "missing_repository"
            status, label = (404, "missing_repository") if missing else (403, "denied")
            code = entry["push"]["exit"]
            ledger.require(type(code) is int and (code == 128 if missing else code in (1, 128)), "wrong Git exit")
            discovery = dict(status=status, media="text/plain", body="not_found" if missing else "ce_exact")
            expected["receive_get"] = dict(before=discovery, restart=discovery)
            facts = dict(no_new_branch=True)
        expected["push"] = dict(exit=code, decision=label)
        for stage in ("initial", "restart"):
            expected[stage] = dict(facts, reads=READS, owner_heads=True, actor_heads=True)
    ledger.require(ledger.encode(entry) == ledger.encode(expected), "unverified inherited observation")
    return status, label


def evidence(args, lock):
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    common = dict(stage="done", paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS),
                  source_sha=args.source_sha, binary_sha256=args.binary_sha256, stable_refs=True,
                  ce_sha=ledger.CE, source_blob=api.BLOB, scope_gitcrab_sha=lock["gitcrab_sha"],
                  plan_sha256=lock["plan_sha256"], scope_approved=False)
    fixture = ledger.digest(Path(api_local.__file__).read_bytes())
    proof, outcomes = {}, {}
    for name, driver, mapping in (("inherited", api_local, api.MAPPING), ("push", git_local, PUSH)):
        path = getattr(args, name)
        receipt = getattr(args, name + "_receipt")
        data = coverage_audit.pinned(path.parent, path.name, receipt)
        if driver is api_local:
            extra = dict(mode="translated_api", main_unchanged=True)
            ledger.require(re.fullmatch(r"17\.[0-9]+", data["postgres"]), "unexpected PostgreSQL")
            common["postgres"] = data["postgres"]
        else:
            ledger.require(re.fullmatch(r"git version [0-9]+(?:\.[0-9]+)+", data["git"]), "unexpected Git")
            extra = dict(mode="translated_cli_http", fixture_sha256=fixture, git=data["git"])
        cases = data["cases"]
        ledger.fields(cases, mapping)
        for key in mapping:
            line, actor, operation = MAPPING[key]
            status, label = observation(cases[key], line, actor, operation)
            proof[key] = dict(qa_id=key, source=f"{SPEC}#L{line}", source_blob=api.BLOB, membership=actor,
                              operation=operation, status=status, local_observation=label, report=name,
                              report_sha256=receipt, driver_sha256=data["driver_sha256"], behavioral_passes=0)
        outcome = outcomes[name] = driver.verdict(data)
        expected = dict(common, **extra, cases=cases, outcome=outcome,
                        driver_sha256=ledger.digest(Path(driver.__file__).read_bytes()))
        ledger.require(outcome in ("difference", "local_match") and ledger.encode(data) == ledger.encode(expected),
                "inconsistent driver result")
    return proof, outcomes


def scenario(actor, operation):
    push = operation == "push"
    steps = [dict(id="visibility", kind="read")]
    if push and actor == "subgroup":
        steps.append(dict(id="discovery", kind="read"))
    steps.extend([dict(id=operation, kind="write"), dict(id="initial", kind="readback"),
                  dict(id="restart", kind="readback")])
    return dict(case_id=f"qa.inherited.{actor}.{operation}", domain="W01", driver="qa",
                client="translated.git.http" if push else "translated.inherited.v4",
                config="inherited-git-http" if push else "inherited-api", data_state="nested-public-readme",
                role=actor + "-developer", legs=list(ledger.LEGS), steps=steps)


def base_draft(args, lock, routes):
    pins = (args.base_reviews, args.base_reviews_receipt, args.base_profile, args.base_profile_receipt)
    if all(value is None for value in pins):
        return b"", []
    ledger.require(all(pins), "supply both pinned draft files")
    raw = ledger.read_file(args.base_reviews.parent, args.base_reviews.name)
    ledger.require(not args.base_reviews.parent.is_symlink() and ledger.digest(raw) == args.base_reviews_receipt
            and raw.endswith(b"\n"), "invalid base reviews")
    profile = coverage_audit.pinned(args.base_profile.parent, args.base_profile.name, args.base_profile_receipt)
    list(ledger.plan_steps(profile))
    active = {case["case_id"]: case for case in profile}
    ledger.require(all(case["legs"] == list(ledger.LEGS) for case in profile), "incomplete draft legs")
    t02 = {c["case_id"]: c for c in rest.profile()}
    used, prefix = set(), bytearray()
    for line in raw.splitlines(keepends=True):
        row = ledger.decode(line)
        key = inventory.key(row)
        ledger.require(key not in used, "duplicate draft key")
        used.add(key)
        if key[0] != "rest":
            ledger.require(key[0] != "qa" and set(row) <= {"kind", "id", "domain", "flag_review"},
                    "only pinned routing reviews may precede the REST draft")
            prefix.extend(line)
            continue
        route = row["id"]
        ledger.require(route in routes, "unknown route")
        original = routes[route]
        unbound(original)
        selected = []
        for name in row["scenario_ids"]:
            ledger.require(name in active, "missing or reused case")
            selected.append(active.pop(name))
        if route in rest.ROUTES:
            ledger.require(original["domain"] == "W03" and row == rest.review(route)
                    and selected == [t02[name] for name in row["scenario_ids"]], "changed T02 mapping")
        else:
            ledger.require(selected and case_links.propose(original, [(c, None) for c in selected])[0] == row,
                    "inconsistent REST draft")
    ledger.require(not active and raw.startswith(prefix)
            and (ledger.digest(prefix) if prefix else None) == lock["inputs"].get("reviews.jsonl"),
            "changed routing prefix or unbound cases")
    return raw, profile


def run(args):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
            and not any(args.out.resolve().is_relative_to(root.resolve())
                        for root in (ledger.ROOT, args.scope, args.ce_source)), "invalid output")
    check_ce(args.ce_source)
    lock, rows, routes, bound = scope_rows(args)
    proof, outcomes = evidence(args, lock)
    reviews, profile = base_draft(args, lock, routes)
    for key in sorted(proof):
        _, actor, operation = MAPPING[key]
        case = scenario(actor, operation)
        patch = dict(scenario_ids=[case["case_id"]], roles=[case["role"]], clients=[case["client"]],
                     data_states=[case["data_state"]], fixture=case["config"])
        inventory.review(rows[key], patch, {})
        reviews += ledger.encode(dict(kind="qa", id=key, **patch))
        profile.append(case)
        proof[key]["case_id"] = case["case_id"]
    ledger.require(not bound.intersection(c["case_id"] for c in profile), "case already bound by F01")
    steps = sum(1 for _ in ledger.plan_steps(profile))
    files = {"reviews.jsonl": reviews, "profile.json": ledger.encode(profile),
             "bindings.jsonl": b"".join(ledger.encode(proof[key]) for key in sorted(proof))}
    summary = dict(ce_sha=ledger.CE, scope_receipt=args.scope_receipt, plan_sha256=lock["plan_sha256"],
                   scope_gitcrab_sha=lock["gitcrab_sha"], source_sha=args.source_sha, binary_sha256=args.binary_sha256,
                   base_reviews_receipt=args.base_reviews_receipt, base_profile_receipt=args.base_profile_receipt,
                   qa_bindings=len(proof), outcomes=outcomes, cases=len(profile), planned_steps=steps,
                   local_families=rspec.reconcile(rows, translated=MAPPING, attempted=proof,
                                                  skipped=rows.keys() - MAPPING.keys()),
                   outputs={key: ledger.digest(value) for key, value in files.items()},
                   approved=False, paired=False, blocked_legs=list(ledger.LEGS), behavioral_passes=0)
    files["summary.json"] = ledger.encode(summary)
    if args.mode == "write":
        args.out.mkdir(mode=0o700)
        for name, data in files.items():
            with (args.out / name).open("xb") as target:
                target.write(data)
    publication.check(args.out, files)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("scope", "ce-source", "inherited", "push", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "inherited-receipt", "push-receipt", "source-sha", "binary-sha256"):
        cli.add_argument("--" + name, required=True)
    for name in ("base-reviews", "base-profile"):
        cli.add_argument("--" + name, type=Path)
        cli.add_argument("--" + name + "-receipt")
    try:
        summary = run(cli.parse_args())
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
        cli.error("cannot reproduce T01 draft, check the scope, source, reports and base draft")
    print("Proposed QA cases", summary["qa_bindings"], "total", summary["cases"], "behavioral votes 0")


if __name__ == "__main__":
    os.umask(0o077)
    main()
