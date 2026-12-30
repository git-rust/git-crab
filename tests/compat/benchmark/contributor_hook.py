"""R00. Follow a merged contribution into W10 issue callbacks on a private receiver."""
import argparse
from contextlib import ExitStack, chdir
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import ce_sources
import clients
import contributor as c
import contributor_access as member
import contributor_artifacts as artifacts
import contributor_browser as visual
import contributor_ci as protocol
import contributor_commits as commits
import contributor_graphql as graphql
import contributor_local as local
import contributor_mail as notice
import contributor_oci as registry
import contributor_publish as publish
import effects
import effects_local
import effects_receiver as receiver
import ledger
import mail_effects
import reviews
import snapshot

PHASES = ("merged", "reloaded", "after_restart", "after_revoked")
ROUTES = {**effects.ROUTES, "edit": "PUT " + c.ISSUE}
ACTIONS = {
    "merged": ("create", "edit", "read", "hook", "history"),
    "reloaded": ("failed", "resend", "read", "hook", "history"),
    "after_restart": ("denied", "read", "hook", "history"),
    "after_revoked": ("denied", "read", "hook", "history"),
}


def anchors(repo):
    result = {}
    for key in ("hook-filter", "hook-replay", "success", "reused-key"):
        path, line, text = effects.RULES[key]
        body = subprocess.check_output([*ce_sources.git(repo), "show", ledger.CE + ":" + path])
        ledger.require(text in body.decode().splitlines()[line - 1], "changed CE spec")
        result[key] = dict(path=path, line=line, sha256=ledger.digest(body))
    return result


def event(items, count, issue, project, developer, marker):
    c.check(receiver.same(items, count), "W10", "delivery_identity")
    c.check(issue["project_id"] == project, "W10", "target_project")
    c.fields(items[0]["body"], dict(
        object_kind="issue", event_type="issue", project=dict(id=project),
        user=dict(id=developer),
        object_attributes=dict(**issue, action="update", author_id=developer,
                               updated_by_id=developer, confidential=False,
                               title=c.TITLE, state="opened", description=marker),
        changes=dict(description=dict(current=marker)),
    ), "W10", "event_to_issue")


def history(rows, first, statuses, durable):
    c.check(effects.journal(rows, first, statuses), "W10", "delivery_order")
    ids = [row["id"] for row in reversed(rows)]
    c.check(ids[:len(durable)] == durable, "W10", "journal_identity")
    return ids


def start(fault, *, publication=False, mail=False, oci=False, ci=False):
    if ci and not publication or fault == "wrong-ci" and not ci:
        raise ValueError("protocol CI requires publication")
    registry.requested(oci, oci, publication, fault)
    if mail and not publication or fault == "wrong-mail" and not mail:
        raise ValueError("mail requires publication")
    if fault not in ("none", "wrong-issue", "wrong-mail") and not (
        publication and fault in ("wrong-file", "wrong-oci", "wrong-ci", "busy-release")
    ):
        raise ValueError("unapproved callback control")
    result = c.start("none")
    result.update(mode="composed_contributor_hook", outcome="blocked",
                  hooks=dict(fault=fault, steps=[], verified=[], requested_routes=[], checkpoints=[]))
    if publication:
        result["mode"] = "composed_publication_hook"
        result["hooks"]["delivered"] = {}
    if ci:
        result["ci"] = protocol.start()
    if oci:
        result["oci"] = registry.start()
    if mail:
        result["mail"] = dict(verified=[], steps=[], requested_routes=[])
    return result


def marker(merged, publication, fault):
    text = "Merged commit " + merged
    if publication is None:
        return text
    c.check(publication.merged == merged, "W09", "published_revision")
    filename = publish.BASELINE if fault == "wrong-file" else publish.BINARY
    return text + " package " + ledger.digest(publication.files[filename])


def linked(result):
    publication = result["publication"]
    c.check(publication["merge_sha"] == result["commits"]["merged"], "W09", "published_revision")
    if result["with_lfs"]:
        c.check(publication["sha256"] == result["attachment_sha256"], "W08", "published_attachment")
    delivered = result["hooks"]["delivered"]
    c.check(set(delivered) == set(PHASES), "W10", "missing_delivery")
    for label, phase in publish.Observer.labels.items():
        c.check(delivered[label] == publication["linked_sha256"][phase], "W10", "event_to_package")


def summarize(result):
    sections = [result, result["hooks"]]
    if "ci" in result:
        sections.append(result["ci"])
    if "commit_reads" in result:
        sections.append(result["commit_reads"])
    if "artifact_lifecycle" in result:
        sections.append(result["artifact_lifecycle"])
    if "publication" in result:
        sections.append(result["publication"])
    if "mail" in result:
        sections.append(result["mail"])
    for section in sections:
        section["requested_routes"] = sorted({row["route"] for row in section["steps"]})


class Observer:
    def __init__(self, report, sink, counts, mail=None, oci=None):
        self.oci = oci
        self.mail = mail
        self.report, self.sink, self.counts = report, sink, counts
        self.durable = []
        fault = "busy-release" if report.get("fault") == "busy-release" else "none"
        self.publisher = publish.Observer(fault) if "delivered" in report else None

    def request(self, kind, *, name=None, actor=c.OWNER, data=None, status=200, **ids):
        method, path = ROUTES[kind].split()
        row = self.api.call("W04" if kind in ("edit", "read") else "W10", name or kind,
                            actor, method, path, data, status=status, **ids)
        c.check(self.sink.token.encode() not in ledger.encode(row), "W10", "masked_receipt")
        if status >= 400:
            c.check(isinstance(row, dict) and bool(row.get("message") or row.get("error")),
                    "W04", "denial_body")
        return row

    def receipts(self, count):
        items = self.sink.await_count(count)
        event(items, count, self.issue, self.pid, self.developer, self.marker)
        return items[0]

    def queue(self, expected):
        for _ in range(41):
            actual = self.counts()
            if actual == expected:
                return
            time.sleep(0.1)
        raise c.Handoff("W10", "delivery_queue")

    def capture(self, journey):
        self.issue = journey.issue.copy()
        self.pid, self.developer = journey.values["id"], journey.actors[c.DEV]
        self.marker = marker(journey.merged, self.publisher.publication if self.publisher else None,
                             self.report["fault"])
        self.queue((0, 0))
        opts = dict(url=self.sink.url, token=self.sink.token, issues_events=True, push_events=False)
        row = self.request("create", data=opts, status=201)
        c.check(isinstance(row, dict) and effects.positive(row.get("id")), "W10", "hook_id")
        self.hook = row["id"]
        self.api.values["hook_id"] = self.hook
        chosen = journey.decoy if self.report["fault"] == "wrong-issue" else self.issue
        edited = self.request("edit", actor=c.DEV, data=dict(description=self.marker),
                              issue_iid=chosen["iid"])
        c.fields(edited, dict(**chosen, description=self.marker), "W04", "edit_accepted")
        self.receipts(1)

    def resume(self):
        first = self.receipts(2)
        self.queue((0, 1))
        rows = self.request("history", name="failed")
        self.durable = history(rows, first, ["503"], self.durable)
        receipt = self.request("resend", data={}, status=201, hook_log_id=self.durable[0])
        c.fields(receipt, dict(response_status=200), "W10", "resend_ack")

    def verify(self, label):
        initial = label == "merged"
        expected = (1, 0) if initial else (0, 2)
        self.queue(expected)
        issue = self.request("read")
        c.fields(issue, dict(**self.issue, title=c.TITLE, description=self.marker, state="opened",
                            author=dict(id=self.developer)), "W04", "effect_persistence")
        hook = self.request("hook")
        c.fields(hook, dict(id=self.hook, url=self.sink.url, issues_events=True, push_events=False),
                 "W10", "recipient")
        rows = self.request("history")
        attempts = 1 if initial else 3
        first = self.receipts(attempts)
        if self.publisher:
            # event() already verified the entire marker against the delivered body and change.
            value = first["body"]["object_attributes"]["description"].rsplit(" ", 1)[-1]
            ledger.hexadecimal(value)
            self.report["delivered"][label] = value
        statuses = [] if initial else ["200", "503"]
        self.durable = history(rows, first, statuses, self.durable)
        self.report["checkpoints"].append(dict(phase=label, attempts=attempts, pending=expected[0],
                                               journal_oldest_first=list(reversed(statuses))))
        self.report["verified"].append(label)

    def __call__(self, label, journey, origin, tokens, proc, root):
        c.check(self.report["verified"] + [label] == list(PHASES[:len(self.report["verified"])+1]),
                "W10", "phase_order")
        if self.publisher:
            # Verify the release first. The callback stops this process on the first phase.
            self.publisher(label, journey, origin, tokens, proc, root)
        if self.oci:
            self.oci(label, self.publisher.publication, origin, tokens, proc)
        if self.mail:
            fault = "wrong-file" if self.report["fault"] == "wrong-mail" else "none"
            self.mail(label, journey, origin, marker(journey.merged, self.publisher.publication, fault))
        self.api = c.Journey(self.report, journey.routes)
        self.api.phase("hook." + label, journey.request)
        self.api.values = journey.values.copy()
        if label == "merged":
            self.capture(journey)
        else:
            current = marker(journey.merged, self.publisher.publication if self.publisher else None,
                             self.report["fault"])
            c.check((journey.issue, journey.values["id"], journey.actors[c.DEV], current)
                    == (self.issue, self.pid, self.developer, self.marker), "W10", "changed_target")
            self.api.values["hook_id"] = self.hook
            if label == "reloaded":
                self.resume()
            else:
                self.request("edit", name="denied", actor=c.DEV,
                             data=dict(description="Rejected " + label), status=404)
        self.verify(label)
        if label == "merged":
            # W10 drops the first acknowledgement only after the verified sender has stopped.
            proc.terminate()
            proc.wait(timeout=5)
            self.sink.release.set()


def complete(result):
    hooks = result["hooks"]
    if "member_reads" in result:
        member.complete(result)
    selectors = [f"hook.{phase}.{action}" for phase in PHASES for action in ACTIONS[phase]]
    c.check([row["selector"] for row in hooks["steps"]] ==
            [f"{key}.{i}" for i, key in enumerate(selectors, 1)], "W10", "callback_sequence")
    c.check(hooks["verified"] == list(PHASES), "W10", "missing_checkpoint")
    if result["mode"] == "composed_publication_hook":
        publish.complete(result["publication"])
        linked(result)
        if "mail" in result:
            notice.complete(result["mail"], hooks["delivered"]["merged"], PHASES)
            result["remaining"].remove("mail")
            result["remaining"].append("other_notifications")
        if "oci" in result:
            registry.complete(result["oci"], result["publication"], PHASES)
            result["remaining"].remove("OCI")
            result["remaining"].append("GitLab_registry")
        if "ci" in result:
            # A failed handoff must not mask an incomplete contribution.
            c.validate(result)
            protocol.complete(result["ci"], result["publication"], result["commits"])
            if "artifact_lifecycle" in result:
                artifacts.complete(result["artifact_lifecycle"], result["publication"])
            if "commit_reads" in result:
                commits.complete(result["commit_reads"])
        result["remaining"].remove("release")
        result["remaining"].remove("packages")
        result["remaining"].extend(["other_package_formats", "release_policy", "restored_publication"])
    c.check(hooks["fault"] == "none", "W10", "unexpected_control_success")
    c.finish(result)
    result["remaining"].remove("webhook")
    result["remaining"].append("other_webhooks")


def run(args, result):
    result["hooks"]["sources"] = anchors(args.ce_source)
    lifecycle = None
    if getattr(args, "commit_reads", False):
        result["commit_reads"] = commits.start(args.ce_source, args.fault)
    if getattr(args, "artifact_lifecycle", False):
        fault = "wrong-retained-file" if args.fault == "wrong-retained-file" else "none"
        result["artifact_lifecycle"] = artifacts.start(args.ce_source, fault)
        lifecycle = artifacts.Probe(result["artifact_lifecycle"])
    if "ci" in result:
        result["ci"]["sources"] = protocol.sources(args.ce_source)
    if "oci" in result:
        registry.oci.verify_tools(args)
    if args.mail:
        result["mail"]["sources"] = mail_effects.sources(args.ce_source)
    if args.publication:
        result["publication_sources"] = publish.anchors(args.ce_source)
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    binary = args.binary.resolve(strict=True)
    if clients.digest(binary) != args.binary_sha256:
        raise ValueError("binary mismatch")
    git_cli = ["git", "-C", ledger.ROOT]
    driver = subprocess.check_output([*git_cli, "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output([*git_cli, "status", "--porcelain", "--", "tests/compat/benchmark",
                                     "tests/compat/db_swap", "tests/smoke.py", "tests/scenarios.tsv"])
    matrix = clients.compile_matrix(args.ce_source)
    if matrix["clients"]["git.http"]["state"] != "local_driver":
        raise RuntimeError("unsupported Git client")
    result["with_lfs"] = args.lfs
    if args.lfs:
        tool = matrix["tools"]["git-lfs"]
        if not tool or tool["version"] != matrix["clients"]["git.lfs"]["tools"]["git-lfs"]:
            raise RuntimeError("unsupported Git LFS client")
        result["lfs_client"] = tool
        result["remaining"].remove("LFS")
        result["remaining"].append("isolated_transfer_LFS")
    specs = reviews.catalog(args.ce_source)
    review_anchors = {key: specs[key]["selector"] for key in ("create", "detail", "comment", "reply", "resolve", "merge")}
    result.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256,
                  driver_sha=driver, driver_dirty=bool(dirty), review_sources=review_anchors,
                  client=matrix["tools"]["git"], verified=[], no_ci=[])
    documents = None
    if getattr(args, "graphql_scope", None) is not None:
        result["stage"] = "graphql_sources"
        documents = graphql.prepare(args.graphql_scope, args.scope_receipt, args.ce_source, args.fault, result)
    browser_lock = None
    if getattr(args, "browser_scope", None) is not None:
        result["stage"] = "ui_sources"
        browser_lock = visual.prepare(args.browser_scope, args.scope_receipt, args.ce_source, result)
    result["stage"] = "scratch"
    if shutil.disk_usage(tempfile.gettempdir()).free < 655*1024**2:
        raise ValueError("insufficient scratch")
    result["stage"] = "database"
    with tempfile.TemporaryDirectory(prefix="r00h-") as raw, chdir(raw):
        root = Path(raw)
        env = {k: os.environ[k] for k in ("PATH", "PGSHAREDIR") if k in os.environ}
        env.update(HOME=raw, TMPDIR=raw, TZ="UTC", LC_ALL="C", FORGE_GRAVATAR_ENABLED="false",
                   PGHOST=str(root/"socket"), PGDATABASE="postgres", PGCONNECT_TIMEOUT="2",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        with ExitStack() as stack, receiver.receiver() as sink, local.t05.smoke.cluster(root, env) as dsn:
            env["FORGE_WEBHOOK_LOCAL_ORIGINS"] = sink.origin
            query = "SELECT current_setting('data_directory'), current_setting('listen_addresses'), current_setting('server_version_num')"
            metadata = snapshot.invoke(env, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", query).decode().strip()
            data, listener, version = metadata.split("|")
            if data != str(root/"pg") or listener or not 170000 <= int(version) < 180000:
                raise ValueError("unexpected PostgreSQL")
            result["postgres"] = version
            env["DATABASE_URL"] = dsn

            def counts():
                return effects_local.queue(dsn, env)

            mail = None
            if args.mail:
                mail = stack.enter_context(notice.receiver(root, result["mail"], binary, env))
            oci = registry.Observer(args, result["oci"], root, env) if "oci" in result else None
            observer = Observer(result["hooks"], sink, counts, mail, oci)
            visit = observer
            if browser_lock is not None:
                scan = visual.browser.observer(binary, result["browser"])
                visit = visual.combine(scan, observer, result)
            if documents is not None:
                visit = graphql.combine(documents, visit, result)
            if getattr(args, "member_reads", False):
                result["member_reads"] = []
                visit = member.combine(visit)
            if "commit_reads" in result:
                visit = commits.combine(visit)
            local.exercise(root, env, binary, result, observer=visit, lifecycle=lifecycle)
            # Bound the no-extra-event assertion by the final application shutdown.
            observer.queue((0, 2))
            if mail:
                mail.verify()
        observer.receipts(3)
    if browser_lock is not None:
        visual.validate(result, browser_lock)
    if documents is not None:
        graphql.validate(result)
    complete(result)
    if documents is not None:
        graphql.wire.apply_outcome(result)
    if browser_lock is not None:
        result["remaining"].remove("UI")
        result["remaining"].append("other_UI_states_roles_and_clients")
        if result["browser"]["different"] and result["outcome"] == "local_match":
            result.update(outcome="difference", failure=dict(owner="T04", step=result["browser"]["different"][0]))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("binary", "ce-source", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--lfs", action="store_true", help="Include an inert attachment via the pinned git-lfs.")
    parser.add_argument("--member-reads", action="store_true", help="check contributor LFS reads from empty stores")
    parser.add_argument("--publication", action="store_true", help="bind the event to a released package file")
    parser.add_argument("--mail", action="store_true", help="check a local mention before and after revocation")
    parser.add_argument("--graphql-scope", type=Path, help="use a private F01 scope for GraphQL reads")
    parser.add_argument("--browser-scope", type=Path, help="use a private F01 scope for Chromium reads")
    parser.add_argument("--scope-receipt", help="independently recorded SHA-256 of scope.lock.json")
    parser.add_argument("--protocol-ci", action="store_true", help="check a synthetic coordinator handoff")
    parser.add_argument("--commit-reads", action="store_true", help="reconcile commit, MR and push pipeline reads")
    parser.add_argument("--artifact-lifecycle", action="store_true", help="check the package after CI archive removal")
    parser.add_argument("--distribution", type=Path)
    parser.add_argument("--skopeo", type=Path)
    parser.add_argument("--fault", choices=("none", "wrong-issue", "wrong-file", "wrong-mail", "wrong-oci", "wrong-ci",
                                            "wrong-graphql", "wrong-retained-file", "wrong-commit", "busy-release"),
                        default="none")
    args = parser.parse_args()
    try:
        oci = registry.requested(args.distribution, args.skopeo, args.publication, args.fault)
    except ValueError as exc:
        parser.error(str(exc))
    if args.commit_reads and not args.protocol_ci or args.fault == "wrong-commit" and not args.commit_reads:
        parser.error("use --commit-reads with --protocol-ci and --publication")
    if (args.artifact_lifecycle and not args.protocol_ci
            or args.fault == "wrong-retained-file" and not args.artifact_lifecycle):
        parser.error("use --artifact-lifecycle with --protocol-ci and --publication")
    if args.fault == "wrong-graphql" and args.graphql_scope is None:
        parser.error("use --graphql-scope with --fault wrong-graphql")
    if args.graphql_scope is not None and (
        not args.publication or not args.scope_receipt or args.out.resolve().is_relative_to(args.graphql_scope.resolve())
        or args.browser_scope is not None and args.browser_scope.resolve() != args.graphql_scope.resolve()
    ):
        parser.error("use --graphql-scope with --publication, a common scope, its receipt and external output")
    if (args.graphql_scope is None and (args.browser_scope is None) != (args.scope_receipt is None)
            or args.browser_scope is not None and (not args.publication or args.out.resolve().is_relative_to(
                args.browser_scope.resolve()))):
        parser.error("use --browser-scope with --scope-receipt, --publication and output outside the scope")
    if args.member_reads and not (args.publication and args.lfs):
        parser.error("use --member-reads with --publication and --lfs")
    if args.mail and not args.publication or args.fault == "wrong-mail" and not args.mail:
        parser.error("use --publication with --mail and --fault wrong-mail")
    if args.protocol_ci and not args.publication or args.fault == "wrong-ci" and not args.protocol_ci:
        parser.error("use --publication with --protocol-ci and --fault wrong-ci")
    if args.fault in ("wrong-file", "busy-release") and not args.publication:
        parser.error("use --publication with --fault "+args.fault)
    if (args.out.resolve().is_relative_to(ledger.ROOT) or args.out.resolve().is_relative_to(args.ce_source.resolve())
            or args.out.exists() or args.out.is_symlink()
            or any(name in os.environ for name in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS"))):
        parser.error("use an isolated process and fresh output outside both source trees")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, local.interrupt)
    # The observer controls change a single read and keep callback inputs intact.
    callback_fault = "none" if args.fault in ("wrong-graphql", "wrong-retained-file", "wrong-commit") else args.fault
    result = start(callback_fault, publication=args.publication, mail=args.mail, oci=oci, ci=args.protocol_ci)
    with args.out.open("xb") as output:
        try:
            run(args, result)
        except c.Handoff as exc:
            result.update(outcome="difference", failure=dict(owner=exc.owner, step=exc.step))
        except local.t05.Difference as exc:
            result.update(outcome="difference", failure=dict(owner="W03", step=str(exc)))
        except (Exception, KeyboardInterrupt) as exc:
            result["lab_error"] = type(exc).__name__
        summarize(result)
        output.write(ledger.encode(result))
    print("R00 contributor callback", result["stage"], result["outcome"], "paired legs blocked")
    return {"local_match": 0, "difference": 1, "blocked": 2}[result["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
