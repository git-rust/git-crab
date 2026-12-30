"""Reproduce public R01 inventory and mapping tables from a frozen F01 and F06 profile."""
import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import io
from itertools import product
import json
from math import prod
from pathlib import Path
import re
import subprocess
from typing import NamedTuple

import ce_sources
import inventory
import ledger
import publication
import schema
import scoring

SOURCES = {"ce_"+key for key in (*ce_sources.FAMILIES.values(), *ce_sources.RUBY, "structure", "ddl",
                                 "feature_support", "optional_service", "service_config")}
STATES = ("required", "needs_review", "excluded", "linked", "support")
REVIEWED = ("absent", "partial", "needs_tests")
COLUMNS = ("inventory", *STATES, "applicable", "reviewed", "implementation_pending", *REVIEWED, "mapped", "untested")


def exact(left, right):
    ledger.require(ledger.encode(left) == ledger.encode(right), "inconsistent totals")


def pinned(path, receipt):
    ledger.hexadecimal(receipt)
    raw = ledger.read_file(path.parent, path.name)
    ledger.require(ledger.digest(raw) == receipt, "changed input")
    return ledger.decode(raw)


def exclusion(row, ce_source):
    note = row["exclusion"]
    ledger.fields(note, ("reason", "review", "evidence"))
    path, _, line = note["evidence"].partition("#L")
    ledger.require(ce_source is not None and note["reason"] == "EE-only"
                   and re.fullmatch(r"#[1-9][0-9]*", note["review"]) and re.fullmatch(r"[1-9][0-9]*", line)
                   and ce_sources.family(path) and ".." not in Path(path).parts, "unverified exclusion")
    body = schema.git(ce_source, "cat-file", "blob", ledger.CE+":"+path)
    lines = body.splitlines()
    number = int(line)
    ledger.require(number <= len(lines) and lines[number-1].strip(), "missing exclusion evidence")
    return note["reason"], note["review"], ledger.digest(lines[number-1])


def mapping(row, cases, selected):
    names = row["scenario_ids"]
    ledger.require(isinstance(names, list) and len(names) == len(set(names)), "duplicate binding")
    if row["disposition"] != "required":
        ledger.require(not names and row["required_legs"] == [], "non-executable binding")
        return False
    exact(row["required_legs"], list(ledger.LEGS))
    if not names:
        return False
    axes = [row[k] for k in ("roles", "clients", "data_states", "required_legs")]
    ledger.require(row["fixture"] and all(isinstance(v, list) and v and len(set(v)) == len(v) for v in axes),
                   "incomplete fixture")
    observed = set()
    for name in names:
        ledger.require(name in cases, "unavailable case")
        case = cases[name]
        ledger.require(case["domain"] == row["domain"] and set(case["legs"]) == set(ledger.LEGS)
                       and case["role"] in axes[0] and case["client"] in axes[1] and case["data_state"] in axes[2],
                       "incompatible case")
        observed.update((case["role"], case["client"], case["data_state"], leg) for leg in case["legs"])
    selected.update(names)
    return all(key in observed for key in product(*axes))


def nonvoting(row):
    if row["disposition"] == "linked":
        aliases = (publication.alias(target) for target in inventory.link_targets(row))
        return "linked", " ".join(aliases), "", ""
    if row["routing_hint"] == "repository_metadata":
        name = Path(row["ce_source"].partition("#")[0]).name
        ledger.require(name in {".gitkeep", ".keep", ".gitignore", ".gitattributes"}, "wrong metadata")
        return "repository_metadata", "", "", ""
    ledger.require(isinstance(row.get("reason"), str) and row["reason"].strip()
                   and re.fullmatch(r"#[1-9][0-9]*", row.get("review", "")), "unjustified support")
    return "reviewed_support", "", row["review"], ledger.digest(row["reason"].encode())


class BindingGap(NamedTuple):
    domain: str
    kind: str
    id: str
    suite: str
    severity: str
    assigned_e8: int
    missing_inputs: str
    missing_cells: int | str


def binding_gap(row, alias, cases):
    """Describe a required key after its named cases have passed mapping validation."""
    ledger.require(row["suite"] in ("T01", "T02", "T03", "T04", "T05")
                   and row["severity"] in ("P0", "P1", "P2"), "invalid binding owner")
    axes = ("roles", "clients", "data_states")
    for key in axes:
        values = row[key]
        ledger.require(isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values)
                       and len(values) == len(set(values)), "invalid binding axis")
    ledger.require(row["fixture"] is None or isinstance(row["fixture"], str) and row["fixture"].strip(),
                   "invalid fixture")
    missing = [key for key in ("scenario_ids", "fixture", *axes) if not row[key]]
    cells = "N/A"
    if all(row[key] for key in axes):
        # Every named case supplies all mandatory legs. Two cases can cover the same cell.
        covered = {(case["role"], case["client"], case["data_state"])
                   for case in (cases[name] for name in row["scenario_ids"])}
        cells = (prod(len(row[key]) for key in axes) - len(covered)) * len(ledger.LEGS)
        ledger.require(cells > 0, "inconsistent binding gap")
    return BindingGap(row["domain"], row["kind"], alias, row["suite"], row["severity"],
                      int("e8_assignment" in row), " ".join(missing), cells)


def count(row, cases, selected, groups, missing, exclusions, metadata, ce_source, gaps):
    kind, identity = inventory.key(row)
    domain, state, implementation = row["domain"], row["disposition"], row["implementation"]
    ledger.require((kind in inventory.EXPECTED or kind in SOURCES) and isinstance(identity, str) and identity
                   and re.fullmatch(r"W(?:0[1-9]|1[01]|07R|08O)|D0[1-7]", domain)
                   and (kind.startswith("ce_") or kind == "page_entry" or state in ("required", "excluded"))
                   and state in STATES and implementation in ("needs_review", *REVIEWED)
                   and (state == "excluded") == (row["exclusion"] is not None), "invalid inventory")
    mapped = mapping(row, cases, selected)
    stats = groups[domain, kind]
    stats["inventory"] += 1
    stats[state] += 1
    alias = publication.alias([kind, identity])
    if state in ("linked", "support"):
        metadata.append((domain, kind, alias, *nonvoting(row)))
        return
    if state == "excluded":
        exclusions.append((domain, kind, alias, *exclusion(row, ce_source)))
        return
    stats["applicable"] += 1
    stats["untested"] += 1
    stats["mapped"] += int(mapped)
    if gaps is not None and state == "required" and not mapped:
        gaps.append(binding_gap(row, alias, cases))
    if implementation in REVIEWED:
        stats["reviewed"] += 1
        stats[implementation] += 1
    else:
        stats["implementation_pending"] += 1
    reason = "mapped_no_observations" if mapped else "no_mapping"
    missing.writerow((domain, kind, alias, implementation, "needs_disposition" if state == "needs_review" else reason))


def collect(path, lock, cases, ce_source, links, gaps=None):
    groups, exclusions, metadata, selected = defaultdict(Counter), [], [], set()
    stream = io.StringIO(newline="")
    missing = csv.writer(stream, lineterminator="\n")
    missing.writerow(("domain", "kind", "id", "implementation", "reason"))
    failures, assigned, dispositions = Counter(), Counter(), Counter()
    required, targets = set(), set()
    resources = inventory.ResourceLinks()
    documents, operations = [], defaultdict(list)
    qa_files, examples = [], defaultdict(list)
    checksum = hashlib.sha256()

    def checked():
        with path.open("rb") as source:
            for raw in source:
                checksum.update(raw)
                row = json.loads(raw, object_pairs_hook=inventory.unique)
                count(row, cases, selected, groups, missing, exclusions, metadata, ce_source, gaps)
                state = row["disposition"]
                resources.observe(row)
                dispositions[state] += 1
                failures.update(inventory.blockers(row))
                kind = row["kind"]
                if "e8_assignment" in row:
                    ledger.require(kind in inventory.EXPECTED and inventory.EXPECTED[kind][1] is not None,
                                   "foreign E8 assignment")
                    assigned[kind] += 1
                if state == "required":
                    required.add(inventory.key(row))
                    if links is not None and row["scenario_ids"]:
                        links[publication.alias(list(inventory.key(row)))] = [
                            publication.alias(name) for name in row["scenario_ids"]]
                    if kind == "graphql_operations":
                        operations[row["ce_source"].partition("#")[0]].append(row)
                if state == "linked":
                    targets.update(map(tuple, inventory.link_targets(row)))
                    if kind == "ce_qa_file":
                        qa_files.append(row)
                    if (kind in ("ce_frontend", "ce_graphql") and row["id"].endswith(".graphql")
                            and row["target"][0] == "graphql_operations"):
                        documents.append(row)
                if kind == "qa":
                    examples[row["ce_source"].partition("#")[0]].append(row)
                yield row

    blockers = []
    if lock["dispositions"].get("excluded"):
        # F06 rejects all exclusions. Check it on the separately bound non-excluded
        # projection only, after validating every original row and CE proof.
        seen, counts, projected = set(), Counter(), hashlib.sha256()
        for row in checked():
            key = inventory.key(row)
            ledger.require(key not in seen, "duplicate inventory key")
            seen.add(key)
            if row["disposition"] != "excluded":
                counts[row["kind"]] += 1
                projected.update(inventory.dumps(row))
        subset = dict(counts=dict(counts), plan_sha256=projected.hexdigest())
        with path.open("rb") as source:
            records = (json.loads(raw, object_pairs_hook=inventory.unique) for raw in source)
            review = scoring.reconcile((r for r in records if r["disposition"] != "excluded"), subset, cases, blockers)
    else:
        review = scoring.reconcile(checked(), lock, cases, blockers)
    ledger.require(checksum.hexdigest() == lock["plan_sha256"] and targets <= required
                   and selected == cases.keys(), "unreconciled scope")
    ledger.require(all(resources.valid(source) for source in resources.sources), "wrong REST resource pair")
    for source in qa_files:
        ledger.require(inventory.qa_link_matches(source, examples[source["id"]]), "wrong QA group")
    for document in documents:
        [operation] = operations[document["id"]]
        ledger.require(inventory.key(operation) == tuple(document["target"])
                       and operation["domain"] == document["domain"] and operation["document_mentions_client"] is False
                       and document["ce_blob"] and operation["ce_blob"] == document["ce_blob"], "wrong GraphQL link")
    exact(dict(dispositions), lock["dispositions"])
    exact(dict(failures), lock["blockers"])
    exact(not failures, lock["approved"])
    exact(dict(assigned), lock["assigned_e8"])
    return groups, stream.getvalue().encode(), exclusions, metadata, review, blockers


def totals(values):
    result = {key: values[key] for key in COLUMNS}
    ledger.require(result["inventory"] == sum(result[k] for k in STATES)
                   and result["applicable"] == result["untested"] == result["required"] + result["needs_review"]
                   and result["reviewed"] + result["implementation_pending"] == result["applicable"]
                   and result["reviewed"] == sum(result[k] for k in REVIEWED), "inconsistent partition")
    return result


def summarize(groups, lock, review):
    domains, kinds, total = defaultdict(Counter), defaultdict(Counter), Counter()
    for (domain, kind), values in sorted(groups.items()):
        domains[domain].update(values)
        kinds[kind].update(values)
        total.update(values)
    exact({k: v["inventory"] for k, v in kinds.items()}, lock["counts"])
    for kind, (n, assigned, _) in inventory.EXPECTED.items():
        ledger.require(kinds[kind]["inventory"] == n and lock["assigned_e8"].get(kind, 0) == (assigned or 0),
                       "incomplete pinned family")
    expected = {k: dict(total=v["applicable"], reviewed=v["reviewed"], mapped=v["mapped"])
                for k, v in kinds.items() if v["applicable"]}
    exact(expected, review)
    return dict(totals=totals(total), domains={k: totals(v) for k, v in domains.items()},
                kinds={k: totals(v) for k, v in kinds.items()})


def check_partition(files, gaps=None):
    """Recount the disjoint public ID lists without consulting private inventory rows."""
    data = ledger.decode(files["scope-summary.json"])
    for key in ("coverage", "agreement", "compatibility"):
        exact(data[key], scoring.ratio(0, 0))
    by_pair, seen = defaultdict(Counter), set()
    outstanding = Counter(gap[:3] for gap in gaps) if gaps is not None else None
    for name in ("untested.csv", "nonvoting.csv", "exclusions.csv"):
        stream = io.TextIOWrapper(io.BytesIO(files[name]), encoding="utf-8", newline="")
        for row in csv.DictReader(stream):
            identity = row["id"]
            ledger.require(identity not in seen and re.fullmatch("key-[0-9a-f]{64}", identity), "duplicate ID")
            seen.add(identity)
            counts = by_pair[row["domain"], row["kind"]]
            counts["inventory"] += 1
            if name == "untested.csv":
                ledger.require(row["reason"] in ("mapped_no_observations", "no_mapping", "needs_disposition")
                               and row["implementation"] in (*REVIEWED, "needs_review"), "unexpected disposition")
                counts["applicable"] += 1
                counts["untested"] += 1
                counts["needs_review" if row["reason"] == "needs_disposition" else "required"] += 1
                counts["mapped"] += int(row["reason"] == "mapped_no_observations")
                if outstanding is not None and row["reason"] == "no_mapping":
                    outstanding[row["domain"], row["kind"], identity] -= 1
                if row["implementation"] in REVIEWED:
                    counts[row["implementation"]] += 1
                    counts["reviewed"] += 1
                else:
                    counts["implementation_pending"] += 1
            elif name == "nonvoting.csv":
                ledger.require(row["reason"] in ("linked", "repository_metadata", "reviewed_support"), "unknown link")
                counts["linked" if row["reason"] == "linked" else "support"] += 1
            else:
                ledger.require(row["reason"] == "EE-only", "unreviewed exclusion")
                counts["excluded"] += 1
    domains, kinds, total = defaultdict(Counter), defaultdict(Counter), Counter()
    inventory_rows = []
    for (domain, kind), values in sorted(by_pair.items()):
        domains[domain].update(values)
        kinds[kind].update(values)
        total.update(values)
        inventory_rows.append((domain, kind, *(values[k] for k in COLUMNS)))
    exact(totals(total), data["totals"])
    exact({k: totals(v) for k, v in domains.items()}, data["domains"])
    exact({k: totals(v) for k, v in kinds.items()}, data["kinds"])
    ledger.require(files["inventory.csv"] == publication.table(("domain", "kind", *COLUMNS), inventory_rows),
                   "inventory table does not add up")
    coverage = csv.DictReader(io.StringIO(files["coverage.csv"].decode()))
    remaining = set(domains)
    for row in coverage:
        domain = row["domain"]
        ledger.require(domain in remaining and all(str(domains[domain][k]) == row[k] for k in COLUMNS)
                       and all(row[k] == "N/A" for k in ("coverage", "agreement", "compatibility")),
                       "inconsistent domain row")
        remaining.remove(domain)
    ledger.require(not remaining, "missing domain")
    if outstanding is not None:
        ledger.require(not any(outstanding.values()), "inconsistent binding gap list")


def render(summary, groups, missing, exclusions, metadata):
    fields = ("inventory", "applicable", "reviewed", "mapped", "untested", "excluded")
    lines = ["# Frozen inventory and planned mappings", "",
             "No paired observations. Behavioral coverage, agreement and confirmed compatibility are N/A.",
             "Reviewed counts implementation dispositions. Mapped counts complete planned case combinations.",
             "Linked and support records have no separate vote. Pending dispositions remain applicable.", "",
             "| Domain | Inventory | Applicable | Reviewed | Mapped | Untested | Excluded |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for key, stats in [*summary["domains"].items(), ("Total", summary["totals"])]:
        lines.append("| " + " | ".join([key, *(str(stats[k]) for k in fields)]) + " |")
    lines.extend(["", "[Inventory by domain and kind](inventory.csv) · [Coverage](coverage.csv) · "
                  + "[Linked and support IDs](nonvoting.csv) · [Untested IDs](untested.csv) · "
                  + "[Reviewed exclusions](exclusions.csv)", ""])
    return {
        "scope-summary.json": ledger.encode(summary),
        "scope.md": "\n".join(lines).encode(),
        "inventory.csv": publication.table(("domain", "kind", *COLUMNS),
            ((domain, kind, *(stats[k] for k in COLUMNS)) for (domain, kind), stats in sorted(groups.items()))),
        "coverage.csv": publication.table(("domain", *COLUMNS, "coverage", "agreement", "compatibility"),
            ((key, *(v[k] for k in COLUMNS), "N/A", "N/A", "N/A") for key, v in summary["domains"].items())),
        "untested.csv": missing,
        "nonvoting.csv": publication.table(("domain", "kind", "id", "reason", "target", "review", "reason_sha256"),
                                            metadata),
        "exclusions.csv": publication.table(("domain", "kind", "id", "reason", "review", "line_sha256"), exclusions),
    }


def binding_files(summary, gaps):
    rows = publication.table(BindingGap._fields, sorted(gaps))
    totals = summary["totals"]
    ledger.require(len(gaps) == totals["required"] - totals["mapped"], "inconsistent mapping count")
    report = dict(summary, gaps=len(gaps), assigned_e8_gaps=sum(g.assigned_e8 for g in gaps),
                  partial_matrix=sum(not g.missing_inputs for g in gaps), binding_gaps_sha256=ledger.digest(rows))
    return {"binding-gaps.csv": rows, "binding-summary.json": ledger.encode(report)}


def rebuild(scope, scope_receipt, profile, profile_receipt, *, ce_source=None, links=None, binding_gaps=False):
    """Return sanitized files without writing to disk or trusting a cached score."""
    path = scope/"inventory.jsonl"
    ledger.require(not scope.is_symlink() and path.is_file() and not path.is_symlink(), "invalid inventory")
    lock = pinned(scope/"scope.lock.json", scope_receipt)
    definitions = pinned(profile, profile_receipt)
    exact(lock["format_version"], inventory.VERSION)
    exact(lock["behavioral_passes"], 0)
    ledger.require(lock["ce_sha"] == ledger.CE and lock["ce_version"] == ce_sources.VERSION
                   and lock["inputs"]["e8-plan.tsv"] == inventory.PLAN, "wrong CE scope")
    ledger.hexadecimal(lock["gitcrab_sha"], 40)
    steps = sum(1 for _ in ledger.plan_steps(definitions))
    cases = {case["case_id"]: case for case in definitions}
    gaps = [] if binding_gaps else None
    groups, missing, exclusions, metadata, review, blockers = collect(path, lock, cases, ce_source, links, gaps)
    summary = summarize(groups, lock, review)
    summary.update(version=1, ce_sha=ledger.CE, ce_version=ce_sources.VERSION, gitcrab_sha=lock["gitcrab_sha"],
                   scope_receipt=scope_receipt, profile_receipt=profile_receipt, plan_sha256=lock["plan_sha256"],
                   profile_sha256=scoring.digest(definitions), scope_approved=lock["approved"],
                   scope_blockers=lock["blockers"], bindings=len(cases), steps=steps,
                   mapping_scope="non_excluded_projection" if exclusions else "full_inventory",
                   mapping_blockers=blockers, coverage=scoring.ratio(0, 0), agreement=scoring.ratio(0, 0),
                   compatibility=scoring.ratio(0, 0), paired=False, behavioral_passes=0, release_verified=False)
    files = render(summary, groups, missing, exclusions, metadata)
    check_partition(files, gaps)
    return binding_files(summary, gaps) if binding_gaps else files


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", choices=("write", "verify"))
    for name in ("scope", "profile", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--scope-receipt", required=True)
    parser.add_argument("--profile-receipt", required=True)
    parser.add_argument("--ce-source", type=Path)
    parser.add_argument("--binding-gaps", action="store_true",
                        help="export only the summary and missing mandatory fixture bindings")
    args = parser.parse_args(argv)
    try:
        if args.mode == "write":
            ledger.require(not args.out.exists() and not args.out.is_symlink()
                           and all(not args.out.resolve().is_relative_to(root.resolve())
                                   for root in (ledger.ROOT, args.scope, args.ce_source) if root), "unsafe destination")
        files = rebuild(args.scope, args.scope_receipt, args.profile, args.profile_receipt,
                        ce_source=args.ce_source, binding_gaps=args.binding_gaps)
        if args.mode == "write":
            args.out.mkdir(mode=0o700)
            for name, data in files.items():
                with (args.out/name).open("xb") as stream:
                    stream.write(data)
        publication.check(args.out, files)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError,
            subprocess.SubprocessError):
        print('{"error":"inconclusive_scope"}')
        return 2
    name = "binding-summary.json" if args.binding_gaps else "scope-summary.json"
    print(ledger.encode(ledger.decode(files[name])["totals"]).decode().rstrip())
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
