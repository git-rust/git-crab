"""Run pinned Users or repository QA examples on a private GitCrab using an isolated RSpec transport."""
import argparse
import http.client
import os
from pathlib import Path
import re
import select
import subprocess
import tempfile
import time

import admin_local as lab
import fixtures_local
import ledger
import projects_local as projects
import rest_client as client
import rest_local as local
import rspec
import rspec_file_bridge as files
import rspec_modules as modules
import rspec_repository_local as repo
import rspec_shared as shared
import rspec_users as users

USERS_BLOB = "cad515d8c6939647295be647cd32bff4f32d7ec0"
RUNTIME = {
    "qa/runtime/address.rb": "c622051bb6da5c2c43ecbfaf11e74c63d83eec2a",
    "qa/runtime/api/request.rb": "bc1c5fd71ac9aca14e99261f01d9a4f2a6941720",
}
HARNESS = Path(__file__).with_suffix(".rb")
NAMES = {"rspec-expectations", "rspec-core", "rspec-support", "diff-lcs"}


def target(key, request):
    ledger.fields(request, ("id", "url", "method", "payload"))
    ledger.require(request["method"] == "GET" and request["payload"] is None, "unexpected Users method")
    action = users.MAPPING[key][0]
    prefix = "/api/v4/users?"
    query = {"list": "", "known": "username=swap-lab&", "absent": "username=[0-9a-f]{20}&"}[action]
    ledger.require(request["id"] == key and re.fullmatch(re.escape(prefix) + query + "private_token=", request["url"]),
                   "unexpected QA request")
    # The upstream helper appends an empty query field. Authentication belongs to the parent.
    return request["url"].removesuffix("private_token=").rstrip("&?")


def project(key, status, body, *, change=False):
    action = users.MAPPING[key][0]
    ledger.require(type(status) is int and 100 <= status <= 599, "wrong status")
    projected = None
    if action != "list" and isinstance(body, list):
        projected = [dict(username=local.OWNER if isinstance(row, dict) and row.get("username") == local.OWNER
                          else "mismatch") for row in body]
    if change:
        ledger.require(action == "known" and status == 200 and projected == [dict(username=local.OWNER)],
                       "changed control needs an exact baseline")
        projected = []
    return dict(status=status, body=projected)


def check(summary, code, change):
    ledger.fields(summary, ("examples",))
    rows = summary["examples"]
    ledger.require(isinstance(rows, list) and len(rows) == len(users.MAPPING), "incomplete RSpec result")
    failed = []
    for key, row in zip(users.MAPPING, rows, strict=True):
        ledger.fields(row, ("id", "line", "result"))
        action, line, _ = users.MAPPING[key]
        ledger.require(row["id"] == key and type(row["line"]) is int and row["line"] == line
                       and row["result"] in ("passed", "failed"), "unexpected RSpec result")
        if row["result"] == "failed":
            failed.append(action)
    ledger.require(code == int(bool(failed)) and (not change or failed == ["known"]), "wrong RSpec exit or failure")
    return "difference" if failed else "local_match"


def prepare(root, source, cache, plan, repository_file):
    def git(*args):
        return rspec.command(["git", "--no-lazy-fetch", "--no-replace-objects", *args], source,
                             dict(PATH=os.environ["PATH"], GIT_CONFIG_GLOBAL=os.devnull,
                                  GIT_CONFIG_NOSYSTEM="1"), "CE")

    ledger.require(git("rev-parse", "HEAD").decode().strip() == ledger.CE, "wrong CE revision")
    lock = git("cat-file", "blob", ledger.CE + ":qa/Gemfile.lock")
    ledger.require(ledger.digest(lock) == rspec.GEMS, "changed dependency lock")
    pins = modules.pins(lock.decode().split("\nCHECKSUMS\n", 1)[1].splitlines(), NAMES)
    packages = modules.packages(cache, pins)
    runner = shared.unpack(root, {name.rsplit("-", 1)[0]: raw for name, raw in packages.items()})
    if repository_file:
        selected, keys, blob, domain = repo.FILE_ID, (repo.FILE_ID,), repo.SPECS[repo.FILE_ID][0], "W03"
    else:
        selected, keys, blob, domain = users.SOURCE, users.MAPPING, USERS_BLOB, "W01"
    spec = selected[2:].split("[")[0]
    blobs = {**RUNTIME, spec: blob}
    for key in keys:
        row = plan[key]
        ledger.require(row["ce_blob"] == blob and row["domain"] == domain
                       and row["suite"] == "T01" and row["required_legs"] == list(ledger.LEGS), "wrong F01 identity")
    for path, blob in blobs.items():
        ref = ledger.CE + ":qa/" + path
        ledger.require(git("rev-parse", ref).decode().strip() == blob, "changed QA sources")
        dest = root / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(git("cat-file", "blob", ref))
    (root/"users.rb").write_bytes(HARNESS.read_bytes())
    env = dict(PATH=os.environ["PATH"], HOME=str(root), TMPDIR=str(root), LC_ALL="C.UTF-8", TZ="UTC")
    ruby = rspec.command(["ruby", "--disable-gems", "-e", "print RUBY_VERSION"], root, env, "ruby").decode()
    ledger.require(re.fullmatch(r"3\.4\.[0-9]+", ruby), "expected Ruby 3.4")
    cmd = [*runner[:-1], f"-I{root/'diff-lcs/lib'}", f"-I{root/'rspec-expectations/lib'}", "users.rb", selected]
    return cmd, env, dict(ruby=ruby, packages=pins, source_blobs=blobs, harness_sha256=ledger.digest(HARNESS.read_bytes()))


def read_frame(stream):
    deadline = time.monotonic() + 20
    data = b""
    while b"\n" not in data:
        remaining = deadline - time.monotonic()
        ledger.require(remaining > 0 and select.select([stream], [], [], remaining)[0], "QA runner timeout")
        chunk = os.read(stream.fileno(), 4097-len(data))
        ledger.require(chunk and len(data) + len(chunk) <= 4096, "incomplete or oversize QA message")
        data += chunk
    ledger.require(data.endswith(b"\n") and data.count(b"\n") == 1, "wrong QA message")
    return ledger.decode(data)


def user_reads(receive, send, read, report):
    for key, (action, line, _) in users.MAPPING.items():
        destination = target(key, receive())
        result = read(destination)
        changed = report["change"] and action == "known"
        reply = project(key, result["status"], result["body"], change=changed)
        report["requests"].append(dict(id=key, line=line, status=reply["status"], changed=changed))
        send(reply)


def exercise(root, command, env, origin, token, report, repository_file):
    with subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0) as runner:
        def receive():
            return read_frame(runner.stdout)

        def send(reply):
            raw = ledger.encode(reply)
            ledger.require(len(raw) <= 4096, "oversize QA reply")
            ledger.require(runner.stdin.write(raw) == len(raw), "incomplete QA reply")

        try:
            if repository_file:
                def exchange(method, path, payload):
                    return client.resource_exchange(origin, token, method, path, payload)

                files.dialogue(receive, send, exchange, report)
            else:
                user_reads(receive, send, lambda path: client.exchange(origin, token, path), report)
            summary = read_frame(runner.stdout)
            runner.stdin.close()
            code = runner.wait(timeout=20)
            ledger.require(not runner.stdout.read(1), "unexpected QA output")
            outcome = files.check(summary, code, report) if repository_file else check(summary, code, report["change"])
            report.update(outcome=outcome, examples=summary["examples"])
        finally:
            if runner.poll() is None:
                runner.kill()


def run(args, report):
    binary = args.binary.resolve(strict=True)
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    ledger.hexadecimal(args.scope_receipt)
    ledger.require(projects.binary_digest(binary) == args.binary_sha256, "wrong binary")
    ledger.require(ledger.digest(ledger.read_file(args.scope, "scope.lock.json")) == args.scope_receipt,
                   "wrong scope")
    scope, plan = rspec.read_plan(args.scope)
    report.update(plan_sha256=scope["plan_sha256"], scope_receipt=args.scope_receipt, scope_approved=scope["approved"],
                  source_sha=args.source_sha, binary_sha256=args.binary_sha256, stage="packages")
    with tempfile.TemporaryDirectory(prefix="qa-") as work:
        root = Path(work).resolve()
        command, env, metadata = prepare(root, args.ce_source, args.gem_cache, plan, args.repository_file)
        report.update(metadata, stage="fixture")
        with fixtures_local.installation(binary) as origin:
            ledger.require(projects.binary_digest(origin.binary) == report["binary_sha256"], "wrong fixture")
            token = origin.cli("create-user", local.OWNER)
            actor = local.api(origin, token, "/user")
            ledger.require(actor.get("username") == local.OWNER and actor.get("is_admin", False) is False,
                           "wrong identity")
            report.update(stage="rspec", postgres=lab.verify_database(Path.cwd(), origin.env))
            exercise(root, command, env, origin, token, report, args.repository_file)
    report["stage"] = "done"


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("ce-source", "scope", "gem-cache", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256", "scope-receipt"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--repository-file", action="store_true", help="select only the nested-file example")
    parser.add_argument("--change", action="store_true", help="alter a matching read before the QA assertion")
    args = parser.parse_args()
    if (args.out.is_symlink() or args.out.exists() or any(
            args.out.resolve().is_relative_to(root.resolve())
            for root in (ledger.ROOT, args.ce_source, args.gem_cache, args.scope))
            or any(os.environ.get(k) for k in ("DATABASE_URL", "FORGE_REPOS", "BASE_URL"))):
        parser.error("use an isolated process and fresh output outside source trees")
    os.umask(0o077)
    report = dict(stage="pins", mode="native_users_with_local_transport", requests=[], ce_sha=ledger.CE,
                  change=args.change, paired=False, behavioral_passes=0, qa_bundle_loaded=False,
                  role="non_admin", blocked_legs=list(ledger.LEGS), outcome="blocked",
                  driver_sha256=ledger.digest(Path(__file__).read_bytes()))
    if args.repository_file:
        report.update(mode="native_file_with_local_transport", role="non_admin_owner", state="fresh_account",
                      expected=repo.SPECS[repo.FILE_ID][2], selected=repo.FILE_ID,
                      bridge_sha256=ledger.digest(Path(files.__file__).read_bytes()))
    try:
        run(args, report)
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, subprocess.SubprocessError,
            http.client.HTTPException) as error:
        report.update(outcome="blocked", failure=type(error).__name__)
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(ledger.encode(report).decode().strip())
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    raise SystemExit(main())
