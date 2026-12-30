"""Check declared E8 isolation inputs without starting or probing services."""
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import stat
import sys

ROOT = Path(__file__).resolve().parents[2]
STORES = {"db", "git", "registry", "keys", "recipient"}


def require(condition, category):
    if not condition:
        raise SystemExit(f"isolation: {category}")


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate key")
    return obj


def recipient(value):
    match = re.fullmatch(r"https?://(127(?:\.[0-9]{1,3}){3}|\[::1\]):([1-9][0-9]{0,4})", value)
    require(match, "recipient")
    host = ip_address(match[1].strip("[]"))
    port = int(match[2])
    require(host.is_loopback and port <= 65535, "recipient")
    return host, port


def check(path):
    source = path.lstat()
    require(stat.S_ISREG(source.st_mode) and source.st_uid == os.getuid()
            and not source.st_mode & 0o022, "manifest owner or mode")
    manifest = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    require(isinstance(manifest, dict) and manifest.keys() == {"version", "ce", "forge"}
            and type(manifest["version"]) is int and manifest["version"] == 1, "format")
    directories = [ROOT]
    endpoints = set()
    namespaces = set()
    stores = set()
    limits = []
    for side in ("ce", "forge"):
        lab = manifest[side]
        require(isinstance(lab, dict) and lab.keys() - {"network_namespace"} == {
            "uid", "directory", "recipient", "external_mail", "limits", "storage"
        }, "origin")
        directory = Path(lab["directory"])
        require(directory.is_absolute() and str(directory.resolve(strict=True)) == lab["directory"],
                "directory path")
        info = directory.stat()
        require(type(lab["uid"]) is int and info.st_uid == lab["uid"]
                and stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700,
                "directory owner or mode")
        for other in directories:
            require(not (directory.samefile(other) or directory.is_relative_to(other)
                         or other.is_relative_to(directory)), "overlapping directories")
        directories.append(directory)
        require(lab["external_mail"] is False, "external mail")
        endpoints.add(recipient(lab["recipient"]))
        if "network_namespace" in lab:
            inode = lab["network_namespace"]
            require(type(inode) is int and inode > 0, "network namespace")
            namespaces.add(inode)
        budget = lab["limits"]
        require(isinstance(budget, dict) and budget.keys() == {"cpu_max", "memory_bytes"}
                and all(type(value) is int and value > 0 for value in budget.values()), "limits")
        limits.append(budget)
        storage = lab["storage"]
        require(isinstance(storage, dict) and storage.keys() == STORES, "storage")
        for identifier in storage.values():
            require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", identifier), "storage ID")
            require(identifier.lower() not in stores, "shared storage")
            stores.add(identifier.lower())
    require(len(endpoints) == 2 or len(namespaces) == 2, "shared recipient")
    require(limits[0] == limits[1], "unequal limits")


if __name__ == "__main__":
    require(len(sys.argv) == 2, "expected one manifest")
    try:
        check(Path(sys.argv[1]))
    except (OSError, RuntimeError, TypeError, ValueError):
        sys.exit("isolation: invalid manifest")
