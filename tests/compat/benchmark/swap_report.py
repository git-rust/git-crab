"""Reproduce the two direct transfer diagnostics from a single private DB Swap receipt."""
import argparse
from collections import Counter
import os
from pathlib import Path
import sys

import direct_b_objects
import direct_c
import direct_c_objects
import ledger
import publication


def directions(raw, receipt, source, binary):
    b = direct_b_objects.extract(raw, receipt, source)
    c = direct_c.extract(raw, receipt, source)
    objects = direct_c_objects.extract(raw, receipt, source)
    ledger.require(all(r["binary_sha256"] == binary and r["pinned_image"] is True
                       and r["ce"] == ledger.CE for r in (b, c, objects)), "wrong binary or image")
    ledger.require(b["input_sha256"] == c["input_sha256"] == objects["receipt"] == receipt
                   and b["gitcrab"] == c["gitcrab"] == objects["source"] == source,
                   "unrelated receipts")
    seed = ledger.decode(raw)["runs"].get("rust", {}).get("cases", {})
    c["seed_selectors"] = (direct_b_objects.trace(seed, "seed") if c["stages"]["seed_identity"]
                           else dict.fromkeys(direct_c.EXPECTED["seed"], "blocked"))
    c.update(receiver_gate=objects["receiver_gate"], objects=objects["objects"],
             object_states=objects["object_states"], copy_counts=objects["copy_counts"],
             supported_evidence_complete=objects["supported_evidence_complete"])
    return {"B": b, "C": c}


def codes(entry):
    labels = [*entry.get("categories", []), *entry.get("classes", []),
              *entry.get("objects", []), *entry.get("sqlstates", [])]
    return ", ".join(labels) or ("malformed" if entry.get("malformed") else "none recorded")


def markdown(summary):
    lines = ["# Direct DB Swap diagnostics", "",
             "Evidence status — " + summary["status"] + ".", "",
             "GitLab FOSS 19.6.2 at " + summary["ce"],
             "Captured GitCrab at " + summary["source"],
             "Captured binary SHA-256 — " + summary["binary"],
             "Requested GitCrab at " + summary["requested_source"],
             "Requested binary SHA-256 — " + summary["requested_binary"],
             "Input SHA-256 — " + summary["receipt"], "",
             "A recorded selector indicates an observation only. Object retention and the full",
             "transfer require separate proof. No behavioral votes or performance decisions are awarded.", "",
             "| Direction | First unmet requirement | Receiver gate | Observed | Blocked | Other |",
             "| --- | --- | --- | ---: | ---: | ---: |"]
    for leg, name in (("B", "CE → GitCrab"), ("C", "GitCrab → CE")):
        row = summary["directions"][leg]
        counts = row["counts"]
        observed, blocked = counts.get("observed", 0), counts.get("blocked", 0)
        lines.append(f"| {name} | {row['first_failed_requirement'] or 'none in subset'} | "
                     f"{row['receiver_gate'] or 'none in subset'} | {observed} | {blocked} | "
                     f"{sum(counts.values()) - observed - blocked} |")
    b, c = (summary["directions"][leg] for leg in ("B", "C"))
    for leg in ("B", "C"):
        missing = summary["directions"][leg]["seed_exceptions"]
        if summary["directions"][leg]["seed_counts"] == {"blocked": len(direct_c.EXPECTED["seed"])}:
            lines.extend(["", "No attributable seed selectors for " + leg + "."])
        elif missing:
            lines.extend(["", "Seed exceptions for " + leg + " — " + ", ".join(sorted(missing))])
    lines.extend(["", "## B · CE → GitCrab", "",
                  "SQLx table present before and after — " + str(b["sqlx"]["before"]) + " / "
                  + str(b["sqlx"]["after"]) + ".", "Receiver signatures — " + codes(b["diagnostics"]),
                  "", "## C · GitCrab → CE", ""])
    for key in ("read_probe", "write_probe"):
        probe = c[key]
        lines.append(f"* {key} — {probe['state']}. Diagnostic signatures — "
                     + codes(probe.get("diagnostics", {})))
    lines.extend(["", "Rails signatures — " + codes(c["diagnostics"]), "",
                  "A rolled-back update cannot demonstrate a committed application write.",
                  "See [seeds.csv](seeds.csv), [replay.csv](replay.csv) and [objects.csv](objects.csv) for the diagnostic rows.",
                  "Unmeasured downtime, restart and prior deletions remain unverified.", ""])
    return "\n".join(lines).encode()


def render(raw, receipt, source, binary, requested_source, requested_binary):
    for value, size in ((source, 40), (binary, 64), (requested_source, 40), (requested_binary, 64)):
        ledger.hexadecimal(value, size)
    reports = directions(raw, receipt, source, binary)
    current = (source, binary) == (requested_source, requested_binary)
    status = "same build" if current else "historical only"
    seeds, replay, objects, states = [], [], [], {}
    for leg, report in reports.items():
        seed_rows = report["seed_selectors"]
        ledger.require(set(seed_rows) == set(direct_c.EXPECTED["seed"]), "invalid seed")
        for selector in direct_c.EXPECTED["seed"]:
            seeds.append([leg, selector, seed_rows[selector], status])
        selectors = report["selectors"]
        ledger.require(set(selectors) == set(direct_c.EXPECTED["replay"])
                       and Counter(selectors.values()) == report["counts"], "missing or extra replay")
        for selector in direct_c.EXPECTED["replay"]:
            replay.append([leg, selector, selectors[selector], status])
        for obj, record in report["objects"].items():
            objects.append([leg, obj, record["seed"]["state"], record["receiver"]["state"],
                            record["receiver"].get("reason") or "", status])
        states[leg] = {k: report[k] for k in ("first_failed_requirement", "receiver_gate", "stages",
                       "counts", "copy_counts", "diagnostics", "supported_evidence_complete", "unproven")}
        states[leg]["seed_counts"] = dict(Counter(seed_rows.values()))
        states[leg]["seed_exceptions"] = [s for s, state in seed_rows.items() if state != "observed"]
    states["B"].update(sqlx=reports["B"]["sqlx"], explicit_targets=reports["B"]["explicit_targets"])
    states["C"].update({key: reports["C"][key] for key in ("read_probe", "write_probe", "http", "explicit_targets")})
    complete = current and all(r["supported_evidence_complete"] for r in reports.values())
    summary = dict(version=1, ce=ledger.CE, source=source, binary=binary, requested_source=requested_source,
                   requested_binary=requested_binary, receipt=receipt, status=status, directions=states,
                   supported_subset_current=complete, direct_verified=False, release=False, behavioral_passes=0)
    return {"summary.json": ledger.encode(summary), "compat_report.md": markdown(summary),
            "seeds.csv": publication.table(["leg", "selector", "state", "evidence"], seeds),
            "replay.csv": publication.table(["leg", "selector", "state", "evidence"], replay),
            "objects.csv": publication.table(["leg", "object", "seed", "receiver", "reason", "evidence"], objects)}


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    cli.add_argument("--results", required=True, type=Path)
    cli.add_argument("--out", required=True, type=Path)
    for name in ("receipt", "source", "binary", "requested-source", "requested-binary"):
        cli.add_argument("--" + name, required=True)
    args = cli.parse_args(argv)
    try:
        ledger.require(not args.results.is_symlink() and args.results.is_file(), "not a regular input")
        files = render(args.results.read_bytes(), args.receipt, args.source, args.binary,
                       args.requested_source, args.requested_binary)
        if args.mode == "write":
            ledger.require(not args.out.resolve().is_relative_to(ledger.ROOT.resolve()), "private output")
            args.out.mkdir(mode=0o700)
            for name, content in files.items():
                with (args.out / name).open("xb") as stream:
                    stream.write(content)
        publication.check(args.out, files)
        summary = ledger.decode(files["summary.json"])
        print("Direct swap subset", summary["status"], "behavioral votes 0")
        return 0 if summary["supported_subset_current"] else 1
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError):
        print("Invalid direct swap evidence", file=sys.stderr)
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
