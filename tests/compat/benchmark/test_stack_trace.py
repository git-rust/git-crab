"""Offline P01 process-tree, accounting and periodic sampling controls."""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import ledger
import memory_trace as meter
import stack_linux as linux
import stack_trace as trace

PLAN = dict(start_ns=1000, end_ns=5000, interval_ns=1000, max_lag_ns=500, hz=100,
            counts=dict(app=2, worker=1, database=2))


def database(i):
    return dict(max_connections=5, active=2, blocked=i % 2, temp_bytes=i * 128, deadlocks=int(i > 1),
                backend_pid=105, epoch=[10, "2024-01-01", None], queue_depth=[1, 0, 7, 5, 0][i])


class Clock:
    def __init__(self):
        self.now = 700

    def perf_counter_ns(self):
        self.now += 1
        return self.now

    def sleep(self, duration):
        self.now += round(duration * 1e9)


class Fixture:
    """One app root with a child forked by another thread, one worker and a database."""

    def __init__(self, path):
        self.proc = path / "proc"
        self.group = path / "cgroup/run"
        self.group.mkdir(parents=True)
        self.children = {role: SimpleNamespace(pid=pid)
                         for role, pid in zip(linux.ROLES, (101, 102, 103))}
        self.group.joinpath("cgroup.procs").write_text("102\n101\n104\n103\n105\n")
        self.group.joinpath("cgroup.stat").write_text("nr_descendants 0\n")
        (self.proc / "self/ns").mkdir(parents=True)
        (self.proc / "self/ns/net").touch()
        namespace = path / "private"
        namespace.touch()
        for pid in (101, 102, 103, 104, 105):
            root = self.proc / str(pid)
            task = root / "task" / str(pid)
            task.mkdir(parents=True)
            (task / "children").touch()
            (root / "cgroup").write_text("0::/run\n")
            (root / "ns").mkdir()
            (root / "ns/net").hardlink_to(namespace)
        (self.proc / "101/task/109").mkdir()
        (self.proc / "101/task/109/children").write_text("104 ")
        (self.proc / "103/task/103/children").write_text("105 ")
        (self.proc / "101/net").mkdir()
        self.frame(0)

    def frame(self, i):
        for pid in (101, 102, 103, 104, 105):
            root = self.proc / str(pid)
            parent = {104: 101, 105: 103}.get(pid, os.getpid())
            stat = f"{pid} (role x) S {parent} " + "0 " * 9 + f"{10+i} 8 " + "0 " * 6 + "987 999"
            (root / "stat").write_text(stat)
            pss = 4 if i == pid - 100 else 2
            (root / "smaps_rollup").write_text(f"Rss: 8 kB\nPss: {pss} kB\nSwap: 1 kB\nSwapPss: 1 kB\n")
            (root / "io").write_text(f"read_bytes: {2*i}\nwrite_bytes: {4*i}\n")
        for key, value in {"memory.current": 100+i, "memory.peak": 160+i, "memory.swap.current": 8-i,
                           "memory.events": f"oom {int(i > 0)}\noom_kill 0\nhigh {i}",
                           "cpu.stat": f"usage_usec {100*i}"}.items():
            (self.group / key).write_text(f"{value}\n")
        lines = ["Inter-| Receive | Transmit", "face |bytes packets |bytes packets"]
        for name, scale in (("lo", 1), ("eth0", 10)):
            lines.append(f"{name}: {scale*i}" + " 0"*7 + f" {scale*i*2}" + " 0"*7)
        (self.proc / "101/net/dev").write_text("\n".join(lines))

    def capture(self, hook=None):
        slots = iter(range(5))

        def observe():
            i = next(slots)
            self.frame(i+1)
            if hook:
                hook(i)
            return database(i)

        return trace.collect(self.children, plan=PLAN, observe=observe)


class Stack(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.fs = Fixture(Path(directory.name).resolve())
        self.clock = Clock()
        for obj, attr, value in (
            (linux, "PROC", self.fs.proc),
            (linux, "CGROUP", self.fs.group.parent),
            (meter, "identity", lambda proc: linux.descendant(proc.pid, os.getpid())),
            (meter, "time", self.clock),
            (trace, "time", self.clock),
            (trace, "os", SimpleNamespace(sysconf=lambda name: 100)),
        ):
            mock = patch.object(obj, attr, value)
            mock.start()
            self.addCleanup(mock.stop)

    def test_complete_real_reader_on_synthetic_files(self):
        bundle = self.fs.capture()
        receipt = ledger.encode(bundle)
        for marker in (b"eth0", b"2024-01-01", b"0::/run", str(self.fs.proc).encode()):
            self.assertNotIn(marker, receipt)
        result = trace.verify(ledger.decode(receipt), plan=PLAN)
        self.assertEqual(result["samples"], 5)
        self.assertFalse(result["capacity_verified"])
        self.assertEqual(result["process_sum"]["peak_pss_bytes"], 12*1024)
        self.assertEqual(result["process_sum"]["mean_pss_bytes"], 58*1024//5)
        self.assertEqual(result["process_sum"]["cpu_ms"], 200)
        self.assertEqual(result["process_sum"]["disk_read_bytes"], 40)
        self.assertEqual(result["process_sum"]["disk_write_bytes"], 80)
        self.assertEqual(result["services"]["app"]["peak_pss_bytes"], 6*1024)
        self.assertEqual(result["services"]["app"]["cpu_ms"], 80)
        self.assertEqual(result["resources"], dict(
            cgroup=dict(usage_us=400, reported_peak_bytes=164, peak_growth_bytes=4, high=4,
                        mean_memory_bytes=102, sampled_peak_memory_bytes=104, mean_swap_bytes=6,
                        sampled_peak_swap_bytes=8, oom=1, oom_kill=0),
            network=dict(rx_bytes=44, tx_bytes=88),
            database=dict(max_connections=5, peak_active=2, peak_blocked=1, peak_queue_depth=7,
                          temp_bytes=512, deadlocks=1)))

    def test_missing_extra_reordered_and_late_slots(self):
        raw = self.fs.capture()["raw"]
        for slots in ((0, 1, 3, 4), (0, 1, 2, 3), (0, 1, 1, 3, 4), (0, 1, 3, 2, 4), (0, 1, 2, 3, 4, 4)):
            with self.subTest(slots=slots), self.assertRaises(ValueError):
                trace.summarize(dict(raw, frames=[raw["frames"][i] for i in slots]), plan=PLAN)
        for key, value in dict(start_ns=2999, end_ns=3501, due_ns=3001, slot=True).items():
            edited = deepcopy(raw)
            edited["frames"][2][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                trace.summarize(edited, plan=PLAN)
        raw["frames"][2]["end_ns"] = 3002
        with self.assertRaisesRegex(ValueError, "outside"):
            trace.summarize(raw, plan=PLAN)

    def test_expected_plan_is_independent(self):
        raw = self.fs.capture()["raw"]
        for k, v in dict(start_ns=0, end_ns=5001, interval_ns=0, hz=True, max_lag_ns=1000,
                         counts=dict(app=2, worker=1), extra=True).items():
            with self.subTest(key=k), self.assertRaises(ValueError):
                trace.schedule(dict(PLAN, **{k: v}))
        for key, value in dict(hz=250, max_lag_ns=600, end_ns=4000).items():
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "plan"):
                trace.summarize(raw, plan=dict(PLAN, **{key: value}))

    def test_collection_stops_on_missed_scan(self):
        def slow(_):
            self.clock.now += 500

        with self.assertRaisesRegex(ValueError, "deadline"):
            self.fs.capture(slow)

    def test_tree_changed_between_reads(self):
        def replace(i):
            if i == 2:
                stat = self.fs.proc / "104/stat"
                stat.write_text(stat.read_text().replace("987", "988"))

        with self.assertRaisesRegex(ValueError, "tree changed"):
            self.fs.capture(replace)

    def test_mixed_namespace_and_root_or_shared_cgroup(self):
        members = linux.tree(self.fs.children, PLAN["counts"])
        app = self.fs.proc / "101"
        for path, replacement in ((self.fs.group / "cgroup.procs", "101 102 103 104 105 106"),
                                  (self.fs.group / "cgroup.stat", "nr_descendants 1"),
                                  (app / "cgroup", "0::/"),
                                  (app / "cgroup", "0::/other")):
            before = path.read_text()
            path.write_text(replacement)
            with self.subTest(case=replacement), self.assertRaises(ValueError):
                linux.boundary(members)
            path.write_text(before)
        for pid in (101, 102, 103, 104, 105):
            (self.fs.proc / str(pid) / "cgroup").write_text("0::/")
        with self.assertRaisesRegex(ValueError, "dedicated"):
            linux.boundary(members)
        (app / "ns/net").unlink()
        (app / "ns/net").hardlink_to(self.fs.proc / "self/ns/net")
        with self.assertRaisesRegex(ValueError, "namespace"):
            linux.boundary(members)

    def test_unowned_duplicate_or_missing_descendant(self):
        sub = self.fs.proc / "101/task/109/children"
        for text in ("", "104 104", "103"):
            sub.write_text(text)
            with self.subTest(text=text), self.assertRaises(ValueError):
                linux.tree(self.fs.children, PLAN["counts"])

    def test_bad_counter_units_and_malformed_network(self):
        self.fs.group.joinpath("memory.current").write_text("100 kB")
        with self.assertRaisesRegex(ValueError, "gauge"):
            linux.cgroup(self.fs.group)
        self.fs.group.joinpath("cpu.stat").write_text("usage_usec 0\nusage_usec 0")
        with self.assertRaisesRegex(ValueError, "counter"):
            linux.cgroup(self.fs.group)
        raw = (self.fs.proc / "101/net/dev").read_bytes()
        for invalid in (b"", raw.replace(b" 0", b" -1"), raw.replace(b"lo:", b"eth0:"), raw[:-4]):
            with self.subTest(bad=invalid), self.assertRaises(ValueError):
                linux.network(invalid)

    def test_resets_are_checked_before_summing(self):
        raw = self.fs.capture()["raw"]
        for area, key in (("cgroup", "usage_us"), ("cgroup", "high"), ("cgroup", "oom"),
                          ("database", "temp_bytes"), ("database", "deadlocks"),
                          ("network", "tx_bytes"), ("process", "cpu_ticks")):
            edited = deepcopy(raw)
            frame = edited["frames"][3]
            if area == "network":
                device = min(frame["resources"]["network"].values(), key=lambda row: row["tx_bytes"])
                device[key] = 0
            elif area == "process":
                frame["members"]["app.0"][key] = 0
            else:
                frame["resources"][area][key] = 0
            with self.subTest(case=key), self.assertRaisesRegex(ValueError, "reset"):
                trace.summarize(edited, plan=PLAN)

    def test_resource_scope_restarts_and_impossible_values(self):
        raw = self.fs.capture()["raw"]
        for area, key, value in (("cgroup", "peak_bytes", 120), ("cgroup", "memory_bytes", 1000),
                                 ("cgroup", "oom_kill", False), ("database", "epoch_sha256", "d"*64),
                                 ("database", "max_connections", 6), ("database", "blocked", 2),
                                 ("database", "queue_depth", -1), (None, "boundary", "e"*32),
                                 (None, "network", {}), (None, "database", None), (None, "start_ns", 1),
                                 (None, "query_ns", 0), (None, "end_ns", 3600)):
            edited = deepcopy(raw)
            resources = edited["frames"][2]["resources"]
            (resources[area] if area else resources)[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                trace.summarize(edited, plan=PLAN)

    def test_query_must_come_from_the_observed_backend(self):
        stack = linux.Stack(self.fs.children, PLAN["counts"], isolated=True)
        for epoch in ([1], [1, "", None], [True, "2024", None]):
            with self.subTest(epoch=epoch), self.assertRaises(ValueError):
                trace.pressure(dict(database(0), epoch=epoch), stack)
        for pid in (101, 103, 106, 105.0):
            with self.subTest(pid=pid), self.assertRaisesRegex(ValueError, "observer"):
                trace.pressure(dict(database(0), backend_pid=pid), stack)
        raw = self.fs.capture()["raw"]
        for frame in raw["frames"]:
            frame["resources"]["database"]["observer"] = frame["members"]["app.0"]["member"]
        with self.assertRaisesRegex(ValueError, "observer absent"):
            trace.summarize(raw, plan=PLAN)

    def test_no_cpu_including_the_observer(self):
        raw = self.fs.capture()["raw"]
        for frame in raw["frames"]:
            frame["resources"]["cgroup"]["usage_us"] = 100
        with self.assertRaisesRegex(ValueError, "inactive stack"):
            trace.summarize(raw, plan=PLAN)

    def test_lost_interface_or_member(self):
        raw = self.fs.capture()["raw"]
        for name in ("network", "members"):
            edited = deepcopy(raw)
            frame = edited["frames"][3]
            (frame["members"] if name == "members" else frame["resources"]["network"]).popitem()
            with self.subTest(name=name), self.assertRaises(ValueError):
                trace.summarize(edited, plan=PLAN)

    def test_control_cannot_replace_isolated_stack(self):
        bundle = self.fs.capture()
        with self.assertRaisesRegex(ValueError, "profile"):
            trace.verify(bundle, plan=PLAN, profile=trace.CONTROL)
        bundle["summary"]["capacity_verified"] = True
        with self.assertRaisesRegex(ValueError, "summary"):
            trace.verify(bundle, plan=PLAN)
        bundle["raw"]["frames"][1]["resources"] = None
        with self.assertRaises(ValueError):
            trace.summarize(bundle["raw"], plan=PLAN)

    def test_missing_probe_and_missed_start(self):
        with self.assertRaisesRegex(ValueError, "missing pressure probe"):
            trace.collect(self.fs.children, plan=PLAN, observe=None)
        self.clock.now = 1500
        with self.assertRaisesRegex(ValueError, "missed sampling start"):
            self.fs.capture()


if __name__ == "__main__":
    unittest.main()
