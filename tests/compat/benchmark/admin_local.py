#!/usr/bin/env python3
"""W11. Instance administration on a private GitCrab and PostgreSQL 17."""
import argparse
from contextlib import chdir
from dataclasses import dataclass
import hashlib
import http.client
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile

import ce_sources
import inventory
import ledger
import rest_client
import rest_local
import snapshot

SETTINGS = "/application/settings"
COUNTERS = "/application/statistics"
WORKERS = "/admin/worker_status"
AUDIT = "/audit_events"
LIMIT = "default_projects_limit"
THEME = "default_syntax_highlighting_theme"
CREATION = "default_project_creation"
COUNT_FIELDS = {"users", "active_users", "groups", "projects", "issues", "notes", "milestones",
                "merge_requests", "snippets", "forks", "ssh_keys"}
SOURCES = {
    "lib/api/settings.rb": {67: "optional :default_project_creation", 87: "optional :default_projects_limit",
                            417: "optional :default_syntax_highlighting_theme"},
    "spec/requests/api/settings_spec.rb": {100: "default_syntax_highlighting_theme", 421: "default_projects_limit: 3",
        422: "default_project_creation: 2", 498: "default_syntax_highlighting_theme: 2",
        573: "default_projects_limit", 574: "DEVELOPER_PROJECT_ACCESS", 648: "default_syntax_highlighting_theme"},
    "spec/requests/api/statistics_spec.rb": {21: "/application/statistics", 46: ":forbidden",
                                            74: "ANALYZE", 94: "count.to_s"},
    "app/models/application_setting.rb": {1399: "default_syntax_highlighting_theme", 1401: "greater_than: 0"},
    "app/models/group.rb": {1007: "super || ::Gitlab::CurrentSettings.default_project_creation"},
    "lib/gitlab/access.rb": {33: "DEVELOPER_PROJECT_ACCESS = 2", 193: "'developer' => DEVELOPER_PROJECT_ACCESS"},
    "lib/api/entities/application_statistics.rb": {},
    "spec/fixtures/api/schemas/statistics.json": {},
}
REMAINDER = ["ce_runtime", "transfer", "signup", "abuse", "queued_jobs", "maintenance", "admin_ui",
             "group_analytics", "project_analytics", "contributions", "time_windows", "value_streams",
             "flags", "templates", "non_http_clients", "optional_services", "residual_source_reconciliation",
             "performance"]


class Difference(Exception):
    """Fixed local assertion identifiers only."""


def check(ok, label):
    if not ok:
        raise Difference(label)


def references(repo):
    def read(rev):
        return subprocess.check_output([*ce_sources.git(repo), "show", ledger.CE+":"+rev],
                                       stderr=subprocess.DEVNULL, timeout=15)

    head = subprocess.check_output([*ce_sources.git(repo), "rev-parse", "HEAD"], text=True).strip()
    if head != ledger.CE or read("VERSION").strip() != b"19.6.2":
        raise ValueError("unapproved CE tree")
    rows = {}
    for path, anchors in SOURCES.items():
        data = read(path)
        lines = data.decode().splitlines()
        if any(text not in lines[line-1] for line, text in anchors.items()):
            raise ValueError("missing CE anchor")
        if path.endswith("statistics.json") and set(ledger.decode(data)["required"]) != COUNT_FIELDS:
            raise ValueError("unexpected statistics schema")
        if path.endswith("application_statistics.rb") and set(re.findall(r"expose :(\w+)", data.decode())) != COUNT_FIELDS:
            raise ValueError("unexpected statistics entity")
        rows[path] = dict(sha256=ledger.digest(data), lines=sorted(anchors))
    return rows


@dataclass(frozen=True)
class Local(rest_local.Local):
    stage: str
    steps: list
    routes: set

    def observed(self, method, route, status, body):
        path = re.sub(r"^/(projects|users)/[1-9][0-9]*(?=/|$)", r"/\1/:id", route)
        path = re.sub(r"/issues/[1-9][0-9]*/notes$", "/issues/:noteable_id/notes", path)
        key = method+" "+path
        extension = route in ("/-/health", "/-/readiness", AUDIT, WORKERS)
        if not extension and key not in self.routes:
            raise ValueError("unmapped request")
        selector = self.stage+"."+method.lower()+"."+re.sub("[^a-z_]+", ".", path).strip(".")
        if route == SETTINGS and method == "PUT":
            selector += "."+next(name for name in (LIMIT, THEME, CREATION) if name in body)
        selector += "."+str(len(self.steps)+1)
        ledger.token(selector)
        row = dict(route=None if extension else key, selector=selector, status=status)
        if extension:
            row["extension"] = key
        self.steps.append(row)


def call(app, token, route, *, method="GET", body=None, status=200):
    """One bounded request to an owned loopback listener. No redirects."""
    is_health = route in ("/-/health", "/-/readiness")
    if not route.startswith("/") or route.startswith("//") or ".." in route or is_health and token:
        raise ValueError("invalid fixture route")
    headers = {"PRIVATE-TOKEN": token} if token else {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    client = http.client.HTTPConnection("127.0.0.1", rest_client.endpoint(app), timeout=12)
    try:
        client.request(method, route if is_health else "/api/v4"+route,
                       body=ledger.encode(body) if body is not None else None, headers=headers)
        response = client.getresponse()
        raw = response.read(rest_client.BOUND+1)
        check(len(raw) <= rest_client.BOUND, "body_size")
        app.observed(method, route, response.status, body)
        if status is None:
            return response.status
        check(response.status == status, "unexpected_http_status")
        if status != 200 and status != 201:
            return status
        if route == "/-/health":
            check(raw == b"GitLab OK" and response.headers.get_content_type() == "text/plain", "health")
            return status
        if route in (COUNTERS, AUDIT, "/-/readiness"):
            check(response.headers.get("Cache-Control") == "no-store", "cache_policy")
        check(response.headers.get_content_type() == "application/json", "not_json")
        return ledger.decode(raw)
    finally:
        client.close()


def denied(app, member):
    results = [call(app, member, path, status=403) for path in (SETTINGS, COUNTERS, AUDIT, WORKERS)]
    results.append(call(app, member, SETTINGS, method="PUT", body={LIMIT: 77}, status=403))
    return results


def overview(app, member, admin):
    call(app, "", "/-/health")
    ready = call(app, "", "/-/readiness")
    check(ready["database"] is True and ready["storage"] is True, "readiness")
    version = call(app, member, "/version")
    check(version == call(app, member, "/metadata") and version["version"] == "19.6.2"
          and version["revision"] == ledger.CE[:11] and version["enterprise"] is False, "metadata")
    workers = call(app, admin, WORKERS)
    check(isinstance(workers["queues"], dict) and workers["queues"], "worker_summary")
    return dict(member_denied=denied(app, member), health=200, ready=True, metadata_matches_ce_pin=True,
                queue_count=len(workers["queues"]))


def statistics(data, *, users, projects=0, groups=0, issues=0, notes=0, milestones=0, blocked=0):
    expected = dict.fromkeys(COUNT_FIELDS, "0")
    expected.update(users=str(users), active_users=str(users-blocked), projects=str(projects),
                    groups=str(groups), issues=str(issues), notes=str(notes), milestones=str(milestones))
    check(data == expected, "counter_shape_or_value")
    return expected


def account(app, admin, token, limit, groups):
    identity = call(app, token, "/user")
    row = call(app, admin, f"/users/{identity['id']}")
    check(row["id"] == identity["id"] and row["is_admin"] is False and row["can_create_group"] is groups
          and type(row["projects_limit"]) is int and row["projects_limit"] == limit, "account_defaults")
    return identity["id"]


def changes(app, admin):
    return [row["details"]["fields"] for row in call(app, admin, AUDIT)
            if row["details"]["custom_message"] == "settings"]


def policy(app, admin):
    before = call(app, admin, SETTINGS)
    check(type(before[LIMIT]) is int and before[LIMIT] == 100000 and before["can_create_group"] is True,
          "initial_settings")
    patch = {LIMIT: 0, "can_create_group": False}
    for _ in range(2):
        check(call(app, admin, SETTINGS, method="PUT", body=patch) == {**before, **patch}, "settings_write")
        check(call(app, admin, SETTINGS) == {**before, **patch}, "settings_readback")
    call(app, admin, SETTINGS, method="PUT", body={LIMIT: -1, "can_create_group": True}, status=400)
    check(call(app, admin, SETTINGS) == {**before, **patch}, "invalid_write_committed")
    events = changes(app, admin)
    check(len(events) == 1 and sorted(events[0]) == sorted(patch), "settings_audit")
    return dict(accepted=2, invalid=400, audited=1)


def creation_policy(app, admin):
    before = call(app, admin, SETTINGS)
    status = call(app, admin, SETTINGS, method="PUT", body={CREATION: 2}, status=None)
    after = call(app, admin, SETTINGS)
    check({k: v for k, v in after.items() if k != CREATION} ==
          {k: v for k, v in before.items() if k != CREATION}, "creation_unrelated_setting")
    check(status in (200, 400, 422), "creation_route_error")
    return dict(present_before=CREATION in before, status=status, developer=type(after.get(CREATION)) is int
                and after[CREATION] == 2)


def issue_checks(app, admin, env):
    initial = call(app, admin, SETTINGS)
    check(type(initial[LIMIT]) is int and initial[LIMIT] == 0 and initial["can_create_group"] is False,
          "settings_not_persisted")
    audits = changes(app, admin)
    check(sum(sorted(fields) == sorted([LIMIT, "can_create_group"]) for fields in audits) == 1, "audit_drift")
    check(type(initial[THEME]) is int and initial[THEME] in (1, 2), "missing_theme")
    creation = initial.get(CREATION)
    valid = type(creation) is int and creation in range(5)
    if valid:
        check(creation == 2, "creation_not_persisted")
    results = []
    for _ in range(2):
        code = call(app, admin, SETTINGS, method="PUT", body={THEME: 2}, status=None)
        check(code in (200, 400, 422), "theme_route_error")
        current = call(app, admin, SETTINGS)
        sql = pg(env, "SELECT default_syntax_highlighting_theme FROM instance_settings")
        check(type(current[THEME]) is int and current[THEME] in (1, 2)
              and str(current[THEME]).encode() == sql, "theme_storage")
        check(type(current[LIMIT]) is int and current[LIMIT] == 0 and current["can_create_group"] is False,
              "policy_drift")
        check(current.get(CREATION) == creation, "unrelated_setting_changed")
        results.append(dict(status=code, persisted=current[THEME]))
    invalid = call(app, admin, SETTINGS, method="PUT", body={THEME: 0}, status=None)
    check(invalid in (400, 422) and call(app, admin, SETTINGS) == current, "invalid_theme_applied")
    valid_writes = all(entry == dict(status=200, persisted=2) for entry in results)
    return dict(limit_audit_count=1, project_creation_field="integer" if valid else ("invalid" if CREATION in initial else "missing"),
                theme_put=results, theme_before=initial[THEME], invalid_theme_status=invalid,
                invalid_theme_control="observed" if valid_writes else "blocked_by_valid_write")


def seed(app, member, learner):
    def post(token, route, data, status=201):
        return call(app, token, route, method="POST", body=data, status=status)

    post(learner, "/groups", dict(path="blockedgroup", name="blockedgroup"), 403)
    post(learner, "/projects", dict(name="blockedproject"), 403)
    group = post(member, "/groups", dict(name="analytics", path="analytics", visibility="private"))
    check(group["project_creation_level"] in {"maintainer", "developer", "noone", "owner", "administrator"}, "group_default")
    project = post(member, "/projects", dict(name="sample", visibility="private", initialize_with_readme=False))
    path = f"/projects/{project['id']}"
    issue = post(member, path+"/issues", {"title": "Synthetic counter"})
    post(member, path+f"/issues/{issue['iid']}/notes", {"body": "One note"})
    post(member, path+"/milestones", {"title": "One milestone"})
    return group["project_creation_level"]


def create(env, binary, name):
    return snapshot.invoke(env, str(binary), "create-user", name).decode().strip()


def exercise(root, env, binary, result):
    admin = create(env, binary, "operator")
    member = create(env, binary, "member")
    check(admin and member and admin != member, "synthetic_actors")
    previous, port = None, 0
    routes = set(inventory.catalogs({})[0]["rest"])
    counts = dict(users=3, groups=1, projects=1, issues=1, notes=1, milestones=1)
    for stage in ("initial", "restart"):
        result["stage"] = stage
        row = result[stage] = {}
        with rest_local.smoke.application(root, env, binary=binary, port=port, with_process=True) as (base, child):
            app = Local(base, child, stage, result["steps"], routes)
            with Path(f"/proc/{child.pid}/exe").open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != result["binary_sha256"]:
                    raise ValueError("wrong server")
            port = rest_client.endpoint(app)
            if previous:
                check(previous.poll() is not None and child.pid != previous.pid, "missing_restart")
            previous = child
            call(app, admin, SETTINGS, status=403)
            snapshot.invoke(env, str(binary), "grant-instance-admin", "operator")
            try:
                row["overview"] = overview(app, member, admin)
                if stage == "initial":
                    row["baseline"] = statistics(call(app, admin, COUNTERS), users=2)
                    row["settings"] = policy(app, admin)
                    row["creation"] = creation_policy(app, admin)
                    learner = create(env, binary, "learner")
                    check(learner and learner not in (admin, member), "synthetic_learner")
                    row["group_default"] = seed(app, member, learner)
                account(app, admin, member, 100000, True)
                uid = account(app, admin, learner, 0, False)
                row["counts"] = statistics(call(app, admin, COUNTERS), **counts)
                row["controls"] = issue_checks(app, admin, env)
                if stage == "initial":
                    call(app, admin, f"/users/{uid}/block", method="POST", status=201)
                    row["blocked_counts"] = statistics(call(app, admin, COUNTERS), **counts, blocked=1)
                    call(app, admin, f"/users/{uid}/unblock", method="POST", status=201)
                    statistics(call(app, admin, COUNTERS), **counts)
                else:
                    check(row["controls"]["theme_before"] == result["initial"]["controls"]["theme_put"][-1]["persisted"],
                          "theme_changed_on_restart")
                    check(row["counts"] == result["initial"]["counts"], "counter_restart")
                    call(app, admin, f"/users/{uid}", method="PUT", body={"projects_limit": 1})
                    account(app, admin, learner, 1, False)
                    call(app, learner, "/projects", method="POST", body={"name": "allowed"}, status=201)
                    call(app, learner, "/projects", method="POST", body={"name": "another"}, status=403)
                    row["final_counts"] = statistics(call(app, admin, COUNTERS), **{**counts, "projects": 2})
            finally:
                snapshot.invoke(env, str(binary), "revoke-instance-admin", "operator")
            row["revoked"] = call(app, admin, SETTINGS, status=403)


def environment(root):
    env = {k: os.environ[k] for k in ("PATH", "PGSHAREDIR") if k in os.environ}
    env.update(HOME=str(root), TMPDIR=str(root), LC_ALL="C", TZ="UTC", FORGE_GRAVATAR_ENABLED="false",
               PGHOST=str(root/"socket"), PGDATABASE="postgres", PGCONNECT_TIMEOUT="2",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    return env


def pg(env, query):
    return snapshot.invoke(env, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", query).strip()


def verify_database(root, env):
    version = pg(env, "SHOW server_version_num").decode()
    if (pg(env, "SHOW data_directory") != os.fsencode(root / "pg") or pg(env, "SHOW listen_addresses")
            or not version.isdigit() or not 170000 <= int(version) < 180000):
        raise ValueError("unexpected PostgreSQL")
    return version


def differences(result):
    issues = []
    first = result["initial"]
    controls = [result[stage]["controls"] for stage in ("initial", "restart")]
    if (first["creation"] != dict(present_before=True, status=200, developer=True)
            or first["group_default"] != "developer"
            or any(control["project_creation_field"] != "integer" for control in controls)):
        issues.append(794)
    writes = [write for control in controls for write in control["theme_put"]]
    if len(writes) != 4 or any(write != dict(status=200, persisted=2) for write in writes):
        issues.append(838)
    return issues


def plan():
    return dict(stage="preflight", paired=False, behavioral_passes=0, ce_sha=ledger.CE, residual_coverage="open",
                blocked_legs=list(ledger.LEGS), residuals=REMAINDER.copy(), mode="single_engine",
                steps=[], requested_routes=[], differences=[])


def run(args, result):
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    binary = args.binary.resolve(strict=True)
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != args.binary_sha256:
            raise ValueError("binary mismatch")
    git = ["git", "-C", ledger.ROOT]
    driver = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output([*git, "status", "--porcelain", "--", "tests/compat/benchmark",
                                     "tests/compat/db_swap", "tests/smoke.py", "tests/scenarios.tsv"])
    result.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                  driver_sha=driver, driver_dirty=bool(dirty), evidence=references(args.ce_source))
    result["stage"] = "scratch"
    if shutil.disk_usage(tempfile.gettempdir()).free < 655*1024**2:
        raise ValueError("insufficient scratch")
    result["stage"] = "database"
    with tempfile.TemporaryDirectory(prefix="w11-") as raw, chdir(raw):
        root = Path(raw)
        env = environment(root)
        with rest_local.smoke.cluster(root, env) as dsn:
            result["postgres"] = verify_database(root, env)
            env["DATABASE_URL"] = dsn
            exercise(root, env, binary, result)
    result["differences"] = differences(result)
    result["stage"] = "finished"


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def exit_code(result):
    if result["stage"] != "finished":
        return 2
    return 1 if result["differences"] else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("binary", "ce-source", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--binary-sha256", required=True)
    args = parser.parse_args()
    if (args.out.resolve().is_relative_to(ledger.ROOT) or args.out.resolve().is_relative_to(args.ce_source.resolve())
            or args.out.exists() or args.out.is_symlink()
            or any(name in os.environ for name in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS"))):
        parser.error("use an isolated process and fresh output outside both source trees")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    result = plan()
    with args.out.open("xb") as output:
        try:
            run(args, result)
        except Difference as exc:
            result["failed_check"] = str(exc)
        except (Exception, KeyboardInterrupt) as exc:
            result["fault"] = type(exc).__name__
        result["requested_routes"] = sorted({row["route"] for row in result["steps"] if row["route"]})
        output.write(ledger.encode(result))
    print("W11", result["stage"], len(result["steps"]), "steps, paired legs blocked")
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
