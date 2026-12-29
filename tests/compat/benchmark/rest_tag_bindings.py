"""Review the two T02 tag list batches against one exact F01 route."""
import argparse
from collections import Counter
import os
from pathlib import Path
import re
import subprocess
import sys

import coverage_audit
import inventory
import ledger
import rest
import rest_client
import rest_tags
import selector_inventory
import ui_bindings

PLAN = "3853037368309b12fe2985b207049c639574113ecd7a6a27ba51e09a2c8dc292"
FIXTURE = "private-five-tags"
ROLES = ("reporter", "outsider", "anonymous")
BATCHES = ("initial", "reloaded")


def attempt(row, request):
    ledger.fields(row, ("id", "role", "route", "step", "status", "differences"))
    ledger.require(row["id"] == rest_tags.ROUTE and all(row[key] == request[key] for key in ("step", "route", "role")),
                   "unexpected tag selector")
    status = row["status"]
    ledger.require(type(status) is int and 200 <= status <= 599, "wrong status")
    denied = request["role"] != "reporter"
    differences = row["differences"]
    ledger.require(isinstance(differences, list) and len(set(differences)) == len(differences)
                   and ("status" in differences) == (status != (404 if denied else 200)), "wrong status difference")
    order = ["status", "content-type", *sorted(rest_client.CONTRACT_HEADERS - {"content-type"})]
    order.extend(["denied"] if denied else ["body", "names", "identity"])
    ledger.require(differences == [key for key in order if key in differences]
                   and not ("body" in differences and {"names", "identity"}.intersection(differences)),
                   "unexpected tag comparison")


def replay(data, source, binary, driver):
    pins = selector_inventory.pins("rest", data)
    ledger.require(pins == dict(driver_sha=driver, source_sha_declared=source, binary_sha256=binary),
                   "different tag build")
    ledger.fields(data, "mode stage outcome routes ce_sha paired behavioral_passes blocked_legs source_sha_declared "
                  "binary_sha256 driver_sha driver_dirty postgres commit initial reloaded unchanged format_version "
                  "request_plan_sha256".split())
    ledger.hexadecimal(data["commit"], 40)
    ledger.require(type(data["format_version"]) is int and data["format_version"] == 1
                   and data["mode"] == "single_engine_tag_pages" and data["routes"] == [rest_tags.ROUTE]
                   and data["request_plan_sha256"] == rest_tags.digest() == PLAN
                   and re.fullmatch(r"17\.[0-9]+", data["postgres"]) and type(data["unchanged"]) is bool,
                   "unexpected tag capture")
    planned = list(rest_tags.requests(1))
    links, cases = [], {}
    for phase in BATCHES:
        batch = data[phase]
        ledger.require(isinstance(batch, list) and len(batch) == len(planned) == 24, "missing tag calls")
        for index, (request, row) in enumerate(zip(planned, batch, strict=True)):
            attempt(row, request)
            name = f"t02.tags.{row['route']}.{row['role']}"
            case = cases.setdefault(name, dict(case_id=name, domain="W03", config=FIXTURE, role=row["role"],
                                               data_state="lightweight-tags", client="rest-v4", driver="contract",
                                               legs=list(ledger.LEGS), steps=[]))
            step = phase + "." + row["step"]
            case["steps"].append(dict(id=step, kind="read" if phase == "initial" else "readback"))
            links.append(dict(case_id=name, step=step, phase=phase, index=index,
                              status=row["status"], differences=row["differences"]))
    if data["unchanged"]:
        ledger.require(ledger.encode(data["initial"]) == ledger.encode(data["reloaded"]), "changed tag replay")
    failed = any(row["differences"] for row in links) or not data["unchanged"]
    ledger.require(data["outcome"] == ("difference" if failed else "local_match"), "changed tag verdict")
    return list(cases.values()), links


def bind(row, cases):
    ledger.require(row["kind"] == "rest" and row["id"] == rest_tags.ROUTE and row["domain"] == "W03"
                   and row["suite"] == "T02" and row["route_catalog"] == rest.CAPTURE
                   and row["disposition"] == "required" and row["exclusion"] is None
                   and row["required_legs"] == list(ledger.LEGS) and row["fixture"] is None
                   and all(row[key] == [] for key in ("clients", "roles", "data_states", "scenario_ids")),
                   "unexpected or previously bound tag route")
    patch = dict(roles=list(ROLES), clients=["rest-v4"], data_states=["lightweight-tags"], fixture=FIXTURE,
                 scenario_ids=[case["case_id"] for case in cases])
    inventory.review(row, patch, {})
    return dict(kind="rest", id=rest_tags.ROUTE, **patch)


def run(args):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source)), "private output")
    lock = coverage_audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    ledger.require(lock["approved"] is False and ledger.encode(lock["behavioral_passes"]) == ledger.encode(0)
                   and not (args.scope / "inventory.jsonl").is_symlink()
                   and lock["inputs"][rest.CAPTURE] == rest.CAPTURE_SHA
                   and lock["inputs"]["e8-plan.tsv"] == inventory.PLAN, "wrong scope")
    for name in ("inventory.py", "ce_sources.py", "owners.py"):
        path = "tests/compat/benchmark/" + name
        ledger.require(ledger.digest(ledger.read_file(ledger.ROOT, path)) == lock["inputs"][path],
                       "different scope compiler")
    rest.check_ce(args.ce_source)
    rest_tags.check_ce(args.ce_source)
    reviews = ledger.read_file(args.reviews.parent, args.reviews.name)
    ledger.require(ledger.digest(reviews) == lock["inputs"]["reviews.jsonl"], "wrong prior reviews")
    prior = coverage_audit.pinned(args.profile.parent, args.profile.name, args.profile_receipt)
    data = coverage_audit.pinned(args.capture.parent, args.capture.name, args.receipt)
    cases, links = replay(data, args.source_sha, args.binary_sha256, args.driver_sha)
    matches = []

    def records():
        for row in inventory.previous(args.scope):
            if row["kind"] == "rest" and row["id"] == rest_tags.ROUTE:
                matches.append(row)
            yield row

    ui_bindings.previous(records(), prior)
    ledger.require(len(matches) == 1, "missing or ambiguous tag route")
    patch = bind(matches[0], cases)
    profile = prior + cases
    list(ledger.plan_steps(profile))
    files = {"profile.json": ledger.encode(profile), "reviews.jsonl": ui_bindings.append(reviews, [patch]),
             "selectors.jsonl": b"".join(map(ledger.encode, links))}
    summary = dict(source_sha=args.source_sha, driver_sha=args.driver_sha, binary_sha256=args.binary_sha256,
                   scope_receipt=args.scope_receipt, profile_receipt=args.profile_receipt, capture=args.receipt,
                   ce_sha=ledger.CE, request_plan_sha256=PLAN, route=rest_tags.ROUTE, cases=len(profile),
                   new_cases=len(cases), linked_steps=len(links), differing_steps=sum(bool(r["differences"]) for r in links),
                   differences=Counter(key for row in links for key in row["differences"]),
                   unchanged=data["unchanged"], outcome=data["outcome"], paired=False, approved=False,
                   behavioral_passes=0, blocked_legs=list(ledger.LEGS),
                   files={name: ledger.digest(raw) for name, raw in files.items()})
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for key in ("scope", "ce-source", "capture", "reviews", "profile", "out"):
        cli.add_argument("--" + key, type=Path, required=True)
    for key in ("source-sha", "driver-sha", "binary-sha256", "receipt", "scope-receipt", "profile-receipt"):
        cli.add_argument("--" + key, required=True)
    args = cli.parse_args()
    try:
        print(ledger.encode(run(args)).decode().strip())
    except (KeyError, OSError, TypeError, ValueError, AttributeError, IndexError, subprocess.SubprocessError):
        print("Invalid tag diagnostic, source plan or review package", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
