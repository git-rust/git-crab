"""Read, set, restart and restore the MR pipeline skip setting without scheduling jobs."""
import argparse
from contextlib import chdir
import http.client
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import journey_graphql_local as wire
import ledger
import projects_local as projects
import rest_client as client
import rest_local as local
import rspec
import rspec_ci_settings as setting

STEPS = {
    "initial": (("owner_read", "control", None), ("default", "read", False),
                ("enable", "write", True), ("enabled", "read", True)),
    "restart": (("owner_restart", "control", None), ("persisted", "read", True),
                ("disable", "write", False), ("restored", "read", False)),
}
GATE = "only_allow_merge_if_pipeline_succeeds"
SUCCESS = "onlyAllowMergeIfPipelineSucceeds"
GATE_QUERY = ('query { project(fullPath: "' + setting.PROJECT + '") { fullPath '
              + SUCCESS + ' ciCdSettings { ' + setting.FIELD + ' } } }')
GATE_IDS = [key for key, (_, _, _, skip, expected) in setting.family.MAPPING.items()
            if skip and isinstance(expected, str)]
GATE_STEPS = (("default", "GET", False), ("enable", "PUT", True), ("enabled", "GET", True),
              ("persisted", "GET", True), ("disable", "PUT", False), ("restored", "GET", False))


def boolean(node, key):
    if not isinstance(node, dict) or key not in node:
        return "absent"
    value = node[key]
    return value if type(value) is bool else "wrong_type"


def gate_requests(origin, token, pid, phase, rows):
    # Hold the skip setting on while testing the additional success requirement.
    for name, method, wanted in (GATE_STEPS[:3] if phase == "initial" else GATE_STEPS[3:]):
        payload = {GATE: wanted} if method == "PUT" else None
        status, headers, raw = client.resource_exchange(origin, token, method, f"/api/v4/projects/{pid}", payload)
        node = ledger.decode(raw)
        ledger.require(isinstance(node, dict) and headers.get("content-type", "").partition(";")[0] == "application/json"
                       and (status == 200 or (method == "PUT" and status in (400, 422))), "unavailable project API")
        row = dict(step=name, method=method, wanted=wanted, status=status, rest=boolean(node, GATE),
                   project=type(node.get("id")) is int and node["id"] == pid
                   and node.get("path_with_namespace") == setting.PROJECT)
        if method == "GET":
            client.endpoint(origin)
            code, media, body = wire.send(origin.base, token, ledger.encode(dict(query=GATE_QUERY)))
            ledger.require(code == 200 and isinstance(body, dict) and (media or "").partition(";")[0]
                           in ("application/json", "application/graphql-response+json"), "unavailable GraphQL endpoint")
            data = body.get("data")
            project = data.get("project") if isinstance(data, dict) else None
            project = project if isinstance(project, dict) else {}
            row.update(graphql=boolean(project, SUCCESS), skip=boolean(project.get(setting.SETTINGS), setting.FIELD),
                       valid=body.get("errors", []) == [] and project.get("fullPath") == setting.PROJECT)
        rows.append(row)


def gate_verdict(rows):
    ledger.require(len(rows) == len(GATE_STEPS), "incomplete success requirement")
    matches = True
    for row, (name, method, wanted) in zip(rows, GATE_STEPS, strict=True):
        ledger.require(row["step"] == name and row["method"] == method and row["wanted"] is wanted,
                       "unexpected success setting step")
        if row["status"] != 200 or row["project"] is not True or row["rest"] is not wanted:
            matches = False
        if method == "GET" and (row["valid"] is not True or row["graphql"] is not wanted or row["skip"] is not True):
            matches = False
    return "local_match" if matches else "difference"


def actor(origin, token):
    row = local.api(origin, token, "/user")
    ledger.require(row["username"] == local.OWNER and row.get("is_admin", False) is False
                   and type(row["id"]) is int and row["id"] > 0, "wrong actor")
    return row["id"]


def verify(origin, token, uid, pid):
    ledger.require(actor(origin, token) == uid and type(pid) is int and pid > 0, "wrong fixture")
    root = f"/projects/{pid}"
    info = local.api(origin, token, root)
    ledger.require(info["id"] == pid and info["path_with_namespace"] == setting.PROJECT
                   and info["visibility"] == "private" and info["namespace"]["kind"] == "user"
                   and info["namespace"]["full_path"] == local.OWNER
                   and info["permissions"]["project_access"]["access_level"] == 50, "not project owner")
    for path in ("/pipelines", "/jobs"):
        ledger.require(local.api(origin, token, root + path) == [], "nonempty CI fixture")


def requests(origin, token, queries, phase, rows):
    for name, mode, wanted in STEPS[phase]:
        document = queries[wanted] if mode == "write" else setting.READ if mode == "read" else setting.CONTROL
        client.endpoint(origin)
        payload = ledger.encode(dict(query=document))
        status, media, body = wire.send(origin.base, token, payload)
        record = setting.project(status, media, body, mode, wanted)
        rows.append(dict(record, step=name, mode=mode, wanted=wanted, document_sha256=ledger.digest(document.encode())))
        ledger.require(status in (200, 400, 422) and record["json"], "unavailable GraphQL endpoint")
        if mode == "control":
            ledger.require(not record["differences"], "CI settings control unavailable")


def verdict(rows):
    expected = (*STEPS["initial"], *STEPS["restart"])
    ledger.require(len(rows) == len(expected), "missing observations")
    for row, (name, mode, wanted) in zip(rows, expected, strict=True):
        ledger.require(row["step"] == name and row["mode"] == mode and row["wanted"] is wanted
                       and row["status"] in (200, 400, 422) and row["json"] is True, "invalid observation")
        if mode == "control":
            ledger.require(not row["differences"] and type(row["observed"]) is bool, "unverified owner")
        elif not row["differences"]:
            ledger.require(row["status"] == 200 and row["observed"] is wanted, "invalid match")
    ledger.require(rows[0]["observed"] is rows[4]["observed"], "unrelated setting changed")
    return "difference" if any(r["differences"] for r in rows) else "local_match"


def run(report, binary, queries):
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    ledger.require(pg.startswith("17."), "PostgreSQL 17 required")
    report.update(stage="postgres", postgres=pg)
    with tempfile.TemporaryDirectory(prefix="t01ci-") as work, chdir(work):
        root = Path(work)
        ledger.require(shutil.disk_usage(root).free >= 750 << 20, "insufficient space")
        env.update(HOME=work, TMPDIR=work, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with local.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            report["stage"] = "account"
            token = local.smoke.run(binary, "create-user", local.OWNER, env=env).stdout.decode().strip()
            port = 0
            for phase in STEPS:
                report["stage"] = phase
                with local.smoke.application(root, env, with_process=True, binary=binary, port=port) as (base, child):
                    origin = local.Local(base, child)
                    ledger.require(projects.binary_digest(f"/proc/{child.pid}/exe") == report["binary_sha256"],
                                   "wrong binary")
                    if phase == "initial":
                        report["stage"] = "private_project"
                        port = client.endpoint(origin)
                        previous = child.pid
                        uid = actor(origin, token)
                        name = setting.PROJECT.split("/")[1]
                        info = local.api(origin, token, "/projects",
                                         dict(name=name, path=name, visibility="private", auto_devops_enabled=False,
                                              initialize_with_readme=False, default_branch="main"))
                        pid = info["id"]
                    else:
                        ledger.require(previous != child.pid and client.endpoint(origin) == port, "invalid restart")
                    report["stage"] = phase + "_owner"
                    verify(origin, token, uid, pid)
                    report["stage"] = phase + "_graphql"
                    if phase == "initial":
                        requests(origin, token, queries, phase, report["rows"])
                    if "success" in report:
                        report["stage"] = phase + "_success"
                        gate_requests(origin, token, pid, phase, report["success"]["rows"])
                    if phase == "restart":
                        report["stage"] = phase + "_graphql"
                        requests(origin, token, queries, phase, report["rows"])
                    report["stage"] = phase + "_idle"
                    verify(origin, token, uid, pid)
                    report["idle_checks"].append(phase)
                ledger.require(child.poll() is not None, "receiver still running")
    ledger.require(report["idle_checks"] == list(STEPS), "unverified idle state")
    outcome = verdict(report["rows"])
    if "success" in report:
        gate = report["success"]
        gate["outcome"] = gate_verdict(gate["rows"])
        if gate["outcome"] != "local_match":
            outcome = "difference"
    report.update(stage="done", outcome=outcome)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "binary", "ce-source", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--require-success", action="store_true",
                        help="also exercise the mandatory pipeline setting for the three MR gating examples")
    args = parser.parse_args()
    if (args.out.is_symlink() or args.out.exists() or any(
            args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.scope, args.ce_source))
            or any(os.environ.get(k) for k in ("DATABASE_URL", "FORGE_REPOS", "BASE_URL"))):
        parser.error("use an isolated process and fresh output outside source trees")
    os.umask(0o077)
    report = dict(stage="pins", mode="qa_setting_owner", paired=False, behavioral_passes=0,
                  outcome="blocked", ce_sha=ledger.CE, resource_blob=setting.BLOB, blocked_legs=list(ledger.LEGS),
                  source_blob=setting.family.BLOB, references=setting.REFERENCES, role="owner",
                  dependent_ids=setting.DEPENDENTS, idle_checks=[], rows=[])
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        ledger.require(projects.binary_digest(binary) == args.binary_sha256, "wrong binary")
        scope, plan = rspec.read_plan(args.scope)
        queries = setting.documents(args.ce_source, plan)
        report.update(binary_sha256=args.binary_sha256, source_sha=args.source_sha, plan_sha256=scope["plan_sha256"],
                      scope_approved=scope["approved"], scope_gitcrab_sha=scope["gitcrab_sha"],
                      driver_sha256=ledger.digest(Path(__file__).read_bytes()),
                      helper_sha256=ledger.digest(Path(setting.__file__).read_bytes()))
        if args.require_success:
            ledger.require(len(GATE_IDS) == 3 and set(GATE_IDS) < set(setting.DEPENDENTS), "gate selection drift")
            report["success"] = dict(dependent_ids=GATE_IDS, rows=[], outcome="blocked", mr_attempts=0,
                                     document_sha256=ledger.digest(GATE_QUERY.encode()),
                                     resource=setting.RESOURCE+"#L379", field=GATE)
        run(report, binary, queries)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError,
            http.client.HTTPException) as error:
        report["outcome"] = "blocked"
        report["failure"] = type(error).__name__
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(ledger.encode(report).decode().strip())
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    raise SystemExit(main())
