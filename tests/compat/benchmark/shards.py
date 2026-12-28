"""Deterministic case scheduling and complete F02 shard collection for one frozen run."""
from graphlib import TopologicalSorter
from pathlib import PurePosixPath

import ingest
import ledger

SHARED = ("migrations/", "tests/compat/benchmark/", "tests/compat/db_swap/",
          "tests/fixtures/", "tools/ce/", "tools/e8/", "scripts/", ".github/")
GLOBAL = {"Cargo.lock", "Cargo.toml", "build.rs", "tests/scenarios.tsv", "tools/ce"}


def digest(data):
    return ledger.digest(ledger.encode(data))


def path(name):
    ledger.require(isinstance(name, str) and name and not name.startswith("/")
                   and str(PurePosixPath(name)) == name and ".." not in name.split("/")
                   and "\\" not in name and "\0" not in name and name != ".", "invalid repository path")
    return name


def graph(cases, bindings):
    ledger.fields(bindings, cases)
    dependencies = {}
    for key, spec in bindings.items():
        ledger.fields(spec, ("needs", "inputs", "issues", "attempts", "timeout_s"))
        for label in ("needs", "inputs", "issues"):
            items = spec[label]
            ledger.require(isinstance(items, list) and len(items) == len(set(items)), "duplicate binding")
        ledger.require(spec["inputs"] and all(path(x) for x in spec["inputs"]), "unbound inputs")
        ledger.require(spec["issues"] and all(type(i) is int and i > 0 for i in spec["issues"]), "unbound issue")
        ledger.require(type(spec["attempts"]) is int and spec["attempts"] > 0
                       and type(spec["timeout_s"]) is int and spec["timeout_s"] > 0, "invalid trial budget")
        dependencies[key] = set(spec["needs"])
        ledger.require(dependencies[key] <= cases.keys(), "orphan prerequisite")
    return dependencies


def layers(edges):
    sorter = TopologicalSorter(edges)
    sorter.prepare()
    while sorter.is_active():
        batch = sorted(sorter.get_ready())
        yield batch
        sorter.done(*batch)


def select(edges, bindings, selectors, issues, changed):
    selected = set(selectors)
    ledger.require(selected <= edges.keys(), "unknown selector")
    for number in issues:
        linked = {k for k, b in bindings.items() if number in b["issues"]}
        ledger.require(type(number) is int and linked, "unknown issue")
        selected.update(linked)
    full = False
    for name in changed:
        name = path(name)
        if full:
            continue
        affected = {k for k, b in bindings.items() if name in b["inputs"]}
        if not affected or name.startswith(SHARED) or name in GLOBAL:
            full = True
        selected.update(affected)
    if full or not selected:
        return set(edges)
    # First invalidate all dependent consumers. Then add setup cases without
    # pulling in unrelated consumers just because they share a prerequisite.
    order = [k for batch in layers(edges) for k in batch]
    for key in order:
        if edges[key] & selected:
            selected.add(key)
    for key in reversed(order):
        if key in selected:
            selected.update(edges[key])
    return selected


def schedule(run, scope, profile, bindings, *, parallel=3, selectors=(), issues=(), changed=()):
    ledger.validate_run(run, scope, profile)
    list(ledger.plan_steps(profile))
    ledger.require(type(parallel) is int and 1 <= parallel <= 64, "invalid concurrency")
    cases = {item["case_id"]: item for item in profile}
    edges = graph(cases, bindings)
    active = select(edges, bindings, selectors, issues, changed)
    jobs = []
    for batch in layers(edges):
        ready = [key for key in batch if key in active]
        normal = [k for k in ready if cases[k]["driver"] != "capacity"]
        groups = [normal[i:i + parallel] for i in range(0, len(normal), parallel)]
        groups.extend([[k] for k in ready if cases[k]["driver"] == "capacity"])
        for group in groups:
            wave = []
            for key in group:
                binding = bindings[key]
                wave.append(dict(case_id=key, driver=cases[key]["driver"], attempts=binding["attempts"],
                                 timeout_s=binding["timeout_s"], dedicated=cases[key]["driver"] == "capacity"))
            jobs.append(wave)
    full = active == cases.keys()
    return dict(version=1, run_sha256=digest(run), bindings_sha256=digest(bindings),
                parallel=parallel, full=full, waves=jobs, omitted=sorted(cases.keys() - active),
                historical_accepted=False,
                deadline_s=sum(max(x["timeout_s"] for x in wave) for wave in jobs))


def envelope(plan, key, batch):
    """The producer supplies an ingest.shard for every case including both sides and all attempts."""
    return dict(schedule_sha256=digest(plan), case_id=key, batch=batch)


def reconcile(plan, incoming, *, trusted_plan):
    """Diagnose missing cases without manufacturing observations."""
    ledger.require(digest(plan) == trusted_plan, "plan changed")
    jobs = {job["case_id"]: job for wave in plan["waves"] for job in wave}
    found = {}
    for item in incoming:
        ledger.fields(item, ("schedule_sha256", "case_id", "batch"))
        key, batch = item["case_id"], item["batch"]
        ledger.require(item["schedule_sha256"] == trusted_plan and key in jobs and key not in found,
                       "duplicate, stale or unexpected shard")
        ledger.require(batch["run_sha256"] == plan["run_sha256"] and batch["driver"] == jobs[key]["driver"],
                       "different build, environment or driver")
        attempts = {}
        for row in batch["records"]:
            event = row["event"]
            ledger.require(event["case_id"] == key and type(event["attempt"]) is int, "misplaced record")
            attempts.setdefault(event["leg"], set()).add(event["attempt"])
        limit = jobs[key]["attempts"]
        ledger.require(attempts and all(len(a) == limit and min(a) == 1 and max(a) == limit
                                        for a in attempts.values()), "trial schedule incomplete")
        found[key] = batch
    return sorted(jobs.keys() - found.keys()), [found[k] for k in sorted(found)]


def finalize(output, run, scope, profile, bindings, incoming, *, parallel, trusted_plan):
    """Rebuild the complete schedule independently. Only full collection can produce an F02 receipt."""
    plan = schedule(run, scope, profile, bindings, parallel=parallel)
    missing, batches = reconcile(plan, incoming, trusted_plan=trusted_plan)
    ledger.require(not missing, "missing shards")
    return ledger.seal(output, run, scope, profile, ingest.collect(run, profile, batches))
