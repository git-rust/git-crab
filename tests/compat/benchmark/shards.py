"""Deterministic case scheduling and complete F02 shard collection for one frozen run."""
from graphlib import TopologicalSorter
from pathlib import PurePosixPath

import ingest
import ledger

SHARED = ("migrations/", "tests/compat/benchmark/", "tests/compat/db_swap/",
          "tests/fixtures/", "tools/ce/", "tools/e8/", "scripts/", ".github/")
GLOBAL = {".gitattributes", ".gitmodules", "Cargo.lock", "Cargo.toml", "build.rs", "tests/scenarios.tsv", "tools/ce"}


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
                case = cases[key]
                wave.append(dict(case_id=key, driver=case["driver"], attempts=binding["attempts"],
                                 legs=list(case["legs"]), steps=[step["id"] for step in case["steps"]],
                                 timeout_s=binding["timeout_s"], dedicated=case["driver"] == "capacity"))
            jobs.append(wave)
    full = active == cases.keys()
    return dict(version=2, run_id=run["run_id"], run_sha256=digest(run), bindings_sha256=digest(bindings),
                parallel=parallel, full=full, waves=jobs, omitted=sorted(cases.keys() - active),
                historical_accepted=False,
                deadline_s=sum(max(x["timeout_s"] for x in wave) for wave in jobs))


def envelope(plan, key, batch):
    """The producer supplies an ingest.shard for every case including both sides and all attempts."""
    return dict(schedule_sha256=digest(plan), case_id=key, batch=batch)


def delivery(plan, job, batch):
    """Check all declared slots without allocating a Cartesian product for a large trial budget."""
    key = job["case_id"]
    ledger.fields(batch, ("version", "driver", "run_sha256", "records"))
    ledger.require(type(batch["version"]) is int and batch["version"] == 1
                   and batch["run_sha256"] == plan["run_sha256"] and batch["driver"] == job["driver"],
                   f"different build, environment or driver for {key}")
    legs, steps = set(job["legs"]), set(job["steps"])
    expected = len(legs) * len(steps) * len(ledger.SIDES) * job["attempts"]
    records = batch["records"]
    ledger.require(isinstance(records, list) and len(records) == expected, f"incomplete shard for {key}")
    seen = set()
    for record in records:
        ledger.fields(record, ("event", "observation"))
        event = record["event"]
        ledger.fields(event, ledger.COLUMNS[:-1])
        ledger.require(isinstance(record["observation"], dict) and record["observation"],
                       f"missing evidence for {key}")
        attempt = event["attempt"]
        ledger.require(event["run_id"] == plan["run_id"] and event["case_id"] == key
                       and type(attempt) is int and 1 <= attempt <= job["attempts"]
                       and event["state"] in ledger.OUTCOMES and event["side"] in ledger.SIDES
                       and isinstance(event["leg"], str) and event["leg"] in legs
                       and isinstance(event["step"], str) and event["step"] in steps,
                       f"misplaced record for {key}")
        slot = event["leg"], attempt, event["side"], event["step"]
        ledger.require(slot not in seen, f"duplicate observation for {key}")
        seen.add(slot)


def reconcile(plan, incoming, *, trusted_plan):
    """Diagnose missing cases without manufacturing observations."""
    ledger.require(digest(plan) == trusted_plan, "plan changed")
    ledger.require(type(plan["version"]) is int and plan["version"] == 2, "obsolete shard plan")
    jobs = {job["case_id"]: job for wave in plan["waves"] for job in wave}
    found = {}
    for item in incoming:
        ledger.fields(item, ("schedule_sha256", "case_id", "batch"))
        key, batch = item["case_id"], item["batch"]
        ledger.require(item["schedule_sha256"] == trusted_plan and key in jobs and key not in found,
                       "duplicate, stale or unexpected shard")
        delivery(plan, jobs[key], batch)
        found[key] = batch
    return sorted(jobs.keys() - found.keys()), [found[k] for k in sorted(found)]


def finalize(output, run, scope, profile, bindings, incoming, *, parallel, trusted_plan):
    """Rebuild the complete schedule independently. Only full collection can produce an F02 receipt."""
    plan = schedule(run, scope, profile, bindings, parallel=parallel)
    missing, batches = reconcile(plan, incoming, trusted_plan=trusted_plan)
    ledger.require(not missing, "missing shards")
    return ledger.seal(output, run, scope, profile, ingest.collect(run, profile, batches))
