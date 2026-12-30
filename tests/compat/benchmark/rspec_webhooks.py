"""Three translated QA callbacks on disposable GitCrab projects with no external delivery."""
import argparse
from contextlib import ExitStack, chdir
from copy import deepcopy
from datetime import datetime
import http.client
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

import effects
import effects_local
import effects_receiver
import ledger
import rest_client as client
import rest_local as local
import rspec
import rspec_ci_settings_local as owner

SPEC = "./qa/specs/features/api/1_manage/integrations/webhook_events_spec.rb"
BLOB = "001a2d6149de21a00f5af72c775a53fba3bbf9cb"
CASES = {
    "tag_push": (5, 239, "Tag Push Hook", "tag_push_events"),
    "release": (6, 251, "Release Hook", "releases_events"),
    "deployment": (7, 269, "Deployment Hook", "deployment_events"),
}
TAG = "qa-v1"
ENVIRONMENT = "qa-preview"
STAMP = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d"
MILLIS = STAMP + r"\.\d{3}"
OFFSET = r"[+-]\d\d:\d\d"


def anchors(repo, plan):
    def rev(ref):
        return rspec.command(["git", "--no-lazy-fetch", "--no-replace-objects", "rev-parse", ref],
                             repo, None, "git").decode().strip()

    source = "qa/" + SPEC[2:]
    ledger.require(rev("HEAD") == ledger.CE and rev(ledger.CE + ":" + source) == BLOB, "wrong event source")
    result = {}
    for kind, (index, line, _, _) in CASES.items():
        key = f"{SPEC}[1:1:{index}]"
        row = plan[key]
        ledger.require(row["ce_blob"] == BLOB and row["kind"] == "qa" and row["domain"] == "W10"
                       and row["suite"] == "T01" and row["ce_source"] == source+"#L1", "wrong declaration")
        result[kind] = dict(id=key, source=f"{source}#L{line}")
    return result


def date_matches(value, pattern):
    if not isinstance(value, str) or re.fullmatch(pattern, value, re.ASCII) is None:
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def differences(kind, deliveries, project, sha, deployment=None):
    count = 2 if kind == "deployment" else 1
    ledger.require(len(deliveries) == count and all(i["valid"] is True for i in deliveries)
                   and len({item["key"] for item in deliveries}) == count
                   and len({item["attempt"] for item in deliveries}) == count, "missing or repeated callback")
    bodies = [item["body"] for item in deliveries]
    for body in bodies:
        ledger.require(body.get("object_kind") == kind and effects.matches(body.get("project"), project),
                       "unrelated callback")
    event = bodies[0]
    if kind == "tag_push":
        ledger.require(event.get("ref") == "refs/tags/"+TAG and event.get("before") == "0"*40
                       and event.get("after") == event.get("checkout_sha") == sha
                       and [c.get("id") for c in event["commits"]] == [sha], "wrong tag")
        return []
    if kind == "release":
        ledger.require(event.get("tag") == TAG and event.get("action") == "create"
                       and effects.matches(event.get("commit"), dict(id=sha)), "wrong release")
        fields = {"created_at": (event.get("created_at"), MILLIS+"Z"),
                  "released_at": (event.get("released_at"), MILLIS+"Z"),
                  "commit.timestamp": (event["commit"].get("timestamp"), STAMP+OFFSET)}
    else:
        ledger.require(effects.positive(deployment) and {e.get("status") for e in bodies} == {"running", "success"}
                       and all(e.get("deployment_id") == deployment and e.get("ref") == "main"
                               and e.get("environment") == ENVIRONMENT
                               and isinstance(e.get("commit_url"), str)
                               and e["commit_url"].endswith("/-/commit/"+sha) for e in bodies), "wrong deployment")
        success = next(e for e in bodies if e["status"] == "success")
        fields = {"status_changed_at": (success.get("status_changed_at"), MILLIS+OFFSET)}
    return [name for name, (value, pattern) in fields.items() if not date_matches(value, pattern)]


def journal_body(kind, body):
    # The journal masks our synthetic Git author even on the owner's read.
    result = deepcopy(body)
    if kind in ("tag_push", "release"):
        commits = result["commits"] if kind == "tag_push" else [result["commit"]]
        ledger.require(len(commits) == 1 and commits[0]["author"]["email"] == "swapowner@example.invalid",
                       "unexpected Git author")
        commits[0]["author"]["email"] = "[REDACTED]"
    return result


def check_journal(kind, deliveries, rows):
    ledger.require(isinstance(rows, list) and len(rows) == len(deliveries), "missing journal entries")
    previous = None
    by_key = {item["key"]: item["body"] for item in deliveries}
    for row in rows:
        headers = row["request_headers"]
        key = headers["Idempotency-Key"]
        ledger.require(key in by_key and row["trigger"] == kind+"_hooks"
                       and effects.positive(row["id"]) and (previous is None or row["id"] < previous)
                       and row["response_status"] == "200"
                       and headers["X-Gitlab-Token"] == "[REDACTED]"
                       and headers["X-Gitlab-Event"] == CASES[kind][2]
                       and ledger.encode(row["request_data"]) == ledger.encode(journal_body(kind, by_key[key])),
                       "journal and delivery differ")
        del by_key[key]
        previous = row["id"]
    ledger.require(not by_key, "unmatched callback")
    return ledger.digest(ledger.encode(rows))


def fixture(origin, token, sink, kind, root):
    name = "qa-" + kind
    info = local.api(origin, token, "/projects", dict(name=name, path=name, visibility="private",
                     builds_access_level="disabled", auto_devops_enabled=False, initialize_with_readme=False,
                     default_branch="main"))
    pid = info["id"]
    ledger.require(effects.positive(pid) and info["path_with_namespace"] == local.OWNER+"/"+name
                   and info["visibility"] == "private", "wrong project")
    path = f"/projects/{pid}"
    option = CASES[kind][3]
    hook = local.api(origin, token, path+"/hooks", dict(url=sink.url, token=sink.token,
                     push_events=False, issues_events=False, **{option: True}))
    ledger.require(effects.positive(hook.get("id")) and hook["url"] == sink.url and hook["project_id"] == pid
                   and [k for k, v in hook.items() if k.endswith("_events") and v] == [option],
                   "wrong hook")
    repo = root / name
    repo.mkdir()
    git = local.git_ops
    env = git._environment(repo)
    git._local(repo, env, "init", "--template=", "-b", "main")
    (repo / "README.md").write_text("# Project\n")
    git._local(repo, env, "add", ".")
    git._local(repo, env, "commit", "-m", "Prepare project")
    sha = git._local(repo, env, "rev-parse", "HEAD").decode().strip()
    ledger.hexadecimal(sha, 40)
    url = origin.base + "/" + local.OWNER + "/" + name + ".git"
    local.remote(origin, token, repo, "push", url, "HEAD:refs/heads/main")
    observed = local.remote(origin, token, repo, "ls-remote", "--refs", url, "refs/heads/main")
    ledger.require(observed.strip() == sha+"\trefs/heads/main", "wrong branch")
    deployment = None
    if kind == "tag_push":
        tag = local.api(origin, token, path+"/repository/tags", dict(tag_name=TAG, ref="main"))
        ledger.require(tag["name"] == TAG and tag["commit"]["id"] == sha, "wrong tag head")
    elif kind == "release":
        release = local.api(origin, token, path+"/releases", dict(tag_name=TAG, ref="main", name=TAG,
                                                                 description="Release"))
        ledger.require(release["tag_name"] == TAG and release["commit"]["id"] == sha, "wrong release head")
    else:
        local.api(origin, token, path+"/environments", dict(name=ENVIRONMENT, tier="testing"))
        record = local.api(origin, token, path+"/deployments", dict(environment=ENVIRONMENT, ref="main",
                           sha=sha, tag=False, status="running"))
        deployment = record["id"]
        ledger.require(effects.positive(deployment) and record["status"] == "running" and record["sha"] == sha,
                       "wrong running deployment")
        status, _, raw = client.resource_exchange(origin, token, "PUT",
                         f"/api/v4{path}/deployments/{deployment}", dict(status="success"))
        ledger.require(status == 200 and effects.matches(ledger.decode(raw),
                       dict(id=deployment, status="success", sha=sha)), "wrong deployment transition")
    return dict(project=dict(id=pid, name=name), sha=sha, deployment=deployment,
                journal=f"{path}/hooks/{hook['id']}/events")


def observe(origin, token, witnesses, sinks):
    result = {}
    for kind, witness in witnesses.items():
        deliveries = sinks[kind].await_count(0)
        gaps = differences(kind, deliveries, witness["project"], witness["sha"], witness["deployment"])
        rows = local.api(origin, token, witness["journal"])
        digest = check_journal(kind, deliveries, rows)
        result[kind] = dict(deliveries=len(deliveries), differences=gaps, journal=digest)
    return result


def run(report, binary):
    env = {k: os.environ[k] for k in ("PATH", "PGSHAREDIR", "LD_LIBRARY_PATH") if k in os.environ}
    pg = subprocess.check_output(["postgres", "--version"], env=env, text=True).split()[2]
    ledger.require(pg.startswith("17."), "PostgreSQL 17 required")
    report.update(stage="postgres", postgres=pg)
    with tempfile.TemporaryDirectory(prefix="qh-") as tmp, chdir(tmp), ExitStack() as stack:
        root = Path(tmp)
        ledger.require(shutil.disk_usage(root).free >= 750 << 20, "insufficient space")
        sinks = {k: stack.enter_context(effects_receiver.receiver(acknowledge=v[2])) for k, v in CASES.items()}
        env.update(HOME=tmp, TMPDIR=tmp, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        db = stack.enter_context(local.smoke.cluster(root, env))
        env.update(DATABASE_URL=db, FORGE_WEBHOOK_LOCAL_ORIGINS=",".join(s.origin for s in sinks.values()))
        token = local.smoke.run(binary, "create-user", local.OWNER, env=env).stdout.decode().strip()
        port = 0
        witnesses = {}
        for phase in ("initial", "restart"):
            report["stage"] = phase
            with local.smoke.application(root, env, with_process=True, binary=binary, port=port) as (base, child):
                origin = local.Local(base, child)
                ledger.require(effects_local.binary_digest(f"/proc/{child.pid}/exe") == report["binary_sha256"],
                               "wrong server")
                if phase == "initial":
                    port = client.endpoint(origin)
                    uid = owner.actor(origin, token)
                    first = child.pid
                    for kind, sink in sinks.items():
                        report["stage"] = kind
                        witnesses[kind] = fixture(origin, token, sink, kind, root)
                    ledger.require(len({w["project"]["id"] for w in witnesses.values()}) == len(CASES),
                                   "reused project")
                    report["stage"] = "delivery"
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        if effects_local.queue(db, env) == (0, 4):
                            break
                        time.sleep(0.1)
                else:
                    ledger.require(child.pid != first and client.endpoint(origin) == port
                                   and owner.actor(origin, token) == uid, "wrong restart")
                ledger.require(effects_local.queue(db, env) == (0, 4), "incomplete delivery")
                report[phase] = observe(origin, token, witnesses, sinks)
            ledger.require(child.poll() is not None, "server still active")
        ledger.require(effects_local.queue(db, env) == (0, 4)
                       and all(len(sinks[k].items) == v["deliveries"] for k, v in report["restart"].items()),
                       "unexpected retry")
    stable = report["initial"] == report["restart"]
    passed = stable and all(not row["differences"] for row in report["initial"].values())
    report.update(stage="done", unchanged=stable, outcome="local_match" if passed else "difference")



def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "binary", "ce-source", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256", "scope-receipt"):
        parser.add_argument("--"+name, required=True)
    args = parser.parse_args()
    if (args.out.is_symlink() or args.out.exists() or any(
            args.out.resolve().is_relative_to(root.resolve()) for root in (ledger.ROOT, args.scope, args.ce_source))
            or any(os.environ.get(k) for k in ("DATABASE_URL", "FORGE_REPOS", "BASE_URL"))):
        parser.error("use an isolated process and private output")
    report = dict(stage="pins", mode="translated_webhooks", paired=False, behavioral_passes=0,
                  outcome="blocked", ce_sha=ledger.CE, source_blob=BLOB, blocked_legs=list(ledger.LEGS))
    try:
        binary = args.binary.resolve(strict=True)
        ledger.hexadecimal(args.source_sha, 40)
        ledger.hexadecimal(args.binary_sha256)
        ledger.require(effects_local.binary_digest(binary) == args.binary_sha256, "wrong binary")
        lock = ledger.read_file(args.scope, "scope.lock.json")
        ledger.require(ledger.digest(lock) == args.scope_receipt, "wrong scope")
        scope, plan = rspec.read_plan(args.scope)
        ledger.require(ledger.encode(scope) == lock, "scope changed")
        report.update(binary_sha256=args.binary_sha256, source_sha=args.source_sha, plan_sha256=scope["plan_sha256"],
                      scope_approved=scope["approved"], scope_gitcrab_sha=scope["gitcrab_sha"],
                      cases=anchors(args.ce_source, plan), scope_receipt=args.scope_receipt,
                      driver_sha256=ledger.digest(Path(__file__).read_bytes()),
                      receiver_sha256=ledger.digest(Path(effects_receiver.__file__).read_bytes()))
        run(report, binary)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError,
            http.client.HTTPException) as error:
        report["failure"] = type(error).__name__
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(ledger.encode(report).decode().strip())
    return {"local_match": 0, "difference": 1, "blocked": 2}[report["outcome"]]


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
