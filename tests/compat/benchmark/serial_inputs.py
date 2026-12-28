"""P02 offline input checks for two short P01 GitCrab diagnostics. No speed verdict."""
import argparse
from pathlib import Path
import sys

import ledger
import memory_trace
import samples
import samples_local


def checked(data, pins):
    """The caller supplies a trusted capture receipt and the intended source and executable."""
    receipt, source, binary = pins
    ledger.hexadecimal(receipt)
    ledger.require(ledger.digest(data) == receipt, "capture digest mismatch")
    record = ledger.decode(data)
    samples_local.verify(record, source_sha=source, binary_sha256=binary)
    return record


def series(raw, operation):
    return [r["received_bytes"] for r in raw["requests"] if r["operation"] == operation]


def compare(before, after, *, baseline, candidate):
    old, new = checked(before, baseline), checked(after, candidate)
    ledger.require(all(a != b for a, b in zip(baseline, candidate)), "expected two distinct builds and captures")
    reasons, sizes = [], {}
    left = old["performance"]["raw"]
    right = new["performance"]["raw"]
    # The final post-request probe is outside the rate denominator. It still belongs
    # to the first trial and cannot overlap the next warm-up on a shared clock.
    if left["pss"][-1]["at_ns"] >= right["requests"][0]["scheduled_ns"]:
        reasons.append("clock_order_unresolved")
    for key in ("driver_sha", "postgres", "fixture_sha256"):
        if old[key] != new[key]:
            reasons.append(f"different.{key}")
    if old["memory"]["raw"]["hz"] != new["memory"]["raw"]["hz"]:
        reasons.append("different.clock_ticks")

    for operation in samples.GETS:
        a, b = series(left, operation), series(right, operation)
        sizes[operation] = {"baseline": a, "candidate": b}
        if a != b:
            reasons.append(f"different.body_bytes.{operation}")
        if len(set(a)) > 1 or len(set(b)) > 1:
            reasons.append(f"variable.body_bytes.{operation}")

    sparse = {p for row in old["rank_quality"].values() for p in row["insufficient"]}
    limits = ["unpaired_single_trials", "no_precommitted_schedule", "release_builds_unverified",
              "environment_and_saturation_unverified", "shared_clock_unverified",
              "payload_equivalence_unverified", *sorted("sparse." + p for p in sparse)]
    return dict(profile="p01-local-inputs-v1", baseline_sha256=baseline[0], candidate_sha256=candidate[0],
                body_bytes_by_cycle=sizes, input_differences=reasons, observed_inputs_match=not reasons,
                performance_blockers=reasons + limits, paired=False, serial_budget_met=False, capacity_verified=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for side in ("baseline", "candidate"):
        parser.add_argument("--" + side, nargs=4, required=True,
                            metavar=("FILE", "RECEIPT_SHA256", "SOURCE_SHA", "BINARY_SHA256"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        ledger.require(not args.out.resolve().is_relative_to(ledger.ROOT), "use a private output")
        result = compare(Path(args.baseline[0]).read_bytes(), Path(args.candidate[0]).read_bytes(),
                         baseline=args.baseline[1:], candidate=args.candidate[1:])
        with open(args.out, "xb", opener=memory_trace.private_open) as output:
            output.write(ledger.encode(result))
    except (OSError, ValueError):
        print("invalid or unavailable serial comparison inputs or output", file=sys.stderr)
        return 2
    print("local inputs only, no performance decision, differences:", len(result["input_differences"]))
    return 0 if result["observed_inputs_match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
