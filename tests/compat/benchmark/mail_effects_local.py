"""W10. A private notification workflow over REST, HTML, sendmail and loopback SMTP."""
import argparse
from contextlib import chdir
import os
from pathlib import Path
from queue import Empty
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time

import clients
import clients_git as t05
import contributor
import effects
import inventory
import ledger
import mail_effects as mail
import mail_effects_smtp as smtp
import rest_local
import snapshot

QUERY = """
SELECT row_to_json(q) FROM (
 SELECT d.id AS qid, d.author AS actor, d.username AS recipient, p.api_id AS pid,
 d.issue_iid AS iid, d.issue_note_id AS note, d.event, d.mentioned, d.attempts,
 d.sent_at IS NOT NULL AS sent, d.next_attempt IS NOT NULL AS pending, e.state,
 e.object_id, e.object_kind AS target, encode(e.payload_sha256,'hex') AS digest
 FROM notification_deliveries d JOIN projects p ON d.project_id=p.id
 LEFT JOIN delivery_effects e ON e.queue_id=d.id AND e.destination='mail'
 ORDER BY d.id) q
"""


def sql(env, query):
    return snapshot.invoke(env, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", query).splitlines()


def start():
    return dict(mode="local_notification_mail", stage="preflight", outcome="blocked",
                ce_sha=ledger.CE, paired=False, behavioral_passes=0, component_votes=0,
                blocked_legs=list(ledger.LEGS), steps=[], requested_routes=[], html=[], queue=[],
                attempts=[], remaining=["inbound", "service_desk", "bounce", "merge_requests",
                                        "browser_javascript", "work_item_rendering", "group_settings", "performance"])


class Run:
    def __init__(self, report, items, env, tokens):
        self.report, self.items, self.env, self.tokens = report, items, env, tokens
        self.ids, self.notes, self.records = [], [], []
        self.pid = self.iid = self.todo = None

    def request(self, name, kind, role="owner", data=None, expected=200):
        route = mail.ROUTES[kind]
        method, path = route.split()
        if ":" in path:
            ledger.require(effects.positive(self.pid), "missing project")
            path = path.replace(":id", str(self.pid))
        if ":" in path:
            ledger.require(effects.positive(self.iid), "missing issue")
            path = re.sub(":(issue_iid|noteable_id|subscribable_id)", str(self.iid), path)
        ledger.require(re.fullmatch(r"/[0-9a-z_/]+", path) and self.origin.verify(), "invalid target")
        code, headers, body = t05.client.request(
            self.origin.base, self.tokens[role], method, path, data, timeout=12)
        selector = self.report["stage"] + "." + name
        ledger.token(selector)
        self.report["steps"].append(dict(selector=selector, role=role, route=route, status=code))
        mail.check(code == expected and headers["Content-Type"] == "application/json", name + "_status")
        if expected >= 400:
            mail.check(isinstance(body, dict) and bool(body.get("message") or body.get("error")),
                       "denial_body")
        return body

    def setup(self):
        names = {"owner": mail.OWNER, "member": mail.MEMBER, "outsider": mail.OTHER}
        people = {}
        for role, username in names.items():
            user = self.request(role, "user", role)
            mail.fields(user, dict(username=username), "fixture_user")
            mail.check(effects.positive(user.get("id")) and not user.get("is_admin"), "fixture_role")
            people[role] = user["id"]
        mail.check(len(set(people.values())) == 3, "unique_users")
        self.author = people["owner"]
        project = self.request("private", "project", data=dict(name=mail.PROJECT, path=mail.PROJECT,
            visibility="private", builds_access_level="disabled", auto_devops_enabled=False,
            initialize_with_readme=False), expected=201)
        mail.fields(project, dict(visibility="private", path_with_namespace=mail.OWNER+"/"+mail.PROJECT),
                    "fixture_project")
        self.pid = project["id"]
        granted = self.request("grant", "membership",
                               data=dict(user_id=people["member"], access_level=30), expected=201)
        mail.fields(granted, dict(id=people["member"], access_level=30), "developer_role")
        self.request("private_settings", "update", "outsider", dict(level="watch"), 404)
        self.level("participating")
        issue = self.request("mention", "issue", data=dict(title=mail.TITLE, description=mail.MENTION),
                             expected=201)
        self.iid = issue["iid"]
        self.issue = contributor.identity(issue, "W04")
        self.url = self.origin.base + mail.path_for(self.iid, "work_items")
        mail.fields(issue, dict(title=mail.TITLE, project_id=self.pid, web_url=self.url), "target_issue")

    def level(self, level):
        changed = self.request("set_" + level, "update", "member", dict(level=level))
        mail.fields(changed, dict(level=level), "updated_level")

    def note(self, name, body, *, notify=True):
        added = self.request(name, "note", data=dict(body=body), expected=201)
        mail.fields(added, dict(body=body, author=dict(id=self.author)), "note_body")
        mail.check(effects.positive(added.get("id")), "note_id")
        if notify:
            self.notes.append(added["id"])

    def verify(self, name, level, password):
        prefs = self.request(name+".prefs", "prefs", "member")
        mail.fields(prefs, dict(level=level), "level_persistence")
        issue = self.request(name+".issue", "read", "member")
        mail.fields(issue, dict(**self.issue, subscribed=True, title=mail.TITLE, web_url=self.url),
                    "subscription")
        todos = self.request(name+".todo", "todos", "member")
        mail.check(isinstance(todos, list) and len(todos) == 1, "one_mention")
        mail.fields(todos[0], dict(project=dict(id=self.pid), target=self.issue, target_type="Issue",
                    state="pending", target_url=self.url, body=mail.TITLE, action_name="mentioned",
                    author=dict(id=self.author)), "todo_identity")
        if self.todo is None:
            self.todo = todos[0].get("id")
        mail.check(effects.positive(self.todo) and todos[0]["id"] == self.todo, "same_todo")
        for role in ("owner", "outsider"):
            mail.check(self.request(name+"."+role+"_todos", "todos", role) == [], "todo_recipient")
        statuses = mail.browser(self.origin, password, self.pid, self.iid, level)
        self.report["html"].append(dict(checkpoint=name, level=level, statuses=statuses))

    def observe(self, name, *, receipt=False, retry=False):
        if receipt:
            try:
                self.records.append(self.items.get(timeout=12))
            except Empty as exc:
                raise TimeoutError("no local delivery") from exc
        for _ in range(45):
            rows = [ledger.decode(row) for row in sql(self.env, QUERY)]
            if len(rows) == 1 + len(self.notes) and all(row["attempts"] > 0 for row in rows):
                if retry or rows[0]["state"] != "retry":
                    break
            time.sleep(0.1)
        self.ids = mail.validate(rows, self.ids, self.pid, self.iid, self.notes, retry)
        mail.check(self.items.empty(), "extra_delivery")
        if receipt:
            n = len(self.records) - 1
            mail.letter(self.records[n], n, self.origin.base, self.iid, rows[-1],
                        self.notes[-1] if self.notes else None)
            self.report["attempts"].append(dict(phase=name, response=smtp.REPLIES[n],
                                                reason=self.records[n]["reason"]))
        for index, row in enumerate(rows):
            accepted = index if retry else index+1
            mail.check(row["digest"] == self.records[accepted]["digest"], "changed_payload")
        self.report["queue"].append(dict(checkpoint=name, states=[r["state"] for r in rows],
                                         attempts=[r["attempts"] for r in rows]))

    def exercise(self, phase, password):
        if phase == "queued":
            self.setup()
            self.observe("deferred", receipt=True, retry=True)
            self.origin.child.terminate()
            self.origin.child.wait(timeout=5)
        elif phase == "retry":
            self.observe("replayed", receipt=True)
            self.verify("active", "participating", password)
            self.request("private_subscription", "subscribe", "outsider", {}, 404)
            self.note("ambiguous", mail.NOTES[0])
            self.observe("lost_ack", receipt=True)
            self.level("disabled")
            self.note("suppressed", "No mail", notify=False)
            self.observe("muted")
        else:
            self.observe("restored")
            self.verify("muted", "disabled", password)
            self.level("participating")
            for action, expected in (("unsubscribe", False), ("subscribe", True)):
                row = self.request(action, action, "member", {}, 201)
                mail.fields(row, dict(**self.issue, subscribed=expected), "subscription_change")
                if not expected:
                    self.note("opted_out", "Unsubscribed", notify=False)
                    self.observe("opted_out")
            self.note("fresh", mail.NOTES[1])
            self.observe("fresh", receipt=True)
            self.verify("resumed", "participating", password)


def run(args, result):
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    binary = args.binary.resolve(strict=True)
    ledger.require(clients.digest(binary) == args.binary_sha256, "binary mismatch")
    git = ["git", "-C", ledger.ROOT]
    driver = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output([*git, "status", "--porcelain", "--", "tests/compat/benchmark",
                                     "tests/compat/db_swap", "tests/smoke.py", "tests/scenarios.tsv"])
    ledger.require(set(mail.ROUTES.values()) <= set(inventory.catalogs({})[0]["rest"]), "unknown route")
    result.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                  driver_sha=driver, driver_dirty=bool(dirty), sources=mail.sources(args.ce_source))
    result["stage"] = "database"
    with tempfile.TemporaryDirectory(prefix="w10m-") as raw, chdir(raw):
        root = Path(raw)
        env = {k: os.environ[k] for k in ("PATH", "PGSHAREDIR") if k in os.environ}
        env.update(HOME=raw, TMPDIR=raw, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   PGHOST=str(root/"socket"), PGDATABASE="postgres", PGCONNECT_TIMEOUT="2",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        with smtp.receiver(root) as (program, items), t05.smoke.cluster(root, env) as dsn:
            query = "SELECT current_setting('data_directory'), current_setting('listen_addresses'), current_setting('server_version_num')"
            data, listener, version = sql(env, query)[0].decode().split("|")
            ledger.require(data == str(root/"pg") and not listener and 170000 <= int(version) < 180000,
                           "unexpected PostgreSQL")
            result["postgres"] = version
            env.update(DATABASE_URL=dsn, FORGE_SENDMAIL=program)
            tokens = {}
            for role, name in (("owner", mail.OWNER), ("member", mail.MEMBER), ("outsider", mail.OTHER)):
                tokens[role] = snapshot.invoke(env, str(binary), "create-user", name).decode().strip()
                snapshot.invoke(env, str(binary), "set-primary-email", name, name+"@example.invalid")
            ledger.require(all(tokens.values()) and len(set(tokens.values())) == 3, "invalid fixture")
            password = secrets.token_urlsafe(32)
            snapshot.invoke(env, str(binary), "set-password", mail.MEMBER, data=(password+"\n").encode())
            scenario = Run(result, items, env, tokens)
            processes, ports = set(), (0, 0)
            for phase in mail.PHASES:
                result["stage"] = phase
                with t05.serve(binary, root, env, ports) as (child, ports, _):
                    ledger.require(child.pid not in processes and clients.digest(f"/proc/{child.pid}/exe")
                                   == args.binary_sha256, "unexpected process")
                    processes.add(child.pid)
                    scenario.origin = rest_local.Local(f"http://127.0.0.1:{ports[0]}", child)
                    scenario.exercise(phase, password)
                ledger.require(child.poll() is not None, "server did not stop")
            scenario.observe("stopped")
        mail.check(items.empty(), "late_mail")
    mail.check(len(result["attempts"]) == 4 and len(result["html"]) == 3, "incomplete_run")
    result.update(stage="finished", outcome="local_match")


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("binary", "ce-source", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--binary-sha256", required=True)
    args = parser.parse_args()
    if (args.out.resolve().is_relative_to(ledger.ROOT) or args.out.resolve().is_relative_to(args.ce_source.resolve())
            or args.out.exists() or args.out.is_symlink()
            or any(name in os.environ for name in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS",
                                                   "FORGE_SENDMAIL", "SMTP_HOST", "MAIL_URL"))):
        parser.error("use an isolated process and fresh output outside both source trees")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    result = start()
    with args.out.open("xb") as output:
        try:
            run(args, result)
        except contributor.Handoff as exc:
            result.update(outcome="difference", failure=dict(owner=exc.owner, step=exc.step))
        except (Exception, KeyboardInterrupt) as exc:
            result["lab_error"] = type(exc).__name__
        result["requested_routes"] = sorted({row["route"] for row in result["steps"]})
        output.write(ledger.encode(result))
    print("W10 local notification", result["stage"], result["outcome"], "paired legs blocked")
    return {"local_match": 0, "difference": 1, "blocked": 2}[result["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
