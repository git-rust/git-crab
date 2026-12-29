"""Private per-process samples for P01. The CLI runs only a two-child meter control."""
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import select
import subprocess
import sys
import time

from ledger import ROOT, decode, digest, encode, fields, hexadecimal, require
import samples


MIB = 1024**2
ROLES = ("app", "worker")
MEMORY = ("pss_bytes", "rss_bytes", "swap_bytes", "swap_pss_bytes")
COUNTERS = ("cpu_ticks", "disk_read_bytes", "disk_write_bytes")
SLOTS = samples.CYCLE + 1
CONTROL_MAX_GAP_NS = 2_000_000_000
PROFILE = "direct-children-linux-v1"


def stat_fields(raw, pid, parent):
    # comm can contain spaces, newlines and parentheses. The suffix starts at field 3.
    prefix, _, suffix = raw.rpartition(b") ")
    parts = suffix.split()
    require(prefix.startswith(f"{pid} (".encode()) and len(parts) >= 20
            and parts[0] not in (b"Z", b"X") and parts[1] == str(parent).encode(),
            "expected a live direct child")
    return int(parts[19]), int(parts[11]) + int(parts[12])


def counters(raw, keys, unit=()):
    found = {}
    for line in raw.splitlines():
        key, _, value = line.partition(b":")
        if key in keys:
            parts = value.split()
            require(key not in found and parts and parts[0].isdigit() and tuple(parts[1:]) == unit,
                    "invalid /proc counter or unit")
            found[key] = int(parts[0])
    require(len(found) == len(keys), "incomplete /proc read")
    return [found[key] for key in keys]


def identity(process):
    require(isinstance(process, subprocess.Popen) and process.poll() is None,
            "owned child exited or unavailable")
    directory = Path("/proc") / str(process.pid)
    start, ticks = stat_fields((directory / "stat").read_bytes(), process.pid, os.getpid())
    return (directory, start), ticks


def read_child(process, expected, token):
    return read_process(lambda: identity(process), expected, token)


def read_process(inspect, expected, token):
    start_ns = time.perf_counter_ns()
    before, initial_ticks = inspect()
    require(before == expected, "process changed before sample")
    directory, _ = before
    mem = counters((directory / "smaps_rollup").read_bytes(),
                   (b"Pss", b"Rss", b"Swap", b"SwapPss"), (b"kB",))
    disk = counters((directory / "io").read_bytes(), (b"read_bytes", b"write_bytes"))
    after, ticks = inspect()
    require(after == before and ticks >= initial_ticks, "process changed during sample")
    return dict(member=token, start_ns=start_ns, end_ns=time.perf_counter_ns(),
                **dict(zip(MEMORY, (n * 1024 for n in mem))), **dict(zip(COUNTERS, (ticks, *disk))))


class Probe:
    """Optional memory callback to samples.collect. The caller owns and reaps each child."""

    def __init__(self, app, worker=None):
        children = [app] if worker is None else [app, worker]
        self.members = {role: (child, identity(child)[0], secrets.token_hex(16))
                        for role, child in zip(ROLES, children)}
        require(len({child.pid for child in children}) == len(children), "duplicate child")
        self.raw = dict(profile=PROFILE, clock="perf_counter_ns", hz=os.sysconf("SC_CLK_TCK"), frames=[])

    def __call__(self):
        slot = len(self.raw["frames"])
        require(slot < SLOTS, "too many samples")
        frame = {role: read_child(*args) for role, args in self.members.items()}
        self.raw["frames"].append(dict(slot=slot, members=frame))
        return frame["app"]["pss_bytes"] / MIB


def metrics(series, hz):
    result = {}
    for key in MEMORY:
        values = [row[key] for row in series]
        result["mean_" + key] = sum(values) // len(values)
        result["peak_" + key] = max(values)
    for key in COUNTERS:
        result[key] = series[-1][key] - series[0][key]
    result["cpu_ms"] = result["cpu_ticks"] * 1000 // hz
    return result


def summarize(raw, *, roles, max_gap_ns):
    """Both the expected membership and allowed time gap come from the caller."""
    require(roles in (ROLES, ("app",)) and samples.natural(max_gap_ns) and max_gap_ns > 0,
            "invalid sampling plan")
    fields(raw, ("profile", "clock", "hz", "frames"))
    hz, frames = raw["hz"], raw["frames"]
    require(raw["profile"] == PROFILE and raw["clock"] == "perf_counter_ns"
            and samples.natural(hz) and hz > 0, "invalid clock or profile")
    require(isinstance(frames, list) and len(frames) == SLOTS, "incomplete series")
    return process_summary(frames, roles, hz, max_gap_ns)


def process_summary(frames, roles, hz, max_gap_ns):
    """Callers check their profile, tick rate, required slots and roles before sharing this reducer."""
    timeline = {role: [] for role in roles}
    sums, starts, spans = [], [], []
    previous_end = 0
    for i, frame in enumerate(frames):
        fields(frame, ("slot", "members"))
        require(samples.natural(frame["slot"]) and frame["slot"] == i, "unexpected slot")
        members = frame["members"]
        fields(members, roles)
        for role in roles:
            row = members[role]
            fields(row, ("member", "start_ns", "end_ns", *MEMORY, *COUNTERS))
            hexadecimal(row["member"], 32)
            require(all(samples.natural(row[k]) for k in row if k != "member"), "invalid integer")
            require(previous_end <= row["start_ns"] < row["end_ns"], "clock overlap or reversal")
            previous_end = row["end_ns"]
            require(all(row[k] % 1024 == 0 for k in MEMORY)
                    and 0 < row["pss_bytes"] <= row["rss_bytes"]
                    and row["swap_pss_bytes"] <= row["swap_bytes"], "invalid memory counters")
            if timeline[role]:
                prior = timeline[role][-1]
                require(prior["member"] == row["member"], "member changed")
                require(all(prior[k] <= row[k] for k in COUNTERS), "counter reset")
            timeline[role].append(row)
        require(len({r["member"] for r in members.values()}) == len(roles), "duplicate member")
        sums.append({k: sum(row[k] for row in members.values()) for k in MEMORY + COUNTERS})
        starts.append(members[roles[0]]["start_ns"])
        spans.append(previous_end - starts[-1])
    gap = max(b - a for a, b in zip(starts, starts[1:]))
    require(max(gap, *spans) <= max_gap_ns, "sampling gap exceeds plan")
    return dict(samples=len(frames), max_gap_ns=gap, max_scan_ns=max(spans),
                services={name: metrics(series, hz) for name, series in timeline.items()},
                children_sum=metrics(sums, hz))


def verify(bundle, *, roles, max_gap_ns):
    fields(bundle, ("raw", "summary"))
    result = summarize(bundle["raw"], roles=roles, max_gap_ns=max_gap_ns)
    require(samples.same(bundle["summary"], result), "memory summary does not match frames")
    return result


def reconcile(bundle, performance, *, roles, max_gap_ns, target, count):
    """Bind the entire scan, including the final slot, to a checked serial GET trial."""
    result = verify(bundle, roles=roles, max_gap_ns=max_gap_ns)
    measured = samples.verify(performance, target=target, count=count)
    require(measured["all_successful"], "unsuccessful measurement")
    raw = performance["raw"]
    timed = raw["requests"][samples.CYCLE:]
    for frame, point in zip(bundle["raw"]["frames"], raw["pss"]):
        members = frame["members"]
        index = point["before"]
        earliest = timed[index]["scheduled_ns"] if index < count else raw["window_end_ns"]
        require(earliest <= members["app"]["start_ns"] and members[roles[-1]]["end_ns"] <= point["at_ns"]
                and point["at_ns"] - earliest <= max_gap_ns, "scan outside sampling slot")
        require(members["app"]["pss_bytes"] / MIB == point["mib"], "app PSS differs")
    return result


# Each small child blocks on stdin between commands. Mappings are never executable.
_CHILD = """
import mmap, sys
pages = None
for line in sys.stdin:
    if pages is not None:
        pages.close()
        pages = None
    if line == "1\\n":
        pages = mmap.mmap(-1, 2 * 1024**2)
        for offset in range(0, len(pages), mmap.PAGESIZE):
            pages[offset] = 1
    print("ok", flush=True)
"""


@contextmanager
def child():
    with subprocess.Popen([sys.executable, "-I", "-S", "-u", "-c", _CHILD],
                          env={"LC_ALL": "C"}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            yield process
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()


def check_control(record):
    fields(record, ("driver_sha", "driver_dirty", "scope", "trace"))
    hexadecimal(record["driver_sha"], 40)
    require(type(record["driver_dirty"]) is bool and record["scope"] == "synthetic-meter-only",
            "unexpected control scope")
    bundle = record["trace"]
    summary = verify(bundle, roles=ROLES, max_gap_ns=CONTROL_MAX_GAP_NS)
    for role, slot in zip(ROLES, (1, 3)):
        series = [frame["members"][role]["pss_bytes"] for frame in bundle["raw"]["frames"]]
        require(series[slot] >= max(v for i, v in enumerate(series) if i != slot) + MIB,
                "disjoint allocation missing")
    return summary


def control():
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT))
    with child() as app, child() as worker:
        probe = Probe(app, worker)
        for slot in range(SLOTS):
            for process, peak in ((app, 1), (worker, 3)):
                process.stdin.write(b"1\n" if slot == peak else b"0\n")
                process.stdin.flush()
                require(select.select([process.stdout], [], [], 2)[0]
                        and process.stdout.readline() == b"ok\n", "meter child unavailable")
            probe()
    summary = summarize(probe.raw, roles=ROLES, max_gap_ns=CONTROL_MAX_GAP_NS)
    return dict(driver_sha=revision, driver_dirty=dirty, scope="synthetic-meter-only",
                trace=dict(raw=probe.raw, summary=summary))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--verify", type=Path)
    parser.add_argument("--sha256")
    args = parser.parse_args()
    if bool(args.verify) != bool(args.sha256):
        parser.error("--verify requires --sha256, --out computes it")
    try:
        if args.verify:
            data = args.verify.read_bytes()
            require(digest(data) == args.sha256, "digest mismatch")
        else:
            require(not args.out.resolve().is_relative_to(ROOT), "keep traces outside the checkout")
            data = encode(control())
        summary = check_control(decode(data))
        if args.out:
            with open(args.out, "xb", opener=private_open) as output:
                output.write(data)
        print(f"synthetic meter only, {summary['samples']} frames, sha256={digest(data)}")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print("meter control blocked" if not isinstance(error, ValueError) else str(error), file=sys.stderr)
        return 2
    return 0


def private_open(path, flags):
    return os.open(path, flags, 0o600)


if __name__ == "__main__":
    raise SystemExit(main())
