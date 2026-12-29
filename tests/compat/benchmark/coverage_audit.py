"""Rebuild F01/E8 and bind reviewed source or current typed local REST evidence to exact keys."""
import argparse
from collections import Counter, defaultdict
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import ce_sources
import inventory
import ledger
import publication
import scoring
import selector_inventory
import selector_inventory_formats as adapters
import users


def pinned(directory, name, receipt):
    ledger.hexadecimal(receipt)
    ledger.require(not directory.is_symlink(), "indirect evidence")
    raw = ledger.read_file(directory, name)
    ledger.require(ledger.digest(raw) == receipt, "receipt mismatch")
    return ledger.decode(raw)


def rebuild(args, directory):
    lock = pinned(args.scope, "scope.lock.json", args.scope_receipt)
    # Regenerating from the original CE tree, fixtures and E8 export also detects
    # a consistently rehashed omission or reassignment in a supplied inventory.
    regenerated = inventory.compile_scope(argparse.Namespace(
        ce_source=args.ce_source, e8=args.e8, reviews=args.reviews, previous=None, out=directory,
    ))
    regenerated["gitcrab_sha"] = lock["gitcrab_sha"]  # Keep the original compiler revision.
    ledger.require(ledger.encode(regenerated) == ledger.encode(lock), "scope does not reproduce")
    return lock


def copy_input(root, snapshot, item):
    name = item["name"]
    ledger.require(re.fullmatch(r"[a-z0-9][a-zA-Z0-9_.-]*\.jsonl?", name), "unsafe member")
    raw = ledger.read_file(root, name)
    ledger.require(ledger.digest(raw) == item["sha256"], "changed diagnostic")
    if (snapshot / name).exists():
        ledger.require(ledger.read_file(snapshot, name) == raw, "conflicting sidecar")
    else:
        (snapshot / name).write_bytes(raw)
    return raw


def real_transport(data):
    """Reject explicit substitutions, including overrides on a single planned step."""
    if isinstance(data, dict):
        for name, value in data.items():
            if name in {"control", "mock", "stand_in", "standin", "fallback", "simulated",
                        "substitute", "inventory_only", "substituted", "fallback_used"}:
                ledger.require(value is False, "substitute transport")
            # A Git blob's mode describes its filesystem representation.
            if name == "mode" and {"status", "case_id", "selector"}.intersection(data):
                ledger.require(value == "single_engine", "unknown transport")
            real_transport(value)
    elif isinstance(data, list):
        for value in data:
            real_transport(value)


def adapter(module, data):
    real_transport(data)
    if module == "rest":
        selector_inventory.pins(module, data)
        adapters.repository(data)
        return "t02-http"
    ledger.require(module in selector_inventory.MODULES and module != "oci", "no REST adapter")
    if module == "runner":
        ledger.require(data["executor"] == "none" and data["runner"] == "protocol-only",
                       "REST runner protocol only")
    if module in {"projects", "planning", "pipelines", "runner", "effects"}:
        ledger.require("mode" not in data and "client" not in data, "unknown direct client")
        return "direct-http"
    ledger.require(data["mode"] == "single_engine", "wrong diagnostic mode")
    if module == "wiki":
        return "legacy-wiki-http"
    if module == "admin":
        return "direct-http"
    profile = users.profile() if module == "users" else data["profile"]
    # The inventory adapter also binds every (case, step) to this profile.
    list(ledger.plan_steps(profile))
    driver = "git" if module == "content" else "contract"
    client = "curl" if module == "packages" else "rest-v4"
    for case in profile:
        ledger.require(
            case["domain"] == selector_inventory.MODULES[module]
            and case["client"] == client and case["driver"] == driver
            and case["legs"] == list(ledger.LEGS), "invalid typed selector"
        )
    if module == "packages":
        ledger.hexadecimal(data["client"]["sha256"])
    return client


def reproduce(args, temp, lock):
    summary = pinned(args.selectors, "summary.json", args.selector_receipt)
    ledger.require(not args.evidence.is_symlink(), "indirect evidence")
    snapshot, output = temp / "snapshot", temp / "index"
    snapshot.mkdir()
    clients = {}
    for item in summary["reports"]:
        raw = copy_input(args.evidence, snapshot, item)
        clients[item["name"]] = adapter(item["module"], ledger.decode(raw))
        if "sidecar" in item:
            copy_input(args.evidence, snapshot, item["sidecar"])
    for item in summary["controls"]:
        copy_input(args.evidence, snapshot, item)
    selector_inventory.run(args.scope, snapshot, summary["current_source_sha"],
                           summary["current_binary_sha256"], output)
    publication.check(args.selectors, {
        name: ledger.read_file(output, name)
        for name in ("summary.json", "REST.csv", "observations.jsonl")
    })
    ledger.require(summary["scope_sha256"] == lock["plan_sha256"]
                   and summary["scope_gitcrab_sha"] == lock["gitcrab_sha"], "wrong scope")
    return summary, clients, ledger.read_file(output, "observations.jsonl")


def selectors(summary, clients, raw, source, binary):
    ledger.hexadecimal(source, 40)
    ledger.hexadecimal(binary)
    reports = {r["name"]: r for r in summary["reports"]}
    ledger.require(bool(reports) and len(reports) == len(summary["reports"])
                   and reports.keys() == clients.keys(), "ambiguous adapter")
    live, past, incomplete = defaultdict(list), Counter(), Counter()
    seen, modules = set(), Counter()
    for line, raw_step in enumerate(raw.splitlines(), 1):
        step = ledger.decode(raw_step)
        report = reports[step["name"]]
        identity = (step["name"], step["selector"], step["step"])
        ledger.require(identity not in seen and step["kind"] == "rest"
                       and step["registered"] is True, "unknown or duplicate selector")
        seen.add(identity)
        key = inventory.key(step)
        if not (report["current"] is True and step["current"] is True
                and report["source_sha_declared"] == source and report["binary_sha256"] == binary):
            past[key] += 1
        elif step["state"] != "called":
            incomplete[key] += 1
        else:
            status = step["http_status"]
            ledger.require(type(status) is int and 200 <= status <= 599, "missing response")
            modules[report["module"]] += 1
            ref = dict(line=line, report=step["name"], client=clients[step["name"]],
                       case=step["selector"], step=step["step"])
            if report["module"] == "rest":
                ledger.require(type(step.get("local_difference")) is bool, "missing T02 outcome")
                ref["local_difference"] = step["local_difference"]
            live[key].append(ref)
    expected = set(selector_inventory.MODULES) | {r["module"] for r in reports.values()}
    return dict(live=live, historical=past, incomplete=incomplete,
                empty_modules=sorted(expected - modules.keys()),
                current_steps=modules)


def exclusion(row, ce_source):
    # inventory.review already required a real, in-scope CE blob and review
    # issue. Bind the exact line as well, without exporting its text.
    note = row["exclusion"]
    ledger.fields(note, {"reason", "evidence", "review"})
    path, _, line = note["evidence"].partition("#L")
    ledger.require(
        row["required_legs"] == [] and not row["scenario_ids"] and note["reason"] == "EE-only"
        and re.fullmatch(r"#[1-9][0-9]*", note["review"]) and re.fullmatch(r"[1-9][0-9]*", line),
        "unreviewed exclusion",
    )
    lines = subprocess.check_output(
        [*ce_sources.git(ce_source), "show", ledger.CE + ":" + path]
    ).splitlines()
    number = int(line)
    ledger.require(number <= len(lines) and lines[number - 1].strip(), "missing evidence line")
    return note | {"line_sha256": ledger.digest(lines[number - 1])}


def assess(row, index, ce_source):
    key = inventory.key(row)
    active = index["live"].get(key, [])
    past = index["historical"][key]
    pending = index["incomplete"][key]
    blockers = inventory.blockers(row)
    item = dict(kind=key[0], id=key[1], domain=row["domain"], suite=row["suite"],
                disposition=row["disposition"], blockers=blockers)
    if row["disposition"] == "excluded":
        ledger.require(not (active or pending or past), "exclusion conflicts with selectors")
        item["proof"] = exclusion(row, ce_source)
        return item
    if row["disposition"] == "linked":
        targets = inventory.link_targets(row)
        if len(targets) == 1:
            item["target"] = targets[0]
        else:
            item["targets"] = targets
        blockers.append("unverified_link")
    if row["disposition"] == "support":
        blockers.append("metadata_only")
    if key[0] in ("graphql_operations", "graphql_roots"):
        blockers.append("missing_wire_document")
        if row.get("document_mentions_client"):
            blockers.append("missing_apollo_evidence")
    if past:
        item["historical_steps"] = past
    if pending:
        item["incomplete_steps"] = pending
        blockers.append("incomplete_steps")
    if active:
        item["local_http"] = active
        blockers.append("local_only")
        if any(s.get("local_difference") for s in active):
            blockers.append("local_difference")
        if not row["scenario_ids"] or not set(row["scenario_ids"]) <= {s["case"] for s in active}:
            blockers.append("no_bound_case")
    else:
        blockers.append("missing_executable_selector")
    if row["disposition"] == "required":
        blockers.extend(("missing_restored_read", "missing_new_write"))
    return item


def audit(rows, lock, index, ce_source, stream):
    counts, assigned, reasons, observed = Counter(), Counter(), Counter(), Counter()
    totals, e8 = defaultdict(Counter), defaultdict(Counter)
    digest = hashlib.sha256()
    remaining = set(index["live"]) | set(index["historical"]) | set(index["incomplete"])

    def checked():
        for row in rows:
            kind = row["kind"]
            item = assess(row, index, ce_source)
            remaining.discard(inventory.key(row))
            counts[kind] += 1
            status = "blocked" if item["blockers"] else "reviewed_exclusion"
            totals[kind][status] += 1
            reasons.update(item["blockers"])
            if "local_http" in item:
                observed[kind] += 1
            if kind in inventory.EXPECTED and inventory.EXPECTED[kind][1] is not None:
                item["e8"] = "assigned" if "e8_assignment" in row else "unassigned"
                e8[kind][item["e8"]] += 1
                if "e8_assignment" in row:
                    assigned[kind] += 1
                if "local_http" in item:
                    e8[kind][item["e8"] + "_local_http"] += 1
            data = ledger.encode(item)
            digest.update(data)
            stream.write(data)
            yield row

    ledger.require(scoring.inventory_digest(checked()) == lock["plan_sha256"]
                   and dict(counts) == lock["counts"] and dict(assigned) == lock["assigned_e8"]
                   and not remaining, "incomplete selector or source inventory")
    for kind, (total, linked, _) in inventory.EXPECTED.items():
        ledger.require(counts[kind] == total and (linked is None or assigned[kind] == linked),
                       "incomplete E8 coverage")
    return dict(by_kind=totals, e8=e8, local_http_keys=observed, reasons=reasons,
                coverage_sha256=digest.hexdigest())


def run(args):
    targets = (args.scope, args.selectors, args.evidence, args.ce_source, ledger.ROOT)
    ledger.require(not args.out.exists() and not args.out.is_symlink()
                   and all(not args.out.resolve().is_relative_to(p.resolve()) for p in targets),
                   "choose a fresh output outside inputs and project")
    with tempfile.TemporaryDirectory() as name:
        temp = Path(name)
        lock = rebuild(args, temp / "scope")
        summary, clients, raw = reproduce(args, temp, lock)
        index = selectors(summary, clients, raw, args.source_sha, args.binary_sha256)
        with (temp / "coverage.jsonl").open("xb") as stream:
            result = audit(inventory.previous(args.scope), lock, index, args.ce_source, stream)
        result.update(
            ce_sha=ledger.CE, ce_version=ce_sources.VERSION, scope_receipt=args.scope_receipt,
            selector_receipt=args.selector_receipt, scope_approved=lock["approved"],
            scope_gitcrab_sha=lock["gitcrab_sha"], source_sha=args.source_sha,
            same_revision=lock["gitcrab_sha"] == args.source_sha, binary_sha256=args.binary_sha256,
            plan_sha256=lock["plan_sha256"], observations_sha256=ledger.digest(raw),
            current_steps=index["current_steps"], empty_modules=index["empty_modules"],
            historical_steps=sum(index["historical"].values()),
            incomplete_steps=sum(index["incomplete"].values()),
            index_counts=summary["counts"], index_source_sha=summary["current_source_sha"],
            index_binary_sha256=summary["current_binary_sha256"],
            unknown=summary["unknown"], controls=summary["controls"],
            coverage_ready=False, paired=False, behavioral_passes=0, blocked_legs=list(ledger.LEGS),
        )
        args.out.mkdir(mode=0o700)
        shutil.copyfile(temp / "coverage.jsonl", args.out / "coverage.jsonl")
        (args.out / "summary.json").write_bytes(ledger.encode(result))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "ce-source", "e8", "selectors", "evidence", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--reviews", type=Path)
    for name in ("scope-receipt", "selector-receipt", "source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        result = run(args)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            subprocess.CalledProcessError) as exc:
        parser.error("invalid coverage evidence (" + type(exc).__name__ + ")")
    print("Local HTTP keys", dict(result["local_http_keys"]), "empty modules",
          result["empty_modules"], "R00 blocked, behavioral passes 0")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
