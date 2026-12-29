"""Propose F01 REST bindings from complete current local driver profiles, without approving them."""
import argparse
from collections import Counter, defaultdict
from itertools import product
import os
from pathlib import Path
import tempfile

import coverage_audit as audit
import inventory
import journey_scope
import ledger
import publication
import selector_inventory_formats as adapters
import users


TYPED = {"users", "content", "packages", "releases", "reviews"}


# Pinned ordered plans, independent of HTTP results. See case_links.md.
DIRECT = {
    "projects": ("W02", "nested-and-personal", "private-hierarchy",
                 "3f6b9fc86da8ecb705fed1e2b708e3e265747b1e19b7dfa5e9ce5f207b9040cd"),
    "planning": ("W04", "two-projects", "private-planning",
                 "3f7d8edd19817e17d182b6d9c4d9aecb370508abcb05d6ee138c3f4a509ca76e"),
    "pipelines": ("W07", "before-runner", "private-ci",
                  "fc3ffffe31f534d0d89d7d33e8ba516f90114edab7bbd2439ddc85178f2f58d4"),
    "runner": ("W07R", "inert-protocol", "private-two-jobs",
               "bb57364b51c61190c68283a9a53e29019e33e0dde5a5d385d4363a7e709b86f7"),
    "effects": ("W10", "loopback-receiver", "private-hooks",
                "0292d9e5a07ad8caf439aeea0717360b7fb98828cc7796c57dfc1e661bba2ea5"),
}
SUPPLEMENTAL = {
    "runner": {"GET /projects/:id/pipelines/:pipeline_id"},
    "pipelines": {"GET /projects/:id/pipelines/:pipeline_id/jobs"},
    "effects": {"POST /projects/:id/issues", "GET /projects/:id/issues/:issue_iid"},
}


def runner_actor(role, route):
    """The HTTP transport skips the user PAT on both Runner and job requests."""
    if route in {"POST /jobs/request", "POST /runners/verify"}:
        actor = "runner-token"
    elif route in {"GET /jobs/:id/artifacts", "POST /jobs/:id/artifacts",
                   "PATCH /jobs/:id/trace", "PUT /jobs/:id"}:
        actor = "job-token"
    else:
        ledger.require(role in ("owner", "reporter", "outsider"), "unknown runner actor")
        return role
    ledger.require(role == "anonymous", "conflicting runner actor")
    return actor


# Only reviewed, complete W02 request sequences can identify a fixture variant.
# The same synthetic account can gain and lose effective roles within one run.
W02_PLANS = {
    "061010c3e8d51e08a35d4ec05bc8564d50401f77551cd7078fc02342e021773a":
        ("w02-membership", "private-role-transitions"),
    "1651f19c82087ea5ebe0487ac4006fae3f47c88d92f1d2e5d5743322a5ab5318":
        ("w02-access-requests", "private-membership-public-requests"),
    "3957e94d2bf33491dc9b7140e4f2741690ef63f618c0cd27678ae6be28f0503e":
        ("w02-requests-shares", "membership-public-requests-private-sharing"),
}


def direct(module, data, calls):
    """Match the whole ordered driver plan before deriving single-HTTP case IDs."""
    domain, config, state, expected = DIRECT[module]
    plan = [[row["selector"], row["role"], row["route"], row.get("expected_status")]
            for row in data["steps"] if row["route"] is not None]
    fingerprint = ledger.digest(ledger.encode(plan))
    extended = module == "projects" and fingerprint in W02_PLANS
    if extended:
        config, state = W02_PLANS[fingerprint]
    else:
        ledger.require(fingerprint == expected, "changed direct plan")
    ledger.require(len(calls) == len(plan), "incomplete direct index")
    profile, indexed = [], []
    for (selector, role, route, _), (line, row) in zip(plan, calls, strict=True):
        ledger.require((row["selector"], row["id"], row["step"]) == (selector, route, "http"),
                       "changed direct binding")
        if route in SUPPLEMENTAL.get(module, ()):
            continue
        if module == "projects" and selector in ("null.put", "null.readback"):
            # CE null semantics remain unconfirmed. The report's review flag is outside the plan pin.
            continue
        if extended and role in ("maintainer", "outsider"):
            role = "fixture-" + role
        if module == "runner":
            role = runner_actor(role, route)
        if module == "pipelines" and selector.startswith("fire."):
            # No PAT, but the client sends the trigger token as a form field.
            role = "trigger-token"
        kind = "write"
        if route.startswith("GET ") or route in ("POST /projects/:id/ci/lint", "POST /runners/verify"):
            readback = (selector.startswith("restart.")
                        or (module == "projects" and selector.endswith(".readback"))
                        or (module == "runner" and selector in ("recovered", "recovered-prefix")))
            kind = "readback" if readback else "read"
        name = f"{domain.lower()}.{selector}"
        profile.append(dict(case_id=name, domain=domain, config=config, data_state=state,
                            client="rest-v4", role=role, driver="contract", legs=list(ledger.LEGS),
                            steps=[dict(id="http", kind=kind)]))
        indexed.append((line, dict(row, selector=name)))
    return profile, indexed


def complete(profile, calls):
    """Require each recorded step once on exactly one method/path in this adapter."""
    by_case = defaultdict(dict)
    for line, row in calls:
        entry = by_case[row["selector"]]
        step = row["step"]
        ledger.require(step not in entry, "duplicate step")
        entry[step] = (line, row)
    planned = {spec["case_id"] for spec in profile}
    ledger.require(len(profile) == len(planned) and planned == by_case.keys(), "changed cases")
    for spec in profile:
        entry = by_case[spec["case_id"]]
        steps = {step["id"] for step in spec["steps"]}
        ledger.require(steps and len(steps) == len(spec["steps"]) and entry.keys() == steps,
                       "changed step plan")
        routes = {row["id"] for _, row in entry.values()}
        ledger.require(len(routes) == 1 and spec["legs"] == list(ledger.LEGS), "invalid case binding")
        if all(r["state"] == "called" and r["current"] is True for _, r in entry.values()):
            yield next(iter(routes)), spec, sorted(line for line, _ in entry.values())


def propose(row, cases):
    if row["scenario_ids"] or row["fixture"] or any(row[k] for k in ("clients", "roles", "data_states")):
        return None, "already_reviewed"
    specs = [case for case, _ in cases]
    if {s["domain"] for s in specs} != {row["domain"]}:
        return None, "owner_review"
    if len({s["config"] for s in specs}) != 1:
        return None, "multiple_fixtures"
    # F06 checks the Cartesian product. Do not invent a role/state pairing.
    axes = [sorted({s[key] for s in specs}) for key in ("role", "client", "data_state")]
    actual = {(s["role"], s["client"], s["data_state"]) for s in specs}
    if set(product(*axes)) != actual:
        return None, "missing_combination"
    names = sorted(s["case_id"] for s in specs)
    patch = dict(scenario_ids=names, fixture=specs[0]["config"], clients=axes[1],
                 roles=axes[0], data_states=axes[2])
    if not all(patch.values()):
        return None, "incomplete_fixture"
    inventory.review(dict(row), patch, {})
    return dict(kind="rest", id=row["id"], **patch), None


# The legacy application report records ordered selectors but omits the actor.
# These positions follow exercise(), overview() and denied() in admin_local.py.
ADMIN_REV = "7218955fcd9bfd8d7ecafff7d7fd8ae36e3f8152"
# The series driver uses the same ordered settings plan and actor positions.
ADMIN_SERIES_REV = "ac6117f3feb02a58993e3ebe28d1a1affeaa5aac"
ADMIN_PLAN = "9a60566bb984704f3d53b86b8a646326fda3fa92f82ac04663b20dc1b6f656e5"
INSTANCE = {"GET /application/settings", "PUT /application/settings",
            "GET /application/statistics", "GET /version", "GET /metadata"}
ACCOUNT = {"PUT /users/:id", "POST /users/:id/block", "POST /users/:id/unblock"}


def admin_profile(data, calls):
    plan = [[row["selector"], row["route"]] for row in data["steps"] if row["route"]]
    ledger.require(data["driver_sha"] in (ADMIN_REV, ADMIN_SERIES_REV)
                   and ledger.digest(ledger.encode(plan)) == ADMIN_PLAN,
                   "unreviewed settings driver")
    profile, indexed = [], []
    for (selector, route), (line, row) in zip(plan, calls, strict=True):
        ledger.require((row["selector"], row["id"], row["step"]) == (selector, route, "http"),
                       "changed settings binding")
        if route not in INSTANCE | ACCOUNT:
            continue
        position = int(selector.rsplit(".", 1)[1])
        if position in (1, 49):
            role = "operator-before-grant"
        elif position in (48, 79):
            role = "operator-after-revocation"
        elif position in (4, 5, 7, 8, 11, 52, 53, 55, 56, 59):
            role = "member"
        else:
            role = "instance-admin"
        domain = "W11" if route in INSTANCE else "W01"
        name = f"w11.{selector}"
        kind = "read" if route.startswith("GET ") else "write"
        if kind == "read" and selector.startswith("restart."):
            kind = "readback"
        profile.append(dict(case_id=name, domain=domain, config="instance-grants",
                            data_state="operator-lifecycle", client="rest-v4", role=role,
                            driver="contract", legs=list(ledger.LEGS), steps=[dict(id="http", kind=kind)]))
        indexed.append((line, dict(row, selector=name)))
    return profile, indexed


def wiki_profile(data, calls):
    ledger.require(data["implementation_sha256"] in adapters.WIKI_DRIVERS, "unknown wiki client")
    roles = {"anonymous_get": "anonymous", "private_outsider_get": "outsider", "reporter_post": "reporter"}
    phases = ("initial", "revised", "restart")
    expected = {(key, phase) for key in roles for phase in phases}
    profile, indexed = [], []
    for line, row in calls:
        key, phase = row["selector"], row["step"]
        ledger.require((key, phase) in expected and key in adapters.WIKI.get(row["id"], ()),
                       "changed wiki observation")
        expected.remove((key, phase))
        name = f"w06.{key}.{phase}"
        kind = "write" if key == "reporter_post" else "readback" if phase == "restart" else "read"
        profile.append(dict(case_id=name, domain="W06", config="private-wiki",
                            data_state="wiki-revision", client="rest-v4", role=roles[key],
                            driver="contract", legs=list(ledger.LEGS), steps=[dict(id=phase, kind=kind)]))
        indexed.append((line, dict(row, selector=name)))
    ledger.require(not expected, "incomplete wiki phases")
    return profile, indexed


def collect(summary, raw, snapshot, source, binary, include_direct=False, include_runner=False,
            include_legacy=False):
    ledger.require((source, binary) == (summary["current_source_sha"], summary["current_binary_sha256"]),
                   "different index build")
    indexed = defaultdict(list)
    for line, data in enumerate(raw.splitlines(), 1):
        row = ledger.decode(data)
        indexed[row["name"]].append((line, row))
    cases, seen = defaultdict(list), set()
    for item in summary["reports"]:
        module = item["module"]
        enabled = include_runner if module == "runner" else include_direct and module in DIRECT
        legacy = include_legacy and module in ("admin", "wiki")
        if item["current"] is not True or not (module in TYPED or enabled or legacy):
            continue
        ledger.require(item["source_sha_declared"] == source and item["binary_sha256"] == binary,
                       "different profile build")
        data = ledger.decode(ledger.read_file(snapshot, item["name"]))
        calls = indexed[item["name"]]
        if legacy:
            profile, calls = (admin_profile if module == "admin" else wiki_profile)(data, calls)
        elif module in DIRECT:
            ledger.require(item["plan_sha256"] == summary["scope_sha256"], "different direct scope")
            profile, calls = direct(module, data, calls)
        else:
            profile = users.profile() if module == "users" else data["profile"]
        for key, spec, lines in complete(profile, calls):
            name = spec["case_id"]
            ledger.require(name not in seen, "case belongs to more than one profile")
            seen.add(name)
            cases[key].append((spec, dict(case_id=name, lines=lines, report=item["name"],
                                          report_sha256=item["sha256"], driver_sha=item["driver_sha"])))
    return cases


def render(args, lock, grouped, active):
    drafts, bindings, profile, reasons = [], [], [], Counter()
    for row in inventory.previous(args.scope):
        if row["kind"] != "rest":
            continue
        route = row["id"]
        cases = grouped.pop(route, [])
        if not cases:
            reasons["untyped_or_partial" if ("rest", route) in active else "no_current_calls"] += 1
            continue
        ledger.require(("rest", route) in active, "missing live evidence")
        proposed, reason = propose(row, cases)
        if reason:
            reasons[reason] += 1
            continue
        drafts.append(proposed)
        profile.extend(case for case, _ in cases)
        bindings.append(dict(kind="rest", id=route, domain=row["domain"],
                             source=row["ce_source"], observations=[proof for _, proof in cases]))
    ledger.require(not grouped and drafts and len(drafts) + sum(reasons.values()) == lock["counts"]["rest"],
                   "empty or partial inventory")
    list(ledger.plan_steps(profile))
    files = {"proposals.jsonl": b"".join(ledger.encode(r) for r in drafts),
             "sources.jsonl": b"".join(ledger.encode(r) for r in bindings),
             "profile.json": ledger.encode(profile)}
    summary = dict(ce=ledger.CE, gitcrab=args.source_sha, binary_sha256=args.binary_sha256,
                   scope_receipt=args.scope_receipt, selector_receipt=args.selector_receipt,
                   plan_sha256=lock["plan_sha256"], by_domain=dict(Counter(r["domain"] for r in bindings)),
                   proposed_routes=len(drafts), cases=len(profile), pending=dict(reasons),
                   outputs={name: ledger.digest(value) for name, value in files.items()},
                   approved=False, behavioral_passes=0, paired=False, blocked_legs=list(ledger.LEGS))
    files["summary.json"] = ledger.encode(summary)
    return files


def supplement(report, receipt, grouped, active):
    """Use only the three reviewed core routes which have no focused observations."""
    ledger.require(report["current"] is True, "historical contributor build")
    names = {"remove", "related_issues", "related_mrs", "unrelated_mrs"}
    routes = {journey_scope.ROUTES[key][1] for key in names}
    eligible = routes & set(report["comparison"]["journey_only"])
    ledger.require(all(key not in grouped and ("rest", key) not in active for key in eligible),
                   "overlapping contributor route")
    added = set()
    for line, row in enumerate(report["observations"], 1):
        route = row["id"]
        if route not in eligible or row["client"] != "core":
            continue
        phase, operation, _ = row["selector"].split(".")
        ledger.require(operation in names and (row["domain"], route) == journey_scope.ROUTES[operation]
                       and row["role"] == "owner" and row["response"] == "success",
                       "unreviewed contributor step")
        name = "r00." + row["selector"]
        kind = "write" if operation == "remove" else "read" if phase == "initial" else "readback"
        spec = dict(case_id=name, domain=row["domain"], config="private-contributor",
                    data_state="linked-issues", client="rest-v4", role=row["role"],
                    driver="contract", legs=list(ledger.LEGS), steps=[dict(id="http", kind=kind)])
        proof = dict(case_id=name, report="contributor", report_sha256=receipt,
                     driver_sha=report["driver_sha"], selector=row["selector"], observation=line)
        grouped.setdefault(route, []).append((spec, proof))
        added.add(route)
    ledger.require(added == eligible, "missing contributor step")
    active.update(("rest", route) for route in added)


def run(args):
    ledger.require(not any(args.out.resolve().is_relative_to(root.resolve()) for root in
                           (args.scope, args.selectors, args.evidence, ledger.ROOT)), "unsafe destination")
    lock = audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    with tempfile.TemporaryDirectory() as name:
        temp = Path(name)
        summary, clients, raw = audit.reproduce(args, temp, lock)
        index = audit.selectors(summary, clients, raw, args.source_sha, args.binary_sha256)
        grouped = collect(summary, raw, temp / "snapshot", args.source_sha, args.binary_sha256,
                          args.include_direct, args.include_runner, args.include_legacy)
        active = set(index["live"])
        if args.journey is not None or args.journey_receipt is not None:
            ledger.require(args.journey is not None and args.journey_receipt is not None,
                           "missing contributor input")
            data = audit.pinned(args.journey.parent, args.journey.name, args.journey_receipt)
            routes, checked = journey_scope.index.catalog(args.scope)
            ledger.require(ledger.encode(lock) == ledger.encode(checked), "scope changed")
            baseline = {key for kind, key in active if kind == "rest"}
            report = journey_scope.summarize(data, routes, lock, args.source_sha, args.binary_sha256, baseline)
            journey_scope.verify_driver(report["driver_sha"], "browser" in data)
            supplement(report, args.journey_receipt, grouped, active)
        files = render(args, lock, grouped, active)
    if args.mode == "write":
        args.out.mkdir(mode=0o700)
        for key, content in files.items():
            with (args.out / key).open("xb") as stream:
                stream.write(content)
    publication.check(args.out, files)
    return ledger.decode(files["summary.json"])


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("scope", "selectors", "evidence", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("scope-receipt", "selector-receipt", "source-sha", "binary-sha256"):
        cli.add_argument("--" + name, required=True)
    cli.add_argument("--include-direct", action="store_true")
    cli.add_argument("--include-runner", action="store_true")
    cli.add_argument("--include-legacy", action="store_true")
    cli.add_argument("--journey", type=Path)
    cli.add_argument("--journey-receipt")
    args = cli.parse_args(argv)
    try:
        summary = run(args)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError):
        cli.error("could not reproduce the proposed bindings")
    print("Proposed REST routes", summary["proposed_routes"], "cases", summary["cases"],
          "behavioral votes 0")


if __name__ == "__main__":
    os.umask(0o077)
    main()
