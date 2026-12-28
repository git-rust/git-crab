"""Read only the caller's fixed process trees and their dedicated Linux accounting boundary."""
from functools import partial
import os
from pathlib import Path
import secrets

from ledger import fields, require
import memory_trace as meter

PROC = Path("/proc")
CGROUP = Path("/sys/fs/cgroup")
ROLES = ("app", "worker", "database")
CUMULATIVE = ("usage_us", "peak_bytes", "oom", "oom_kill", "high")
GAUGES = ("memory_bytes", "swap_bytes")


def descendant(pid, parent):
    directory = PROC / str(pid)
    start, ticks = meter.stat_fields((directory / "stat").read_bytes(), pid, parent)
    return (directory, start), ticks


def tree(children, counts, *, recursive=True):
    """Pin ancestry, including descendants forked by non-leader threads."""
    fields(children, ROLES)
    members = {}
    seen = set()
    for role in ROLES:
        child = children[role]
        root, _ = meter.identity(child)
        pending = [(child.pid, os.getpid(), root)]
        i = 0
        while pending:
            pid, parent, identity = pending.pop()
            require(pid not in seen and i < counts[role], "duplicate or unexpected process")
            seen.add(pid)
            members[f"{role}.{i}"] = (pid, parent, identity)
            i += 1
            if not recursive:
                continue
            tasks = list((identity[0] / "task").iterdir())
            require(tasks, "missing task list")
            descendants = sorted(int(p) for task in tasks for p in (task / "children").read_bytes().split())
            for subpid in descendants:
                require(subpid > 0, "invalid descendant")
                pending.append((subpid, pid, descendant(subpid, pid)[0]))
        require(i == counts[role], "missing process")
    return members


def boundary(members):
    """Check all memberships before opening any shared counters. Never use the host fallback."""
    directories = [identity[0] for _, _, identity in members.values()]
    groups = {(directory / "cgroup").read_text().strip() for directory in directories}
    networks = {(directory / "ns/net").stat().st_ino for directory in directories}
    require(len(groups) == len(networks) == 1 and (PROC / "self/ns/net").stat().st_ino not in networks,
            "shared or mixed namespace")
    group = groups.pop()
    require(group.startswith("0::/") and "\n" not in group, "expected unified cgroup v2")
    path = CGROUP / group[4:]
    require(path != CGROUP and path.is_relative_to(CGROUP) and ".." not in path.parts
            and path.resolve(strict=True) == path,
            "expected a dedicated cgroup")
    pids = sorted(int(p) for p in (path / "cgroup.procs").read_bytes().split())
    require(pids == sorted(pid for pid, _, _ in members.values())
            and counters(path / "cgroup.stat", ("nr_descendants",)) == [0], "shared or nested cgroup")
    return path, path.stat().st_ino, networks.pop()


def counters(path, keys):
    rows = {}
    for line in path.read_bytes().splitlines():
        key, value = line.split()
        name = key.decode("ascii")
        require(name not in rows and value.isdigit(), "invalid cgroup counter")
        rows[name] = int(value)
    require(set(keys) <= rows.keys(), "missing cgroup counter")
    return [rows[k] for k in keys]


def cgroup(path):
    def gauge(name):
        value = (path / name).read_bytes().strip()
        require(value.isdigit(), "invalid cgroup gauge")
        return int(value)

    oom, kill, high = counters(path / "memory.events", ("oom", "oom_kill", "high"))
    usage, = counters(path / "cpu.stat", ("usage_usec",))
    return dict(usage_us=usage, memory_bytes=gauge("memory.current"), swap_bytes=gauge("memory.swap.current"),
                peak_bytes=gauge("memory.peak"), oom=oom, oom_kill=kill, high=high)


def network(raw):
    lines = raw.splitlines()
    require(len(lines) > 2 and b"Receive" in lines[0] and b"Transmit" in lines[0]
            and lines[1].count(b"bytes") == 2, "invalid network header")
    interfaces = {}
    for line in lines[2:]:
        device, sep, values = line.rpartition(b":")
        name, values = device.strip(), values.split()
        require(sep and name and name not in interfaces and len(values) == 16
                and all(v.isdigit() for v in values), "invalid network counter")
        interfaces[name] = dict(rx_bytes=int(values[0]), tx_bytes=int(values[8]))
    return interfaces


class Stack:
    def __init__(self, children, counts, *, isolated):
        self.children = children
        self.counts = counts
        self.members = tree(children, counts, recursive=isolated)
        self.aliases = {label: secrets.token_hex(16) for label in self.members}
        self.boundary = boundary(self.members) if isolated else None
        self.token = secrets.token_hex(16)
        self.interfaces = {}

    def check(self):
        require(tree(self.children, self.counts, recursive=self.boundary is not None) == self.members,
                "process tree changed")
        if self.boundary:
            require(boundary(self.members) == self.boundary, "accounting boundary changed")

    def snapshot(self):
        return {key: meter.read_process(partial(descendant, pid, parent), identity, self.aliases[key])
                for key, (pid, parent, identity) in self.members.items()}

    def resources(self):
        path, _, _ = self.boundary
        app = self.members["app.0"][2][0]
        devices = network((app / "net/dev").read_bytes())
        if not self.interfaces:
            self.interfaces = {dev: secrets.token_hex(16) for dev in devices}
        require(devices.keys() == self.interfaces.keys(), "network devices changed")
        return dict(boundary=self.token, cgroup=cgroup(path),
                    network={self.interfaces[k]: row for k, row in devices.items()})
