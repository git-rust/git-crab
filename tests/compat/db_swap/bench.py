#!/usr/bin/env python3
"""Run the four phases of the offline, disposable CE / GitCrab exchange."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import traceback

import client
import compare
import exchange
import lab
import runtime_probe
import upstream
import workload

TESTS = Path(__file__).resolve().parents[2]
sys.path.append(str(TESTS))
import smoke  # noqa: E402


def record(phase):
    return dict(started=None, phase=phase, errors=[], cases={}, metrics={})


def error(target, stage, exc):
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    description = f"{stage} {type(exc).__name__} at {Path(frame.filename).name}:{frame.lineno}"
    if re.fullmatch(r"fixture /[a-z_/0-9]+ HTTP [0-9]+", str(exc)):
        description += " "+str(exc)
    if not (isinstance(exc, RuntimeError) and exchange.signatures(str(exc))):
        target["errors"].append(description)
    target["errors"].extend(exchange.signatures(getattr(exc, "stderr", None) or str(exc)))
    print(description, flush=True)


def pss(text):
    return int(re.search(rb"^Pss:\s+(\d+)", text, re.M)[1])/1024


def puma(lab):
    pid = int(re.search(rb"^run: puma: \(pid (\d+)\)", lab.cmd("gitlab-ctl", "status", "puma"))[1])
    return lambda: pss(lab.cmd("cat", f"/proc/{pid}/smaps_rollup", user="git"))


def exercise(target, base, credentials, ssh, work, samples, memory):
    session = client.Client(base, credentials, ssh, target)
    try:
        workload.run(session, work, target["phase"])
    except Exception as exc:
        error(target, "workload", exc)
    if target["phase"] == "replay" and "issues.next" not in target["cases"]:
        # Even if the UI/API cannot resolve the old project, observe both
        # operations. A 5xx/401 here is evidence of a blocker, never success.
        project = "/projects/swap-lab%2Fsample"
        session.api("replay.existing", "GET", project)
        session.api("replay.write", "POST", project+"/issues",
                    body={"title": "Database exchange check"}, expect=(201,))
    try:
        upstream.check(session, upstream.root())
    except (Exception, SystemExit) as exc:
        error(target, "upstream JSON schemas", exc)
    if target["cases"].get("projects.private", {}).get("ok"):
        try:
            session.measure(samples, memory)
        except Exception as exc:
            error(target, "performance", exc)
    else:
        session.skip("perf.success", "No authenticated private fixture")


def native_guard():
    return lab.defer_interrupts(os.getenv("SWAP_LAB_JOURNAL"))


def rust_run(target, root, env, fixtures, samples, admin=None, credentials=None, *, expiry=None, native_cluster=None):
    target["started"] = False
    try:
        if admin is not None:
            repos = root / "repos"
            repos.mkdir(mode=0o700)
            created = repos.lstat()
        with smoke.application(root, env, with_process=True, guard=native_guard) as (base, proc):
            target["started"] = True
            startup = (root/"app.log").read_text()
            ssh = int(startup.split("SSH listening on 127.0.0.1:")[1].split()[0])
            if admin is not None:
                runtime_probe.repository_host_key(repos, created, env, ssh, startup)
                target["runtime"] = runtime_probe.native(env, ssh, base, expected=native_cluster)
                target["runtime"]["workers"] = runtime_probe.workers(base, "rust", admin)
                credentials = client.token_set(base, admin, expiry=expiry)
            exercise(target, base, credentials, ssh, fixtures, samples,
                     lambda: pss(Path(f"/proc/{proc.pid}/smaps_rollup").read_bytes()))
            if admin is not None:
                target["runtime"]["repository_host_key_sha256"] = runtime_probe.repository_host_key(
                    repos, created, env, ssh, startup)
    finally:
        for name in ("app.log", "pg.log"):
            if (root/name).is_file():
                target["errors"].extend(exchange.signatures((root/name).read_bytes()))
    return credentials


def run_b(ce, target, root, fixtures, credentials, samples, env):
    target["witness"] = exchange.copy_ce(ce, root/"repos")
    with exchange.bridge(ce, root) as dsn:
        result = subprocess.check_output(["psql", "-XAtq", dsn, "-c", "SELECT current_database()"],
                                         env=env, stderr=subprocess.PIPE, timeout=20)
        if result.strip() != b"swap_b":
            raise RuntimeError("CE clone not connected")
        try:
            rust_run(target, root, dict(env, DATABASE_URL=dsn), fixtures, samples, credentials=credentials)
        finally:
            target["witness"]["sqlx_table_after"] = ce.pg(
                "SELECT to_regclass('public._sqlx_migrations') IS NOT NULL", "swap_b") == "t"


def run_c(ce, target, root, dsn, env, fixtures, credentials, samples):
    target["witness"] = exchange.copy_rust(ce, root, dsn, env)
    try:
        target["probes"] = exchange.active_record(ce)
    except Exception as exc:
        error(target, "ActiveRecord diagnostic", exc)
    offsets = exchange.log_offsets(ce)
    try:
        target["started"] = False
        code = exchange.restart_ce(ce, client.request)
        target["http"] = code
        if code in (0, 502, 503, 504):
            target["errors"].append(f"Rails unavailable, last HTTP status {code}")
            return
        target["started"] = True
        if code != 200:
            target["errors"].append(f"Rails returned HTTP {code} during readiness")
        exercise(target, ce.url, credentials, ce.ssh, fixtures, samples, puma(ce))
    finally:
        target["errors"].extend(exchange.signatures(exchange.rails_tail(ce, offsets)))


def save(data, out):
    for target in data["runs"].values():
        target["errors"] = list(dict.fromkeys(target["errors"]))
    (out/"results.json").write_text(json.dumps(data, indent=2, allow_nan=False)+"\n")
    return compare.report(data, out)


def native_environment():
    env = {k: v for k, v in os.environ.items()
           if k in {"HOME", "PATH", "LD_LIBRARY_PATH", "PGSHAREDIR", "TMPDIR", "LANG", "LC_ALL"}}
    return dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def evidence(out):
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    source = Path(os.environ.get("FORGE_SOURCE", TESTS.parent))
    git = ["git", "-C", source]
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    dirty = bool(subprocess.check_output([*git, "status", "--porcelain", "--", "src", "crates",
                                         "migrations", "Cargo.toml", "Cargo.lock", "build.rs"]))
    with open(smoke.BINARY, "rb") as binary:
        digest = hashlib.file_digest(binary, "sha256").hexdigest()
    runs = {name: dict(record(phase), target=name) for phase, names in compare.PAIRS.items() for name in names}
    data = dict(gitcrab=sha, ce=lab.PIN, version="19.6.2", runs=runs,
                expected=json.loads(Path(__file__).with_name("cases.json").read_text()))
    data.update(source_dirty=dirty, binary_sha256=digest, image=lab.IMAGE,
                schemas="CE 19.6.2 + projections" if upstream.root() else "projections only")
    return data


def run(ce, out, admin, samples, data):
    runs = data["runs"]
    ce_keys = rust_keys = None
    with tempfile.TemporaryDirectory(prefix="swap-") as raw, contextlib.ExitStack() as stack:
        root = Path(raw)
        native, clone, ce_work, rust_work = [root/name for name in ("native", "clone", "ce", "rust")]
        for path in (native, clone, ce_work, rust_work):
            path.mkdir(mode=0o700)
        env = native_environment()
        try:
            env["HOME"] = str(native)
            dsn = stack.enter_context(smoke.cluster(native, env, guard=native_guard))
            env["DATABASE_URL"] = dsn
            native_cluster = runtime_probe.separate(env, runs["ce"], ce)
        except Exception as exc:
            error(runs["rust"], "origin isolation", exc)
            return save(data, out)
        # Sequential provisioning can straddle UTC midnight.
        expiry = client.token_expiry()
        try:
            print("A / CE", flush=True)
            runs["ce"]["started"] = True
            ce_keys = client.token_set(ce.url, admin, expiry=expiry)
            exercise(runs["ce"], ce.url, ce_keys, ce.ssh, ce_work, samples, puma(ce))
        except Exception as exc:
            error(runs["ce"], "CE seed", exc)
        save(data, out)
        try:
            print("A / GitCrab", flush=True)
            token = smoke.run(smoke.BINARY, "create-user", "swapadmin", env=env).stdout.decode().strip()
            smoke.run(smoke.BINARY, "grant-instance-admin", "swapadmin", env=env)
            rust_keys = rust_run(runs["rust"], native, env, rust_work, samples, admin=token,
                                 expiry=expiry, native_cluster=native_cluster)
        except Exception as exc:
            error(runs["rust"], "GitCrab seed", exc)
        save(data, out)
        try:
            runtime_probe.separate(env, runs["ce"], ce, expected=native_cluster)
            print("Fencing CE writers", flush=True)
            exchange.fence(ce)
        except Exception as exc:
            for label in ("B", "C"):
                error(runs[label], "CE fence", exc)
            return save(data, out)
        try:
            print("B / GitCrab on CE data", flush=True)
            if ce_keys:
                run_b(ce, runs["B"], clone, ce_work, ce_keys, samples, env)
            else:
                runs["B"]["errors"].append("No CE credentials")
        except Exception as exc:
            error(runs["B"], "B", exc)
        save(data, out)
        try:
            print("C / CE on GitCrab data", flush=True)
            if rust_keys:
                run_c(ce, runs["C"], native, dsn, env, rust_work, rust_keys, samples)
            else:
                runs["C"]["errors"].append("No GitCrab credentials")
        except Exception as exc:
            error(runs["C"], "C", exc)
        print("D / report", flush=True)
        return save(data, out)


def interrupt(*_):
    raise lab.Terminated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL"))
    parser.add_argument("--disposable", action="store_true")
    parser.add_argument("--ssh-port", type=int)
    args = parser.parse_args()
    if args.samples < 4 or args.samples % 4:
        parser.error("samples must be a positive multiple of four")
    if args.out.resolve().is_relative_to(TESTS.parent):
        parser.error("keep evidence outside the checkout")
    if args.out.exists():
        parser.error("use a new output directory")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    if upstream.root():
        import ce_tools
        ce_tools.require(ce_tools.SCHEMA_VALIDATOR)
    if args.base_url:
        if not args.disposable:
            parser.error("explicitly confirm a disposable loopback fixture with --disposable")
        target = record("seed")
        target["started"] = True
        with tempfile.TemporaryDirectory(prefix="swap-") as tmp:
            exercise(target, args.base_url, client.from_env(), args.ssh_port, Path(tmp), args.samples, None)
        args.out.mkdir(parents=True)
        (args.out/"results.json").write_text(json.dumps(target, indent=2)+"\n")
        return int(bool(target["errors"]) or not all(c["ok"] for c in target["cases"].values()))
    if not os.access(smoke.BINARY, os.X_OK):
        parser.error("set FORGE_BIN to the GitCrab binary from this checkout")
    data = evidence(args.out)
    stage = "CE startup"
    result = None
    try:
        with lab.Lab().clean() as ce:
            if os.environ.get("SWAP_LAB_JOURNAL"):
                data["origin_label"] = ce.label
            stage = "CE runtime"
            data["runs"]["ce"]["runtime"] = runtime_probe.omnibus(ce)
            stage = "CE admin bootstrap"
            data["runs"]["ce"]["started"] = True
            admin = ce.admin()
            stage = "CE worker readiness"
            data["runs"]["ce"]["runtime"]["workers"] = runtime_probe.workers(ce.url, "ce", admin)
            stage = "exchange"
            result = run(ce, args.out, admin, args.samples, data)
    except lab.Terminated:
        if not os.environ.get("SWAP_LAB_JOURNAL"):
            raise
        return 128 + signal.SIGTERM
    except Exception as exc:
        if stage == "CE startup":
            data["runs"]["ce"]["started"] = False
        error(data["runs"]["ce"], "CE cleanup" if result is not None else stage, exc)
        save(data, args.out)
        print(args.out/"compat_report.md")
        return 2
    print(args.out/"compat_report.md")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
