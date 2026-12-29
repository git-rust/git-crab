"""Recompute E8 and assess a single measured workload plus bound recovery observations."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile


PROFILE_BYTES = Path(__file__).with_name("capacity-v1.json").read_bytes()
PROFILE = json.loads(PROFILE_BYTES)
PROFILE_SHA = hashlib.sha256(PROFILE_BYTES).hexdigest()
CE = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
IMAGE = "sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831"
SIDES = ("ce", "forge")
WINDOWS = ("idle", "load")
DIRECTIONS = ("ce_to_forge", "forge_to_ce")
COUNTERS = ("cpu_ms", "mean_pss_bytes", "peak_pss_bytes", "disk_read_bytes", "disk_write_bytes",
            "tcp_rx_bytes", "tcp_tx_bytes")
# E7 host roots, the two namespace observers, and the mandatory Omnibus services.
COMMON = {"runner", "proxy", "registry", "tcp"}
SERVICES = {"ce": COMMON | {"omnibus", "ssh-forward", "ce-nginx", "ce-sshd", "ce-postgresql",
                             "ce-gitaly", "ce-puma", "ce-sidekiq"},
            "forge": COMMON | {"forge", "postgres"}}
CGROUP = ("oom", "oom_kill", "cpu_throttled", "memory_high", "io_full_us", "lost_samples")
DATABASE = ("max_connections", "peak_active", "blocked_samples", "temp_bytes", "deadlocks", "samples", "lost_samples")


def template():
    return {
        "profile_sha256": PROFILE_SHA, "input_sha256": None,
        "candidate": dict.fromkeys(("run_id", "revision", "binary_sha256")),
        "host": dict.fromkeys(("cpu_model", "ram_bytes", "storage", "network")),
        "target_ms": None, "initial_copy_ms": None, "rollback_ms": None,
        "acknowledgments": {key: dict.fromkeys(("accepted", "recovered", "rolled_back")) for key in DIRECTIONS},
        "rounds": {key: {window: {
            "limits": {side: dict.fromkeys(("cpu_max", "memory_max", "cpus", "shared")) for side in SIDES},
            "elapsed_ms": None, "samples": None, "cgroup": dict.fromkeys(CGROUP), "first_ms": None,
            "database_includes_observer": False,
            "database": {side: dict.fromkeys(DATABASE) for side in SIDES},
        } for window in WINDOWS} for key in "AB"},
    }


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def valid_cpuset(value, required=()):
    # Linux prints cpuset.cpus.effective as maximal, ascending runs of set bits.
    if not isinstance(value, str):
        return False
    minimum = 0
    missing = set(required)
    for part in value.split(","):
        span = re.fullmatch(r"(0|[1-9][0-9]*)(?:-([1-9][0-9]*))?", part)
        if not span:
            return False
        first = int(span[1])
        last = int(span[2]) if span[2] else first
        if first < minimum or (span[2] and last <= first):
            return False
        minimum = last + 2
        missing = {cpu for cpu in missing if not first <= cpu <= last}
    return not missing


def browser_clients(env):
    """Accept only the scheduling choices recorded by the E8 driver."""
    error = "invalid browser scheduling"
    require(isinstance(env["profile"], dict), error)
    ui = env["profile"].get("ui_clients")
    require(isinstance(ui, dict) and type(ui.get("nice_adjustment")) is int, error)
    if ui == {"affinity": "inherited", "nice_adjustment": 0}:
        return ui
    cpus = ui.get("cpus")
    require(ui == {"affinity": "per_client", "cpus": cpus, "nice_adjustment": 10}
            and isinstance(cpus, list) and len(cpus) == 2 and all(type(cpu) is int for cpu in cpus)
            and cpus[0] != cpus[1] and valid_cpuset(env["limits"]["cpus"], cpus), error)
    return ui


def number(value, *, minimum=0, integer=False):
    require(type(value) in ((int,) if integer else (int, float))
            and math.isfinite(value) and value >= minimum, "missing or invalid counter")
    return value


def counts(stage):
    rule = PROFILE["environment"]["warmups" if stage == "warm" else "repetitions"]
    return {op: rule.get(group, rule["other"]) for group, ops in PROFILE["operations"].items() for op in ops}


def digest(value, length=64):
    require(isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{length}}}", value), "invalid digest")
    return value


def windows_digest(source_sha, rounds):
    """Keep the collected windows together with the exact input they describe."""
    data = json.dumps([source_sha, rounds], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def text(value):
    require(isinstance(value, str) and value.strip() and len(value) < 1024, "missing lab metadata")


def check_identity(report, record, source_sha, *, direct=False):
    env = report["environment"]
    candidate = record["candidate"]
    require(record["profile_sha256"] == PROFILE_SHA and record["input_sha256"] == digest(source_sha),
            "different input or profile")
    require(report["error"] == "" and type(report["passed"]) is bool
            and re.fullmatch("[a-z0-9]{1,48}", report["run_id"])
            and candidate == {"run_id": report["run_id"], "revision": digest(env["forge"]["revision"], 40),
                              "binary_sha256": digest(env["forge"]["sha256"])}
            and env["forge"]["require_ce_assets"] is True, "candidate or driver mismatch")
    require(env["ce"]["revision"] == CE and env["ce"]["image"] == IMAGE and env["ce"]["version"] == "19.6.2"
            and report["transfer_modes"] == dict.fromkeys(DIRECTIONS, "direct" if direct else "converted"),
            "unverified transfer or CE")
    driver = digest(env["driver_revision"], 40)
    require(report["exchange"]["resume"]["driver_revision"] == driver, "capacity driver changed after round A")
    clients = env["clients"]
    require(isinstance(clients["curl"], str) and re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+[a-zA-Z0-9.+_-]*", clients["curl"])
            and isinstance(clients["ssh"], str) and re.fullmatch(r"OpenSSH_[0-9]+[.][0-9]+(?:p[0-9]+)?", clients["ssh"]),
            "invalid transport client versions")
    require(clients["runner"] == "19.6.0" and clients["registry"] == "v4.43.0-gitlab"
            and clients["qa"]["revision"] == CE and clients["qa"]["mode"] == "upstream_qa"
            and clients["qa"]["seed"] == 20261, "client mismatch")
    for field in ("git", "lfs", "node", "chromium", "playwright"):
        text(clients[field])
    for field in ("ruby", "bundler", "chromedriver"):
        text(clients["qa"][field])
    # Python equality treats true, 1 and 1.0 alike, including in the API concurrency list.
    expected = PROFILE["environment"]
    profile = {key: env["profile"][key] for key in expected}
    require(json.dumps(profile, sort_keys=True) == json.dumps(expected, sort_keys=True), "different workload")
    for key in ("cpu_model", "storage", "network"):
        text(record["host"][key])
    number(record["host"]["ram_bytes"], minimum=1, integer=True)
    limits = env["limits"]
    require(set(limits) == {"cpu_max", "memory_max", "cpus", "shared"}
            and limits["shared"] is True and re.fullmatch(r"(?:[1-9]\d*|max) [1-9]\d*", limits["cpu_max"])
            and re.fullmatch(r"[1-9]\d*|max", limits["memory_max"])
            and valid_cpuset(limits["cpus"]), "invalid cgroup budget")
    return limits


def micros(value):
    # ci.sh and registry.sh both report milliseconds to whole microseconds.
    us = round(number(value) * 1000)
    require(us / 1000 == value, "invalid timing precision")
    return us


def queue_series(raw, metrics, expected):
    require(isinstance(raw, list) and all(isinstance(row, dict) for row in raw), "invalid client data")
    totals, active = [], 0
    for row in raw:
        if row.get("op") != "ci.pipeline":
            continue
        require(number(row.get("bytes"), integer=True) == PROFILE["fixture"]["ci_payload_bytes"],
                "wrong CI payload size")
        elapsed = micros(row.get("ms"))
        require(row.get("ok") is True and row.get("timeout", False) is False
                and elapsed > 0 and micros(row.get("submit_ms")) <= elapsed, "invalid CI sample")
        total = micros(row.get("producer_queue_ms")) + micros(row.get("consumer_queue_ms"))
        require(total == micros(row.get("queue_ms")), "inconsistent CI queue")
        require(total <= elapsed, "CI queue exceeds pipeline duration")
        totals.append(total)
        active += elapsed
    require(len(totals) == expected, "incomplete CI series")
    require(active == round(number(metrics["active_ms"]) * 1000), "inconsistent CI duration")
    totals.sort()
    for p in (50, 95, 99):
        rank = (p * expected + 99) // 100
        require(micros(metrics["queue_ms"][f"p{p}_ms"]) == totals[rank - 1], "inconsistent CI queue percentile")


def check_queues(source, report):
    for label in "AB":
        for stage in ("warm", "load"):
            expected = counts(stage)["ci.pipeline"]
            for side in SIDES:
                queue_series(source["rounds"][label]["raw"][side][stage],
                             report["rounds"][label][stage][side]["ci.pipeline"], expected)


def check_registry_traffic(services, prefix, image_bytes):
    # edge.cjs forwards each /v2/ upload and download to Registry. Generic packages
    # also cross the outer proxy, but go to the application behind it.
    for key, op in (("tcp_rx_bytes", "registry.generic.publish"), ("tcp_tx_bytes", "registry.generic.download")):
        packages = counts("load")[op] * PROFILE["fixture"]["generic_package_bytes"]
        require(number(services["registry"][key], integer=True) >= image_bytes,
                f"{prefix} registry {key} below OCI traffic")
        require(number(services["proxy"][key], integer=True) >= packages + image_bytes,
                f"{prefix} proxy {key} below combined package and OCI traffic")


def registry_interval_us(timings, end):
    # Both clients read the same host clock. Each barrier releases only
    # after both clients have recorded the preceding operation.
    start = min(rows[0][0] for rows in timings)
    for pair in zip(*timings, strict=True):
        require(all(begin >= end and elapsed > 0 for begin, elapsed in pair),
                "invalid or overlapping registry samples")
        end = max(begin + elapsed for begin, elapsed in pair)
    return start, end


def check_registry(source):
    size = PROFILE["fixture"]["generic_package_bytes"]
    generic = ("registry.generic.publish", "registry.generic.download")
    ops = ("registry.oci.push", "registry.oci.pull")
    sequence = [*generic, *ops]
    registry_ms = {}
    # The four series run sequentially on the same host.
    end = 0
    for label in "AB":
        for stage in ("warm", "load"):
            expected = counts(stage)
            images, timings = {}, []
            for side in SIDES:
                rows = source["rounds"][label]["raw"][side][stage]
                for op in generic:
                    sizes = [row.get("bytes") for row in rows if row.get("op") == op]
                    require(len(sizes) == expected[op] and all(type(n) is int and n == size for n in sizes),
                            f"{label}.{stage}.{side}.{op} wrong generic package payload")
                # registry.sh pushes and pulls the same config, compressed layer and manifest.
                # Their combined size can change from one tag to the next.
                oci = [row for row in rows if row.get("op") in ops]
                require([row["op"] for row in oci] == list(ops) * expected[ops[0]],
                        f"{label}.{stage}.{side} incomplete OCI push/pull pairs")
                sizes = [row.get("bytes") for row in oci]
                require(all(type(n) is int and n > 0 for n in sizes) and sizes[::2] == sizes[1::2],
                        f"{label}.{stage}.{side} inconsistent OCI push/pull bytes")
                images[side] = sizes[::2]
                steps = [row for row in rows if row.get("op") in sequence]
                require([row["op"] for row in steps] == sequence * expected[ops[0]],
                        f"{label}.{stage}.{side} registry operations out of order")
                timings.append([(number(row.get("start_us"), minimum=1, integer=True), micros(row.get("ms")))
                                for row in steps])
            require(images["ce"] == images["forge"], f"{label}.{stage} different OCI image sizes")
            start, end = registry_interval_us(timings, end)
            if stage == "load":
                for side in SIDES:
                    services = source["rounds"][label]["resources"]["load"][side]["services"]
                    check_registry_traffic(services, f"{label}.load.{side}", sum(images[side]))
                registry_ms[label] = (end - start) / 1000
    return registry_ms


def operations(data, label, misses):
    for stage in ("warm", "load"):
        expected = counts(stage)
        for side in SIDES:
            stats = data[stage][side]
            require(set(stats) == set(expected), "missing or unknown operation")
            for key, n in expected.items():
                row = stats[key]
                require(row.get("valid", True) is True and number(row["n"], integer=True) == n and number(row["errors"], integer=True) == 0
                        and number(row["timeouts"], integer=True) == 0, f"{label}.{stage}.{key} incomplete")
                require(0 < number(row["p50_ms"]) <= number(row["p95_ms"]) <= number(row["p99_ms"])
                        and number(row["ops_per_second"]) > 0, "invalid operation measurements")
                if key == "ci.pipeline":
                    number(row["queue_ms"]["p95_ms"])
    rows = []
    for key in sorted(expected):
        ce, forge = (data["load"][side][key] for side in SIDES)
        if forge["p95_ms"] > ce["p95_ms"]:
            misses.add(f"{label}.{key}.p95_ms")
        if forge["ops_per_second"] < ce["ops_per_second"]:
            misses.add(f"{label}.{key}.ops_per_second")
        if key == "ci.pipeline" and forge["queue_ms"]["p95_ms"] > ce["queue_ms"]["p95_ms"]:
            misses.add(f"{label}.ci.queue.p95_ms")
        row = {"round": label, "operation": key}
        for side, measured in zip(SIDES, (ce, forge)):
            row[side] = {k: measured[k] for k in ("n", "errors", "timeouts", "p50_ms", "p95_ms", "p99_ms",
                                                  "ops_per_second")}
            if key == "ci.pipeline":
                row[side]["queue_p95_ms"] = measured["queue_ms"]["p95_ms"]
        rows.append(row)
    return rows


def service_totals(row, side):
    samples = number(row["samples"], minimum=2, integer=True)
    # The last snapshot is taken after a separate barrier. Every complete
    # second before it must have its own poll, including client setup.
    periodic = number(row["periodic_ms"], minimum=1, integer=True)
    offsets = row["periodic_offsets_ms"]
    require(isinstance(offsets, list) and len(offsets) == samples - 1 and periodic < row["elapsed_ms"]
            and len(offsets) >= periodic // 1000, "incomplete process window")
    for slot, offset in enumerate(offsets):
        require(number(offset, integer=True) // 1000 == slot and offset <= periodic,
                "invalid process sampling slot")
    hz = number(row["clock_ticks_per_second"], minimum=1, integer=True)
    services = row["services"]
    require(isinstance(services, dict) and SERVICES[side] <= services.keys(), "missing sampled service")
    totals = {key: row["total"][key] for key in COUNTERS}
    for service in [totals, *services.values()]:
        for key in COUNTERS:
            number(service[key], integer=True)
        require(0 < service["mean_pss_bytes"] <= service["peak_pss_bytes"]
                and service["peak_pss_bytes"] % 1024 == 0, "invalid service PSS")

    def reconcile(key, scale=1, divisor=1):
        # E7 floors each published value after summing raw ticks or KiB.
        # Recover the possible integer range before comparing the sums.
        def interval(service):
            value = service[key]
            lower = (value * divisor + scale - 1) // scale
            upper = ((value + 1) * divisor - 1) // scale
            if key == "mean_pss_bytes":
                # At least one sample reaches the peak and none can exceed it.
                peak = service["peak_pss_bytes"] // scale
                lower = max(lower, peak)
                upper = min(upper, samples * peak)
            require(lower <= upper, f"invalid {key} granularity")
            return lower, upper

        bounds = [interval(service) for service in services.values()]
        low, high = interval(totals)
        require(sum(a for a, _ in bounds) <= high and low <= sum(b for _, b in bounds),
                f"{key} does not match sampled services")
        return bounds

    reconcile("cpu_ms", 1000, hz)
    pss = reconcile("mean_pss_bytes", 1024, samples)
    for key in ("disk_read_bytes", "disk_write_bytes", "tcp_rx_bytes", "tcp_tx_bytes"):
        reconcile(key)
    # A service contributes at least its minimum sum minus (samples - 1) peaks
    # at every poll, including the polls where other services peak.
    peaks = [service["peak_pss_bytes"] for service in services.values()]
    floors = [max(0, low * 1024 - (samples - 1) * peak)
              for (low, _), peak in zip(pss, peaks, strict=True)]
    minimum = sum(floors) + max(peak - floor for peak, floor in zip(peaks, floors, strict=True))
    require(minimum <= totals["peak_pss_bytes"] <= sum(peaks), "inconsistent simultaneous PSS peak")
    return totals


def resources(pair, obs, label, window, limits, misses):
    prefix = f"{label}.{window}"
    require(obs["limits"] == dict.fromkeys(SIDES, limits)
            and all(obs["limits"][side]["shared"] is True for side in SIDES), f"{prefix} unmatched cgroups")
    elapsed = [number(pair[side]["elapsed_ms"], minimum=60000, integer=True) for side in SIDES]
    barrier_ms = number(obs["elapsed_ms"], minimum=1, integer=True)
    require(max(*elapsed, barrier_ms) - min(*elapsed, barrier_ms) < 100, f"{prefix} mismatched windows")
    require(pair["ce"]["clock_ticks_per_second"] == pair["forge"]["clock_ticks_per_second"],
            f"{prefix} inconsistent clock frequency")
    # Both boundaries count, with one observation at each whole second strictly between them.
    samples = number(obs["samples"], integer=True)
    require(samples == (barrier_ms - 1) // 1000 + 2, f"{prefix} incomplete observer coverage")
    cg = {k: number(obs["cgroup"][k], integer=True) for k in CGROUP}
    require(not cg["lost_samples"], f"{prefix} missing cgroup samples")
    if cg["oom"] or cg["oom_kill"]:
        misses.add(f"{prefix}.oom")
    signals = {k for k in ("cpu_throttled", "memory_high", "io_full_us") if cg[k]}
    automated = "round" in obs
    observer = obs["database_includes_observer"]
    require(type(observer) is bool, "missing database sampling mode")
    require(not automated or observer, "missing automated observer")
    result = {"round": label, "window": window, "elapsed_ms": barrier_ms, "samples": samples, "cgroup": cg,
              "database_includes_observer": observer}
    for side in SIDES:
        numbers = service_totals(pair[side], side)
        if window == "load":
            # The sampler can check the fixed package floor before the evaluator sees the OCI rows.
            check_registry_traffic(pair[side]["services"], f"{prefix}.{side}", image_bytes=0)
        db = {k: number(obs["database"][side][k], integer=True) for k in DATABASE}
        require(db["samples"] == samples and not db["lost_samples"] and db["blocked_samples"] <= samples
                and 0 < db["max_connections"]
                and int(observer) + int(db["blocked_samples"] > 0) <= db["peak_active"] <= db["max_connections"],
                "invalid database sampling")
        if db["peak_active"] == db["max_connections"]:
            signals.add(f"{side}.db_full")
        if db["deadlocks"]:
            misses.add(f"{prefix}.{side}.deadlocks")
        result[side] = {**numbers, "database": db, "elapsed_ms": pair[side]["elapsed_ms"],
                        "periodic_ms": pair[side]["periodic_ms"], "samples": pair[side]["samples"]}
    for key in ("cpu_ms", "mean_pss_bytes", "peak_pss_bytes"):
        if result["forge"][key] > result["ce"][key]:
            misses.add(f"{prefix}.{key}")
    times = obs["first_ms"]
    require(isinstance(times, dict) and set(times) == signals, "incomplete first saturation evidence")
    # The observer uses the shared stop timestamp. E7 truncates its own elapsed times.
    for signal, offset in times.items():
        require(number(offset, integer=automated) <= barrier_ms, "signal outside observation window")
        if automated:
            # Only a full database can be observed at the baseline. Deltas need a later poll.
            require(offset >= 1000 or (offset == 0 and signal.endswith(".db_full")),
                    "signal before the first periodic sample")
    if times:
        offset, signal = min((v, k) for k, v in times.items())
        result["first_saturation"] = {"round": label, "window": window, "signal": signal, "offset_ms": offset}
    return result


def check_database_limits(windows):
    # PostgreSQL sets max_connections at startup. Neither driver restarts
    # the databases between idle and load within a round.
    for side in SIDES:
        require(windows["idle"]["database"][side]["max_connections"]
                == windows["load"]["database"][side]["max_connections"],
                f"{side} max_connections changed between idle and load")


def check_host_clock(rounds):
    # resources() already matched the two sides of each window. E7 reads
    # getconf CLK_TCK on the same Linux host throughout this profile.
    rates = {rounds[label]["resources"][window]["ce"]["clock_ticks_per_second"]
             for label in "AB" for window in WINDOWS}
    require(len(rates) == 1, "inconsistent clock frequency across windows")


def check_checkpoint(report):
    """Bind the evaluator's recovery summary to the same frozen pair as the measurements."""
    exchange = report["exchange"]
    fence, resume = exchange["checkpoint"], exchange["resume"]
    require(exchange["round_b"] == "completed" and digest(fence["attempt"], 32) == resume["attempt"],
            "incomplete or mismatched recovery attempt")
    proof = report["recovery"]
    manifests = {key: exchange[key]["direct"]["source_sha256"] for key in DIRECTIONS}
    require(proof["verified_manifest_sql_sha256"] == manifests, "different source checkpoints")
    require(manifests["ce_to_forge"] != manifests["forge_to_ce"], "same SQL dump for both origins")
    start = number(fence["fence_start_ms"], minimum=1, integer=True)
    # The four sequential phases finish before both targets pass the read checks.
    # The observed interval also includes waits, so the sum is only a lower bound.
    phases = number(resume["conversion_and_restart_ms"], minimum=1, integer=True)
    for key in ("freeze_and_storage_ms", "dump_and_direct_ms", "conversion_ms"):
        phases += number(fence[key], minimum=1, integer=True)
    for operation in ("reads", "writes"):
        verified = number(resume[f"{operation}_verified_ms"], minimum=1, integer=True)
        require(proof["interval"][f"fence_to_{operation}_ms"] == verified - start,
                "recovery interval differs from observed timestamps")
    require(phases <= proof["interval"]["fence_to_reads_ms"], "recovery shorter than transfer phases")


def recovery_trial(report, record, misses):
    """Validate measurements separately from the outcome of both readbacks."""
    proof = report["recovery"]
    interval = proof["interval"]
    reads = number(interval["fence_to_reads_ms"], minimum=1, integer=True)
    writes = number(interval["fence_to_writes_ms"], minimum=1, integer=True)
    freeze = number(report["exchange"]["checkpoint"]["freeze_and_storage_ms"], minimum=1, integer=True)
    require(freeze <= reads < writes, "inconsistent recovery times")
    target = record.get("target_ms")
    downtime = "open" if target is None else "met" if writes <= number(target, minimum=1, integer=True) else "missed"
    if downtime == "missed":
        misses.add("recovery.target_ms")
    counts, lost, unexpected = {}, {}, {}
    for direction in DIRECTIONS:
        digest(proof["verified_manifest_sql_sha256"][direction])
        acknowledgments = record["acknowledgments"][direction]
        ids = {}
        for phase in ("accepted", "recovered", "rolled_back"):
            values = acknowledgments[phase]
            require(isinstance(values, list) and values, "missing acknowledgment evidence")
            ids[phase] = {digest(item) for item in values}
            require(len(ids[phase]) == len(values), "duplicate acknowledgment")
        verified = ids["accepted"] & ids["recovered"] & ids["rolled_back"]
        counts[direction] = len(verified)
        lost[direction] = len(ids["accepted"] - verified)
        unexpected[direction] = len((ids["recovered"] | ids["rolled_back"]) - ids["accepted"])
    return {"target_ms": target, "downtime": downtime, "verified_acknowledgments": counts,
            "lost_acknowledgments": lost, "unexpected_acknowledgments": unexpected,
            "initial_copy_ms": number(record["initial_copy_ms"], minimum=1, integer=True),
            "freeze_and_storage_ms": freeze, "fence_to_reads_ms": reads, "fence_to_writes_ms": writes,
            "rollback_ms": number(record["rollback_ms"], minimum=1, integer=True)}


def acknowledgments_match(trial):
    return not any(trial["lost_acknowledgments"].values()) and not any(trial["unexpected_acknowledgments"].values())


def recovery(report, record, misses):
    timing = recovery_trial(report, record, misses)
    require(acknowledgments_match(timing), "lost or unexpected acknowledgment")
    del timing["lost_acknowledgments"], timing["unexpected_acknowledgments"]
    return timing


def check_lfs(data, run_id, label):
    # lfs.sh feeds OpenSSL a Bash here-string, including its trailing newline.
    seed = f"{run_id}-lfs{'-b' if label == 'B' else ''}\n".encode()
    payload = hashlib.shake_256(seed).digest(PROFILE["fixture"]["lfs_new_bytes_per_round"])
    expected = hashlib.sha256(payload).hexdigest()
    for side in SIDES:
        try:
            receipt = data["state"][side]["supplemental"]["lfs"]
            require(receipt["passed"] is True and receipt["content_sha256"] == expected,
                    f"{label}.{side} wrong LFS payload")
        except (KeyError, TypeError) as error:
            raise ValueError(f"{label}.{side} missing LFS evidence") from error


def round_skipped(budget):
    # E8 omits the flag for measured rounds.
    skipped = budget.get("skipped", False)
    require(type(skipped) is bool, "invalid round skip flag")
    return skipped


def assess(report, record, source_sha, *, direct=False, registry_ms=None):
    misses, measured, windows = set(), [], []
    try:
        limits = check_identity(report, record, source_sha, direct=direct)
        ui = browser_clients(report["environment"])
        check_checkpoint(report)
        labeled = 0
        for label in "AB":
            data = report["rounds"][label]
            budget = report["budgets"][label]
            require(data and not round_skipped(budget), "missing round")
            if budget["passed"] is not True or budget["misses"] != []:
                misses.add(f"{label}.e8_budget")
            check_lfs(data, report["run_id"], label)
            measured.extend(operations(data, label, misses))
            # E7 waits for both sides after each family. API active_ms is
            # the wall time of the entire group at one concurrency level.
            durations = {
                name: max(math.fsum(number(data["load"][side][op]["active_ms"]) for op in family)
                          for side in SIDES)
                for name, family in PROFILE["operations"].items()
            }
            if registry_ms is not None:
                durations["registry"] = max(durations["registry"], registry_ms[label])
            active = math.fsum(durations.values())
            for window in WINDOWS:
                observation = record["rounds"][label][window]
                if "round" in observation or "window" in observation:
                    require(observation.get("round") == label and observation.get("window") == window,
                            "incorrect capacity window")
                    labeled += 1
                result = resources(data["resources"][window], observation, label, window, limits, misses)
                # E7 truncates the monotonic pre-barrier interval to whole milliseconds.
                duration = 60000 if window == "idle" else math.floor(active)
                for side in SIDES:
                    require(0 < duration <= result[side]["periodic_ms"], "incomplete process window")
                windows.append(result)
            check_database_limits(record["rounds"][label])
        check_host_clock(report["rounds"])
        # Older and manual records have no labels. Never mix them with a labeled set.
        if labeled or "windows_sha256" in record:
            require(labeled == len(windows), "missing capacity window label")
            require(record.get("windows_sha256") == windows_digest(source_sha, record["rounds"]),
                    "capacity windows do not match the collected input")
        timing = recovery(report, record, misses)
    except (KeyError, TypeError, AttributeError, OverflowError) as error:
        raise ValueError("incomplete or invalid evidence") from error
    env = report["environment"]
    clients = json.dumps(env["clients"], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {"driver_revision": env["driver_revision"], "clients_sha256": hashlib.sha256(clients.encode()).hexdigest(),
            "profile": PROFILE["name"], "profile_sha256": PROFILE_SHA, "input_sha256": source_sha,
            "candidate": record["candidate"], "e8_passed": report["passed"], "limits": limits, "ui_clients": ui,
            "status": "failed" if misses else "open" if timing["downtime"] == "open" else "within_profile",
            "misses": sorted(misses), "concurrency_per_side": PROFILE["environment"]["concurrency"],
            "first_saturation": next((w["first_saturation"] for w in windows if "first_saturation" in w), None),
            "operations": measured, "resources": windows, "recovery": timing}


def unique(items):
    result = dict(items)
    require(len(items) == len(result), "duplicate evidence key")
    return result


def evaluate(source, observations, evaluator):
    raw = source.read_bytes()
    record = json.loads(observations.read_bytes(), object_pairs_hook=unique)
    source_sha = hashlib.sha256(raw).hexdigest()
    require(record["input_sha256"] == source_sha, "input digest mismatch")
    # Use E8's stage, state, resource and recovery checks on the exact bytes that were bound.
    source_data = json.loads(raw, object_pairs_hook=unique)
    with tempfile.TemporaryDirectory() as work:
        snapshot = Path(work) / "input.json"
        snapshot.write_bytes(raw)
        result = subprocess.run([evaluator.resolve(strict=True), snapshot], capture_output=True, timeout=90)
    report = json.loads(result.stdout, object_pairs_hook=unique)
    require(all(key in source_data and report.get(key) == source_data[key]
                for key in ("run_id", "environment", "exchange", "error")),
            "unrelated evaluator output")
    require(result.returncode in (0, 1) and (result.returncode == 0) == (report["passed"] is True),
            "inconsistent E8 exit status")
    return assess_input(source_data, report, record, source_sha)


def resource_json(row):
    # E8 adds total.cpu_seconds. Compare all measured fields, retaining JSON types.
    total = {**row["total"]}
    total.pop("cpu_seconds", None)
    return json.dumps({**row, "total": total}, sort_keys=True, allow_nan=False)


def assess_input(source_data, report, record, source_sha, *, direct=False):
    # Dict equality alone can equate JSON booleans with integer CPU IDs.
    require(browser_clients(source_data["environment"]) == report["environment"]["profile"]["ui_clients"],
            "different browser scheduling")
    check_queues(source_data, report)
    registry_ms = check_registry(source_data)
    for label in "AB":
        check_lfs(source_data["rounds"][label], report["run_id"], label)
        for window in WINDOWS:
            raw = source_data["rounds"][label]["resources"][window]
            measured = report["rounds"][label]["resources"][window]
            for side in SIDES:
                require(resource_json(raw[side]) == resource_json(measured[side]),
                        f"{label}.{window}.{side} mismatched E8 resource samples")
    return assess(report, record, source_sha, direct=direct, registry_ms=registry_ms)


def main(*, table=None):
    parser = argparse.ArgumentParser(description=table.__doc__ if table else __doc__)
    if not table:
        parser.add_argument("--template", action="store_true", help="Print blank supplemental observations")
    parser.add_argument("--input", type=Path, help="Paired E8 final.json from round B")
    parser.add_argument("--record", type=Path, help="Supplemental observations bound to the exact input bytes")
    parser.add_argument("--evaluator", type=Path, help="Locally built, trusted E8 example executable")
    args = parser.parse_args()
    if not table and args.template:
        print(json.dumps(template(), indent=2))
        return 0
    if not (args.input and args.record and args.evaluator):
        parser.error("Supply --input, --record and --evaluator")
    try:
        report = evaluate(args.input, args.record, args.evaluator)
    except (ValueError, KeyError, TypeError, OSError, OverflowError, subprocess.SubprocessError):
        print("Capacity evidence missing, inconsistent or invalid.", file=sys.stderr)
        return 2
    print(table(report) if table else json.dumps(report, indent=2, allow_nan=False))
    return int(report["status"] != "within_profile")


if __name__ == "__main__":
    sys.exit(main())
