"""Evaluate separately scheduled build regressions on native and direct DB Swap targets."""
import argparse
import json
import os
from pathlib import Path
import sys

import budgets
import ledger
import publication
import samples
import serial_report
import swap_report


def plans(plan):
    ledger.fields(plan, ("version", "builds", "trials", "count", "noise_ppm", "environment"))
    ledger.require(type(plan["version"]) is int and plan["version"] == 1, "invalid version")
    builds = plan["builds"]
    ledger.fields(builds, budgets.SIDES)
    for pin in builds.values():
        ledger.fields(pin, ("source", "binary", "swap_receipt"))
        ledger.hexadecimal(pin["source"], 40)
        ledger.hexadecimal(pin["binary"])
        ledger.hexadecimal(pin["swap_receipt"])
    ledger.require(all(builds["baseline"][key] != builds["candidate"][key]
                       for key in ("source", "binary", "swap_receipt")), "need two distinct builds")
    result = {}
    for leg in serial_report.LEGS:
        # In C the CE receiver stays fixed. The GitCrab origin of its data changes.
        targets = {s: ledger.IMAGE_SHA256 if leg == "C" else builds[s]["binary"] for s in budgets.SIDES}
        current = dict(version=budgets.VERSION, profile=samples.PROFILE, comparison="before_after_" + leg,
                       environment=plan["environment"], builds=targets, trials=plan["trials"],
                       count=plan["count"], noise_ppm=plan["noise_ppm"])
        budgets.freeze(current)
        result[leg] = current
    return result


def freeze(plan):
    return ledger.digest(ledger.encode(dict(format="direct-trends-v1", ce=ledger.CE, image=ledger.IMAGE_SHA256,
                                            plan=plan, profiles=plans(plan))))


def review(plan, captures, raw, *, lock, receipt):
    ledger.require(ledger.digest(raw) == receipt and freeze(plan) == lock, "changed series or plan")
    series = ledger.decode(raw)
    ledger.fields(series, ("lock", "results"))
    ledger.require(series["lock"] == lock, "unrelated series")
    ledger.fields(series["results"], serial_report.LEGS)
    ledger.fields(captures, budgets.SIDES)
    gates = {}
    for side, pin in plan["builds"].items():
        evidence = swap_report.directions(captures[side], pin["swap_receipt"], pin["source"], pin["binary"])
        gates[side] = {leg: report["supported_evidence_complete"] for leg, report in evidence.items()}
    legs = {}
    last = -1
    for leg, profile in plans(plan).items():
        trials = series["results"][leg]
        ready = leg == "A" or all(gates[side][leg] for side in budgets.SIDES)
        if isinstance(trials, dict):
            ledger.fields(trials, ("blocked",))
            reason = trials["blocked"]
            ledger.require(reason in (*serial_report.REASONS, "startup_refused"), "unknown blocker")
            legs[leg] = dict(status="blocked", blockers=[reason], metrics={}, ready=ready)
            continue
        ledger.require(ready, "unavailable direct replay")
        ledger.require(isinstance(trials, list), "missing trial list")
        records = []
        for trial in trials:
            ledger.require(isinstance(trial, dict) and trial.get("side") in budgets.SIDES
                           and trial.get("swap_receipt") == plan["builds"][trial["side"]]["swap_receipt"],
                           "wrong origin for measured receiver")
            records.append({k: v for k, v in trial.items() if k != "swap_receipt"})
        result = budgets.evaluate(profile, records, precommit=budgets.freeze(profile))
        first = trials[0]["performance"]["raw"]["requests"][0]["scheduled_ns"]
        ledger.require(first > last, "overlapping or reordered legs")
        last = trials[-1]["performance"]["raw"]["pss"][-1]["at_ns"]
        lengths = {tuple(r["received_bytes"] for r in t["performance"]["raw"]["requests"]) for t in trials}
        if len(lengths) != 1:
            result["blockers"].append("different_response_sizes")
            result["serial_budget_met"] = False
        state = "met" if result["serial_budget_met"] else "not_met"
        legs[leg] = dict(status=state, ready=ready, **result)
    return dict(version=1, scope=budgets.SCOPE, ce=ledger.CE, image=ledger.IMAGE_SHA256,
                lock=lock, receipt=receipt, builds=plan["builds"], gates=gates, legs=legs,
                serial_budget_met=all(r["status"] == "met" for r in legs.values()),
                capacity_verified=False, direct_verified=False, release=False)


def read(path):
    return ledger.read_file(path.parent, path.name)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("plan", "baseline", "candidate", "series", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--lock", required=True)
    cli.add_argument("--receipt", required=True)
    args = cli.parse_args(argv)
    try:
        captures = {side: read(getattr(args, side)) for side in budgets.SIDES}
        report = review(ledger.decode(read(args.plan)), captures, read(args.series), lock=args.lock, receipt=args.receipt)
        files = {"summary.json": ledger.encode(report),
                 "performance.csv": publication.table(serial_report.HEADERS, serial_report.rows(report))}
        ledger.require(not args.out.resolve().is_relative_to(ledger.ROOT.resolve()), "private output")
        args.out.mkdir(mode=0o700)
        for name, body in files.items():
            with (args.out / name).open("xb") as stream:
                stream.write(body)
        publication.check(args.out, files)
        print(json.dumps(dict(serial_budget_met=report["serial_budget_met"], release=False)))
        return 0 if report["serial_budget_met"] else 1
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, ArithmeticError):
        print(json.dumps(dict(invalid=True, release=False)))
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
