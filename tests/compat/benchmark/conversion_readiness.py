"""Reconcile D05 native preflight and synthetic E8 controls against retained D02 and Git."""
import argparse
from pathlib import Path
import re
import subprocess

import conversion
import ledger
import reverse_inventory as inventory
import schema
import snapshot


def load(path, receipt):
    ledger.hexadecimal(receipt)
    raw = ledger.read_file(path.parent, path.name)
    ledger.require(ledger.digest(raw) == receipt, "report receipt mismatch")
    return ledger.decode(raw)


def driver_digest(revision, name):
    path = schema.HERE / name
    blob = schema.git(schema.ROOT, "cat-file", "blob", f"{revision}:{path.relative_to(schema.ROOT)}")
    ledger.require(blob == ledger.read_file(schema.HERE, name), "driver drift")
    return ledger.digest(blob)


def reference(args):
    raw = inventory.evidence(args.d02, args.receipt)
    meta = ledger.decode(raw["comparison.json"])["metadata"]
    tree = inventory.bind(args, meta)
    conversion.verify_drivers(args.candidate)
    _, rails, expected = schema.sources(args.ce_source, args.candidate)
    supported = conversion.gate("candidate", args.candidate)
    archive = ledger.decode(raw["migrations.json"])
    impact = inventory.inspect(expected, archive, rails, inventory.catalog(raw["rust.jsonl"]), supported)
    rows = map(ledger.decode, raw["rust.jsonl"].splitlines())
    database = next((row[-1] for row in rows if row[:-1] == ["database", "", "", ""]), {})
    ledger.require(impact["first_unsupported"] == 321 and 310 in expected, "unsupported control set")
    first = impact["impact"][0]
    affected = dict(version=first["version"], source=first["source"],
                    created_tables=[rel for _, kind, rel, _ in first["objects"] if kind == "table"])
    inputs = dict(candidate=args.candidate, binary_sha256=args.binary_sha256, migrations_tree=tree,
                  ce=schema.CE, version="19.6.2", structure_sha256=schema.STRUCTURE)
    d02 = dict(driver=meta["driver"], history=conversion.history(expected, archive["sqlx_applied"]),
               comparison_sha256=ledger.digest(raw["comparison.json"]),
               migrations_sha256=ledger.digest(raw["migrations.json"]))
    driver_digest(meta["driver"], "ledger.py")
    return dict(inputs=inputs, d02=d02, first=affected, boundaries=conversion.boundaries(expected),
                versions=sorted(expected), source_max=max(rails), candidate_schema=supported,
                postgres=database["version"],
                native_driver=driver_digest(meta["driver"], "conversion.py"),
                controls_driver=driver_digest(meta["driver"], "conversion_checkpoint.py"))


def projections(versions):
    """Predict all observed synthetic fields from the actual source sequence, including its holes."""
    forward = [dict(control=name, marker_matches=name != "marker", profile_matches=name != "release_links")
               for name in ("baseline", "marker", "release_links")]
    cases = [(v, "baseline", "accepted" if v <= inventory.LIMIT else "unsupported")
             for v in sorted({311, 315, 320, 321, max(versions)})]
    cases.extend([(320, "wiki", "wiki"), (320, "name", "nonreplayable"),
                  (320, "migration_runs", "migration_runs"), (320, "checksum", "history"),
                  (320, "gap", "history")])
    reverse = []
    for version, name, gate in cases:
        count = sum(v <= version for v in versions)
        errors = []
        if name in ("checksum", "gap"):
            errors.append(dict(scenario="SQLx bootstrap", version=310,
                               problem="missing" if name == "gap" else "checksum"))
        history = dict(last=version, rows=count - int(name == "gap"), errors=errors,
                       supported_prefix=name != "gap", valid=not errors)
        populated = []
        if name == "name":
            populated.append(dict(version=315, table="ci_pipelines", column="name"))
        if name == "migration_runs":
            populated.append(dict(version=302, table="migration_runs", column=None))
        reverse.append(dict(version=version, control=name, gate=gate, history=history,
                            fixture_counts=conversion.COUNTS if version >= 319 else dict(accounts=4, projects=4),
                            nonreplayable=populated,
                            beyond_supported={"project_daily_fetches": 0} if version >= 321 else {}))
    return forward, reverse


def native_contents(data):
    counts, extra, populated = data["fixture_counts"], data["beyond_supported"], data["nonreplayable"]
    ledger.fields(counts, conversion.COUNTS)
    ledger.fields(extra, ("project_daily_fetches",))
    ledger.require(all(type(n) is int and n >= 0 for n in (*counts.values(), *extra.values())),
                   "invalid native counts")
    allowed = [dict(version=v, table=t, column=k or None) for v, t, _, k in conversion.EMPTY]
    ledger.require(isinstance(populated, list), "invalid native predicates")
    return dict(fixture_counts=counts, beyond_supported=extra,
                fixture_mismatches=[k for k, n in conversion.COUNTS.items() if counts[k] != n],
                nonreplayable=[item for item in allowed if item in populated],
                complete_shape="not_checked", wiki_identity="not_checked")


def assess(source, preflight, controls):
    native = preflight["fresh_native"]
    ledger.fields(native, ("history", "postgres", "contents"))
    pg = source["postgres"]
    cli = preflight["forward"]["importer_preflight"]
    ledger.require(isinstance(pg, str) and re.fullmatch(r"[1-9][0-9]{5}", pg)
                   and type(cli) is bool, "invalid native control")
    data = native_contents(native["contents"])
    end = max(source["versions"])
    first, boundaries = source["first"], source["boundaries"]
    supported = source["candidate_schema"]
    common = dict(driver=source["d02"]["driver"], gates=conversion.GATES,
                  execution=dict.fromkeys(conversion.PHASES, "not_run"))
    fwd, rev = projections(source["versions"])
    expected = dict(common, kind="e8_checkpoint_predicates", implementation_sha256=source["controls_driver"],
                    synthetic=True, binary="not_run", ce_target=schema.CE, postgres=pg,
                    forward_marker=conversion.MARKER, controls_match=True, candidate=source["inputs"]["candidate"],
                    candidate_schema=supported, first_unsupported=first, boundaries=boundaries, source_end=end,
                    installed_history="not_examined", checkpoint_eligibility="unverified",
                    behavioral_passes=0, forward=fwd, reverse=rev)
    # Exact canonical JSON keeps numeric lookalikes distinct from booleans.
    ledger.require(ledger.encode(controls) == ledger.encode(expected), "inconsistent synthetic controls")

    forward = []
    if source["source_max"] != conversion.MARKER:
        forward.append("forward_marker_source")
    if not cli:
        forward.append("importer_cli")
    reverse = [] if supported else ["reverse_schema"]
    failures = reverse + forward
    if data["nonreplayable"]:
        reverse.append("native_contents")
        failures.append("native_contents")
    paired = "blocked" if failures else "needs_checkpoint"
    expected = dict(common, kind="e8_preflight", inputs=source["inputs"], d02=source["d02"],
                    implementation_sha256=source["native_driver"], paired_prerequisites=paired, failures=failures,
                    fresh_native=dict(history=source["d02"]["history"], postgres=pg, contents=data),
                    forward=dict(source_max=source["source_max"], expected_max=conversion.MARKER,
                                 importer_preflight=cli, installed_marker="unknown", checkpoint="not_checked"),
                    reverse=dict(candidate_schema=supported, source_end=end, source_boundaries=boundaries,
                                 first_beyond_supported=first, checkpoint="not_checked"))
    ledger.require(ledger.encode(preflight) == ledger.encode(expected), "inconsistent preflight")
    return dict(paired_prerequisites=paired, postgres=pg, behavioral_passes=0, execution=common["execution"],
                forward=dict(expected["forward"], status="blocked" if forward else "needs_checkpoint",
                             blockers=forward, synthetic_controls=len(fwd)),
                reverse=dict(status="blocked" if reverse else "needs_checkpoint", blockers=reverse,
                             synthetic_controls=len(rev), first_unsupported=first, source_end=end,
                             candidate_schema=supported, history=source["d02"]["history"],
                             checkpoint="not_checked", **data))


def check(args):
    preflight = load(args.preflight, args.preflight_sha256)
    controls = load(args.controls, args.controls_sha256)
    source = reference(args)
    result = assess(source, preflight, controls)
    return dict(kind="conversion_readiness", inputs=source["inputs"], evidence_driver=source["d02"]["driver"],
                driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                implementation_sha256=ledger.digest(Path(__file__).read_bytes()), d02_receipt=args.receipt,
                preflight_sha256=args.preflight_sha256, controls_sha256=args.controls_sha256, **result)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "d02", "preflight", "controls"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("candidate", "binary-sha256", "receipt", "preflight-sha256", "controls-sha256"):
        parser.add_argument("--" + name, required=True)
    try:
        report = check(parser.parse_args())
    except (snapshot.CheckpointError, subprocess.SubprocessError, OSError, TypeError, KeyError, ValueError,
            RecursionError):
        print('{"kind":"conversion_readiness","error":"inconclusive_input"}')
        return 2
    print(ledger.encode(report).decode().rstrip())
    return int(report["paired_prerequisites"] == "blocked")


if __name__ == "__main__":
    raise SystemExit(main())
