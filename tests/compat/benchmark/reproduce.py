"""R03. Compare two independently pinned R01 HTTP exports without granting acceptance."""

import argparse
import csv
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import sys

import ingest
import ledger
import oracle
import publication
import reproduce_details
import scoring
import serial_report

FAILURES = (csv.Error, OSError, KeyError, TypeError, ValueError, IndexError, AttributeError,
            ArithmeticError, RecursionError, oracle.Failure)
GATES = ("R00", "independent_operators", "B", "C", "converted_forward", "converted_reverse",
         "rollback", "integrity", "capacity", "performance", "negative_controls", "R02")


@dataclass(frozen=True)
class Experiment:
    bundle: Path
    receipt: str
    lock: str
    report: Path
    serial: Path | None = None
    serial_lock: str | None = None
    serial_receipt: str | None = None


class Rejected(ValueError):
    """Emit only fixed stage names. Exceptions can contain private paths and response data."""


def inspect(spec, scope, rules, label):
    stage = "ledger"
    try:
        run, _, profile, observations = ledger.verify(spec.bundle, spec.receipt)
        stage = "artifacts"
        index = ledger.decode(ledger.read_file(spec.bundle, "events.json"))
        keys = {event["artifact_sha256"] for event in index}
        ledger.require(len(keys) == len(index)
                       and keys == {p.name for p in (spec.bundle / "artifacts").iterdir()}, "extra artifacts")
        stage = "scoring_lock"
        ledger.require(scoring.digest([run, rules]) == spec.lock, "unexpected lock")
        stage = "coverage"
        cases = {case["case_id"]: case for case in profile}
        ledger.require(cases.keys() == rules.keys(), "wrong rule set")
        for name, case in cases.items():
            scoring.plan_cell(case, rules[name])
            oracle.plan(rules[name]["policy"])
        batches = scoring.index(observations, run, cases, rules)
        # Ledger completeness is relative to received attempts. Require even the final planned attempt.
        expected = sum(rules[name]["attempts"] * len(ledger.SIDES)
                       for name, _, _ in ledger.plan_steps(profile))
        ledger.require(len(observations) == expected, "incomplete schedule")
        stage = "serial_inputs"
        if spec.serial is not None:
            ledger.require(ledger.digest(spec.serial.read_bytes()) == spec.serial_receipt,
                           "wrong serial receipt")
        stage = "rebuild"
        files = publication.rebuild(spec.bundle, spec.receipt, scope, rules, spec.lock,
                                    serial=spec.serial, serial_lock=spec.serial_lock,
                                    serial_receipt=spec.serial_receipt)
        stage = "export"
        publication.check(spec.report, files)
        summary = ledger.decode(files["summary.json"])
        ledger.require(summary["execution"]["expected"] == expected, "wrong execution count")
        stage = "diagnostics"
        reproduce_details.verify(files, run, cases, rules, index, batches)
        return run, batches, summary, files
    except FAILURES:
        raise Rejected(label + "." + stage) from None


def normalize(summary):
    """Verify each run-bound reference locally before removing it from the cross-run projection."""
    data = ledger.decode(ledger.encode(summary))
    # compare() requires distinct verified run IDs but identical environment fields.
    del data["receipt"], data["lock_sha256"], data["provenance"]["run_id"]
    series = data["performance"]
    if isinstance(series, dict):
        del series["receipt"], series["lock"]
        for leg in series["legs"].values():
            leg.pop("trials_sha256", None)
    return data


class Drift:
    def __init__(self):
        self.counts = Counter()
        self.examples = []

    def add(self, reason, **where):
        self.counts[reason] += 1
        if len(self.examples) < 20:
            self.examples.append(dict(reason=reason, **where))


def compare_events(left, right, rules, drift):
    """Compare corresponding sides across runs, preserving each policy's ordered identity bindings."""
    if left.keys() != right.keys():
        raise Rejected("pair.coverage")
    for identity in sorted(left):
        case, leg, attempt = identity
        a, b = left[identity], right[identity]
        if a.keys() != b.keys():
            raise Rejected("pair.coverage")
        point = dict(case=publication.alias(case), leg=leg, attempt=attempt)
        policy = rules[case]["policy"]
        results = [oracle.compare_events([batch[k] for k in sorted(batch)], policy, leg=leg, attempt=attempt)
                   for batch in (a, b)]
        if ledger.encode(results[0]) != ledger.encode(results[1]):
            drift.add("attempt_outcome", **point)
        for side in ledger.SIDES:
            first, second = oracle.Projection(None, side), oracle.Projection(None, side)
            project = True
            for spec in policy["steps"]:
                key = (spec["id"], side)
                where = dict(**point, step=publication.alias(spec["id"]), side=side)
                (event_a, raw_a), (event_b, raw_b) = a[key], b[key]
                if event_a["state"] != event_b["state"]:
                    drift.add("event_state", **where)
                    project = False
                    continue
                if event_a["state"] != "observed":
                    project = False
                if project:
                    try:
                        projected_a = first.step(raw_a, spec)
                        projected_b = second.step(raw_b, spec)
                    except oracle.Failure:
                        # Keep reproducible failures comparable without masking changed failing responses.
                        project = False
                    else:
                        try:
                            oracle.equal(projected_a, projected_b)
                        except oracle.Failure:
                            drift.add("normalized_observation", **where)
                        continue
                if ledger.encode(raw_a) != ledger.encode(raw_b):
                    drift.add("unprojected_observation", **where)


def compare_reports(left, right, drift):
    for name in ("cases.csv", "bindings.csv", "blockers.csv"):
        if left[3][name] != right[3][name]:
            drift.add(name)
    a, b = normalize(left[2]), normalize(right[2])
    series_a, series_b = a.pop("performance"), b.pop("performance")
    for name in sorted(a.keys() | b.keys()):
        if name not in a or name not in b or ledger.encode(a[name]) != ledger.encode(b[name]):
            drift.add("summary." + name)
    if type(series_a) is not type(series_b):
        raise Rejected("pair.serial_presence")
    if isinstance(series_a, dict):
        for leg in serial_report.LEGS:
            report_a, report_b = series_a["legs"][leg], series_b["legs"][leg]
            if report_a["plan_sha256"] != report_b["plan_sha256"]:
                raise Rejected("pair.serial_plan")
            if ledger.encode(report_a) != ledger.encode(report_b):
                drift.add("serial_leg", leg=leg)
        if ledger.encode(series_a) != ledger.encode(series_b):
            drift.add("serial_summary")


def disposition(reproduced):
    return dict(version=1, scope="offline_http_report", report_reproducible=reproduced,
                benchmark_ready=False, product_ready=False, release=False, gates=dict.fromkeys(GATES, "blocked"))


def evidence(summary):
    series = summary["performance"]
    result = dict(receipt=summary["receipt"], lock=summary["lock_sha256"],
                  provisional=summary["provisional"], execution=summary["execution"],
                  counts={k: summary["full"][k] for k in ("N", "P", "D", "unresolved")})
    if isinstance(series, dict):
        result.update(serial_receipt=series["receipt"], serial_lock=series["lock"],
                      serial={leg: row["status"] for leg, row in series["legs"].items()},
                      serial_reasons={leg: row["blockers"] for leg, row in series["legs"].items()})
    else:
        result.update(serial=dict.fromkeys(serial_report.LEGS, "not_evaluated"),
                      serial_reasons={leg: ["no_series"] for leg in serial_report.LEGS})
    return result


def compare(first, second, scope, rules):
    if (first.receipt == second.receipt or first.lock == second.lock
            or first.bundle.resolve() == second.bundle.resolve()
            or first.report.resolve() == second.report.resolve()):
        raise Rejected("pair.reused_evidence")
    left = inspect(first, scope, rules, "first")
    right = inspect(second, scope, rules, "second")
    if left[0]["run_id"] == right[0]["run_id"]:
        raise Rejected("pair.reused_run_id")
    for key in left[0]:
        if key != "run_id" and left[0][key] != right[0][key]:
            raise Rejected("pair." + key)
    drift = Drift()
    compare_reports(left, right, drift)
    compare_events(left[1], right[1], rules, drift)
    return dict(**disposition(not drift.counts), exports_verified=True,
                first=evidence(left[2]), second=evidence(right[2]),
                changes=dict(drift.counts), examples=drift.examples,
                **{k: left[0][k] for k in ("gitcrab_sha", "driver_sha", "ce_sha", "binary_sha256",
                                           "profile_sha256", "scope_sha256", "plan_sha256")})


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "rules"):
        cli.add_argument("--" + name, type=Path, required=True)
    for label in ("first", "second"):
        for name in ("bundle", "receipt", "lock", "report", "serial", "serial-lock", "serial-receipt"):
            cli.add_argument(f"--{label}-{name}", type=Path if name in ("bundle", "report", "serial") else str,
                             required=not name.startswith("serial"))
    args = vars(cli.parse_args(argv))
    try:
        specs = [Experiment(**{k.removeprefix(side): v for k, v in args.items() if k.startswith(side)})
                 for side in ("first_", "second_")]
        result = compare(*specs, args["scope"], ingest.read(args["rules"]))
        code = 0 if result["report_reproducible"] else 1
    except FAILURES as error:
        result = dict(**disposition(False), rejection=str(error) if isinstance(error, Rejected) else "invalid_input")
        code = 2
    print(ledger.encode(result).decode().strip())
    return code


if __name__ == "__main__":
    sys.exit(main())
