"""Build a pinned release from a fresh Git export for the private F03 lab."""
import argparse
import contextlib
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile

import ledger

ROOT = ledger.ROOT
COMMAND = ("cargo", "build", "--release", "--frozen", "--bin", "forge-server")
FILES = {"receipt.json", "build.log", "forge-server"}


def git(env, *args):
    return subprocess.run(["git", "--no-replace-objects", "-C", ROOT, "-c", "core.hooksPath=/dev/null",
                           "-c", "core.fsmonitor=false", *args], env=env, check=True, timeout=60,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout


def inputs(candidate):
    ledger.hexadecimal(candidate, 40)
    env = dict(PATH=os.environ["PATH"], GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="",
               GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
    ledger.require(git(env, "rev-parse", "HEAD").strip() == candidate.encode()
                   and not git(env, "status", "--porcelain", "--untracked-files=normal"), "dirty or different candidate")
    tree = git(env, "rev-parse", candidate + "^{tree}").decode().strip()
    ledger.hexadecimal(tree, 40)
    return dict(version=1, candidate=candidate, tree=tree, command=list(COMMAND),
                lock_sha256=ledger.digest(git(env, "show", candidate + ":Cargo.lock"))), env


def version(env, name):
    return subprocess.run([name, "--version"], env=env, check=True, timeout=30, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.strip()


def compile_release(env, source, log, timeout):
    with log.open("xb") as output, subprocess.Popen(
            COMMAND, cwd=source, env=env, stdin=subprocess.DEVNULL, stdout=output,
            stderr=subprocess.STDOUT, start_new_session=True) as process:
        try:
            code = process.wait(timeout=timeout)
        except (KeyboardInterrupt, subprocess.TimeoutExpired):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise
        ledger.require(code == 0, "release build failed")


def checksum(path):
    ledger.require(path.is_file() and path.resolve() == path and path.stat().st_size > 0, "invalid build artifact")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def manifest(out, pins, compilers):
    ledger.fields(compilers, ("cargo", "rustc"))
    for name, value in compilers.items():
        ledger.require(re.fullmatch(name + r" [0-9]+\.[0-9]+\.[0-9]+[^\r\n]{0,120}", value),
                       "invalid compiler version")
    ledger.require(os.access(out/"forge-server", os.X_OK), "not executable")
    return ledger.encode(dict(pins, compilers=compilers, binary_sha256=checksum(out/"forge-server"),
                              log_sha256=checksum(out/"build.log")))


def private(out):
    ledger.require(out.resolve() == out and not out.is_relative_to(ROOT)
                   and out.parent.stat().st_uid == os.getuid() and not out.parent.stat().st_mode & 0o022,
                   "private build directory required")


def create(candidate, out, timeout):
    pins, env = inputs(candidate)
    private(out)
    ledger.require(not out.exists() and not out.is_symlink() and 0 < timeout <= 86400, "fresh destination required")
    out.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="workspace-", dir=out) as tmp:
        source = Path(tmp)/"source"
        source.mkdir()
        # A separate index excludes ignored files and an existing target directory.
        export = dict(env, GIT_INDEX_FILE=str(Path(tmp)/"index"), GIT_WORK_TREE=str(source))
        git(export, "read-tree", candidate)
        git(export, "checkout-index", "--all", "--index")
        ledger.require(checksum(source/"Cargo.lock") == pins["lock_sha256"] and not (source/"target").exists(),
                       "wrong build inputs")
        build = {k: os.environ[k] for k in ("PATH", "CARGO_HOME", "RUSTUP_HOME", "LD_LIBRARY_PATH") if k in os.environ}
        build.update(HOME=tmp, TMPDIR=tmp, TZ="UTC", LC_ALL="C", CARGO_NET_OFFLINE="true", CARGO_INCREMENTAL="0")
        compilers = {name: version(build, name) for name in ("cargo", "rustc")}
        compile_release(build, source, out/"build.log", timeout)
        git(export, "diff-files", "--no-ext-diff", "--ignore-submodules=all", "--quiet")
        ledger.require(inputs(candidate)[0] == pins, "candidate changed during build")
        binary = source/"target/release/forge-server"
        ledger.require(binary.resolve() == binary and binary.is_file() and os.access(binary, os.X_OK), "missing binary")
        with binary.open("rb") as src, (out/"forge-server").open("xb") as dest:
            shutil.copyfileobj(src, dest)
        (out/"forge-server").chmod(0o700)
    raw = manifest(out, pins, compilers)
    with (out/"receipt.json").open("xb") as receipt:
        receipt.write(raw)
    return ledger.digest(raw)


def verify(candidate, out, receipt):
    ledger.hexadecimal(receipt)
    pins, _ = inputs(candidate)
    private(out)
    ledger.require(out.stat().st_uid == os.getuid() and not out.stat().st_mode & 0o077
                   and {p.name for p in out.iterdir()} == FILES, "wrong build bundle")
    raw = ledger.read_file(out, "receipt.json")
    ledger.require(ledger.digest(raw) == receipt, "wrong build receipt")
    data = ledger.decode(raw)
    ledger.require(manifest(out, pins, data["compilers"]) == raw, "changed build evidence")
    return data["binary_sha256"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", choices=("build", "verify"))
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--receipt")
    parser.add_argument("--timeout", type=int, default=3600)
    args = parser.parse_args(argv)
    try:
        out = args.out.absolute()
        ledger.require((args.mode == "verify") == (args.receipt is not None), "unexpected receipt")
        receipt = args.receipt if args.mode == "verify" else create(args.candidate, out, args.timeout)
        binary = verify(args.candidate, out, receipt)
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt):
        print("Blocked candidate build or receipt. Inspect the private build directory.", file=sys.stderr)
        return 2
    print(ledger.encode(dict(candidate=args.candidate, binary_sha256=binary, receipt=receipt)).decode().strip())
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
