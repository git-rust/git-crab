"""Render selected fields from the trusted E8 capacity evaluator."""
import sys

import capacity as c


def table(title, columns, rows):
    def line(values):
        return "| " + " | ".join("—" if value is None else str(value) for value in values) + " |"

    return "\n".join((f"## {title}\n", line(columns), line(["---"] * len(columns)), *map(line, rows)))


def markdown(report):
    """Recompute a paired E8 comparison and print its redacted Markdown tables."""
    candidate, limits = report["candidate"], report["limits"]
    first, timing = report["first_saturation"], report["recovery"]
    signal = ("No saturation signal was observed." if first is None else
              "First saturation signal in {round} {window} was {signal} at {offset_ms} ms.".format(**first))
    missed = "Missed thresholds include " + ", ".join(report["misses"]) + "." if report["misses"] else ""
    clients = report["concurrency_per_side"]
    ui = report["ui_clients"]
    affinity = ("Browser clients inherited their CPU affinity." if ui["affinity"] == "inherited" else
                f"The browser profile assigned CPU {ui['cpus'][0]} to CE and CPU {ui['cpus'][1]} to GitCrab.")
    windows = report["resources"]
    warm = c.counts("warm")
    metrics = ("n", "errors", "timeouts", "p50_ms", "p95_ms", "p99_ms", "ops_per_second")
    process = ("elapsed_ms", "periodic_ms", "samples", *c.COUNTERS)
    recovery = ("initial_copy_ms", "freeze_and_storage_ms", "fence_to_reads_ms", "fence_to_writes_ms",
                "rollback_ms", "target_ms", "downtime")
    return "\n\n".join((
        f"# E8 {report['profile']} · {report['status']}",
        f"The full E8 evaluation {'passed' if report['e8_passed'] else 'failed'}. {missed}".rstrip(),
        f"CE revision `{c.CE}` on image `{c.IMAGE}`. GitCrab revision `{candidate['revision']}` "
        f"with binary SHA-256 `{candidate['binary_sha256']}`.",
        f"Driver revision `{report['driver_revision']}`. Client inventory SHA-256 `{report['clients_sha256']}`.",
        f"Profile SHA-256 `{report['profile_sha256']}`. Input SHA-256 `{report['input_sha256']}`.",
        f"Both rounds used the cache setting `{c.PROFILE['environment']['cache']}`.",
        f"{affinity} The requested nice adjustment was {ui['nice_adjustment']}.",
        f"{c.PROFILE['topology']} Each side used API concurrency {clients['api']} and "
        f"concurrency {clients['other']} for other operations. Shared limits were cpu.max `{limits['cpu_max']}`, "
        f"memory.max `{limits['memory_max']}` and CPUs `{limits['cpus']}`.",
        signal,
        table("A before transfer and B after conversion",
              ("round", "operation", "side", "warmups", *metrics, "queue_p95_ms"),
              ((r["round"], r["operation"], side, warm[r["operation"]], *(r[side][k] for k in metrics),
                r[side].get("queue_p95_ms")) for r in report["operations"] for side in c.SIDES)),
        table("Processes", ("round", "window", "side", *process),
              ((r["round"], r["window"], side, *(r[side][k] for k in process)) for r in windows for side in c.SIDES)),
        table("Databases", ("round", "window", "side", "includes_observer", *c.DATABASE),
              ((r["round"], r["window"], side, r["database_includes_observer"],
                *(r[side]["database"][k] for k in c.DATABASE)) for r in windows for side in c.SIDES)),
        table("Shared cgroup", ("round", "window", "elapsed_ms", "samples", *c.CGROUP),
              ((r["round"], r["window"], r["elapsed_ms"], r["samples"], *(r["cgroup"][k] for k in c.CGROUP))
               for r in windows)),
        table("Recovery", recovery, [[timing[k] for k in recovery]]),
        table("Verified acknowledgments", ("direction", "count"),
              ((d, timing["verified_acknowledgments"][d]) for d in c.DIRECTIONS)),
    ))


def main():
    return c.main(table=markdown)


if __name__ == "__main__":
    sys.exit(main())
