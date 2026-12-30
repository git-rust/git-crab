"""T01 local MR pipeline events on real Git pushes. Never register or claim a runner."""
import argparse
from contextlib import chdir
import http.client
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import ledger
import projects_local as projects
import rest_client as client
import rest_local as local
import rspec
import rspec_ci_settings as setting
import rspec_ci_settings_local as probe
import rspec_mr_pipelines as family

CASES = {key: (profile, skip, list(sources))
         for key, (_, _, profile, skip, sources) in family.MAPPING.items()
         if isinstance(sources, tuple)}
INVALID_CONFIG = ("CI configuration .gitlab-ci.yml: expected a CI YAML mapping: "
                  "mapping values are not allowed in this context at line 1 column 14")
REST = "ci_skip_branch_pipelines_for_mrs"
PIPELINE_FIELDS = ("id", "iid", "project_id", "source", "ref", "sha", "status")
# Only the disposable cluster created by run(). Keep error text and runner details out of the report.
SNAPSHOT = """
WITH project AS (SELECT id,api_id FROM projects WHERE api_id=:'pid'::bigint),
mr AS (SELECT r.id FROM project p JOIN reviews r ON r.project_id=p.id
       WHERE r.iid=:'iid'::bigint AND r.source_branch=:'branch'),
events AS (SELECT e.receipt FROM project p JOIN push_events e ON e.project_id=p.id
           WHERE e.new_oid=:'sha' AND e.branch=:'branch' AND NOT e.tag),
attempts AS (
    SELECT q.finished_at IS NOT NULL AS finished,q.pipeline_id,
      CASE WHEN q.error IS NULL AND q.pipeline_id IS NOT NULL THEN 'created'
           WHEN q.error=:'invalid_config' AND q.pipeline_id IS NULL THEN 'invalid_yaml'
           WHEN q.error='The pipeline did not run. Review the workflow:rules configuration for the pipeline.' THEN 'workflow'
           WHEN q.error='The resulting pipeline would have been empty. Review the rules configuration for the relevant jobs.'
             THEN 'job_rules' ELSE 'other' END AS result
    FROM project p JOIN ci_merge_request_pipeline_requests q ON q.project_id=p.id
    JOIN mr ON mr.id=q.merge_request_id
    WHERE q.sha=:'sha' AND q.branch=:'branch' AND NOT q.user_initiated AND q.target_project_id=p.id),
runs AS (
    SELECT c.id,c.iid,p.api_id project_id,c.source,coalesce(c.merge_request_ref,c.branch) ref,
           c.sha,c.status,c.config_error IS NULL AS valid,
           coalesce(c.config_error=:'invalid_config', false) AS yaml_error,
           (SELECT count(*) FROM ci_jobs j WHERE j.pipeline_id=c.id) job_count,
           CASE WHEN c.source='push' THEN c.push_receipt IN (SELECT receipt FROM events)
                ELSE c.merge_request_id IN (SELECT id FROM mr) END AS linked,
           (SELECT count(*) FROM ci_jobs j WHERE j.pipeline_id=c.id AND j.name='test_job' AND j.status='pending') jobs
    FROM project p JOIN ci_pipelines c ON c.project_id=p.id WHERE c.sha=:'sha')
SELECT json_build_object(
    'events',(SELECT count(*) FROM events),
    'attempts',coalesce((SELECT json_agg(a) FROM attempts a),'[]'),
    'runs',coalesce((SELECT json_agg(r ORDER BY r.id DESC) FROM runs r),'[]'),
    'idle', NOT EXISTS (SELECT FROM ci_project_runners) AND NOT EXISTS
        (SELECT FROM ci_jobs WHERE runner_id IS NOT NULL OR started_at IS NOT NULL));
"""


def check_errors(origin, token, row, sql):
    if row["profile"] != "invalid":
        return
    for run in sql["runs"]:
        ledger.require(type(run["id"]) is int and run["id"] > 0, "invalid pipeline ID")
        detail = local.api(origin, token, f"/projects/{row['pid']}/pipelines/{run['id']}")
        run["detail_matches"] = (ledger.encode([detail.get(k) for k in PIPELINE_FIELDS])
                                 == ledger.encode([run[k] for k in PIPELINE_FIELDS])
                                 and detail.get("yaml_errors") == detail.get("config_error") == INVALID_CONFIG)


def job_matches(profile, run):
    invalid = profile == "invalid"
    count = 0 if invalid else 1
    return (run["valid"] is (not invalid)
            and run["yaml_error"] is invalid and run["status"] == ("failed" if invalid else "pending")
            and type(run["jobs"]) is int and type(run["job_count"]) is int
            and run["jobs"] == run["job_count"] == count
            and (not invalid or run["detail_matches"] is True))


def list_digest(rows):
    return ledger.digest(ledger.encode([{key: item.get(key) for key in PIPELINE_FIELDS} for item in rows]))


def selected(row, sql, api, *, opening=False):
    """No scheduler evidence means blocked, including when no pipeline is expected."""
    ledger.require(sql["idle"] is True and sql["events"] == 1 and len(sql["attempts"]) == 1,
                   "incomplete push or unsafe runner state")
    attempt, = sql["attempts"]
    allowed = {"created", "workflow", "job_rules"}
    if row["profile"] == "invalid":
        allowed.add("invalid_yaml")
    ledger.require(attempt["finished"] is True and attempt["result"] in allowed
                   and (attempt["result"] == "created") == (attempt["pipeline_id"] is not None),
                   "unconfirmed scheduling decision")
    expected = CASES[row["id"]][2]
    want = "workflow" if row["profile"] == "branch" else "created" if family.MR in expected else "job_rules"
    if opening and row["profile"] != "mr" and family.PUSH not in expected:
        expected = [family.PUSH, *expected]
    sources = []
    issues = []
    for run in sql["runs"]:
        source = run["source"]
        ledger.require(source in (family.MR, family.PUSH) and run["sha"] == row["sha"]
                       and run["project_id"] == row["pid"] and type(run["id"]) is int and run["id"] > 0,
                       "unexpected pipeline")
        sources.append(source)
        ref = row["branch"] if source == family.PUSH else f"refs/merge-requests/{row['iid']}/head"
        if run["ref"] != ref or run["linked"] is not True:
            issues.append("ref")
        if not job_matches(row["profile"], run):
            issues.append("job")
    linked = [run["id"] for run in sql["runs"] if run["source"] == family.MR]
    if linked != ([] if attempt["pipeline_id"] is None else [attempt["pipeline_id"]]):
        issues.append("mr_link")
    ledger.require(isinstance(api, list) and all(isinstance(item, dict) for item in api), "missing list")
    listed = list_digest(api)
    if listed != list_digest(sql["runs"]):
        issues.append("rest")
    if sorted(sources) != sorted(expected):
        issues.append("sources")
    if attempt["result"] != want:
        issues.append("decision")
    return dict(rest_sha256=listed, pipeline_iids=[run["iid"] for run in sql["runs"]],
                decision=attempt["result"], expected_decision=want, sources=sources,
                pipeline_ids=[run["id"] for run in sql["runs"]], differences=sorted(set(issues)),
                snapshot_sha256=ledger.digest(ledger.encode(sql)))


def snapshot(env, row):
    ledger.hexadecimal(row["sha"], 40)
    command = ["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-d", env["DATABASE_URL"]]
    command.extend(["-v", f"invalid_config={INVALID_CONFIG}"])
    for key in ("pid", "iid", "branch", "sha"):
        command.extend(["-v", f"{key}={row[key]}"])
    for _ in range(40):
        result = subprocess.run(command, input=SNAPSHOT.encode(), env=env, capture_output=True, check=True, timeout=5)
        sql = ledger.decode(result.stdout)
        ledger.require(sql["idle"] is True, "unexpected runner activity")
        if sql["events"] and (not row["iid"] or sql["attempts"] and all(item["finished"] for item in sql["attempts"])):
            break
        time.sleep(0.25)
    return sql


def observe(origin, token, env, row, *, opening=False):
    sql = snapshot(env, row)
    pid, iid, sha = row["pid"], row["iid"], row["sha"]
    mr = local.api(origin, token, f"/projects/{pid}/merge_requests/{iid}")
    ledger.require(mr["iid"] == iid and mr["sha"] == sha and mr["source_branch"] == row["branch"]
                   and mr["target_branch"] == "main" and mr["state"] == "opened", "stale MR")
    check_errors(origin, token, row, sql)
    listed = local.api(origin, token, f"/projects/{pid}/pipelines?sha={sha}")
    return selected(row, sql, listed, opening=opening)


def before_mr(row, sql, api):
    """MR-only workflow deliberately has no initial branch pipeline."""
    ledger.require(sql["events"] == 1 and not sql["attempts"] and sql["idle"] is True,
                   "missing branch processing evidence")
    if row["profile"] == "mr":
        ledger.require(api == [] and sql["runs"] == [], "unexpected branch pipeline")
    else:
        ledger.require(len(api) == len(sql["runs"]) == 1, "missing branch pipeline")
        run, = sql["runs"]
        ledger.require(run["source"] == family.PUSH and run["ref"] == row["branch"]
                       and run["sha"] == row["base"] and run["project_id"] == row["pid"]
                       and run["linked"] is True and job_matches(row["profile"], run)
                       and ledger.encode([api[0].get(k) for k in PIPELINE_FIELDS])
                       == ledger.encode([run[k] for k in PIPELINE_FIELDS]), "no branch control")
    return dict(processed=True, count=len(api), rest_sha256=list_digest(api),
                snapshot_sha256=ledger.digest(ledger.encode(sql)))


def git_push(origin, token, repo, branch, message):
    git = local.git_ops
    env = git._environment(repo)
    git._local(repo, env, "add", ".")
    git._local(repo, env, "commit", "-m", message)
    sha = git._local(repo, env, "rev-parse", "HEAD").decode("ascii").strip()
    ledger.hexadecimal(sha, 40)
    client.endpoint(origin)
    url = origin.base + "/" + setting.PROJECT + ".git"
    local.remote(origin, token, repo, "push", url, f"HEAD:refs/heads/{branch}")
    head = local.remote(origin, token, repo, "ls-remote", "--refs", url, f"refs/heads/{branch}")
    ledger.require(head.strip() == f"{sha}\trefs/heads/{branch}", "Git head mismatch")
    return sha


def workload(origin, token, env, repo, row):
    branch = row["branch"]
    local.git_ops._local(repo, local.git_ops._environment(repo), "switch", "-c", branch, "main")
    yaml = family.config(row["profile"]).encode()
    row["yaml_sha256"] = ledger.digest(yaml)
    (repo / ".gitlab-ci.yml").write_bytes(yaml)
    (repo / "initial.txt").write_text("initial content")
    row["base"] = git_push(origin, token, repo, branch, f"Initial {branch}")
    root = f"/projects/{row['pid']}"
    sql = snapshot(env, dict(row, iid=0, sha=row["base"]))
    prior = local.api(origin, token, root + "/pipelines?sha=" + row["base"])
    check_errors(origin, token, row, sql)
    row["branch_control"] = before_mr(row, sql, prior)
    mr = local.api(origin, token, root + "/merge_requests",
                   dict(source_branch=branch, target_branch="main", title=f"Review {branch}"))
    row["iid"] = mr["iid"]
    ledger.require(type(row["iid"]) is int and row["iid"] > 0, "missing MR")
    row["opening"] = observe(origin, token, env, dict(row, sha=row["base"]), opening=True)
    (repo / "update.txt").write_text("updated content")
    row["sha"] = git_push(origin, token, repo, branch, "Push to existing MR")
    ledger.require(row["sha"] != row["base"], "no revision")
    row["initial"] = observe(origin, token, env, row)


def option(origin, token, pid, uid, queries, phase):
    ledger.require(probe.actor(origin, token) == uid, "wrong actor")
    rows = []
    wanted = phase != "default"
    for mode in (["control", "write", "read"] if phase == "enabled" else ["control", "read"]):
        query = {"control": setting.CONTROL, "read": setting.READ, "write": queries[True]}[mode]
        client.endpoint(origin)
        result = probe.wire.send(origin.base, token, ledger.encode(dict(query=query)))
        item = setting.project(*result, mode, None if mode == "control" else wanted)
        ledger.require(item["status"] == 200 and item["json"] and (mode != "control" or not item["differences"]),
                       "GraphQL control unavailable")
        rows.append(dict(item, mode=mode, document_sha256=ledger.digest(query.encode())))
    info = local.api(origin, token, f"/projects/{pid}")
    ledger.require(info["id"] == pid and info["path_with_namespace"] == setting.PROJECT
                   and info["permissions"]["project_access"]["access_level"] == 50 and info["visibility"] == "private",
                   "wrong project")
    rest = info.get(REST)
    return dict(rows=rows, rest=rest if type(rest) is bool else "missing_or_invalid",
                available=rest is wanted and all(not row["differences"] for row in rows))


def verdict(report):
    ledger.require(set(report["cases"]) == set(CASES) and set(report["options"]) == {"default", "enabled", "restart"},
                   "incomplete run")
    available = all(item["available"] is True for item in report["options"].values())
    for key, (profile, skip, expected) in CASES.items():
        row = report["cases"][key]
        ledger.require(row["id"] == key and row["skip"] is skip and row["profile"] == profile
                       and row["expected"] == expected, "wrong selector")
        phase = "enabled" if skip else "default"
        if skip and not report["options"][phase]["available"]:
            ledger.require(row["outcome"] == "blocked" and "initial" not in row, "missing prerequisite")
            continue
        ledger.require(row["branch_control"]["processed"] is True and "opening" in row
                       and "initial" in row and "restart" in row, "missing readback")
        row["unchanged"] = ledger.encode(row["initial"]) == ledger.encode(row["restart"])
        if not row["unchanged"] or any(row[stage]["differences"] for stage in ("opening", "initial", "restart")):
            row["outcome"] = "difference"
        elif not report["options"][phase]["available"] or (skip and not report["options"]["restart"]["available"]):
            row["outcome"] = "blocked"
        else:
            row["outcome"] = "local_match"
    return "local_match" if available and all(row["outcome"] == "local_match"
                                              for row in report["cases"].values()) else "difference"


def run(report, binary, queries):
    env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "PGSHAREDIR") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    ledger.require(pg.startswith("17."), "PostgreSQL 17 required")
    report.update(stage="postgres", postgres=pg)
    with tempfile.TemporaryDirectory(prefix="t01mr-") as work, chdir(work):
        root = Path(work)
        repo = root / "git"
        repo.mkdir()
        ledger.require(shutil.disk_usage(root).free >= 750 << 20, "insufficient space")
        env.update(HOME=work, TMPDIR=work, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with local.smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            report["stage"] = "account"
            token = local.smoke.run(binary, "create-user", local.OWNER, env=env).stdout.decode().strip()
            with local.smoke.application(root, env, with_process=True, binary=binary) as (base, child):
                origin = local.Local(base, child)
                port = client.endpoint(origin)
                ledger.require(projects.binary_digest(f"/proc/{child.pid}/exe") == report["binary_sha256"],
                               "wrong binary")
                report["stage"] = "project"
                uid = probe.actor(origin, token)
                name = setting.PROJECT.split("/")[1]
                project = local.api(origin, token, "/projects",
                                    dict(name=name, path=name, visibility="private", auto_devops_enabled=False,
                                         initialize_with_readme=False, default_branch="main"))
                pid = project["id"]
                probe.verify(origin, token, uid, pid)
                idle(env)
                local.git_ops._local(repo, local.git_ops._environment(repo), "init", "--template=", "-b", "main")
                (repo / "README.md").write_text("# MR events\n")
                git_push(origin, token, repo, "main", "Initial project")
                for phase in ("default", "enabled"):
                    report["stage"] = phase
                    option_row = option(origin, token, pid, uid, queries, phase)
                    report["options"][phase] = option_row
                    for key, (profile, skip, expected) in CASES.items():
                        if skip != (phase == "enabled"):
                            continue
                        report["stage"] = f"{phase}_{profile}"
                        row = dict(id=key, profile=profile, skip=skip, expected=expected, outcome="blocked",
                                   pid=pid, branch=f"{phase}-{profile}")
                        report["cases"][key] = row
                        if not skip or option_row["available"]:
                            idle(env)
                            workload(origin, token, env, repo, row)
                idle(env)
            ledger.require(child.poll() is not None, "receiver still running")
            report["stage"] = "restart"
            with local.smoke.application(root, env, with_process=True, binary=binary, port=port) as (other, second):
                origin = local.Local(other, second)
                ledger.require(base == other and child.pid != second.pid
                               and projects.binary_digest(f"/proc/{second.pid}/exe") == report["binary_sha256"],
                               "invalid restart")
                report["options"]["restart"] = option(origin, token, pid, uid, queries, "restart")
                for row in report["cases"].values():
                    if "initial" in row:
                        row["restart"] = observe(origin, token, env, row)
                idle(env)
            ledger.require(second.poll() is not None, "receiver still running")
    report.update(stage="done", outcome=verdict(report))


def idle(env):
    query = """SELECT NOT EXISTS (SELECT FROM ci_project_runners)
               AND NOT EXISTS (SELECT FROM ci_jobs WHERE runner_id IS NOT NULL OR started_at IS NOT NULL)"""
    command = ["psql", "-XAtq", "-d", env["DATABASE_URL"], "-c", query]
    ledger.require(subprocess.check_output(command, env=env, stderr=subprocess.PIPE, timeout=5).strip() == b"t",
                   "runner or execution detected")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "binary", "ce-source", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    if (args.out.is_symlink() or args.out.exists() or any(
            args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.scope, args.ce_source))
            or any(os.environ.get(k) for k in ("DATABASE_URL", "FORGE_REPOS", "BASE_URL"))):
        parser.error("use an isolated process and fresh output outside source trees")
    os.umask(0o077)
    report = dict(stage="pins", mode="qa_mr_push_local", paired=False, behavioral_passes=0,
                  outcome="blocked", ce_sha=ledger.CE, resource_blob=setting.BLOB, blocked_legs=list(ledger.LEGS),
                  source_blob=family.BLOB, role="owner", options={}, cases={})
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        ledger.require(projects.binary_digest(binary) == args.binary_sha256, "wrong binary")
        scope, plan = rspec.read_plan(args.scope)
        ledger.require(len(CASES) == 10 and all(plan[key]["ce_blob"] == family.BLOB for key in CASES),
                       "missing QA case")
        queries = setting.documents(args.ce_source, plan)
        report.update(binary_sha256=args.binary_sha256, source_sha=args.source_sha, plan_sha256=scope["plan_sha256"],
                      scope_approved=scope["approved"], scope_gitcrab_sha=scope["gitcrab_sha"],
                      driver_sha256=ledger.digest(Path(__file__).read_bytes()))
        run(report, binary, queries)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError,
            http.client.HTTPException) as error:
        report["outcome"] = "blocked"
        report["failure"] = type(error).__name__
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(report["stage"], report["outcome"])
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    raise SystemExit(main())
