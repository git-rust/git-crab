"""Propose F01 REST bindings from complete current local driver profiles, without approving them."""
import argparse
from collections import Counter, defaultdict
from itertools import product
import os
from pathlib import Path
import tempfile

import coverage_audit as audit
import inventory
import ledger
import publication
import users


TYPED = {"users", "content", "packages", "releases", "reviews"}


def complete(profile, calls):
    """Require each recorded step once on exactly one method/path in this adapter."""
    by_case = defaultdict(dict)
    for line, row in calls:
        entry = by_case[row["selector"]]
        step = row["step"]
        ledger.require(step not in entry, "duplicate step")
        entry[step] = (line, row)
    planned = {spec["case_id"] for spec in profile}
    ledger.require(len(profile) == len(planned) and planned == by_case.keys(), "changed cases")
    for spec in profile:
        entry = by_case[spec["case_id"]]
        steps = {step["id"] for step in spec["steps"]}
        ledger.require(steps and len(steps) == len(spec["steps"]) and entry.keys() == steps,
                       "changed step plan")
        routes = {row["id"] for _, row in entry.values()}
        ledger.require(len(routes) == 1 and spec["legs"] == list(ledger.LEGS), "invalid case binding")
        if all(r["state"] == "called" and r["current"] is True for _, r in entry.values()):
            yield next(iter(routes)), spec, sorted(line for line, _ in entry.values())


def propose(row, cases):
    if row["scenario_ids"] or row["fixture"] or any(row[k] for k in ("clients", "roles", "data_states")):
        return None, "already_reviewed"
    specs = [case for case, _ in cases]
    if {s["domain"] for s in specs} != {row["domain"]}:
        return None, "owner_review"
    if len({s["config"] for s in specs}) != 1:
        return None, "multiple_fixtures"
    # F06 checks the Cartesian product. Do not invent a role/state pairing.
    axes = [sorted({s[key] for s in specs}) for key in ("role", "client", "data_state")]
    actual = {(s["role"], s["client"], s["data_state"]) for s in specs}
    if set(product(*axes)) != actual:
        return None, "missing_combination"
    names = sorted(s["case_id"] for s in specs)
    patch = dict(scenario_ids=names, fixture=specs[0]["config"], clients=axes[1],
                 roles=axes[0], data_states=axes[2])
    if not all(patch.values()):
        return None, "incomplete_fixture"
    inventory.review(dict(row), patch, {})
    return dict(kind="rest", id=row["id"], **patch), None


def collect(summary, raw, snapshot, source, binary):
    ledger.require((source, binary) == (summary["current_source_sha"], summary["current_binary_sha256"]),
                   "different index build")
    indexed = defaultdict(list)
    for line, data in enumerate(raw.splitlines(), 1):
        row = ledger.decode(data)
        indexed[row["name"]].append((line, row))
    cases, seen = defaultdict(list), set()
    for item in summary["reports"]:
        if item["module"] not in TYPED or item["current"] is not True:
            continue
        ledger.require(item["source_sha_declared"] == source and item["binary_sha256"] == binary,
                       "different profile build")
        data = ledger.decode(ledger.read_file(snapshot, item["name"]))
        profile = users.profile() if item["module"] == "users" else data["profile"]
        for key, spec, lines in complete(profile, indexed[item["name"]]):
            name = spec["case_id"]
            ledger.require(name not in seen, "case belongs to more than one profile")
            seen.add(name)
            cases[key].append((spec, dict(case_id=name, lines=lines, report=item["name"],
                                          report_sha256=item["sha256"], driver_sha=item["driver_sha"])))
    return cases


def render(args, lock, grouped, active):
    drafts, bindings, profile, reasons = [], [], [], Counter()
    for row in inventory.previous(args.scope):
        if row["kind"] != "rest":
            continue
        route = row["id"]
        cases = grouped.pop(route, [])
        if not cases:
            reasons["untyped_or_partial" if ("rest", route) in active else "no_current_calls"] += 1
            continue
        ledger.require(("rest", route) in active, "missing live evidence")
        proposed, reason = propose(row, cases)
        if reason:
            reasons[reason] += 1
            continue
        drafts.append(proposed)
        profile.extend(case for case, _ in cases)
        bindings.append(dict(kind="rest", id=route, domain=row["domain"],
                             source=row["ce_source"], observations=[proof for _, proof in cases]))
    ledger.require(not grouped and drafts and len(drafts) + sum(reasons.values()) == lock["counts"]["rest"],
                   "empty or partial inventory")
    list(ledger.plan_steps(profile))
    files = {"proposals.jsonl": b"".join(ledger.encode(r) for r in drafts),
             "sources.jsonl": b"".join(ledger.encode(r) for r in bindings),
             "profile.json": ledger.encode(profile)}
    summary = dict(ce=ledger.CE, gitcrab=args.source_sha, binary_sha256=args.binary_sha256,
                   scope_receipt=args.scope_receipt, selector_receipt=args.selector_receipt,
                   plan_sha256=lock["plan_sha256"], by_domain=dict(Counter(r["domain"] for r in bindings)),
                   proposed_routes=len(drafts), cases=len(profile), pending=dict(reasons),
                   outputs={name: ledger.digest(value) for name, value in files.items()},
                   approved=False, behavioral_passes=0, paired=False, blocked_legs=list(ledger.LEGS))
    files["summary.json"] = ledger.encode(summary)
    return files


def run(args):
    ledger.require(not any(args.out.resolve().is_relative_to(root.resolve()) for root in
                           (args.scope, args.selectors, args.evidence, ledger.ROOT)), "unsafe destination")
    lock = audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    with tempfile.TemporaryDirectory() as name:
        temp = Path(name)
        summary, clients, raw = audit.reproduce(args, temp, lock)
        index = audit.selectors(summary, clients, raw, args.source_sha, args.binary_sha256)
        grouped = collect(summary, raw, temp / "snapshot", args.source_sha, args.binary_sha256)
        files = render(args, lock, grouped, index["live"])
    if args.mode == "write":
        args.out.mkdir(mode=0o700)
        for key, content in files.items():
            with (args.out / key).open("xb") as stream:
                stream.write(content)
    publication.check(args.out, files)
    return ledger.decode(files["summary.json"])


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("scope", "selectors", "evidence", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "selector-receipt", "source-sha", "binary-sha256"):
        cli.add_argument("--" + name, required=True)
    args = cli.parse_args(argv)
    try:
        summary = run(args)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError):
        cli.error("could not reproduce the proposed bindings")
    print("Proposed REST routes", summary["proposed_routes"], "cases", summary["cases"],
          "behavioral votes 0")


if __name__ == "__main__":
    os.umask(0o077)
    main()
