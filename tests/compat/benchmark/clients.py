"""T05 pinned client matrix. Read CE evidence and local tool metadata offline."""

import argparse
import csv
import hashlib
import importlib.metadata
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import ce_sources
import ledger

MATRIX = Path(__file__).with_suffix(".tsv")
PIN = "2f5372861be4d02ca00256146a4f9efd873501cf3c6b819ef60410111909a25f"
GIT = ("git.http", "git.ssh")
STATES = ("fresh", "warm")
PROBES = {"git": (["git", "--version"], r"git version (\S+)"),
          "git-lfs": (["git-lfs", "version"], r"git-lfs/(\S+)"),
          "ssh": (["ssh", "-V"], r"OpenSSH_([0-9.]+p[0-9]+)")}
PYTHON = {"feedparser", "python-gitlab", "playwright", "pip", "twine"}


def matrix(data):
    if ledger.digest(data) != PIN:
        raise ValueError("unreviewed client matrix")
    result = {}
    for entry in csv.DictReader(io.StringIO(data.decode()), delimiter="\t"):
        key = entry["id"]
        ledger.token(key)
        if key in result or not all(entry.values()):
            raise ValueError("duplicate or incomplete client")
        row = dict(entry, roles=entry["roles"].split(","), dependencies=entry["dependencies"].split(","),
                   tools=dict(pair.split("=") for pair in entry["tools"].split(",")),
                   data_states=list(STATES), required_legs=list(ledger.LEGS))
        result[key] = row
    return result


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def installed(name):
    """No client authentication or discovery. Do not execute arbitrary matrix commands."""
    if name in PYTHON:
        try:
            return dict(version=importlib.metadata.version(name))
        except importlib.metadata.PackageNotFoundError:
            return None
    path = shutil.which(name)
    if not path:
        return None
    if name not in PROBES and name != "ssh-keygen":
        return {"version": None}
    # OpenSSH ships ssh-keygen without a version flag. Retain its own digest
    # and require a sibling ssh binary for the distribution's version.
    if name == "ssh-keygen" and Path(path).with_name("ssh").resolve() != Path(shutil.which("ssh") or "").resolve():
        return {"version": None}
    command, pattern = PROBES["ssh" if name == "ssh-keygen" else name]
    with tempfile.TemporaryDirectory() as home:
        env = dict(PATH=os.environ["PATH"], HOME=home, LC_ALL="C", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        try:
            result = subprocess.run(command, env=env, cwd=home, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return {"version": None}
    match = re.match(pattern, result.stdout + result.stderr)
    return dict(version=match[1] if match and not result.returncode else None, sha256=digest(path))


def readiness(row, tools):
    missing = [name for name in row["tools"] if tools[name] is None]
    unknown = [name for name in row["tools"] if tools[name] and not tools[name]["version"]]
    mismatch = [name for name, version in row["tools"].items() if tools[name]
                and tools[name]["version"] and tools[name]["version"] != version]
    state = ("missing_tool" if missing else "unsupported_version" if mismatch else "version_unknown" if unknown
             else "local_driver" if row["id"] in GIT else "no_driver")
    return dict(state=state, missing=missing, unverified=unknown, mismatched=mismatch)


def compile_matrix(checkout):
    git = ce_sources.git(checkout)
    head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    version = subprocess.check_output([*git, "show", head + ":VERSION"], text=True).strip()
    if head != ledger.CE or version != ce_sources.VERSION:
        raise ValueError("unexpected CE pin")
    rows = matrix(MATRIX.read_bytes())
    tools = {name: installed(name) for name in sorted({k for row in rows.values() for k in row["tools"]})}
    docs = {}
    for row in rows.values():
        path, line = row["source"].split("#L")
        if path not in docs:
            blob = subprocess.check_output([*git, "show", head + ":doc/" + path])
            docs[path] = (ledger.digest(blob), blob.splitlines())
        checksum, lines = docs[path]
        if not (1 <= int(line) <= len(lines) and lines[int(line) - 1].strip()):
            raise ValueError("invalid CE source anchor")
        row.update(ce_document_sha256=checksum, **readiness(row, tools))
    return dict(version=1, suite="T05", ce_sha=head, ce_version=version, matrix_sha256=PIN, clients=rows,
                tools=tools, behavioral_passes=0, supported_drivers=list(GIT))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--ce-source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if any(args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.ce_source)):
        parser.error("output must be outside source trees")
    os.umask(0o077)
    try:
        report = compile_matrix(args.ce_source)
        with args.out.open("xb") as file:
            file.write(ledger.encode(report))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print("T05 matrix unavailable", type(error).__name__, file=sys.stderr)
        return 2
    print("T05 locked client workflows", len(report["clients"]), "behavioral passes", 0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
