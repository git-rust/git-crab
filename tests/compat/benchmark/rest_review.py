"""Reproduce the local F01 proposal queue and combine it with the T02 repository profile."""
import argparse
import os
from pathlib import Path
import subprocess
import tarfile

import case_links
import coverage_audit
import inventory
import ledger
import publication
import rest
import rest_requests as plan


def combine(locked, drafts, profile, replace):
    """Replace whole local fixtures only when every displaced case is named."""
    list(ledger.plan_steps(profile))
    cases = {case["case_id"]: case for case in profile}
    rows, displaced = {}, {}
    for draft in drafts:
        route = draft["id"]
        ledger.require(route in locked and route not in rows, "unknown or duplicate proposal")
        selected = []
        for name in draft["scenario_ids"]:
            ledger.require(name in cases, "missing or reused case")
            case = cases.pop(name)
            ledger.require(case["legs"] == list(ledger.LEGS), "missing case leg")
            selected.append((case, None))
        ledger.require(selected and case_links.propose(locked[route], selected)[0] == draft,
                       "proposal and profile disagree")
        rows[route] = draft
        if route in plan.ROUTES:
            displaced[route] = draft["scenario_ids"]
    ledger.require(not cases, "unbound case")
    removed = sorted(name for names in displaced.values() for name in names)
    ledger.require(sorted(replace) == removed, "explicit replacement list differs")
    for route in plan.ROUTES:
        row = locked[route]
        ledger.require(row["domain"] == "W03" and row["exclusion"] is None
                       and not any(row[k] for k in ("scenario_ids", "roles", "clients", "fixture", "data_states")),
                       "T02 conflicts with existing review")
        rows[route] = plan.review(route)
    repository = plan.profile()
    merged = [case for case in profile if case["case_id"] not in removed] + repository
    list(ledger.plan_steps(merged))
    ledger.require({c["case_id"] for c in repository} == plan.CASES.keys(), "incomplete T02 profile")
    for case in repository:
        route, role = plan.CASES[case["case_id"]]
        row = rows[route]
        ledger.require(case["case_id"] in row["scenario_ids"] and case["role"] == role
                       and role in row["roles"] and case["client"] in row["clients"]
                       and case["data_state"] in row["data_states"] and case["domain"] == row["domain"]
                       and case["legs"] == list(ledger.LEGS), "invalid T02 binding")
    return dict(sorted(rows.items())), merged, displaced


def reviews(scope, source, rows):
    expected = scope["inputs"].get("reviews.jsonl")
    ledger.require((source is None) == (expected is None), "missing or unexpected base reviews")
    data = b""
    if source is not None:
        data = ledger.read_file(source.parent, source.name)
        ledger.require(ledger.digest(data) == expected, "base review digest changed")
        seen = set()
        for line in data.splitlines():
            key = inventory.key(ledger.decode(line))
            ledger.require(key not in seen and not (key[0] == "rest" and key[1] in rows),
                           "duplicate base review")
            seen.add(key)
        if data and not data.endswith(b"\n"):
            data += b"\n"
    return data + b"".join(ledger.encode(row) for row in rows.values())


def run(args):
    roots = (ledger.ROOT, args.scope, args.links, args.selectors, args.evidence, args.ce_source)
    ledger.require(not any(args.out.resolve().is_relative_to(root.resolve()) for root in roots),
                   "output overlaps inputs")
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists()),
                   "choose a fresh output directory")
    lock = coverage_audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    links = case_links.run(argparse.Namespace(**(vars(args) | {"mode": "verify", "out": args.links})))
    scope, locked, _, _ = rest.index(args.scope, args.ce_source, args.e8.read_bytes())
    ledger.require(ledger.encode(scope) == ledger.encode(lock) and scope["plan_sha256"] == links["plan_sha256"],
                   "different scope")

    def checked(name):
        data = ledger.read_file(args.links, name)
        ledger.require(ledger.digest(data) == links["outputs"][name], "verified proposals changed")
        return data

    drafts = [ledger.decode(line) for line in checked("proposals.jsonl").splitlines()]
    rows, profile, replaced = combine(locked, drafts, ledger.decode(checked("profile.json")), args.replace_case)
    files = {"reviews.jsonl": reviews(scope, args.reviews, rows), "profile.json": ledger.encode(profile)}
    summary = dict(ce=ledger.CE, scope_receipt=args.scope_receipt, links_receipt=ledger.digest(ledger.encode(links)),
                   replaced=replaced, proposed_routes=len(rows), cases=len(profile),
                   outputs={key: ledger.digest(value) for key, value in files.items()},
                   approved=False, behavioral_passes=0, paired=False, blocked_legs=list(ledger.LEGS))
    files["summary.json"] = ledger.encode(summary)
    if args.mode == "write":
        args.out.mkdir(mode=0o700)
        for key, content in files.items():
            with (args.out / key).open("xb") as stream:
                stream.write(content)
    publication.check(args.out, files)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("scope", "selectors", "evidence", "links", "ce-source", "e8", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "selector-receipt", "source-sha", "binary-sha256"):
        cli.add_argument("--" + name, required=True)
    for name in ("include-direct", "include-runner", "include-legacy"):
        cli.add_argument("--" + name, action="store_true")
    cli.add_argument("--journey", type=Path)
    cli.add_argument("--journey-receipt")
    cli.add_argument("--reviews", type=Path, help="original F01 review input, if any")
    cli.add_argument("--replace-case", action="append", default=[], help="one displaced local case ID")
    args = cli.parse_args()
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    try:
        summary = run(args)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError,
            subprocess.SubprocessError, tarfile.TarError):
        cli.error("cannot reproduce F01 draft, check receipts, original reviews and replacements")
    print("Proposed REST routes", summary["proposed_routes"], "cases", summary["cases"], "behavioral votes 0")


if __name__ == "__main__":
    os.umask(0o077)
    main()
