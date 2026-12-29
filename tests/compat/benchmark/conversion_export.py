"""Reconcile D05 conversion records and E8 fence intervals for the joined report."""
import hashlib
import time

import conversion_stages as stages
import candidate
import ledger
import publication

DIRECTIONS = {"ce_to_forge": "converted_forward", "forge_to_ce": "converted_reverse"}
METRICS = ("fence_to_reads", "fence_to_writes", "reads_to_writes")


def check_resume(initial, final, report):
    # resume.sh retains the original A and moves the two subset records to initial_conversion.
    for field in ("environment", "run_id"):
        ledger.require(ledger.encode(initial[field]) == ledger.encode(final[field]), "different E8 run")
    ledger.require(ledger.encode(initial["rounds"]["A"]) == ledger.encode(final["rounds"]["A"]),
                   "different source round")
    before, after = initial["exchange"], final["exchange"]
    ledger.require(ledger.encode(before["checkpoint"]) == ledger.encode(after["checkpoint"])
                   and isinstance(after["resume"], dict) and isinstance(final["error"], str)
                   and after["round_b"] == ("interrupted" if final["error"] else "completed"), "wrong checkpoint")
    for key in DIRECTIONS:
        ledger.require(ledger.encode(before[key]["direct"]) == ledger.encode(after[key]["direct"])
                       and ledger.encode(before[key]["converted"]) == ledger.encode(after[key]["initial_conversion"]),
                       "different migration or initial conversion")
    for field in ("run_id", "environment", "exchange", "error"):
        ledger.require(ledger.encode(final[field]) == ledger.encode(report[field]), "different evaluator input")
    modes = report["transfer_modes"]
    ledger.fields(modes, DIRECTIONS)
    ledger.require(report["direct_passed"] is False and all(v in ("converted", "blocked") for v in modes.values())
                   and isinstance(report["failures"], list) and report["passed"] is (not report["failures"]),
                   "inconsistent conversion assessment")
    ledger.fields(report["budgets"], "AB")
    for label, budget in report["budgets"].items():
        skipped = stages.E8.round_skipped(budget)
        ledger.require(skipped is (report["rounds"][label] is None) and type(budget["passed"]) is bool
                       and (not report["passed"] or budget["passed"]), "contradictory E8 budget")
        if skipped:
            ledger.require(not budget["passed"], "skipped budget passed")
        else:
            ledger.require(isinstance(budget["misses"], list) and not (budget["passed"] and budget["misses"])
                           and all(isinstance(item, str) and item for item in budget["misses"]),
                           "invalid measured budget")
    # examples/e8.rs discards B when either transfer fails its object checks.
    for label in "AB":
        if label == "B" and "blocked" in modes.values():
            ledger.require(report["rounds"][label] is None, "unexpected replay for a blocked transfer")
        else:
            ledger.require(ledger.encode(report["rounds"][label]["state"]) ==
                           ledger.encode(final["rounds"][label]["state"]), "unrelated evaluator state")


def check_digests(row, tag):
    pipeline, ci = row["pipelines"], row["ci"]
    first, last = pipeline["first"], pipeline["last"]
    ledger.hexadecimal(ci["sha"], 40)
    ledger.require(type(first) is type(last) is int and 0 < first and first+21 <= last < 2**63,
                   "invalid pipeline history")
    # Both E7 scripts use Bash here-strings. ci.sh appends one line to the 64 KiB payload.
    artifact = hashlib.shake_256(b"forge-e7\n").digest(65536) + f"{last}-{ci['sha']}\n".encode()
    package = hashlib.shake_256(f"forge-e7-{tag}\n".encode()).digest(65536)
    registry = row["registry"]
    ledger.require(ci["status"] == "success" and ci["artifact_verified"] is True
                   and pipeline["last_artifact_sha256"] == ledger.digest(artifact)
                   and registry["tag"] == tag and registry["first_release_verified"] is True
                   and registry["file"] == "sha256:" + ledger.digest(package), "incorrect E8 fixture digest")


def check_continuity(source, target):
    """Recheck the transfer observations that link the two workloads in examples/e8.rs."""
    deleted, fresh = source["marker"]["deleted"], target["new_deleted_iid"]
    ledger.require(type(deleted) is type(fresh) is int and 0 < deleted < fresh
                   and type(target["events"]) is int and target["events"] == 88
                   and type(target["delivery_count"]) is int and target["delivery_count"] == 1
                   and target["durable_edit"] is target["durable_delete"] is True,
                   "incomplete post-restart evidence")
    check_digests(source, "1.0.100")
    check_digests(target, "4.0.100")
    for row in (source, target):
        ledger.hexadecimal(row["git"]["main"], 40)
        ledger.hexadecimal(row["git"]["refs"])
    ledger.require(source["pipelines"]["last"] < target["pipelines"]["first"]
                   and source["ci"]["sha"] == target["ci"]["sha"]
                   and source["git"]["main"] == target["git"]["main"]
                   and source["git"]["refs"] != target["git"]["refs"],
                   "stale or unrelated replay objects")


def intervals(final, report, replay):
    proof = report["recovery"]
    if proof["interval"] is None:
        ledger.require(report["passed"] is False, "missing recovery interval")
        return None
    ledger.require(replay == "origins_observed" and all(mode == "converted" for mode in report["transfer_modes"].values()),
                   "no complete converted transfer")
    for src, dst in (("ce", "forge"), ("forge", "ce")):
        check_continuity(final["rounds"]["A"]["state"][src], final["rounds"]["B"]["state"][dst])

    # Check both SQL digests, the four sequential phases and the two clock differences.
    stages.E8.check_checkpoint(report)
    reads = proof["interval"]["fence_to_reads_ms"]
    writes = proof["interval"]["fence_to_writes_ms"]
    ledger.require(type(reads) is type(writes) is int and 0 < reads < writes, "invalid conversion interval")
    return dict(fence_to_reads=reads, fence_to_writes=writes, reads_to_writes=writes-reads)


def check_capacity_trial(report, receipt, raw_sha):
    """Match the supplemental capacity observer to the post-write rollback, without awarding capacity."""
    observed = receipt["capacity"]
    stages.E8.check_identity(report, observed, raw_sha)
    stages.E8.recovery_trial(report, observed, set())
    recovery = receipt["recovery"]
    after = recovery["after_writes"]
    ledger.require(observed["target_ms"] == recovery["target_ms"]
                   and observed["initial_copy_ms"] == recovery["initial_copy_ms"]
                   and observed["rollback_ms"] == after["rollback_ms"], "different capacity trial")
    for direction in DIRECTIONS:
        for key in ("accepted", "recovered", "rolled_back"):
            ledger.require(set(observed["acknowledgments"][direction][key]) ==
                           set(after["acknowledgments"][direction][key]), "different post-write ledger")


def rollback(final, report, receipt, raw_sha):
    # The operator approves canonical final.json. The capacity record pins its original bytes.
    candidate.check_identity(final, receipt, time.time())
    for name in ("curl", "ssh"):
        stages.E8.text(final["environment"]["clients"][name])
    for side in stages.E8.SIDES:
        state = final["rounds"]["A"]["state"][side]
        projects, marker = state["projects"], state["marker"]
        ids = [projects[key] for key in ("git", "registry", "ci", "ui")]
        issues = [state["work_item"], marker["iid"], marker["deleted"]]
        ledger.require(all(type(value) is int and value > 0 for value in [*ids, *issues, marker["id"]])
                       and len(set(ids)) == 4 and len(set(issues)) == 3 and type(marker["project_id"]) is int
                       and marker["project_id"] == projects["ui"] and marker["retried"] is True
                       and type(marker["outsider"]) is int and marker["outsider"] == 404,
                       "invalid E8 rollback fixture")
    budgets = {label: candidate.budget_status(report["budgets"][label]) for label in "AB"}
    ledger.require("skipped" not in budgets.values(), "incomplete E8 rounds")
    recovery = receipt["recovery"]
    for phase in candidate.ROLLBACKS:
        ledgers = recovery[phase]["acknowledgments"]
        ledger.fields(ledgers, DIRECTIONS)
        for values in ledgers.values():
            ledger.fields(values, ("accepted", "recovered", "rolled_back"))
    timing = candidate.recovery(report, recovery)
    ledger.require(timing["downtime"] != "unverified", "incomplete rollback trials")
    if "capacity" in receipt:
        check_capacity_trial(report, receipt, raw_sha)
    met = timing["downtime"] == "met" and all(stages.E8.acknowledgments_match(timing[p]) for p in candidate.ROLLBACKS)
    target = timing["target_ms"]
    return dict(timing, checks_met=met, evaluator_budgets=budgets,
                capacity_trial_matched=True if "capacity" in receipt else None,
                target_margin_ms=None if target is None else target - timing["fence_to_writes_ms"])


def rollback_rows(timing):
    for phase in candidate.ROLLBACKS:
        row = timing[phase]
        for direction in DIRECTIONS:
            verified = row["verified_acknowledgments"][direction]
            lost = row["lost_acknowledgments"][direction]
            yield (phase, direction, verified + lost, verified, lost, row["unexpected_acknowledgments"][direction],
                   row["rollback_ms"])


def rebuild(args):
    inputs = {}
    receipts = {}
    for key in ("a", "final", "report", "lab"):
        path = getattr(args, "conversion_" + key)
        receipt = getattr(args, "conversion_" + key + "_receipt")
        if path is None and receipt is None:
            continue
        ledger.require(path is not None and receipt is not None, "incomplete conversion input")
        raw = ledger.read_file(path.parent, path.name)
        ledger.require(ledger.digest(raw) == receipt, "changed conversion input")
        receipts[key] = receipt
        inputs[key] = raw
    if not inputs:
        return None
    ledger.require(set(inputs) in ({"a"}, {"a", "final", "report"}, {"a", "final", "report", "lab"}),
                   "incomplete conversion bundle")
    first, copies, migration = stages.read_e8(args.source, args.binary, (inputs["a"], receipts["a"]))
    exchange = first["exchange"]
    ledger.require(first["error"] == "" and first["rounds"]["B"] is None and "resume" not in exchange
                   and exchange["round_b"] == "blocked before writes"
                   and all(exchange[d]["converted"]["passed"] is False for d in DIRECTIONS), "not an E8 round A")
    record, report = first, None
    modes = dict.fromkeys(DIRECTIONS, "not_run")
    if "final" in inputs:
        record, _, _ = stages.read_e8(args.source, args.binary, (inputs["final"], receipts["final"]))
        report = ledger.decode(inputs["report"])
        check_resume(first, record, report)
        manifests = report["recovery"]["verified_manifest_sql_sha256"]
        ledger.require(manifests is None or manifests == copies, "different SQL copies")
        modes = report["transfer_modes"]

    converted = {}
    rows = []
    for direction, key in DIRECTIONS.items():
        origin = first["rounds"]["A"]["state"][direction.split("_")[0]]["origin"]
        item = converted[key] = stages.converter(record["exchange"][direction], origin)
        rows.append((direction, migration[direction], item["status"], modes[direction],
                     ",".join(item.get("missing_stores", ())), ",".join(item.get("missing_reads", ()))))
    replay = stages.replay(record, converted)
    timing = intervals(record, report, replay) if report is not None else None
    passed = report["passed"] if report is not None else None
    summary = dict(receipts=receipts, driver=first["environment"]["driver_revision"], image=stages.E8.IMAGE,
                   migration_only=migration, **converted, transfer_modes=modes, round_b=replay,
                   evaluator_passed=passed, intervals_ms=timing, complete=passed is True and timing is not None,
                   matched_fixture_digests=dict(ci_artifacts=4, generic_packages=4) if timing else None,
                   conversion_verified=False, behavioral_passes=0, release=False)
    tables = {
        "stages.csv": publication.table(("direction", "migration_only", "converter", "transfer_mode",
                                         "missing_stores", "missing_reads"), rows),
        "intervals.csv": publication.table(("metric", "ms"),
                                           ((key, timing[key] if timing else "unverified") for key in METRICS)),
    }
    if "lab" in inputs:
        ledger.require(timing is not None, "rollback needs a continuous converted exchange")
        summary["rollback"] = rollback(record, report, ledger.decode(inputs["lab"]), receipts["final"])
        tables["rollback.csv"] = publication.table(
            ("phase", "direction", "accepted", "verified", "lost", "unexpected", "trial_rollback_ms"),
            rollback_rows(summary["rollback"]))
    return summary, tables


def markdown(data):
    timing = data["intervals_ms"]
    result = "not run" if data["evaluator_passed"] is None else ("passed" if data["evaluator_passed"] else "failed")
    lines = ["", "## E8 converted transfer", "",
             f"Round B — {data['round_b'].replace('_', ' ')}. Evaluator — {result}.",
             (f"Fence to verified reads {timing['fence_to_reads']} ms, to verified writes "
              f"{timing['fence_to_writes']} ms across both converted targets." if timing else "Timing unverified."),
             "See [migration and conversion stages](conversion/stages.csv) and [intervals](conversion/intervals.csv).",
             "The records add no HTTP votes and do not establish direct transfer, integrity or release readiness."]

    if "rollback" in data:
        control = data["rollback"]
        outcome = "met" if control["checks_met"] else "not met"
        budgets = control["evaluator_budgets"]
        objective = control["downtime"]
        if control["target_ms"] is not None:
            objective += f" (target {control['target_ms']} ms, margin {control['target_margin_ms']} ms)"
        lines.extend(["", "### Converted rollback trials", "",
                      f"E8 evaluator budgets — A {budgets['A']}, B {budgets['B']}.",
                      f"Downtime objective — {objective}. Combined rollback checks — {outcome}.",
                      f"Before writes {control['before_writes']['rollback_ms']} ms, "
                      f"after writes {control['after_writes']['rollback_ms']} ms.",
                      "See [acknowledgments by direction](conversion/rollback.csv).",
                      "These two trials remain separate from D07 and direct DB Swap."])
    return lines
