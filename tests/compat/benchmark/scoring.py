"""Recompute locked outcomes from verified primary events with a trusted comparator."""

from collections import Counter, defaultdict
import hashlib
from itertools import product
import json
import re

CE = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
LEGS = ("A", "B", "C", "converted_forward", "converted_reverse", "rollback")
SIDES = ("reference", "candidate")
UNRESOLVED = ("blocked", "missing", "invalid_oracle", "skipped", "lab_error", "flaky")
GATES = {"integrity": "transfer", "performance": "measurement", "service_limit": "measurement"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def encode(value, ascii_only=True):
    return (
        json.dumps(
            value, sort_keys=True, ensure_ascii=ascii_only, allow_nan=False, separators=(",", ":")
        )
        + "\n"
    ).encode()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def inventory_digest(rows):
    checksum = hashlib.sha256()
    for row in rows:
        checksum.update(encode(row, False))
    return checksum.hexdigest()


def ratio(numerator, denominator):
    require(
        type(numerator) is int and type(denominator) is int and 0 <= numerator <= denominator,
        "inconsistent counts",
    )
    percent = "N/A"
    if denominator:
        whole, fraction = divmod(numerator * 10000 // denominator, 100)
        percent = f"{whole}.{fraction:02}".rstrip("0").rstrip(".") + "%"
    return dict(numerator=numerator, denominator=denominator, percent=percent)


def tally(statuses):
    count = Counter(statuses)
    n, p, d = count.total(), count["match"], count["difference"]
    return dict(
        N=n,
        P=p,
        D=d,
        unresolved=n - p - d,
        compatibility=ratio(p, n),
        coverage=ratio(p + d, n),
        agreement=ratio(p, p + d),
    )


def reconcile(inventory, scope, cases, blockers):
    if inventory is None:
        blockers.append(dict(reason="missing_inventory"))
        return {}
    counts = Counter()
    seen = set()
    linked = set()
    review = defaultdict(lambda: dict(total=0, reviewed=0, mapped=0))

    def checked():
        for row in inventory:
            kind = row["kind"]
            key = (kind, row["id"])
            require(
                key not in seen and row["exclusion"] is None, "duplicate or excluded inventory row"
            )
            seen.add(key)
            counts[kind] += 1
            yield row
            if row["disposition"] in ("linked", "support"):
                continue
            stats = review[kind]
            stats["total"] += 1
            stats["reviewed"] += int(row["implementation"] in ("absent", "partial", "needs_tests"))
            names = set(row["scenario_ids"])
            axes = (row["roles"], row["clients"], row["data_states"], row["required_legs"])
            if (
                row["disposition"] != "required"
                or not names
                or not names <= cases.keys()
                or not all(axes)
            ):
                continue
            actual = {
                (case["role"], case["client"], case["data_state"], leg)
                for case in map(cases.__getitem__, names)
                for leg in case["legs"]
            }
            if all(item in actual for item in product(*axes)):
                linked.update(names)
                stats["mapped"] += 1

    require(
        inventory_digest(checked()) == scope["plan_sha256"] and dict(counts) == scope["counts"],
        "inventory changed",
    )
    if linked != cases.keys():
        blockers.append(dict(reason="unbound_cases", count=len(cases.keys() - linked)))
    for kind, stats in review.items():
        for field in ("reviewed", "mapped"):
            if stats[field] != stats["total"]:
                blockers.append(
                    dict(
                        reason="incomplete_" + field, kind=kind, count=stats["total"] - stats[field]
                    )
                )
    return dict(review)


def plan_cell(case, rule):
    require(
        set(rule) == {"policy", "outcome", "purpose", "attempts"}
        and isinstance(rule["outcome"], str)
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", rule["outcome"])
        and type(rule["attempts"]) is int
        and rule["attempts"] > 0,
        "invalid scoring rule",
    )
    policy = rule["policy"]
    steps = [step["id"] for step in case["steps"]]
    require(
        policy["case_id"] == case["case_id"]
        and steps
        and len(set(steps)) == len(steps)
        and steps == [step["id"] for step in policy["steps"]],
        "incomplete assertion policy",
    )
    legs = case["legs"]
    require(legs and set(legs) <= set(LEGS) and len(legs) == len(set(legs)), "invalid legs")
    purpose = rule["purpose"]
    kinds = {step["kind"] for step in case["steps"]}
    if purpose == "behavior":
        require(
            case["driver"] != "capacity" and "measurement" not in kinds,
            "unexpected performance vote",
        )
    else:
        require(
            purpose in GATES
            and kinds == {GATES[purpose]}
            and (case["driver"] == "capacity") == (purpose != "integrity"),
            "invalid independent gate",
        )
    return (rule["outcome"], case["role"], case["config"], case["data_state"])


def index(observations, run, cases, rules):
    events = defaultdict(dict)
    for event, body in observations:
        name, leg, attempt = event["case_id"], event["leg"], event["attempt"]
        require(
            event["run_id"] == run["run_id"]
            and name in cases
            and leg in cases[name]["legs"]
            and type(attempt) is int
            and 1 <= attempt <= rules[name]["attempts"],
            "foreign event or unplanned attempt",
        )
        pair = (event["step"], event["side"])
        batch = events[name, leg, attempt]
        require(
            pair not in batch
            and pair[1] in SIDES
            and any(pair[0] == step["id"] for step in cases[name]["steps"])
            and event["state"] in (*UNRESOLVED, "observed")
            and isinstance(body, dict)
            and body,
            "invalid or duplicate observation",
        )
        batch[pair] = (event, body)
    return events


def compare_cell(case, leg, rule, events, compare_events, execution, blockers):
    name = case["case_id"]
    statuses = set()
    for attempt in range(1, rule["attempts"] + 1):
        key = dict(case_id=name, leg=leg, attempt=attempt)
        batch = events.get((name, leg, attempt), {})
        complete = True
        for step, side in product(case["steps"], SIDES):
            event, body = batch.get((step["id"], side), ({"state": "missing"}, {}))
            state = event["state"]
            execution[state] += 1
            if state != "observed":
                complete = False
                blocker = dict(**key, step=step["id"], side=side, reason=state)
                if body.get("reason") == "unsupported":
                    blocker["suspected"] = "unsupported"
                blockers.append(blocker)
        if not complete:
            statuses.add("unresolved")
            continue
        result = compare_events(list(batch.values()), rule["policy"], leg=leg, attempt=attempt)
        status = result["status"]
        require(
            all(result[field] == value for field, value in key.items())
            and type(result["attempt"]) is int
            and status in ("difference", "match", "unsupported", *UNRESOLVED),
            "invalid oracle result",
        )
        if status != "match":
            step = result["first_step"]
            require(step is None or any(s["id"] == step for s in case["steps"]), "foreign step")
            blockers.append(dict(**key, reason=status, step=step))
        statuses.add("difference" if status == "unsupported" else status)
    if "flaky" in statuses:
        return "unresolved"
    if {"difference", "match"} <= statuses:
        blockers.append(dict(case_id=name, leg=leg, reason="flaky"))
        return "unresolved"
    return intersect(statuses)


def intersect(statuses):
    if "difference" in statuses:
        return "difference"
    return "match" if set(statuses) == {"match"} else "unresolved"


def views(rows):
    directions = {leg: tally(r["legs"][leg] for r in rows if leg in r["legs"]) for leg in LEGS}
    return dict(full=tally(r["status"] for r in rows), directions=directions)


def decide(report, gates, blockers):
    decisions = {}
    for dimension, legs in (
        ("functional", ("A",)),
        ("direct", ("B", "C")),
        ("conversion", LEGS[3:5]),
        ("recovery", ("rollback",)),
    ):
        scores = report["directions"]
        decisions[dimension] = all(scores[leg]["P"] == scores[leg]["N"] > 0 for leg in legs)
        for leg in legs:
            if not scores[leg]["N"]:
                blockers.append(dict(reason="empty_direction", leg=leg))
    for dimension in GATES:
        rows = [r for r in gates if r["purpose"] == dimension]
        legs = {leg for row in rows for leg in row["legs"]}
        complete = bool(rows) and (dimension != "integrity" or set(LEGS[1:]) <= legs)
        if not complete:
            blockers.append(dict(reason="missing_gate", gate=dimension))
        decisions[dimension] = complete and all(r["status"] == "match" for r in rows)
    decisions["compatibility"] = (
        not report["provisional"] and report["full"]["P"] == report["full"]["N"] > 0
    )
    decisions["release"] = all(decisions.values()) and not blockers
    if report["provisional"]:
        return dict.fromkeys(decisions, False)
    return decisions


def recompute(verified, rules, compare_events, *, lock_sha256, inventory=None, expected=None):
    """Use ledger.verify's tuple and in-process oracle.compare_events, never cached verdicts."""
    run, scope, profile, observations = verified
    require(
        run["source_dirty"] is False
        and re.fullmatch("[0-9a-f]{64}", run["binary_sha256"])
        and run["ce_sha"] == scope["ce_sha"] == CE
        and scope["ce_version"] == "19.6.2"
        and run["gitcrab_sha"] == scope["gitcrab_sha"]
        and run["plan_sha256"] == scope["plan_sha256"]
        and run["scope_sha256"] == digest(scope)
        and run["profile_sha256"] == digest(profile)
        and digest([run, rules]) == lock_sha256,
        "changed run, plan or build",
    )
    cases = {case["case_id"]: case for case in profile}
    require(
        len(cases) == len(profile) and cases.keys() == rules.keys(),
        "incomplete or duplicate case rules",
    )
    blockers = []
    if not cases:
        blockers.append(dict(reason="empty_scope"))
    if scope["approved"] is not True or scope["blockers"]:
        blockers.append(dict(reason="unsealed_scope"))
    review = reconcile(inventory, scope, cases, blockers)
    provisional = bool(blockers)
    events = index(observations, run, cases, rules)
    execution = Counter({state: 0 for state in ("observed", *UNRESOLVED)})
    groups = {}
    for name in sorted(cases):
        case, rule = cases[name], rules[name]
        key = plan_cell(case, rule)
        purpose = rule["purpose"]
        group = groups.setdefault(
            (purpose, key),
            dict(
                key=list(key),
                domain=case["domain"],
                purpose=purpose,
                cases=[],
                legs=defaultdict(list),
            ),
        )
        require(group["domain"] == case["domain"], "ambiguous domain")
        group["cases"].append(name)
        for leg in case["legs"]:
            group["legs"][leg].append(
                compare_cell(case, leg, rule, events, compare_events, execution, blockers)
            )
    rows, gates = [], []
    domains = defaultdict(list)
    for group in groups.values():
        group["legs"] = {leg: intersect(statuses) for leg, statuses in group["legs"].items()}
        group["status"] = intersect(group["legs"].values())
        if group["purpose"] == "behavior":
            rows.append(group)
            domains[group["domain"]].append(group)
        else:
            gates.append(group)
    report = dict(
        version=1,
        lock_sha256=lock_sha256,
        profile_sha256=run["profile_sha256"],
        binary_sha256=run["binary_sha256"],
        scope_sha256=run["scope_sha256"],
        ce_version=scope["ce_version"],
        ce_sha=CE,
        gitcrab_sha=run["gitcrab_sha"],
        provisional=provisional,
        review=review,
        execution=dict(execution, expected=execution.total()),
        outcomes=rows,
        gates=gates,
        blockers=blockers,
        domains={name: views(group) for name, group in domains.items()},
        **views(rows),
    )
    report["decisions"] = decide(report, gates, blockers)
    if expected is not None:
        require(encode(expected) == encode(report), "summary does not reproduce")
    return report
