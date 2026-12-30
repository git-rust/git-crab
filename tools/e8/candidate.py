"""Bind a recomputed E8 run to a separate, time-limited lab record."""
from collections import Counter
from functools import cache
import hashlib
import json
import re
import runpy
import subprocess
import tempfile
import time
from pathlib import Path

if __package__:
    from . import capacity
else:
    import capacity


CE = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
SIDES = ("ce", "forge")
ROUNDS = ("A", "B")
ROLLBACKS = ("before_writes", "after_writes")
SUMMARY = {"version": 1, "scope": "full CE replacement"}


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def digest(obj):
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def verified_attempts(ledger, directory, record, now):
    """Keep both sides of each latest F02 attempt pinned by the lab record."""
    if (not isinstance(record, dict) or record.keys() != {"receipt", "run_sha256", "expires", "attempts"}
            or not isinstance(record["attempts"], list) or not record["attempts"]
            or not all(isinstance(record[k], str) and re.fullmatch(r"[0-9a-f]{64}", record[k])
                       for k in ("receipt", "run_sha256"))
            or type(record["expires"]) is not int or not now < record["expires"]):
        raise ValueError("invalid or expired ledger record")

    expected = {}
    for target in record["attempts"]:
        if (not isinstance(target, dict) or target.keys() != {"case_id", "leg", "attempt"}
                or not isinstance(target["case_id"], str) or not isinstance(target["leg"], str)
                or type(target["attempt"]) is not int or target["attempt"] < 1):
            raise ValueError("invalid ledger attempt")
        key = target["case_id"], target["leg"]
        if key in expected:
            raise ValueError("duplicate ledger case and leg")
        expected[key] = target["attempt"]

    run, _, profile, rows = ledger.verify(directory, record["receipt"])
    raw = json.dumps(run, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if hashlib.sha256((raw + "\n").encode("ascii")).hexdigest() != record["run_sha256"]:
        raise ValueError("unexpected ledger run")

    latest = {(case["case_id"], leg): 0 for case in profile for leg in case["legs"]}
    if expected.keys() != latest.keys():
        raise ValueError("ledger targets disagree with the profile")
    selected = {}
    for event, observation in rows:
        key = event["case_id"], event["leg"]
        latest[key] = max(latest[key], event["attempt"])
        state = event["state"]
        if state in ("missing", "skipped", "blocked"):
            fields = ("reason", "stage") if state == "blocked" else ("reason",)
            if not any(isinstance(observation.get(k), str) and observation[k].strip() for k in fields):
                raise ValueError(f"{state} ledger observation requires an explanation")
        if event["attempt"] == expected[key]:
            selected[event["case_id"], event["leg"], event["step"], event["side"]] = (event, observation)
    if latest != expected:
        raise ValueError("latest ledger attempts disagree with the lab record")
    return [
        selected[case["case_id"], leg, step["id"], side]
        for case in profile
        for leg in case["legs"]
        for step in case["steps"]
        for side in ("reference", "candidate")
    ]


def identity(raw):
    env = raw["environment"]
    clients = env["clients"]
    state = raw["rounds"]["A"]["state"]
    fixtures = {side: {key: state[side][key] for key in ("origin", "projects", "marker")}
                for side in SIDES}
    return {
        "run_id": raw["run_id"], "revision": env["forge"]["revision"],
        "binary_sha256": env["forge"]["sha256"], "ce_revision": env["ce"]["revision"],
        "clients_sha256": digest(clients), "fixtures_sha256": digest(fixtures),
    }


def check_identity(raw, record, now):
    bound = identity(raw)
    if (not all(type(record[k]) is int for k in ("started", "finished", "expires"))
            or bound != record["candidate"] or bound["ce_revision"] != CE
            or not re.fullmatch(r"[a-z0-9]{1,48}", bound["run_id"])
            or not re.fullmatch(r"[0-9a-f]{40}", bound["revision"])
            or not re.fullmatch(r"[0-9a-f]{64}", bound["binary_sha256"])
            or not 0 < record["started"] <= record["finished"] <= now < record["expires"]
            or record["input_sha256"] != digest(raw)):
        raise ValueError("unexpected build, expired evidence or incorrect run identity")
    rounds = raw["rounds"]
    if set(rounds) != set(ROUNDS):
        raise ValueError("expected exactly two rounds")
    a, b = [rounds[key]["state"] for key in ROUNDS]
    origins = [a[s]["origin"] for s in SIDES]
    if (not all(isinstance(item, str) and item for item in origins)
            or origins[0] == origins[1] or [b[s]["origin"] for s in SIDES] != origins[::-1]):
        raise ValueError("invalid origin exchange")
    return bound


def recovery(report, record):
    """Validate both isolated rollback trials and expose only counts and durations."""
    if record is None or report.get("error") != "":
        return {"downtime": "unverified"}
    try:
        capacity.check_checkpoint(report)
        result = {}
        previous = {}
        for phase in ROLLBACKS:
            trial = record[phase]
            inputs = {"initial_copy_ms": record["initial_copy_ms"], "target_ms": record.get("target_ms"),
                      "rollback_ms": trial["rollback_ms"], "acknowledgments": trial["acknowledgments"]}
            timing = capacity.recovery_trial(report, inputs, set())
            for direction in capacity.DIRECTIONS:
                accepted = set(inputs["acknowledgments"][direction]["accepted"])
                if direction in previous and not previous[direction] < accepted:
                    raise ValueError("round B lost prior writes or added no acknowledged write")
                previous[direction] = accepted
            fields = ("rollback_ms", "verified_acknowledgments", "lost_acknowledgments", "unexpected_acknowledgments")
            result[phase] = {key: timing.pop(key) for key in fields}
            result.update(timing)
        return result
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return {"downtime": "unverified"}


@cache
def access_contract():
    script = Path(__file__).resolve().parents[2] / "scripts/compare-effective-access.py"
    return runpy.run_path(str(script))


def effective_access(bound, evidence):
    """Recheck the three phase documents. Only aggregate counts can leave the lab."""
    if (not isinstance(evidence, dict) or set(evidence) != {"candidate", "source", "converted", "restored"}
            or evidence["candidate"] != bound):
        return {"candidate_passed": False, "reason": "missing_or_unbound"}
    result = access_contract()["compare"](evidence)
    failures = result["blockers"]
    return {
        "candidate_passed": result["candidate_passed"],
        "phase_count": result["phase_count"],
        "cases_per_phase": result["cases_per_phase"],
        "blockers": len(failures),
        "extra_permissions": sum(row[-1] == "extra_permission" for row in failures),
        "lost_permissions": sum(row[-1] == "lost_permission" for row in failures),
        "status_differences": len(result["status_differences"]),
        "representation_differences": len(result["representation_differences"]),
    }


def direct_capacity(raw, report, receipt, source_sha):
    """Recompute the direct pair's resource checks without disclosing host data."""
    try:
        record = receipt["capacity"]
        rollback = receipt["recovery"]
        # Capacity observations and the decision must cover the same post-write trial.
        for key in ("initial_copy_ms", "target_ms"):
            if record[key] != rollback[key]:
                return "unverified"
        trial = rollback["after_writes"]
        if record["rollback_ms"] != trial["rollback_ms"]:
            return "unverified"
        # Both recovery validators reject duplicate and missing writes independently.
        # The two observers can read those writes back in different orders.
        for direction in capacity.DIRECTIONS:
            expected = trial["acknowledgments"][direction]
            observed = record["acknowledgments"][direction]
            if set(expected["accepted"]) != set(observed["accepted"]):
                return "unverified"
        return capacity.assess_input(raw, report, record, source_sha, direct=True)["status"]
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError):
        return "unverified"


def budget_status(budget):
    if capacity.round_skipped(budget):
        return "skipped"
    if budget["passed"] is True and budget["misses"] == []:
        return "passed"
    return "failed"


def summary(report, bound, planned, measured, rollback=None, access=None, *, capacity_status="unverified",
            access_reviewed=False):
    # The catalog comes independently from the compiled evaluator. Require every
    # ID, including any result that is absent from both observed rounds.
    def index(rows):
        table = {(r[0], r[1]): r[4:] for r in rows}
        if not table or len(table) != len(rows):
            raise ValueError("missing or duplicate contracts")
        return table

    if index(planned) != index(measured):
        raise ValueError("changed contract or scenario")
    if report["run_id"] != bound["run_id"]:
        raise ValueError("wrong evaluator output")
    def round_counts(rows):
        totals = {}
        for column, key in enumerate(ROUNDS, 2):
            totals[key] = Counter(dict.fromkeys(("covered", "failed", "skipped", "missing"), 0))
            totals[key].update(row[column] for row in rows)
        return totals

    counts = round_counts(measured)
    families = {}
    for row in measured:
        families.setdefault(row[0], []).append(row)
    gaps = len(report["coverage"]["missing"])
    parity = not gaps and all(c["covered"] == len(planned) for c in counts.values())
    modes = {direction: report["transfer_modes"][direction] for direction in capacity.DIRECTIONS}
    if any(mode not in ("direct", "converted", "blocked") for mode in modes.values()):
        raise ValueError("unknown transfer mode")
    if not isinstance(report["failures"], list):
        raise ValueError("invalid evaluator failure list")
    budgets = {key: budget_status(report["budgets"][key]) for key in ROUNDS}
    # Timings and rollback ledgers require both transfers and both workload rounds.
    completed = "blocked" not in modes.values() and "skipped" not in budgets.values()
    timing = recovery(report, rollback if completed else None)
    decisions = effective_access(bound, access)
    checks = {
        "direct_boot": all(mode == "direct" for mode in modes.values()),
        "conversion": all(mode == "converted" for mode in modes.values()),
        "recovery": timing["downtime"] == "met" and all(
            capacity.acknowledgments_match(timing[phase]) for phase in ROLLBACKS),
        "effective_access": decisions["candidate_passed"],
        "functional_parity": parity,
        "capacity": capacity_status == "within_profile",
        "resource_budgets": all(status == "passed" for status in budgets.values()),
    }
    if decisions.get("status_differences") or decisions.get("representation_differences"):
        checks["access_differences_explained"] = access_reviewed is True
    # Even successful conversions do not certify a direct database swap.
    passed = (report["passed"] is True and not report["failures"] and checks["direct_boot"]
              and checks["recovery"] and checks["effective_access"] and parity
              and checks.get("access_differences_explained", True)
              and checks["resource_budgets"] and checks["capacity"])
    return {**SUMMARY, "candidate": bound, "checks": checks,
            "e8": {"passed": report["passed"] is True, "failure_count": len(report["failures"]),
                   "transfer_modes": modes, "blocked_transfers": sum(mode == "blocked" for mode in modes.values()),
                   "budgets": budgets},
            "recovery": timing, "effective_access": decisions, "capacity": capacity_status,
            "contracts": len(planned), "rounds": counts, "capability_gaps": gaps,
            "families": {name: round_counts(rows) for name, rows in families.items()},
            "verdict": "GO" if passed else "NO-GO"}


def access_lines(path, expected):
    # Hash the original bytes, including runner markers and line endings.
    checksum = hashlib.sha256()
    encoding = "utf-8-sig"
    with path.open("rb") as stream:
        for raw in stream:
            checksum.update(raw)
            yield from raw.decode(encoding).splitlines()
            encoding = "utf-8"  # Only strip a BOM at the very start of the file.
    if checksum.hexdigest() != expected:
        raise ValueError("unbound access job output")


def access_from_log(path, bound, evidence):
    """Read the approved output of one ce-access.yml comparison step, never a saved verdict alone."""
    if (not isinstance(evidence, dict) or set(evidence) != {"candidate", "log_sha256"}
            or evidence["candidate"] != bound):
        raise ValueError("unbound access job output")
    docs = {phase: {"provider": "gitlab-foss-19.6.2" if phase == "source" else "gitcrab", "observations": []}
            for phase in ("source", "converted", "restored")}
    cases_per_phase = len(access_contract()["plan"]())
    capture = None
    for line in access_lines(path, evidence["log_sha256"]):
        line = re.sub(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ", "", line)
        if not line.startswith("{"):
            continue
        item = json.loads(line, object_pairs_hook=unique)
        if capture is not None:
            raise ValueError("multiple access reports")
        if "phase" in item:
            rows = docs[item["phase"]]["observations"]
            if len(rows) >= cases_per_phase:
                raise ValueError("too many access observations")
            rows.append(item)
        elif set(item) != {"stage", "confirmed"}:
            capture = item
    # The pinned CE image reports exactly eleven characters via /version.
    # check_identity has already verified the full CE revision independently.
    if (not capture or capture["ce"] != "19.6.2" or capture["ce_revision"] != CE[:11]
            or capture["candidate"] != bound["revision"] or capture["binary_sha256"] != bound["binary_sha256"]
            or capture["candidate_passed"] is not True):
        raise ValueError("wrong or incomplete access job")
    return {"candidate": evidence["candidate"], **docs}, capture


def evaluate(source, record, evaluator, rows, ids, *, access_log=None):
    data = source.read_bytes()
    raw = json.loads(data, object_pairs_hook=unique)
    receipt = json.loads(record.read_bytes(), object_pairs_hook=unique)
    bound = check_identity(raw, receipt, time.time())
    issues = receipt.get("blocking_issues", [])
    if (not isinstance(issues, list) or any(type(n) is not int or n <= 0 for n in issues)
            or len(set(issues)) != len(issues)):
        raise ValueError("expected unique positive issue numbers")
    # Evaluate the same bytes we checked, without opening the operator's path twice.
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / "input.json"
        snapshot.write_bytes(data)
        tool = evaluator.resolve(strict=True)
        inventory = subprocess.run([tool, "--inventory"], capture_output=True, check=True, timeout=60)
        result = subprocess.run([tool, snapshot], capture_output=True, timeout=60)
    planned = json.loads(inventory.stdout, object_pairs_hook=unique)
    report = json.loads(result.stdout, object_pairs_hook=unique)
    if (planned["kind"] != "inventory" or result.returncode not in (0, 1)
            or any(key not in raw or report.get(key) != raw[key] for key in ("environment", "exchange", "error"))
            or (result.returncode == 0) != (report["passed"] is True)):
        raise ValueError("inconsistent evaluator output")
    for family, keys in ids.items():
        group = report["coverage"]["inventory"][family]
        if set(group["contracts"]) != set(keys):
            raise ValueError("incomplete evaluator output")
    access = receipt.get("effective_access")
    # Bind the operator's explanation to all three documents or the original
    # job digest and build identity. Counts alone can describe different cases.
    review = receipt.get("access_review")
    reviewed = (isinstance(review, dict) and isinstance(review.get("explanation"), str)
                and bool(review["explanation"].strip()) and review.get("evidence_sha256") == digest(access))
    if access_log is not None:
        access, capture = access_from_log(access_log, bound, access)
    verdict = summary(report, bound, list(rows(planned["coverage"], ids)),
                      list(rows(report["coverage"], ids)), receipt.get("recovery"), access,
                      access_reviewed=reviewed,
                      capacity_status=direct_capacity(raw, report, receipt, hashlib.sha256(data).hexdigest()))
    if access_log is not None:
        totals = verdict["effective_access"].copy()
        totals["phases"] = totals.pop("phase_count")
        totals["missing_per_phase"] = dict.fromkeys(("source", "converted", "restored"), 0)
        if digest(totals) != digest({key: capture[key] for key in totals}):
            raise ValueError("access job totals disagree with observations")
    # The inventory and evaluation processes can outlive the receipt.
    if not receipt["finished"] <= time.time() < receipt["expires"]:
        raise ValueError("candidate evidence expired during evaluation")
    verdict["input_sha256"] = receipt["input_sha256"]
    verdict["blocking_issues"] = [f"https://github.com/git-rust/git-crab/issues/{n}" for n in sorted(issues)]
    if issues:
        verdict["verdict"] = "NO-GO"
    return verdict
