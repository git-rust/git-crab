"""Reconcile the E8 forward CI receipts with synthetic SQL and file evidence."""
import contextlib
from copy import deepcopy
import io
from pathlib import Path
import tempfile
import unittest

import conversion_ci_links as links
import ledger
import test_conversion_copies as inputs


def lines(rows):
    return b"".join(map(ledger.encode, rows))


def sum_file(root, paths):
    return inputs.sums({path: ledger.digest((root/path).read_bytes()) for path in paths}).encode()


def pipelines():
    _, rows, traces, files = inputs.ci_history()
    stamp = "2026-03-01T10:12:15+00:00"
    for row in rows:
        row.update(partition_id=100, before_sha="0"*40, tag=False, protected=True, pipeline_schedule_id=None,
                   trigger_id=None, merge_request_id=None, created_at=stamp, updated_at=stamp, started_at=stamp,
                   finished_at=stamp)
        for stage, job in enumerate(row["jobs"]):
            job.update(user_id=row["user_id"], ref=row["ref"], tag=False, runner_id=9, stage_index=stage,
                       when="on_success", retried=False, allow_failure=False, failure_reason=None, queued_at=stamp,
                       started_at=stamp, finished_at=stamp, erased_at=None, artifacts_expire_at=None, tag_list=[])
            for item in job["artifacts"]:
                item.update(format={1: 2, 2: 3, 3: 1}[item["type"]], accessibility=0, locked=None, expires_at=None)
    return rows, traces, files


class Forward:
    def __init__(self, path):
        self.home = path
        self.checkpoint = path/"inputs"
        self.checkpoint.mkdir()
        self.pins, self.raw = inputs.fixture(self.checkpoint)
        self.out = path/"forward"
        self.ci = self.out/"ci"
        for name in ("files", "metadata", "queues"):
            (self.ci/name).mkdir(parents=True)
        self.rows, traces, files = pipelines()
        state = self.raw["rounds"]["A"]["state"]["ce"]
        self.manifest = {k: state[k] for k in ("origin", "projects", "pipelines", "marker", "work_item", "events")}
        (self.out/"manifest.json").write_bytes(ledger.encode(self.manifest))
        sha = self.raw["exchange"]["ce_to_forge"]["direct"]["source_sha256"]
        (self.out/"source_sha256").write_text(sha+"\n")
        for path, data in files.items():
            name = Path(path)
            if name.name == "metadata.gz":
                dest = self.ci/"metadata"/(name.parent.name+".gz")
            elif path.startswith("gitlab-ci/"):
                dest = self.ci/"files"/name.name
            else:
                dest = self.ci/"files"/(name.parent.name+".bin")
            dest.write_bytes(data)
        self.imports = deepcopy(self.rows)
        results, target, jobs = [], [], []
        for p in self.imports:
            ids = {str(j["id"]): j["id"] for j in p["jobs"]}
            results.append(dict(source_id=p["id"], target_id=p["id"], action="imported", jobs=ids))
            for job in p["jobs"]:
                jid = job["id"]
                artifacts = {a["type"]: a for a in job["artifacts"]}
                item = dict(pipeline=p["id"], iid=p["iid"], sha=p["sha"], id=jid, name=job["name"], trace=traces[jid])
                if 1 in artifacts:
                    item["archive"] = artifacts[1]["sha256"]
                target.append(item)
                summary = dict(item, pending=3 not in artifacts)
                if 2 in artifacts:
                    summary["metadata"] = dict(id=artifacts[2]["id"], digest=artifacts[2]["sha256"])
                if summary["pending"]:
                    size = (self.ci/"files"/f"{jid}.log").stat().st_size
                    job["unarchived_trace"] = dict(project_id=5, partition_id=100, pipeline_id=p["id"],
                                                   job_id=jid, size=size, sha256=traces[jid])
                jobs.append(summary)
        self.receipts = dict(first=dict(pipelines=results, skipped_junit=0, skipped_metadata=22),
                             retry=dict(pipelines=[dict(r, action="matched") for r in results],
                                        skipped_junit=0, skipped_metadata=22),
                             manifest=dict(project=5, pipelines=22, jobs=jobs, unarchived=22, supplemented=0),
                             preflight=dict(passed=True, blockers={}, examples=[], counts=dict(
                                 pipelines=22, new_pipelines=22, jobs=44, artifacts=66, skipped_metadata=22,
                                 archived_traces=22, unarchived_traces=22)),
                             target=target)
        self.ready, self.retries = [], []
        self.classes = dict(archive_trace=22)
        self.schedule = [{"class": "Ci::ArchiveTraceWorker", "args": [j["id"]], "jid": f"worker{j['id']}"}
                         for j in jobs if j["pending"]]
        self.queue()
        self.source(lines(self.rows))
        self.write()

    def queue(self, retry_scores=None):
        q = self.ci/"queues"
        (q/"names").write_bytes(b"default\nmailers\n")
        (q/"ready").write_bytes(lines(self.ready))
        counts = dict(ready=len(self.ready), pending_authz_events=0, retry=len(self.retries), schedule=len(self.schedule))
        fence = f"ready {len(self.ready)}\n"
        if self.ready:
            counts["idle_authz_poller"] = len(self.ready)
            fence += f"idle_authz_poller {len(self.ready)}\n"
        fence += "pending_authz_events 0\n"
        for key, jobs in (("retry", self.retries), ("schedule", self.schedule)):
            scores = retry_scores if key == "retry" and retry_scores else [1900000000.125+i for i in range(len(jobs))]
            records = [dict(job=job, due=due) for job, due in zip(jobs, scores, strict=True)]
            raw = b"".join(ledger.encode(item["job"]) + ledger.encode(item["due"]) for item in records) or b"\n"
            (q/(key+".raw")).write_bytes(raw)
            (q/key).write_bytes(lines(records))
            fence += f"{key} {len(jobs)}\n{ledger.digest(raw)}  -\n"
        fence = fence.encode()
        (self.checkpoint/"fence/queues").write_bytes(fence)
        pin = self.raw["exchange"]["checkpoint"]
        pin["ce"] = counts
        pin["sha256"]["fence/queues"] = ledger.digest(fence)
        self.receipts["queue.json"] = dict(ready=len(self.ready), mail_retries_held=len(self.retries),
                                           scheduled=len(self.schedule), classes=self.classes.copy(), unarchived=22,
                                           unique_ids=len(self.ready)+len(self.retries)+len(self.schedule))

    def mixed(self):
        self.raw["rounds"]["A"]["state"]["ce"]["git"] = dict(main="d"*40)
        self.ready = [{"queue": "default", "class": "Authz::ProjectAuthorizations::RefreshWorker",
                       "jid": f"poll-{i}", "args": [1]} for i in range(2)]
        self.retries = [{"class": "ActiveJob::QueueAdapters::SidekiqAdapter::JobWrapper", "jid": f"mail-{i}",
                         "args": [dict(job_class="ActionMailer::MailDeliveryJob", arguments=["private-fixture"])]}
                        for i in range(2)]
        for kind, args in (
            ("Ci::StuckBuilds::DropScheduledWorker", []),
            ("UpdateHighestRoleWorker", [2]),
            ("TodosDestroyer::EntityLeaveWorker", [2, 11, "Project"]),
            ("ReactiveCaching::LowUrgencyWorker", ["Ci::ListConfigVariablesService", "11-2", "d"*40, "refs/heads/main"]),
            ("ReactiveCaching::LowUrgencyWorker", ["Ci::PipelineCreation::FindPipelineInputsService",
                                                   "5|1|web|main", self.rows[0]["sha"]]),
        ):
            self.schedule.append({"queue": "default", "class": kind, "jid": f"other-{len(self.schedule)}",
                                  "args": args})
        self.classes.update(ce_maintenance=1, check_grants=1, ce_todo_cleanup=1, ci_preview_cache=2)
        self.reseal()

    def reseal(self, retry_scores=None):
        self.queue(retry_scores)
        self.source(lines(self.rows))
        self.write()

    def source(self, data):
        (self.ci/"pipelines").write_bytes(data)
        (self.checkpoint/"ce/pipelines").write_bytes(data)
        pins = self.raw["exchange"]["checkpoint"]["sha256"]
        pins["ce/pipelines"] = ledger.digest(data)
        (self.checkpoint/"SHA256SUMS").write_text(inputs.sums(pins))
        self.e8 = self.home/"e8.json"
        self.e8.write_bytes(ledger.encode(self.raw))

    def seal(self):
        names = ["manifest", "pipelines", "import.ndjson", "queue.json"]
        for subdir in ("metadata", "queues"):
            names += [str(p.relative_to(self.ci)) for p in (self.ci/subdir).iterdir()]
        if (self.ci/"files/artifact-locks.json").exists():
            names.append("files/artifact-locks.json")
        (self.ci/"SHA256SUMS").write_bytes(sum_file(self.ci, names))
        self.pin = ledger.digest(sum_file(self.ci, ("SHA256SUMS", "preflight", "first", "retry", "target")))

    def write(self):
        for name, row in self.receipts.items():
            (self.ci/name).write_bytes(ledger.encode(row))
        (self.ci/"import.ndjson").write_bytes(lines(self.imports))
        self.seal()

    def args(self):
        options = [item for k, v in self.pins.items() for item in ("--"+k, v)]
        return [*options, "--checkpoint", str(self.checkpoint), "--forward", str(self.out),
                "--e8", str(self.e8), ledger.digest(self.e8.read_bytes()), "--ci-sha256", self.pin]

    def run(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = links.main(self.args())
        return code, ledger.decode(out.getvalue())


class Links(unittest.TestCase):
    def setUp(self):
        self.f = Forward(Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())

    def reject(self):
        self.assertEqual(self.f.run(), (2, dict(invalid=True, release=False, behavioral_passes=0)))

    def test_complete_forward_rows_without_disclosing_job_data(self):
        code, result = self.f.run()
        self.assertEqual(code, 0)
        self.assertEqual(result["ci_receipt"], self.f.pin)
        self.assertEqual(result["ci_job_links"], 44)
        self.assertEqual(result["ci_indexes_retained"], 22)
        self.assertEqual(result["ci_live_traces"], 22)
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertIs(result["conversion_verified"], False)
        self.assertIs(result["release"], False)
        self.assertNotIn("private-", str(result))
        self.assertNotIn("a"*40, str(result))

    def test_ready_retries_and_all_schedule_classes_without_dispatch(self):
        self.f.mixed()
        code, result = self.f.run()
        self.assertEqual(code, 0)
        self.assertEqual(result["ci_queues"], dict(
            ready=2, mail_retries_held=2, scheduled=27, unarchived=22, unique_ids=31, execution_verified=False,
            classes=dict(archive_trace=22, ce_maintenance=1, check_grants=1, ce_todo_cleanup=1, ci_preview_cache=2)))
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertIs(result["conversion_verified"], False)
        for value in ("private-fixture", "poll-0", "mail-0", "11-2", "5|1|web|main", "d"*40):
            self.assertNotIn(value, str(result))

    def test_queue_identities_are_unique_across_ready_retry_and_schedule(self):
        self.f.mixed()
        for jid in ("", True, self.f.ready[0]["jid"], self.f.schedule[0]["jid"], self.f.retries[1]["jid"]):
            self.f.retries[0]["jid"] = jid
            self.f.reseal()
            self.reject()

    def test_only_two_idle_default_pollers_can_remain_ready(self):
        self.f.mixed()
        job = self.f.ready[0]
        for key, value in (("args", [True]), ("queue", "other"), ("class", "UpdateHighestRoleWorker")):
            original, job[key] = job[key], value
            self.f.reseal()
            self.reject()
            job[key] = original
        self.f.ready.append(dict(job, jid="third"))
        self.f.reseal()
        self.reject()

    def test_only_held_mail_deliveries_can_retry(self):
        self.f.mixed()
        job = self.f.retries[0]
        for key, value in (("class", "OtherWorker"), ("args", []), ("args", [dict(job_class="OtherJob")]),
                           ("args", job["args"] + [None])):
            original, job[key] = job[key], value
            self.f.reseal()
            self.reject()
            job[key] = original

    def test_retry_payload_and_timestamp_must_match_the_raw_fenced_queue(self):
        self.f.mixed()
        for key in ("retry.raw", "retry"):
            path = self.f.ci/"queues"/key
            data = path.read_bytes()
            for old, new in ((b"mail-1", b"other"), (b".125", b".25"), (b"private-fixture", b"changed")):
                path.write_bytes(data.replace(old, new))
                self.f.seal()
                self.reject()
            path.write_bytes(data)

    def test_rehashing_raw_and_normalized_retries_cannot_replace_the_fence(self):
        self.f.mixed()
        for key in ("retry.raw", "retry"):
            path = self.f.ci/"queues"/key
            path.write_bytes(path.read_bytes().replace(b"mail-1", b"other"))
        self.f.seal()
        self.reject()

    def test_queue_names_are_sorted_unique_and_include_the_ready_queue(self):
        self.f.mixed()
        for data in (b"mailers\n", b"default\ndefault\n", b"mailers\ndefault\n", b"default\nother queue\n", b""):
            (self.f.ci/"queues/names").write_bytes(data)
            self.f.seal()
            self.reject()

    def test_all_fence_counts_and_all_reported_classes_are_recomputed(self):
        self.f.mixed()
        summary = self.f.receipts["queue.json"]
        counts = self.f.raw["exchange"]["checkpoint"]["ce"]
        for group in (counts, summary, summary["classes"]):
            for key in group.keys() - {"classes"}:
                group[key] += 1
                self.f.e8.write_bytes(ledger.encode(self.f.raw))
                self.f.write()
                self.reject()
                group[key] -= 1

    def test_type_confusion_and_unknown_workers_do_not_inherit_an_existing_disposition(self):
        self.f.mixed()
        for key, value in (("args", [405, 406]), ("args", [405.0]), ("class", "AnotherWorker")):
            job = self.f.schedule[0]
            original, job[key] = job[key], value
            self.f.reseal()
            self.reject()
            job[key] = original

    def test_preview_cache_must_match_the_project_actor_revision_and_ref_together(self):
        self.f.mixed()
        for index, pos, value in ((-1, 1, "5|2|web|main"), (-1, 2, "d"*40), (-2, 1, "11-3"),
                                  (-2, 2, self.f.rows[0]["sha"]), (-2, 3, "other")):
            args = self.f.schedule[index]["args"]
            original, args[pos] = args[pos], value
            self.f.reseal()
            self.reject()
            args[pos] = original
        self.f.schedule[-1]["queue"] = "other"
        self.f.reseal()
        self.reject()

    def test_git_preview_requires_the_frozen_main_revision(self):
        self.f.mixed()
        del self.f.raw["rounds"]["A"]["state"]["ce"]["git"]
        self.f.reseal()
        self.reject()

    def test_queued_grant_refresh_must_name_one_exported_user(self):
        self.f.mixed()
        grant = self.f.schedule[-4]
        grant["class"] = "AuthorizedProjectUpdate::UserRefreshFromReplicaWorker"
        grant["args"] = [4]
        self.f.reseal()
        self.assertEqual(self.f.run()[0], 0)
        for args in ([999], [True], [1, 2], []):
            grant["args"] = args
            self.f.reseal()
            self.reject()

    def test_dropped_ci_references_do_not_count_as_maintenance(self):
        self.f.mixed()
        maintenance = self.f.schedule[-5]
        for worker, args, other in (
            ("Ci::DailyBuildGroupReportResultsWorker", [self.f.rows[-1]["id"]], [405]),
            ("Ci::JobToken::LogAuthorizationWorker", [11, 5, []], [11, 99, []]),
        ):
            maintenance.update({"class": worker, "args": args})
            self.f.reseal()
            self.assertEqual(self.f.run()[0], 0)
            maintenance["args"] = other
            self.f.reseal()
            self.reject()

    def test_idle_cleanup_cannot_be_assumed_for_a_retried_or_manual_job(self):
        self.f.mixed()
        for key, value in (("retried", True), ("when", "manual")):
            job = self.f.rows[-1]["jobs"][-1]
            original = job[key]
            job[key] = self.f.imports[-1]["jobs"][-1][key] = value
            self.f.reseal()
            self.reject()
            job[key] = self.f.imports[-1]["jobs"][-1][key] = original
        self.f.schedule[-5]["args"] = [405]
        self.f.reseal()
        self.reject()

    def test_redis_score_order_and_lexical_tie_break_survive_renormalization(self):
        self.f.mixed()
        due = 1900000000.125
        self.f.reseal([due, due])
        self.assertEqual(self.f.run()[0], 0)
        self.f.reseal([due + 1, due])
        self.reject()
        self.f.retries.reverse()
        self.f.reseal([due, due])
        self.reject()

    def test_every_queue_file_must_be_accounted_for(self):
        q = self.f.ci/"queues"
        (q/"extra").write_bytes(b"private-fixture")
        self.f.seal()
        self.reject()
        (q/"extra").rename(self.f.home/"other")
        (q/"retry.raw").write_bytes(b"")
        self.f.seal()
        self.reject()

    def test_sql_readback_must_preserve_project_job_pairs_even_when_all_ids_survive(self):
        target = self.f.receipts["target"]
        for field in ("pipeline", "iid", "id", "trace", "archive"):
            target[0][field], target[2][field] = target[2][field], target[0][field]
            self.f.write()
            self.reject()
            target[0][field], target[2][field] = target[2][field], target[0][field]

    def test_file_cannot_add_a_parent_reference_to_a_pinned_api_pipeline(self):
        for key in ("merge_request_id", "trigger_id", "pipeline_schedule_id"):
            for rows in (self.f.rows, self.f.imports):
                rows[0][key] = 77
            self.f.source(lines(self.f.rows))
            self.f.write()
            self.reject()
            for rows in (self.f.rows, self.f.imports):
                rows[0][key] = None

    def test_matched_job_ids_under_another_pipeline_or_repeated_row(self):
        for stage in ("first", "retry"):
            rows = self.f.receipts[stage]["pipelines"]
            first, second = rows[:2]
            first["jobs"], second["jobs"] = second["jobs"], first["jobs"]
            self.f.write()
            self.reject()
            first["jobs"], second["jobs"] = second["jobs"], first["jobs"]
            rows[1] = first
            self.f.write()
            self.reject()
            rows[1] = second

    def test_first_import_must_be_fresh_and_retry_must_reuse_every_receipt(self):
        for stage, action in (("first", "matched"), ("retry", "imported")):
            item = self.f.receipts[stage]["pipelines"][0]
            old = item["action"]
            item["action"] = action
            self.f.write()
            self.reject()
            item["action"] = old

    def test_target_and_manifest_cannot_move_a_trace_or_archive_together(self):
        for key in ("archive", "trace", "pipeline", "iid"):
            for rows in (self.f.receipts["target"], self.f.receipts["manifest"]["jobs"]):
                rows[0][key], rows[2][key] = rows[2][key], rows[0][key]
            self.f.write()
            self.reject()
            for rows in (self.f.receipts["target"], self.f.receipts["manifest"]["jobs"]):
                rows[0][key], rows[2][key] = rows[2][key], rows[0][key]

    def test_live_trace_must_bind_all_four_identities_digest_and_size(self):
        row = self.f.imports[1]["jobs"][0]["unarchived_trace"]
        for field in row:
            old = row[field]
            row[field] = "b"*64 if field == "sha256" else old+1
            self.f.write()
            self.reject()
            row[field] = old

    def test_changed_job_reference_even_with_an_agreeing_export(self):
        for field, value in (("user_id", True), ("ref", "other"), ("tag", True)):
            for rows in (self.f.rows, self.f.imports):
                rows[0]["jobs"][0][field] = value
            self.f.source(lines(self.f.rows))
            self.f.write()
            self.reject()
            for rows in (self.f.rows, self.f.imports):
                rows[0]["jobs"][0][field] = rows[0][field]

    def test_metadata_bytes_still_required_for_skipped_artifacts(self):
        first, second = sorted((self.f.ci/"metadata").iterdir())[:2]
        first.write_bytes(second.read_bytes())
        self.f.seal()
        self.reject()

    def test_staged_bytes_must_match_archive_and_live_or_archived_trace(self):
        for name in ("4001.bin", "4003.bin", "405.log"):
            path = self.f.ci/"files"/name
            old = path.read_bytes()
            path.write_bytes(b"x"+old[1:])
            self.reject()
            path.write_bytes(old)

    def test_pins_cover_receipts_outside_the_internal_manifest(self):
        for name in ("first", "retry", "target", "preflight"):
            path = self.f.ci/name
            old = path.read_bytes()
            path.write_bytes(old+b"\n")
            self.reject()
            path.write_bytes(old)

    def test_source_dump_and_manifest_must_match_the_frozen_copy(self):
        path = self.f.out/"source_sha256"
        old = path.read_bytes()
        path.write_bytes(b"c"*64+b"\n")
        self.reject()
        path.write_bytes(old)
        self.f.manifest["projects"]["ci"] = 7
        (self.f.out/"manifest.json").write_bytes(ledger.encode(self.f.manifest))
        self.reject()

    def test_disagreeing_preflight_or_metadata_count(self):
        for key, field, value in (("preflight", "passed", 1), ("retry", "skipped_metadata", 21),
                                  ("first", "skipped_junit", False), ("manifest", "supplemented", 1)):
            data = self.f.receipts[key]
            old = data[field]
            data[field] = value
            self.f.write()
            self.reject()
            data[field] = old

    def test_redis_receipt_cannot_assign_a_pending_job_to_an_archived_trace(self):
        self.f.schedule[0]["args"] = [400]
        self.f.queue()
        self.f.source(lines(self.f.rows))
        self.f.write()
        self.reject()

    def test_rehashed_schedule_cannot_replace_the_fenced_input(self):
        for name in ("schedule", "schedule.raw"):
            path = self.f.ci/"queues"/name
            path.write_bytes(path.read_bytes().replace(b"worker405", b"changed405"))
        self.f.seal()
        self.reject()

    def test_schedule_must_agree_with_raw_worker_and_due_time(self):
        path = self.f.ci/"queues/schedule"
        original = path.read_bytes()
        for data in (original.replace(b"405", b"505"), original.replace(b".125", b".126"), original+b"{}"):
            path.write_bytes(data)
            self.f.seal()
            self.reject()

    def test_held_expiring_payload_needs_the_frozen_ce_map_and_count(self):
        locks = ledger.encode(dict(revision=ledger.CE, locked=1, unlocked=0))
        for folder in (self.f.ci/"files", self.f.checkpoint/"ce"):
            (folder/"artifact-locks.json").write_bytes(locks)
        self.f.raw["exchange"]["checkpoint"]["sha256"]["ce/artifact-locks.json"] = ledger.digest(locks)
        for rows in (self.f.rows, self.f.imports):
            rows[-1]["jobs"][0]["artifacts"][0].update(locked=1, expires_at="2027-01-01T00:00:00Z")
        self.f.source(lines(self.f.rows))
        self.f.receipts["preflight"]["counts"]["locked_artifacts"] = 1
        self.f.write()
        self.assertEqual(self.f.run()[0], 0)
        changed = dict(revision=ledger.CE, locked=0, unlocked=1)
        (self.f.ci/"files/artifact-locks.json").write_bytes(ledger.encode(changed))
        self.f.seal()
        self.reject()

    def test_indirect_target_refused(self):
        path = self.f.ci/"target"
        path.rename(self.f.home/"target")
        path.symlink_to(self.f.home/"target")
        self.reject()
