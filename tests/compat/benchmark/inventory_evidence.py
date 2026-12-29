"""Trace verified HTTP outcomes back to the source keys in the sealed F01 plan."""
from collections import Counter
import csv
import io

import ledger
import publication
import scope_table
import scoring


def rows(content):
    return csv.DictReader(io.StringIO(content.decode()))


def index(http):
    result = {}
    counts = Counter()
    for row in rows(http["cases.csv"]):
        key = row["key"]
        ledger.require(key not in result and row["status"] in ("match", "difference", "unresolved")
                       and all(row[name] != "unplanned" for name in ledger.LEGS),
                       "incomplete HTTP evidence")
        result[key] = row["status"]
        counts[key] = int(row["clients"])
    bindings = {}
    for pair in rows(http["bindings.csv"]):
        ledger.require(pair["case"] not in bindings and pair["key"] in result, "ambiguous case")
        bindings[pair["case"]] = pair["key"]
    ledger.require(dict(Counter(bindings.values())) == dict(counts), "incomplete case bindings")
    return bindings, result


def render(directory, report, plan, http, links):
    bindings, states = index(http)
    ledger.require(set(bindings) == {case for cases in links.values() for case in cases},
                   "missing scenario or case")
    inventory = list(rows(directory["inventory.csv"]))
    groups = {(row["domain"], row["kind"]): Counter() for row in inventory}
    missing_stream = io.StringIO(newline="")
    missing = csv.writer(missing_stream, lineterminator="\n")
    missing.writerow(("domain", "kind", "id", "implementation", "reason"))
    trace = []
    for row in rows(directory["untested.csv"]):
        identity, domain = row["id"], row["domain"]
        counts = groups[domain, row["kind"]]
        reason = row["reason"]
        if reason == "mapped_no_observations":
            keys = sorted({bindings[c] for c in links[identity]})
            ledger.require(keys, "empty complete mapping")
            trace.extend((domain, row["kind"], identity, k, states[k]) for k in keys)
            state = scoring.intersect([states[k] for k in keys])
            if state != "unresolved":
                counts[state] += 1
                continue
            reason = "unresolved_outcome"
        counts["untested"] += 1
        missing.writerow((domain, row["kind"], identity, row["implementation"], reason))

    fields = (*scope_table.COLUMNS, "match", "difference")
    domains = {name: Counter() for name in plan["domains"]}
    totals = Counter()
    for entry in inventory:
        domain = entry["domain"]
        counts = groups[domain, entry["kind"]]
        ledger.require(sum(counts.values()) == int(entry["applicable"]), "unreconciled source family")
        for field in fields:
            if field not in ("untested", "match", "difference"):
                counts[field] = int(entry[field])
            counts.setdefault(field, 0)
        domains[domain].update(counts)
        totals.update(counts)
    for name, counts in domains.items():
        ledger.require(counts["applicable"] == plan["domains"][name]["applicable"], "unreconciled domain")
    ledger.require(totals["inventory"] == plan["totals"]["inventory"], "inconsistent inventory")
    summary = dict(version=1, receipt=report["receipt"], plan_sha256=report["provenance"]["plan_sha256"],
                   profile_sha256=report["profile_sha256"], scope_sha256=report["scope_sha256"],
                   domains=domains, totals=totals, provisional=report["provisional"], release=False)
    return {
        "coverage.json": ledger.encode(summary),
        "coverage.csv": publication.table(("domain", *fields),
            ((k, *(stats[f] for f in fields)) for k, stats in sorted(domains.items()))),
        "outcomes.csv": publication.table(("domain", "kind", "id", "key", "status"), trace),
        "untested.csv": missing_stream.getvalue().encode(),
        "nonvoting.csv": directory["nonvoting.csv"],
        "exclusions.csv": directory["exclusions.csv"],
        "inventory.csv": publication.table(("domain", "kind", *fields),
            ((domain, kind, *(stats[f] for f in fields)) for (domain, kind), stats in sorted(groups.items()))),
    }


def rebuild(scope, sealed, http):
    report = ledger.decode(http["summary.json"])
    links = {}
    files = scope_table.rebuild(scope, report["scope_sha256"], sealed / "profile.json",
                                report["profile_sha256"], links=links)
    plan = ledger.decode(files["scope-summary.json"])
    ledger.require(plan["plan_sha256"] == report["provenance"]["plan_sha256"]
                   and plan["ce_sha"] == report["ce_sha"] and plan["gitcrab_sha"] == report["gitcrab_sha"]
                   and plan["profile_sha256"] == report["profile_sha256"], "unrelated inventory")
    return render(files, report, plan, http, links)
