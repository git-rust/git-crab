"""D03. Audit a populated CE seed and the corresponding B receiver offline."""
import argparse
from collections import Counter
from pathlib import Path

import direct_b
import direct_c
import direct_c_objects
import ledger

UNPROVEN = ("independent_receiver_identity", "matching_object_storage", "sqlx_rows_and_checksums",
            "prior_deletions", "pending_effects", "post_restart_api", "post_restart_git",
            "time_to_verified_read_and_write", "chronological_log_order")


def diagnostics(errors):
    result = direct_c.diagnostics(errors)
    if result.get("malformed"):
        return result
    # The producer sorts and deduplicates signatures. Do not invent a log chronology.
    known = [direct_b.failure(line) for line in errors]
    kinds = sorted({item["category"] for item in known if item["category"] != "unclassified"})
    result.update(categories=kinds, category=kinds[0] if len(kinds) == 1 else None)
    if "incompatible_project_id" in kinds:
        result["objects"] = sorted(set(result["objects"]) | {"projects.id"})
    return result


def sqlx_presence(witness):
    def flag(name):
        value = witness.get(name) if isinstance(witness, dict) else None
        return value if type(value) is bool else None

    before, after = flag("sqlx_table_before"), flag("sqlx_table_after")
    return dict(before=before, after=after, changed=None if None in (before, after) else before != after)


def trace(cases, phase):
    return {name: direct_c.selector(name, cases.get(name)) for name in direct_c.EXPECTED[phase]}


def projections(seed, cases, blocked):
    records = {}
    for key in direct_c_objects.OBJECTS:
        origin = direct_c_objects.assess(seed, key, False)
        reason = "invalid_seed_projection" if origin["state"] != "observed" else blocked
        parent = direct_c_objects.DISCUSSIONS.get(key)
        if not reason and parent and records[parent]["receiver"]["state"] != "observed":
            reason = "unverified_parent"
        replay = (dict(state="blocked", reason=reason) if reason
                  else direct_c_objects.assess(cases, key, True))
        records[key] = dict(seed=origin, receiver=replay)
    return records


def extract(raw, receipt, candidate):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(receipt)
    ledger.require(ledger.digest(raw) == receipt, "artifact mismatch")
    data = ledger.decode(raw)
    ledger.require(isinstance(data, dict) and data.get("ce") == direct_c.lab.PIN
                   and data.get("version") == "19.6.2" and data.get("gitcrab") == candidate
                   and data.get("source_dirty") is False, "revision or clean-source mismatch")
    ledger.hexadecimal(data.get("binary_sha256"))
    ledger.require(data.get("expected") == direct_c.EXPECTED, "different selector plan")
    runs = data.get("runs")
    ledger.require(isinstance(runs, dict), "expected DB Swap runs")
    seed, receiver = runs.get("ce", {}), runs.get("B", {})
    ledger.require(isinstance(seed, dict) and isinstance(receiver, dict), "invalid run")
    source, cases = seed.get("cases", {}), receiver.get("cases", {})
    ledger.require(isinstance(source, dict) and isinstance(cases, dict), "invalid cases")
    seed_selectors = trace(source, "seed")
    seed_ok = (seed.get("phase") == "seed" and seed.get("target", "ce") == "ce"
               and seed.get("started") is True
               and all(value == "observed" for name, value in seed_selectors.items() if name != "perf.success"))
    witness = receiver.get("witness")
    copy_ok = direct_c.compare.copy_error("B", witness) is None
    counts = {}
    if copy_ok:
        for name, minimum in direct_c_objects.MINIMUM.items():
            value = witness[name]
            # CE can store auxiliary repositories. HEAD count is a floor, not a project count.
            counts[name] = ("below_seed" if value < minimum else "extra"
                            if value > minimum and name != "git_head_files" else "expected")
    sqlx = sqlx_presence(witness)
    findings = diagnostics(receiver.get("errors"))
    receiver_checks = dict(
        copy=copy_ok, copy_counts=copy_ok and "below_seed" not in counts.values(),
        receiver_identity=receiver.get("phase") == "replay" and receiver.get("target", "B") == "B"
        and "probes" not in receiver and "http" not in receiver,
        rust_started=receiver.get("started") is True,
        no_schema_refusal="incompatible_project_id" not in findings.get("categories", []),
    )
    gate = next((name for name, ok in receiver_checks.items() if not ok), None)
    blocked = gate if seed_ok else "ce_seed_workload"
    statuses = (dict.fromkeys(direct_c.EXPECTED["replay"], "blocked") if blocked
                else trace(cases, "replay"))
    if statuses["perf.success"] == "observed" and not direct_c.sampled(receiver):
        statuses["perf.success"] = "invalid"
    objects = projections(source, cases, blocked)
    readback = direct_c.readback(cases, statuses)
    stages = dict(
        ce_seed_workload=seed_ok, **receiver_checks,
        receiver_errors_clear=receiver.get("errors") == [],
        replay=set(cases) == set(statuses) and all(v == "observed" for v in statuses.values()),
        application_readback=all(readback.values()),
        object_retention=all(row["receiver"]["state"] == "observed" for row in objects.values()),
        exact_seed_counts=copy_ok and set(counts.values()) == {"expected"},
        complete_seed=seed_ok and set(source) == set(seed_selectors) and seed.get("errors") == []
        and seed_selectors["perf.success"] == "observed" and direct_c.sampled(seed),
        pinned_image=data.get("image") == direct_c.lab.IMAGE,
    )
    first = next((name for name, ok in stages.items() if not ok), None)
    return dict(version=1, kind="phase_b_objects", input_sha256=receipt, ce=data["ce"], gitcrab=candidate,
                binary_sha256=data["binary_sha256"], pinned_image=stages["pinned_image"],
                explicit_targets="target" in seed and "target" in receiver,
                seed_counts=dict(Counter(seed_selectors.values())), seed_selectors=seed_selectors,
                stages=stages, first_failed_requirement=first, receiver_gate=gate,
                sqlx=sqlx, copy_counts=counts, diagnostics=findings,
                selectors=statuses, counts=dict(Counter(statuses.values())), objects=objects,
                application_readback=readback, numeric_identity="masked",
                supported_evidence_complete=first is None, phase_b_verified=False,
                behavioral_passes=0, unproven=list(UNPROVEN))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        report = extract(ledger.read_file(args.results.parent, args.results.name), args.sha256, args.candidate)
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        parser.error("invalid or incompatible DB Swap evidence")
    print(ledger.encode(report).decode().strip())
    return int(not report["supported_evidence_complete"])


if __name__ == "__main__":
    raise SystemExit(main())
