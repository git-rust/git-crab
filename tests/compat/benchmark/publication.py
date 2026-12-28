"""Rebuild a sanitized HTTP contract report from one independently pinned ledger."""
import argparse
import csv
import io
import json
from pathlib import Path
import re
import sys

import ingest
import ledger
import oracle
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


def public_summary(report, receipt):
    # Never export arbitrary labels, request URLs, field values, or text supplied by a driver.
    approved = ("version", "ce_version", "ce_sha", "gitcrab_sha", "binary_sha256",
                "scope_sha256", "profile_sha256", "lock_sha256", "provisional",
                "execution", "full", "directions", "decisions")
    summary = {k: report[k] for k in approved}
    summary.update(receipt=receipt, review={alias(k): v for k, v in report["review"].items()},
                   domains={k if re.fullmatch("W[0-9]{2}[A-Z]?", k) else alias(k): v
                            for k, v in report["domains"].items()},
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
                  "", f"Blocker records — {data['blockers']}. See the CSV tables for stable evidence keys.", ""])
    extra = b"" if data["performance"] == "not_evaluated" else serial_report.markdown(data["performance"])
    return "\n".join(lines).encode() + extra


def render(report, receipt, performance=None):
    summary = public_summary(report, receipt)
    extra = {}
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


def rebuild(directory, receipt, scope, rules, lock, *, serial=None, serial_lock=None, serial_receipt=None):
    verified = ledger.verify(directory, receipt)
    run, frozen, profile, _ = verified
    ledger.require(ledger.encode(ledger.check_inventory(scope, profile)) == ledger.encode(frozen),
                   "different scope")
    ledger.require(all(r["purpose"] == "behavior" for r in rules.values())
                   and all(case["driver"] == "contract" for case in profile),
                   "unsupported comparison policy")
    with (scope / "inventory.jsonl").open("rb") as stream:
        report = scoring.recompute(verified, rules, oracle.compare_events, lock_sha256=lock,
                                   inventory=(ledger.decode(line) for line in stream))
    ledger.require(run["gitcrab_sha"] == report["gitcrab_sha"], "wrong revision")
    performance = None
    inputs = (serial, serial_lock, serial_receipt)
    if any(v is not None for v in inputs):
        ledger.require(all(inputs), "missing serial input")
        performance = serial_report.evaluate(run, ingest.read(serial), serial_lock, serial_receipt)
    return render(report, receipt, performance)


def check(directory, files):
    ledger.require(not directory.is_symlink() and {p.name for p in directory.iterdir()} == set(files)
                   and all(ledger.read_file(directory, name) == data for name, data in files.items()),
                   "report does not reproduce")


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("ledger", "scope", "rules", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--receipt", required=True)
    cli.add_argument("--lock", required=True)
    cli.add_argument("--serial", type=Path)
    cli.add_argument("--serial-lock")
    cli.add_argument("--serial-receipt")
    args = cli.parse_args(argv)
    try:
        files = rebuild(args.ledger, args.receipt, args.scope, ingest.read(args.rules), args.lock,
                        serial=args.serial, serial_lock=args.serial_lock, serial_receipt=args.serial_receipt)
        if args.mode == "write":
            args.out.mkdir(mode=0o700)
            for name, content in files.items():
                with (args.out / name).open("xb") as handle:
                    handle.write(content)
        check(args.out, files)
        summary = ledger.decode(files["summary.json"])
        budget = summary["performance"]["serial_budget_met"] if args.serial else None
        print(json.dumps({"verified": True, "claim": summary["claim"], "release": False, "serial_budget_met": budget,
                          "compatibility": summary["full"]["compatibility"]}, sort_keys=True))
        return 0 if summary["decisions"]["compatibility"] and budget is not False else 1
    except (OSError, KeyError, TypeError, ValueError, IndexError, AttributeError):
        print(json.dumps({"verified": False, "release": False}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
