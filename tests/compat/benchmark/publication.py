"""Rebuild a sanitized HTTP contract report from one independently pinned ledger."""
import argparse
import csv
import io
import json
from pathlib import Path
import sys

import ingest
import ledger
import report_details
import report_history
import scoring
import serial_report


def alias(key):
    return "key-" + scoring.digest(key)


def table(headers, rows):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(rows)
    return stream.getvalue().encode()


def provenance(run):
    # The ledger validates all revision/digest shapes. Runtime identifiers may contain private labels.
    keys = ("driver_sha", "image_sha256", "machine_sha256", "config_sha256", "fixture_sha256", "plan_sha256")
    return dict(driver="contract", **{k: run[k] for k in keys},
                **{k: alias(run[k]) for k in ("run_id", "runtime", "clock", "fixture_seed")})


def public_summary(report, receipt, run):
    # Never export arbitrary labels, request URLs, field values, or text supplied by a driver.
    approved = ("version", "ce_version", "ce_sha", "gitcrab_sha", "binary_sha256",
                "scope_sha256", "profile_sha256", "lock_sha256", "provisional",
                "execution", "full", "directions", "decisions")
    summary = {k: report[k] for k in approved}
    summary.update(receipt=receipt, provenance=provenance(run),
                   review={alias(k): v for k, v in report["review"].items()},
                   domains={report_details.public_domain(k): v for k, v in report["domains"].items()},
                   performance="not_evaluated", transfer_integrity="not_evaluated",
                   blockers=len(report["blockers"]))
    ledger.require(summary["decisions"]["release"] is False, "HTTP evidence cannot grant release")
    summary["claim"] = "provisional" if summary["provisional"] else "HTTP profile only"
    return ledger.decode(ledger.encode(summary))


def markdown(data):
    lines = ["# HTTP contract evidence", "", f"Scope — {data['claim']}.",
             "Release remains unverified. Transfer integrity was not evaluated.",
             "No performance series supplied." if data["performance"] == "not_evaluated"
             else "See the separate serial performance decision below.", "",
             f"GitLab FOSS {data['ce_version']} at `{data['ce_sha']}`",
             f"GitCrab at `{data['gitcrab_sha']}`", f"Ledger `{data['receipt']}`", "",
             "## Run and environment", "",
             *(f"- {name} `{value}`" for name, value in data["provenance"].items()), "",
             "## Results", "",
             "| Scope | Required | Matched | Different | Unresolved | Confirmed | Resolved | Among resolved |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    groups = {"All required legs": data["full"], **data["directions"]}
    groups.update({key: domain["full"] for key, domain in sorted(data["domains"].items())})
    for name, row in groups.items():
        scores = [row[k]["percent"] for k in ("compatibility", "coverage", "agreement")]
        if data["provisional"]:
            scores = ["withheld"] * 3
        lines.append(f"| {name} | {row['N']} | {row['P']} | {row['D']} | {row['unresolved']} | "
                     + " | ".join(scores) + " |")
    lines.extend(["", "Confirmed counts matches over all required outcomes. Resolved also counts differences.",
                  "Agreement among resolved outcomes excludes inconclusive results. Never add direction totals.",
                  "", f"Blocker records — {data['blockers']}. [Inspect HTTP attempts](details.html) or open [differences.csv](differences.csv).", ""])
    extra = b"" if data["performance"] == "not_evaluated" else serial_report.markdown(data["performance"])
    history = report_history.markdown(data["history"]) if "history" in data else b""
    return "\n".join(lines).encode() + extra + history


def render(report, receipt, performance=None, comparison=None, *, details, run):
    summary = public_summary(report, receipt, run)
    extra = {"differences.csv": table(report_details.COLUMNS, details),
             "details.html": report_details.page(details)}
    if comparison is not None:
        summary["history"], rows = comparison
        extra["history.csv"] = table(report_history.COLUMNS, rows)
    if performance is not None:
        summary["performance"] = performance
        extra["performance.csv"] = table(serial_report.HEADERS, serial_report.rows(performance))
    if summary["provisional"]:
        for view in (summary, *summary["domains"].values()):
            for row in (view["full"], *view["directions"].values()):
                for key in ("compatibility", "coverage", "agreement"):
                    row[key]["percent"] = "withheld"
    cases = []
    for row in report["outcomes"]:
        cases.append([alias(row["key"]), row["status"], len(row["cases"]),
                      *(row["legs"].get(leg, "unplanned") for leg in scoring.LEGS)])
    failures = []
    for block in report["blockers"]:
        failures.append([alias(block.get("case_id")), block.get("leg", ""), block.get("attempt", ""),
                         block["reason"], alias(block.get("step")), block.get("count", "")])
    return {**extra,"summary.json": ledger.encode(summary), "compat_report.md": markdown(summary),
            "cases.csv": table(["key", "status", "clients", *scoring.LEGS], cases),
            "blockers.csv": table(["case", "leg", "attempt", "reason", "step", "count"], failures),
            "bindings.csv": table(["key", "case"], ((alias(row["key"]), alias(case))
                                  for row in report["outcomes"] for case in row["cases"]))}


def audited(directory, receipt, scope, rules, lock):
    verified = ledger.verify(directory, receipt)
    run, frozen, profile, _ = verified
    ledger.require(ledger.encode(ledger.check_inventory(scope, profile)) == ledger.encode(frozen),
                   "different scope")
    ledger.require(all(r["purpose"] == "behavior" for r in rules.values())
                   and all(case["driver"] == "contract" for case in profile),
                   "unsupported comparison policy")
    anchors = {name: [] for name in rules}

    def inventory(stream):
        for line in stream:
            row = ledger.decode(line)
            for name in row.get("scenario_ids", []):
                if name in anchors:
                    anchors[name].append(scoring.digest(row))
            yield row

    capture = report_details.Capture()
    with (scope / "inventory.jsonl").open("rb") as stream:
        report = scoring.recompute(verified, rules, capture.compare, lock_sha256=lock,
                                   inventory=inventory(stream))
    ledger.require(run["gitcrab_sha"] == report["gitcrab_sha"], "wrong revision")
    history = report_history.index(run, profile, rules, report, anchors, receipt)
    return run, report, history, capture.rows(verified, report)


def rebuild(directory, receipt, scope, rules, lock, *, serial=None, serial_lock=None, serial_receipt=None,
            previous=None):
    run, report, current, details = audited(directory, receipt, scope, rules, lock)
    comparison = None
    if previous is not None:
        comparison = report_history.compare(audited(*previous)[2], current)
    performance = None
    inputs = (serial, serial_lock, serial_receipt)
    if any(v is not None for v in inputs):
        ledger.require(all(inputs), "missing serial input")
        performance = serial_report.evaluate(run, ingest.read(serial), serial_lock, serial_receipt)
    return render(report, receipt, performance, comparison, details=details, run=run)


def check(directory, files):
    ledger.require(not directory.is_symlink() and {p.name for p in directory.iterdir()} == set(files)
                   and all(ledger.read_file(directory, name) == data for name, data in files.items()),
                   "report does not reproduce")


def arguments(cli):
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("ledger", "scope", "rules", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--receipt", required=True)
    cli.add_argument("--lock", required=True)
    cli.add_argument("--serial", type=Path)
    cli.add_argument("--serial-lock")
    cli.add_argument("--serial-receipt")
    for name in ("ledger", "scope", "rules", "receipt", "lock"):
        cli.add_argument("--previous-" + name, type=str if name in ("receipt","lock") else Path)


def from_args(args):
    prior = (args.previous_ledger, args.previous_receipt, args.previous_scope, args.previous_rules,
             args.previous_lock)
    previous = None
    if any(value is not None for value in prior):
        ledger.require(all(prior), "incomplete previous evidence")
        previous = (*prior[:3], ingest.read(args.previous_rules), args.previous_lock)
    return rebuild(args.ledger, args.receipt, args.scope, ingest.read(args.rules), args.lock,
                    serial=args.serial, serial_lock=args.serial_lock, serial_receipt=args.serial_receipt,
                    previous=previous)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    arguments(cli)
    args = cli.parse_args(argv)
    try:
        files = from_args(args)
        if args.mode == "write":
            args.out.mkdir(mode=0o700)
            for name, content in files.items():
                with (args.out / name).open("xb") as handle:
                    handle.write(content)
        check(args.out, files)
        summary = ledger.decode(files["summary.json"])
        budget = summary["performance"]["serial_budget_met"] if args.serial else None
        trend = summary.get("history", {}).get("unchanged_scope_pass")
        print(json.dumps({"verified": True, "claim": summary["claim"], "release": False, "serial_budget_met": budget,
                          "unchanged_scope_pass": trend,
                          "compatibility": summary["full"]["compatibility"]}, sort_keys=True))
        return 0 if summary["decisions"]["compatibility"] and budget is not False and trend is not False else 1
    except (OSError, KeyError, TypeError, ValueError, IndexError, AttributeError):
        print(json.dumps({"verified": False, "release": False}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
