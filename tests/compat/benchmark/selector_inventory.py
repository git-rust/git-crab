"""Index local REST diagnostic selectors against the F01 lock, without parity credit."""

import argparse
from collections import Counter, defaultdict
import csv
import os
from pathlib import Path
import re

import ce_sources
import inventory
import ledger
import rest
import selector_inventory_formats as adapters

# Keep indexes without optional diagnostics reproducible byte for byte.
OPTIONAL_MODULES = {"rest": "W03"}
MODULES = {
    "users": "W01",
    "projects": "W02",
    "content": "W03",
    "planning": "W04",
    "reviews": "W05",
    "wiki": "W06",
    "pipelines": "W07",
    "runner": "W07R",
    "packages": "W08",
    "oci": "W08O",
    "releases": "W09",
    "effects": "W10",
    "admin": "W11",
}


def catalog(scope):
    ledger.require(
        not scope.is_symlink() and not (scope / "inventory.jsonl").is_symlink(), "indirect lock"
    )
    lock = ledger.decode(ledger.read_file(scope, "scope.lock.json"))
    ledger.require(
        lock["inputs"][rest.CAPTURE] == rest.CAPTURE_SHA
        and lock["inputs"]["e8-plan.tsv"] == inventory.PLAN
        and type(lock["behavioral_passes"]) is int
        and lock["behavioral_passes"] == 0
        and lock["approved"] is (not lock["blockers"]),
        "wrong F01 lock",
    )
    raw = ledger.read_file(ledger.ROOT, rest.CAPTURE)
    ledger.require(ledger.digest(raw) == rest.CAPTURE_SHA, "changed route capture")
    expected = {" ".join(pair) for pair in ledger.decode(raw)["routes"]}
    routes = {}
    counts = Counter()
    for row in inventory.previous(scope):
        counts[row["kind"]] += 1
        if row["kind"] != "rest":
            continue
        key = row["id"]
        ledger.require(
            key not in routes
            and row["domain"] in MODULES.values()
            and row["route_catalog"] == rest.CAPTURE
            and row["suite"] == "T02"
            and row["matrix_id"] == inventory.normalize(key)
            and row["disposition"] == "required"
            and row["required_legs"] == list(ledger.LEGS),
            "invalid or duplicate REST binding",
        )
        routes[key] = row["domain"]
    ledger.require(
        routes.keys() == expected and len(routes) == 1544 and counts == lock["counts"],
        "incomplete REST lock",
    )
    return routes, lock


def pins(module, data):
    for key, size in (("driver_sha", 40), ("source_sha_declared", 40), ("binary_sha256", 64)):
        ledger.hexadecimal(data[key], size)
    ledger.require(
        data["ce_sha"] == ledger.CE
        and data.get("ce_version", ce_sources.VERSION) == ce_sources.VERSION
        and data["paired"] is False
        and type(data["behavioral_passes"]) is int
        and data["behavioral_passes"] == 0
        and data["blocked_legs"] == list(ledger.LEGS)
        and (data.get("driver_dirty") is False or (module == "wiki" and "driver_dirty" not in data))
        and data["stage"] == "finished"
        and "fault" not in data,
        "not a finished local diagnostic",
    )
    if module == "wiki":
        ledger.hexadecimal(data["implementation_sha256"])
    return {k: data[k] for k in ("driver_sha", "source_sha_declared", "binary_sha256")}


def sidecar(root):
    paths = [name for name in ("user-routes.jsonl", "review.jsonl") if (root / name).exists()]
    ledger.require(len(paths) == 1, "supply exactly one W01 review sidecar")
    raw = ledger.read_file(root, paths[0])
    return [ledger.decode(line) for line in raw.splitlines()], dict(
        name=paths[0], sha256=ledger.digest(raw)
    )


def combine(routes, by_key):
    rows = []
    for key, domain in sorted(routes.items()):
        entries = by_key[key]
        live = sorted({name for name, current, state in entries if current and state == "called"})
        past = sorted(
            {name for name, current, state in entries if not current and state == "called"}
        )
        status = "unmapped"
        if live:
            status = "current_called"
        elif past:
            status = "historical_called"
        elif any(state in adapters.BLOCKED for _, _, state in entries):
            status = "blocked"
        elif entries:
            status = "declared_only"
        rows.append(
            dict(
                kind="rest",
                id=key,
                domain=domain,
                status=status,
                current_modules="|".join(live),
                historical_modules="|".join(past),
                declared_modules="|".join(sorted({k for k, _, _ in entries})),
                current_steps=sum(current and state == "called" for _, current, state in entries),
                unresolved_steps=sum(state in adapters.BLOCKED for _, _, state in entries),
            )
        )
    return rows


def collect(routes, root, source, binary):
    ledger.hexadecimal(source, 40)
    ledger.hexadecimal(binary)
    ledger.require(root.is_dir() and not root.is_symlink(), "invalid evidence directory")
    steps = []
    by_key = defaultdict(list)
    reports = []
    seen = set()
    present = set()
    unknown = []
    controls = []
    extensions = []
    supported = MODULES | OPTIONAL_MODULES
    for path in sorted(root.glob("*.json")):
        name = path.name
        module = name.split("-")[0].removesuffix(".json")
        if module not in supported:
            continue
        ledger.require(
            re.fullmatch(r"[a-z0-9]+(?:-[a-zA-Z0-9_.]+)*\.json", name), "invalid module label"
        )
        raw = ledger.read_file(root, name)
        data = ledger.decode(raw)
        digest = ledger.digest(raw)
        if name == "oci-control.json":
            ledger.require(
                data["ce_sha_target"] == ledger.CE
                and data["mode"] == "gitcrab_distribution_control"
                and data["stage"] == "control_complete",
                "unexpected OCI control",
            )
            controls.append(dict(name=name, sha256=digest, reason="no REST selector evidence"))
            continue
        revision = pins(module, data)
        identity = (module, revision["source_sha_declared"], revision["binary_sha256"])
        ledger.require(identity not in seen, "duplicate module run for the same build")
        seen.add(identity)
        present.add(module)
        current = identity[1:] == (source, binary)
        info = dict(
            name=name,
            module=module,
            domain=supported[module],
            current=current,
            sha256=digest,
            **revision,
        )
        review = None
        if module == "users":
            review, info["sidecar"] = sidecar(root)
        parsed = adapters.parse(module, data, review)
        info.update(
            non_rest=parsed["non_rest"],
            declared=len(parsed["declared"]),
            states=Counter(item["state"] for item in parsed["steps"]),
        )
        for key in ("plan_sha256", "profile_sha256", "matrix_sha256", "scope_gitcrab_sha"):
            if key in data:
                ledger.hexadecimal(data[key], 40 if key == "scope_gitcrab_sha" else 64)
                info[key] = data[key]
        for extra in parsed.get("extensions", []):
            extensions.append(dict(name=name, current=current, **extra))
        if module == "wiki":
            info.update(
                implementation_sha256=data["implementation_sha256"], driver_cleanliness="unrecorded"
            )
        if module == "rest":
            info.update(format_version=data.get("format_version", 0), request_plan_sha256=adapters.REST_PLAN,
                        local_differences=sum(row["local_difference"] for row in parsed["steps"]),
                        restart_unchanged=data["unchanged"])
        reports.append(info)
        for key in sorted(parsed["declared"]):
            by_key[key].append((module, current, "declared"))
            if key not in routes:
                unknown.append(dict(name=name, id=key, kind="rest", current=current))
        for item in parsed["steps"]:
            key = item["id"]
            steps.append(
                dict(kind="rest", name=name, current=current, registered=key in routes, **item)
            )
            by_key[key].append((module, current, item["state"]))
    ledger.require(bool(reports), "no recognized local diagnostics")
    rows = combine(routes, by_key)
    totals = defaultdict(Counter)
    for row in rows:
        totals[row["domain"]][row["status"]] += 1
    summary = dict(
        by_domain=totals,
        extensions=extensions,
        ce_sha=ledger.CE,
        ce_version=ce_sources.VERSION,
        current_source_sha=source,
        current_binary_sha256=binary,
        paired=False,
        behavioral_passes=0,
        blocked_legs=list(ledger.LEGS),
        reports=reports,
        controls=controls,
        absent_modules=sorted(set(MODULES) - present),
        unknown=unknown,
        counts=Counter(row["status"] for row in rows),
        declared_rest=sum(bool(row["declared_modules"]) for row in rows),
        current_declared_rest=sum(
            any(current and state == "declared" for _, current, state in by_key[key])
            for key in routes
        ),
        current_states=Counter(x["state"] for x in steps if x["registered"] and x["current"]),
        historical_states=Counter(
            x["state"] for x in steps if x["registered"] and not x["current"]
        ),
    )
    return summary, rows, steps


def run(scope, root, source, binary, out):
    ledger.require(
        not out.exists()
        and not out.is_symlink()
        and not any(
            out.resolve().is_relative_to(parent.resolve()) for parent in (root, scope, ledger.ROOT)
        ),
        "choose a fresh output outside inputs and project",
    )
    routes, lock = catalog(scope)
    summary, rows, steps = collect(routes, root, source, binary)
    for item in summary["reports"]:
        if "scope_gitcrab_sha" in item:
            ledger.require(item["plan_sha256"] == lock["plan_sha256"], "different F01 plan")
    summary.update(
        scope_sha256=lock["plan_sha256"],
        scope_gitcrab_sha=lock["gitcrab_sha"],
        scope_approved=lock["approved"],
    )
    out.mkdir(mode=0o700)
    with (out / "REST.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    with (out / "observations.jsonl").open("xb") as stream:
        for step in steps:
            stream.write(ledger.encode(step))
    summary["outputs"] = {
        name: ledger.digest(ledger.read_file(out, name))
        for name in ("REST.csv", "observations.jsonl")
    }
    with (out / "summary.json").open("xb") as stream:
        stream.write(ledger.encode(summary))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "evidence", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        summary = run(args.scope, args.evidence, args.source_sha, args.binary_sha256, args.out)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
        parser.error("invalid scope, evidence or output (" + type(exc).__name__ + ")")
    print(
        "REST IDs",
        dict(summary["counts"]),
        "unknown",
        len(summary["unknown"]),
        "behavioral passes 0",
    )


if __name__ == "__main__":
    main()
