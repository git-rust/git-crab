"""Run the paired CE replacement checks and write a report keyed by roadmap criteria."""
import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import os
import re
from secrets import token_urlsafe
import subprocess
import sys
from urllib.parse import urlsplit

import qa_report
from run import HERE, PIN, api, ce_tools, disposable_server, git, smoke, valid_run_id


ROOT = HERE.parents[1]
SUITES = {
    "schemas": "E01.02.02-01",
    **{f"qa_native_{name}": "E01.02.02-01" if name == "api" else "E02.01.01-01"
       for name in qa_report.SELECTION},
    "performance": "E07.02.02-01",
    "paired_fixture": "E01.02.01-01",
}
SERVER_SOURCE = ("Cargo.toml", "Cargo.lock", "build.rs", "rust-toolchain.toml", "src", "migrations", "web",
                 "tools/frontend", "tools/ce")


def verified_revision():
    ce_tools.require(ce_tools.SCHEMA_VALIDATOR)
    revision = git(ROOT, "rev-parse", "HEAD")
    companion = ROOT / "tools/ce"
    if (git(companion, "rev-parse", "HEAD") != git(ROOT, "rev-parse", f"{revision}:tools/ce")
            or git(companion, "status", "--porcelain", "--untracked-files=no")):
        raise SystemExit("Expected the clean tools/ce checkout pinned by GitCrab")
    return revision


def write_log(path, log, secrets):
    path.parent.mkdir(parents=True, exist_ok=True)
    for secret in secrets:
        log = log.replace(secret, "[redacted]")
    log = re.sub(r"(?:glpat-|glrt-|glcbt-|fg_)[A-Za-z0-9_-]+", "[redacted]", log)
    path.write_text(log, encoding="utf-8")


def execute(command, path, env, secrets):
    try:
        result = subprocess.run(command, cwd=ROOT, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=700)
        raw, code = result.stdout, result.returncode
    except subprocess.TimeoutExpired as error:
        raw, code = error.output or b"", 124
    write_log(path, raw.decode(errors="replace"), secrets)
    return code


def loopback_origin(base):
    try:
        port = urlsplit(base).port
    except ValueError:
        return False
    return bool(port and base == f"http://127.0.0.1:{port}")


@contextmanager
def qa_target(args, ce, env):
    group, visibility = args.ce_qa_group, args.ce_qa_group_visibility
    settings = {"GITLAB_SANDBOX_NAME": group, "QA_GROUP_VISIBILITY": visibility}
    if ce:
        yield args.ce_base, env | settings, ()
        return
    with disposable_server(None, prefix="forge-native-qa-") as (_, local_env, base, user, token):
        if not loopback_origin(base):
            raise RuntimeError("Expected a local QA server")
        password = token_urlsafe(24)
        subprocess.run([smoke.BINARY, "set-password", user], env=local_env, check=True,
                       input=(password + "\n").encode(), timeout=60)
        status, created = api(base, token, "/groups", "POST", {"name": group, "path": group, "visibility": visibility})
        if (status != 201 or not isinstance(created, dict)
                or created.get("path") != group or created.get("visibility") != visibility):
            raise RuntimeError(f"Create local QA group: HTTP {status}")
        local_env.pop("GITLAB_QA_ADMIN_ACCESS_TOKEN", None)
        settings.update(GITLAB_USERNAME=user, GITLAB_PASSWORD=password, GITLAB_QA_ACCESS_TOKEN=token,
                        QA_NO_ADMIN_ENV="true")
        yield base, local_env | settings, (password, token)


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def check(results, name, target, passed, evidence, reason=None, **details):
    status = "skipped" if passed is None else "passed" if passed else "failed"
    results.append({"criterion": SUITES[name], "mode": name, "target": target,
                    "status": status, "evidence": evidence, "reason": reason, **details})
    print(f"{target} {name}: {status}", flush=True)


def fixture_matches(report, candidate):
    try:
        values = report["ce"]["values"]
        return (report["ce_upstream"] == PIN and report["forge_binary_sha256"] == candidate["binary_sha256"]
                and report["fixture_revision"] == candidate["revision"] and report["differences"] == {}
                and values == report["forge"]["values"] and set(values["projects"]) == {"private", "public"}
                and all(values["projects"][key].get("git") for key in ("private", "public"))
                and bool(values["groups"]) and values["private_group_outsider_http"] == 404
                and values["private_ci_graph_outsider"] is None)
    except (AttributeError, KeyError, TypeError):
        return False


def record(args, results, name, target, cases, file, log, code):
    path = file if file.is_file() else log
    check(results, name, target, bool(cases) and all(status == "passed" for status in cases.values()),
          str(path.relative_to(args.output)), command_exit=code, expected=len(cases),
          evidence_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
          cases=[{"id": key, "status": cases[key]} for key in sorted(cases)])


def target_checks(args, target, env, report, secrets):
    results = report["results"]
    browser = report["candidate"]["browser"]
    if browser not in ("chrome", "firefox"):
        raise ValueError("QA_BROWSER must be chrome or firefox")
    upstream, root = args.upstream, args.output / target
    ce = target == "ce"
    remote = ["--base", args.ce_base] if ce else []
    contracts = root / "contracts"
    contract_file = contracts / "report.json"
    contract_log = contracts / "command.log"
    identity = ["--run-id", report["candidate"]["run_id"], "--round", report["round"]]
    code = execute([sys.executable, HERE / "run.py", ROOT, upstream, "--label", target,
                    *identity, "--output", contracts, *remote], contract_log, env, secrets)
    schemas = qa_report.schema_cases(read_json(contract_file), target, report["candidate"], report["round"], code)
    record(args, results, "schemas", target, schemas, contract_file, contract_log, code)
    examples = {}
    for suite, ids in report["qa_plan"]["suites"].items():
        directory = root / f"native-{suite}"
        native_file, native_log = directory / "report.json", directory / "command.log"
        try:
            with qa_target(args, ce, env) as (base, qa_env, qa_secrets):
                code = execute([sys.executable, HERE / "native.py", upstream, "--base", base, "--label", target,
                                "--group", args.ce_qa_group, "--group-visibility", args.ce_qa_group_visibility,
                                *identity, "--suite", suite, "--output", directory],
                               native_log, qa_env | {"QA_BROWSER": browser}, [*secrets, *qa_secrets])
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            code = 1
            write_log(native_log, f"QA setup failed ({type(error).__name__})\n", secrets)
        observed = read_json(native_file)
        if (observed.get("browser") != browser
                or not qa_report.matches_run(observed, report["candidate"], report["round"])):
            observed = {}
        cases = qa_report.native_cases(observed, target, suite,
                                       report["qa_plan"]["declarations"], ids, code)
        record(args, results, f"qa_native_{suite}", target, cases, native_file, native_log, code)
        examples.update(cases)

    if args.performance:
        log = root / "performance.json"
        code = execute([sys.executable, HERE.parent / "performance.py", "--label", target, *remote], log, env, secrets)
        performance = read_json(log)
        required = {f"{label}_c{n}" for label in ("branch", "branches", "commit", "history") for n in (1, 4)}
        measured = performance.get("measurements")
        valid = (performance.get("build") == target and isinstance(measured, dict)
                 and measured.keys() == required | {"clone_c1"}
                 and all(isinstance(row, dict) and row.get("n") == (12 if key == "clone_c1" else 80)
                         and all(type(row.get(field)) in (int, float) and row[field] >= 0
                                 for field in ("p50_ms", "p95_ms")) for key, row in measured.items())
                 and (ce or performance.get("server_binary_sha256") == report["candidate"]["binary_sha256"]))
        check(results, "performance", target, code == 0 and valid, str(log.relative_to(args.output)), command_exit=code)
    else:
        check(results, "performance", target, None, None, "Enable with --performance using the same CPU and topology.")

    return examples, schemas


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ce-base", required=True, help="Disposable stock CE instance")
    parser.add_argument("--ce-actors", required=True, type=Path, help="Actor directory used by paired_fixture.py")
    parser.add_argument("--ce-qa-group", required=True, help="Disposable stock group owned by the auth actor")
    parser.add_argument("--ce-qa-group-visibility", choices=("public", "private"), default="public")
    parser.add_argument("--upstream", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="New directory outside the source tree")
    parser.add_argument("--declarations", required=True, type=Path, help="Pinned QA metadata and dry-run directory")
    parser.add_argument("--round", required=True, choices=("A", "B"))
    parser.add_argument("--run-id", required=True, help="Candidate lab run ID")
    parser.add_argument("--performance", action="store_true")
    args = parser.parse_args()
    browser = os.environ.get("QA_BROWSER", "chrome")
    if browser not in ("chrome", "firefox"):
        parser.error("QA_BROWSER must be chrome or firefox")
    args.output, args.upstream, args.ce_actors = (path.resolve() for path in (args.output, args.upstream, args.ce_actors))
    args.ce_base = args.ce_base.rstrip("/")
    if git(args.upstream, "rev-parse", "HEAD") != PIN:
        parser.error("Expected the pinned FOSS checkout")
    if not valid_run_id(args.run_id):
        parser.error("Expected a candidate run ID of 1 to 48 lowercase letters or digits")
    if args.output.is_relative_to(ROOT) or args.output.is_relative_to(args.upstream):
        parser.error("Keep evidence outside both source checkouts")
    if git(args.upstream, "status", "--porcelain", "--untracked-files=no", "--", "qa"):
        parser.error("Expected the clean pinned FOSS QA source")
    server_revision = verified_revision()
    try:
        declarations, sources = qa_report.declarations(args.declarations, args.upstream)
        plan = qa_report.selection(declarations)
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(f"Cannot prepare the pinned QA selection ({type(error).__name__})")
    owner = read_json(args.ce_actors / "auth.json")
    if not all(owner.get(key) for key in ("username", "token", "password")):
        parser.error("auth.json requires a test username, token and password")
    status, version = api(args.ce_base, owner["token"], "/version")
    revision = version.get("revision", "") if status == 200 else ""
    if (status != 200 or version.get("version") != "19.6.2" or version.get("enterprise") is not False
            or not re.fullmatch("[0-9a-f]{7,40}", revision) or not PIN.startswith(revision)):
        parser.error("CE /api/v4/version does not identify the pinned FOSS 19.6.2 build")
    with open(smoke.BINARY, "rb") as binary:
        digest = hashlib.file_digest(binary, "sha256").hexdigest()
    server_tree = subprocess.check_output(["git", "-C", ROOT, "ls-tree", "-r", server_revision, "--", *SERVER_SOURCE])
    report = {"forge": {"revision": server_revision, "binary_sha256": digest,
                        "server_tree_sha256": hashlib.sha256(server_tree).hexdigest(),
                        "source_dirty": bool(git(ROOT, "status", "--porcelain", "--untracked-files=no"))},
              "ce": {"source_revision": PIN, "api_revision": version["revision"], "version": version["version"]},
              "results": []}
    if report["forge"]["source_dirty"]:
        parser.error("Record paired evidence from a clean GitCrab checkout")
    report.update(candidate={"run_id": args.run_id, "revision": report["forge"]["revision"],
                             "binary_sha256": digest, "ce_revision": PIN, "browser": browser},
                  round=args.round, qa_plan={"declaration_sources": sources, "suites": plan,
                                             "declarations": declarations})
    env = os.environ.copy()
    env["FORGE_BIN"] = smoke.BINARY
    secrets = [value for file in args.ce_actors.glob("*.json")
               for name, value in read_json(file).items() if name in {"token", "password"} and value]
    if admin_token := env.get("GITLAB_QA_ADMIN_ACCESS_TOKEN"):
        secrets.append(admin_token)
    username, token, password = (owner[key] for key in ("username", "token", "password"))
    ce_env = env | {"QA_USERNAME": username, "QA_TOKEN": token, "GITLAB_USERNAME": username,
                    "GITLAB_QA_ACCESS_TOKEN": token, "GITLAB_PASSWORD": password,
                    "BENCH_USER": username, "BENCH_TOKEN": token}
    args.output.mkdir(parents=True)
    results = report["results"]
    fixture = args.output / "paired-fixture.json"
    code = execute([sys.executable, HERE / "paired_fixture.py", "--ce-base", args.ce_base, "--ce-actors", args.ce_actors,
                    "--upstream", args.upstream, "--output", fixture],
                   args.output / "paired-fixture.log", env, secrets)
    pair = read_json(fixture)
    check(results, "paired_fixture", "both", code == 0 and fixture_matches(pair, report["candidate"]), fixture.name,
          command_exit=code, differences=pair.get("differences", []))
    examples, schemas = {}, {}
    for target, settings in (("ce", ce_env), ("forge", env)):
        examples[target], schemas[target] = target_checks(args, target, settings, report, secrets)
    with open(smoke.BINARY, "rb") as binary:
        if (hashlib.file_digest(binary, "sha256").hexdigest() != digest
                or verified_revision() != report["candidate"]["revision"]
                or git(ROOT, "status", "--porcelain", "--untracked-files=no")):
            parser.error("Candidate changed during the paired run")
    report["contracts"] = qa_report.join(declarations, plan, examples, schemas)
    for key, row in declarations.items():
        row["execution"] = {side: report["contracts"]["qa"][key][side] for side in qa_report.TARGETS}
    report["counts"] = {state: sum(row["status"] == state for row in results)
                        for state in ("passed", "failed", "skipped")}
    (args.output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return int(report["counts"]["failed"] > 0)


if __name__ == "__main__":
    sys.exit(main())
