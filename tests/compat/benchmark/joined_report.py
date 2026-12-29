"""Rebuild independent HTTP, serial and direct-transfer reports for a requested build."""
import argparse
import json
import os
from pathlib import Path
import sys

import capacity_export
import conversion_export
import inventory_evidence
import ledger
import publication
import rollback_budgets
import startup_export
import swap_report


def transfers(swap):
    headers = ("leg", "evidence", "receiver_gate", "first_failure", "observed", "blocked", "other",
               "time_to_verified_read_ns", "time_to_verified_write_ns", "downtime_ns")
    rows = []
    for leg in ("B", "C"):
        direction = swap["directions"][leg]
        counts = direction["counts"]
        observed, blocked = counts.get("observed", 0), counts.get("blocked", 0)
        rows.append([leg, swap["status"], direction["receiver_gate"], direction["first_failed_requirement"],
                     observed, blocked, sum(counts.values()) - observed - blocked,
                     "unverified", "unverified", "unverified"])
    return publication.table(headers, rows)


def recovery_report(args):
    targets = {key: getattr(args, key + "_ns") for key in rollback_budgets.LIMITS}
    if args.recovery is None:
        ledger.require(args.recovery_receipt is None and all(v is None for v in targets.values()),
                       "missing recovery evidence")
        return None

    raw = ledger.read_file(args.recovery.parent, args.recovery.name)
    result = rollback_budgets.verify(raw, args.recovery_receipt, targets)
    record = ledger.decode(raw)
    fields = ("receiver_fence", "rollback_to_read", "rollback_to_write", "rollback_verified")
    trial = record["trial"]
    times = {k: trial["measured_ns"][k] if trial is not None else None for k in fields}
    return dict(result, profile="synthetic-pg-bare-git", receipt=args.recovery_receipt,
                driver_sha256=record["sources"], targets_ns=targets, intervals_ns=times)


def recovery_table(recovery):
    actual = recovery["actual_ns"] or {}
    rows = [[key, value if value is not None else "unverified", "", "observed" if value is not None else "blocked"]
            for key, value in recovery["intervals_ns"].items()]
    for key in rollback_budgets.LIMITS:
        target = recovery["targets_ns"][key]
        rows.append([key, actual.get(key, "unverified"), "unset" if target is None else target,
                     recovery["checks"][key]])
    return publication.table(("metric", "actual_ns", "target_ns", "status"), rows)


def markdown(summary):
    http, swap = summary["http"], summary["swap"]
    full = http["full"]
    budget = summary["serial_budget_met"]
    performance = "not evaluated" if budget is None else ("met" if budget else "not met")
    lines = ["# GitLab FOSS 19.6.2 benchmark evidence", "",
             "GitCrab revision `" + http["gitcrab_sha"] + "`",
             "Binary SHA-256 `" + http["binary_sha256"] + "`",
             "CE revision `" + http["ce_sha"] + "`", "",
             "## HTTP contract profile", "",
             "Run `" + http["provenance"]["run_id"] + "` · " + http["claim"] + ".",
             f"Required {full['N']}, matched {full['P']}, different {full['D']}, unresolved {full['unresolved']}.",
             "Coverage " + full["coverage"]["percent"] + ", agreement among resolved outcomes "
             + full["agreement"]["percent"] + ", confirmed " + full["compatibility"]["percent"] + ".",
             "See [domains and provenance](http/compat_report.md), [cases](http/cases.csv),",
             "[differences](http/differences.csv) and [attempts](http/details.html).", "",
             "Serial budget — " + performance + "."]
    if budget is not None:
        lines.append("See [per-leg resource deltas](http/performance.csv).")
    if "history" in http:
        lines.append("See [historical comparisons](http/history.csv).")
    if "capacity" in summary:
        lines.extend(capacity_export.markdown(summary["capacity"]))
    if "conversion" in summary:
        lines.extend(conversion_export.markdown(summary["conversion"]))
    if "startup" in summary:
        lines.extend(startup_export.markdown(summary["startup"]))
    if "inventory" in summary:
        totals = summary["inventory"]["totals"]
        lines.extend(["", "## Source inventory", "",
                      f"Applicable {totals['applicable']}, implementation reviewed {totals['reviewed']},",
                      f"matched {totals['match']}, different {totals['difference']}, untested {totals['untested']}.",
                      "These counts trace source IDs to existing outcomes and add no behavioral votes.",
                      "See [domains](inventory/coverage.csv), [source mappings](inventory/inventory.csv),",
                      "[outcomes](inventory/outcomes.csv), [unresolved IDs](inventory/untested.csv),",
                      "[nonvoting IDs](inventory/nonvoting.csv) and [exclusions](inventory/exclusions.csv)."])
    if "recovery" in summary:
        control = summary["recovery"]
        lines.extend(["", "## Synthetic recovery", "",
                      "Independent D07 PostgreSQL and Git control — " + control["status"] + ".",
                      "See [recovery intervals and targets](recovery.csv).",
                      "These timings do not measure either application or either direct transfer."])
        if "failed_at" in control:
            lines.append("First blocked stage — " + control["failed_at"] + ".")
    lines.extend(["", "## Direct transfers", "",
                  "DB Swap input — " + swap["status"] + ".",
                  "These diagnostic selectors have no weight in the HTTP scores.",
                  "See [B and C separately](transfer.csv), [receiver diagnostics](swap/compat_report.md)",
                  "and [object retention](swap/objects.csv).", "",
                  "## Outstanding evidence", "",
                  "Implementation audit, conversion, full transfer integrity, rollback, time to verified reads",
                  "and writes, downtime, capacity and release readiness remain unverified.", ""])
    return "\n".join(lines).encode()


def rebuild(args):
    groups = {"http": publication.from_args(args)}
    http = ledger.decode(groups["http"]["summary.json"])
    ledger.require((http["gitcrab_sha"], http["binary_sha256"]) == (args.source, args.binary),
                   "requested HTTP build differs")
    raw = ledger.read_file(args.swap.parent, args.swap.name)
    ledger.require(ledger.digest(raw) == args.swap_receipt, "wrong swap receipt")
    data = ledger.decode(raw)
    groups["swap"] = swap_report.render(raw, args.swap_receipt, data["gitcrab"], data["binary_sha256"],
                                        args.source, args.binary)
    swap = ledger.decode(groups["swap"]["summary.json"])
    ledger.require(swap["ce"] == http["ce_sha"] == ledger.CE, "wrong CE revision")
    budget = http["performance"]["serial_budget_met"] if args.serial else None
    trend = http.get("history", {}).get("unchanged_scope_pass")
    complete = (http["decisions"]["compatibility"] and budget is True and trend is not False
                and swap["supported_subset_current"])
    if args.inventory:
        groups["inventory"] = inventory_evidence.rebuild(args.scope, args.ledger, groups["http"])
    capacity = capacity_export.rebuild(args)
    if capacity is not None:
        workload, groups["capacity"] = capacity
        complete = complete and workload["status"] == "consistent"
    conversion = conversion_export.rebuild(args)
    if conversion is not None:
        diagnostics, groups["conversion"] = conversion
        complete = complete and diagnostics["complete"]
        if "rollback" in diagnostics:
            complete = complete and diagnostics["rollback"]["checks_met"]
    artifacts = {folder + "/" + name: ledger.digest(body)
                 for folder, files in groups.items() for name, body in files.items()}
    table = transfers(swap)
    artifacts["transfer.csv"] = ledger.digest(table)
    summary = dict(version=1, http=http, swap=swap, artifacts=artifacts, serial_budget_met=budget,
                   supported_subset_current=complete, direct_verified=False, release=False,
                   pending=["implementation_audit", "conversion", "transfer_integrity", "rollback",
                            "verified_reads", "verified_writes", "downtime", "capacity", "release"])
    if args.inventory:
        summary["inventory"] = ledger.decode(groups["inventory"]["coverage.json"])
    root = {"transfer.csv": table}
    recovery = recovery_report(args)
    if recovery is not None:
        complete = complete and recovery["status"] == "met"
        summary.update(version=2, recovery=recovery, supported_subset_current=complete)
        root["recovery.csv"] = recovery_table(recovery)
        artifacts["recovery.csv"] = ledger.digest(root["recovery.csv"])
    if capacity is not None:
        summary.update(version=3, capacity=workload)
    if conversion is not None:
        summary.update(version=5 if "rollback" in diagnostics else 4, conversion=diagnostics)
    startup = startup_export.rebuild(args)
    if startup is not None:
        complete = complete and startup["ready"]
        summary.update(version=6, startup=startup, supported_subset_current=complete)
        root["startup.csv"] = startup_export.table(startup)
        artifacts["startup.csv"] = ledger.digest(root["startup.csv"])
    root.update({"compat_report.md": markdown(summary), "summary.json": ledger.encode(summary)})
    return root, groups, complete


def write(folder, files):
    folder.mkdir(mode=0o700)
    for name, content in files.items():
        with (folder / name).open("xb") as stream:
            stream.write(content)


def verify(directory, root, groups):
    ledger.require(not directory.is_symlink() and {p.name for p in directory.iterdir()} == root.keys() | groups.keys()
                   and all(ledger.read_file(directory, name) == data for name, data in root.items()),
                   "report does not reproduce")
    for folder, files in groups.items():
        publication.check(directory / folder, files)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    publication.arguments(cli)
    cli.add_argument("--inventory", action="store_true", help="require the complete frozen F01 source inventory")
    cli.add_argument("--source", required=True)
    cli.add_argument("--binary", required=True)
    cli.add_argument("--swap", required=True, type=Path)
    cli.add_argument("--swap-receipt", required=True)
    cli.add_argument("--startup-ce-source", type=Path, help="local pinned CE source repository")
    cli.add_argument("--startup-d02", type=Path, help="private D02 catalog directory")
    cli.add_argument("--startup-d03", type=Path, help="private D03 startup report")
    cli.add_argument("--startup-receipt", help="independent D02 and D03 five-file digest")
    cli.add_argument("--recovery", type=Path, help="private synthetic D07 record")
    cli.add_argument("--recovery-receipt")
    cli.add_argument("--capacity-plan", type=Path, help="frozen E8 v1 comparison plan")
    cli.add_argument("--capacity-lock")
    cli.add_argument("--capacity-series", type=Path, help="private raw E8 trial directory")
    cli.add_argument("--capacity-receipt", help="independently retained SHA-256 of the E8 trial index")
    for key in ("a", "final", "report", "lab"):
        cli.add_argument("--conversion-" + key, type=Path, help="private D05 E8 " + key + " record")
        cli.add_argument("--conversion-" + key + "-receipt", help="independently retained SHA-256")
    for key in rollback_budgets.LIMITS:
        cli.add_argument("--" + key + "-ns", type=int)
    args = cli.parse_args(argv)
    try:
        root, groups, complete = rebuild(args)
        if args.mode == "write":
            protected = (ledger.ROOT, args.ledger, args.scope, args.previous_ledger, args.previous_scope,
                         args.startup_ce_source, args.startup_d02)
            ledger.require(not any(args.out.resolve().is_relative_to(p.resolve()) for p in protected if p),
                           "private output")
            write(args.out, root)
            for folder, files in groups.items():
                write(args.out / folder, files)
        verify(args.out, root, groups)
        print(json.dumps(dict(verified=True, complete=complete, release=False)))
        return 0 if complete else 1
    except (OSError, KeyError, TypeError, ValueError, IndexError, AttributeError, ArithmeticError, RuntimeError):
        print(json.dumps(dict(verified=False, complete=False, release=False)))
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
