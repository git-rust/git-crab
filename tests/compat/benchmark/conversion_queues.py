"""D05. Reconcile retained Sidekiq business effects with the E8 fence and CI history."""
from collections import Counter
import re

import conversion_ci as ci
import ledger

FILES = {"names", "ready", "retry", "retry.raw", "schedule", "schedule.raw"}
ARCHIVE = "Ci::ArchiveTraceWorker"
POLL = "Authz::ProjectAuthorizations::RefreshWorker"
MAIL = "ActiveJob::QueueAdapters::SidekiqAdapter::JobWrapper"
PREVIEW = "ReactiveCaching::LowUrgencyWorker"
GRANTS = {"AuthorizedProjectUpdate::UserRefreshFromReplicaWorker", "UpdateHighestRoleWorker"}
MAINTENANCE = {"FlushCounterIncrementsWorker", "UpdateProjectStatisticsWorker", "Namespaces::RootStatisticsWorker"}
CLEANUP = {"Ci::StuckBuilds::DropCancelingWorker", "Ci::StuckBuilds::DropRunningWorker",
           "Ci::StuckBuilds::DropScheduledWorker"}
TODOS = {"TodosDestroyer::ConfidentialIssueWorker", "TodosDestroyer::EntityLeaveWorker",
         "TodosDestroyer::PrivateFeaturesWorker", "TodosDestroyer::ProjectPrivateWorker"}


def lines(data):
    ledger.require(not data or data.endswith(b"\n"), "truncated queue export")
    return data.split(b"\n")[:-1]


def timed(files, name):
    raw = files[name+".raw"]
    pairs = lines(raw) if raw != b"\n" else []
    records = lines(files[name])
    ledger.require(raw and len(pairs) == 2*len(records), "incomplete scheduled records")
    jobs = []
    previous = None
    for payload, score, line in zip(pairs[::2], pairs[1::2], records, strict=True):
        row = ledger.decode(line)
        ledger.fields(row, ("job", "due"))
        due = ledger.decode(score)
        order = (due, payload)  # ZRANGE breaks equal scores by the original member bytes.
        ledger.require(type(due) in (float, int) and type(row["due"]) in (float, int)
                       and row["due"] == due and (previous is None or previous < order)
                       and ledger.encode(row["job"]) == ledger.encode(ledger.decode(payload)),
                       "different queue payload, order or due time")
        previous = order
        jobs.append(row["job"])
    return jobs


def preview(job, state, rows, members):
    """Rebuild the form cache keys in tools/e8/ci-preview.jq from frozen identities."""
    project = ci.positive(state["projects"]["git"])
    developer, = (ci.positive(row["user_id"]) for row in members
                  if row["source_id"] == project and row["access_level"] == 30)
    owner = rows[0]
    candidates = [(owner["project_id"], owner["user_id"], owner["sha"], "main")]
    if "git" in state:
        head = state["git"]["main"]
        ledger.hexadecimal(head, 40)
        candidates.extend((project, developer, head, ref) for ref in ("main", "refs/heads/main"))
    for pid, uid, sha, ref in candidates:
        if job["queue"] == "default" and job["args"] in (
            ["Ci::PipelineCreation::FindPipelineInputsService", f"{pid}|{uid}|web|{ref}", sha],
            ["Ci::ListConfigVariablesService", f"{pid}-{uid}", sha, ref],
        ):
            return True
    return False


def disposition(job, state, rows, identities):
    kind, args = job["class"], job["args"]
    ledger.require(isinstance(args, list), "missing scheduled arguments")
    if kind == ARCHIVE:
        ledger.require(len(args) == 1, "wrong archive arguments")
        return "archive_trace"
    if kind == PREVIEW and preview(job, state, rows, identities["members"]):
        return "ci_preview_cache"
    if kind in GRANTS:
        user, = args
        ledger.require(ci.positive(user) in {a["id"] for a in identities["accounts"]}, "unknown grant recipient")
        return "check_grants"
    if kind == "Ci::DailyBuildGroupReportResultsWorker":
        pipeline, = args
        ledger.require(ci.positive(pipeline) in {p["id"] for p in rows}, "unknown report pipeline")
        return "ce_maintenance"
    if kind == "Ci::JobToken::LogAuthorizationWorker":
        ledger.require(len(args) in (2, 3) and all(ci.positive(pid) in state["projects"].values() for pid in args[:2])
                       and (len(args) == 2 or isinstance(args[2], list)), "unknown CI authorization")
        return "ce_maintenance"
    if kind in CLEANUP:
        ledger.require(job["queue"] == "default" and args == []
                       and all(j["retried"] is False and j["when"] == "on_success"
                               for p in rows for j in p["jobs"]), "unexpected CI cleanup")
        return "ce_maintenance"
    if kind in MAINTENANCE:
        return "ce_maintenance"
    if kind in TODOS:
        return "ce_todo_cleanup"
    raise ValueError("unmapped scheduled worker")


def reconcile(files, fence, counts, summary, jobs, state, rows, identities):
    ready = [ledger.decode(line) for line in lines(files["ready"])]
    retries, scheduled = timed(files, "retry"), timed(files, "schedule")
    names = lines(files["names"]) if files["names"] != b"\n" else []
    ledger.require(files["names"] and names == sorted(set(names))
                   and all(re.fullmatch(rb"[A-Za-z0-9_-]+", n) for n in names)
                   and (not ready or b"default" in names), "unexpected queue inventory")
    ledger.require(len(ready) <= 2 and all(j["class"] == POLL and j["queue"] == "default"
                   and ledger.encode(j["args"]) == b"[1]\n" for j in ready), "unexpected ready worker")
    ledger.require(all(j["class"] == MAIL and isinstance(j["args"], list) and len(j["args"]) == 1
                       and j["args"][0]["job_class"] == "ActionMailer::MailDeliveryJob"
                       for j in retries), "unexpected held retry")

    expected = dict(ready=len(ready))
    if ready:
        expected["idle_authz_poller"] = len(ready)
    expected.update(pending_authz_events=0, retry=len(retries), schedule=len(scheduled))
    text = []
    for name, count in expected.items():
        text.append(f"{name} {count}\n")
        if name in ("retry", "schedule"):
            text.append(ledger.digest(files[name+".raw"])+"  -\n")
    ledger.require("".join(text).encode() == fence and ledger.encode(counts) == ledger.encode(expected),
                   "queue totals or raw digests differ from fence")

    ids = [worker["jid"] for group in (ready, retries, scheduled) for worker in group]
    ledger.require(all(isinstance(jid, str) and jid for jid in ids) and len(ids) == len(set(ids)),
                   "missing or repeated queue identity")
    classes = Counter(disposition(j, state, rows, identities) for j in scheduled)
    pending = sorted(ci.positive(j["args"][0]) for j in scheduled if j["class"] == ARCHIVE)
    ledger.require(pending == sorted(j["id"] for j in jobs if j["pending"]), "unmatched archive jobs")
    observed = dict(ready=len(ready), mail_retries_held=len(retries), scheduled=len(scheduled),
                    classes=dict(classes), unarchived=len(pending), unique_ids=len(ids))
    ledger.require(ledger.encode(observed) == ledger.encode(summary), "different queue summary")
    return dict(observed, execution_verified=False)
