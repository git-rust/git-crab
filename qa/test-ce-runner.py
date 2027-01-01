"""Offline checks for the disposable Runner. No network, images, Git or processes."""
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import unittest
from unittest.mock import MagicMock, Mock, call, patch
from zipfile import ZipFile

import ce_runner as lab
import runner_box as box
import runner_gate as gate
import runner_receiver as receiver

BASE = "http://127.0.0.1:12345"
BEFORE = "b" * 40
SHA = "a" * 40


def assignment():
    return {"id": 13, "token": "synthetic",
            "git_info": {"sha": SHA, "ref": "main", "ref_type": "branch", "repo_url": "http://gitlab-ci-token:synthetic@127.0.0.1:12345/root/tag-history.git"},
            "job_info": {"project_id": 8, "pipeline_id": 11, "name": "producer",
                         "project_full_path": "root/tag-history", "tag_list": [lab.TAG], "stage": "build"},
            "variables": [{"key": "LAB_MASK", "masked": True, "value": "example-mask"},
                          {"key": "CI_PROJECT_PATH", "value": "root/tag-history"},
                          {"key": "CI_COMMIT_SHA", "value": SHA},
                          {"key": "CI_PIPELINE_SOURCE", "value": "push"},
                          {"key": "CI_COMMIT_REF_PROTECTED", "value": "true"}],
            "steps": [{"name": "script", "script": list(gate.SCRIPTS["producer"])}],
            "artifacts": [{"paths": ["proof.txt"]}], "dependencies": []}


def fixture(job="producer"):
    return gate.Policy(BASE, SHA, 8, 11, {"producer": 13, "consumer": 14}, job, "example-mask")


class Gate(unittest.TestCase):
    def test_subscription_must_survive_readback_before_a_push(self):
        hook = lab.Hook(BASE, "synthetic")
        path = "/api/v4/projects/8/hooks"
        row = {"id": 7, "project_id": 8, "token_present": True, "url": BASE + "/hooks",
               "push_events": True, "job_events": False, "pipeline_events": False}
        for existing in (None, 7):
            for change in ({}, {"id": 8}, {"id": True}, {"url": BASE + "/other"}, {"push_events": 1},
                           {"job_events": True}, {"pipeline_events": True}, {"project_id": 9},
                           {"project_id": "8"}, {"project_id": 8.0}, {"token_present": False}, {"token_present": 1}):
                with self.subTest(existing=existing, change=change), \
                        patch.object(lab, "request", return_value=(201, json.dumps(row).encode())) as post, \
                        patch.object(lab, "api", side_effect=[row, row | change] if existing else [row | change]) as api, \
                        patch("builtins.print"):
                    def subscribe():
                        return lab.subscribe(BASE, "owner", 8, hook, include_history=False, existing=existing)

                    if change:
                        with self.assertRaises(ValueError):
                            subscribe()
                    else:
                        self.assertEqual(subscribe(), 7)
                    self.assertEqual(post.call_count, int(existing is None))
                    self.assertEqual(api.call_args, call(BASE, "owner", path + "/7"))

    def test_subscription_requires_numeric_project_before_writing(self):
        hook = lab.Hook(BASE, "synthetic")
        for project in (True, 0, -1, "8", 8.0):
            with self.subTest(project=project), patch.object(lab, "request") as post:
                with self.assertRaises(ValueError):
                    lab.subscribe(BASE, "owner", project, hook, include_history=False)
                post.assert_not_called()

    def test_incomplete_subscription_write_cannot_be_confirmed_by_a_later_read(self):
        hook = lab.Hook(BASE, "synthetic")
        row = {"id": 7, "project_id": 8, "token_present": True, "url": BASE + "/hooks",
               "push_events": True, "job_events": False, "pipeline_events": False}
        for key in ("project_id", "token_present"):
            partial = {k: v for k, v in row.items() if k != key}
            for existing in (None, 7):
                with self.subTest(key=key, existing=existing), \
                        patch.object(lab, "request", return_value=(201, json.dumps(partial).encode())) as post, \
                        patch.object(lab, "api", side_effect=[partial, row] if existing else [row]) as api, \
                        patch("builtins.print"):
                    with self.assertRaises(ValueError):
                        lab.subscribe(BASE, "owner", 8, hook, include_history=False, existing=existing)
                    self.assertEqual(post.call_count, int(existing is None))
                    self.assertEqual(api.call_count, int(existing is not None))

    def test_failed_subscription_reports_only_http_status_without_retry(self):
        hook = lab.Hook(BASE, "synthetic")
        for code in (400, 422, 503):
            with self.subTest(code=code), patch.object(lab, "request", return_value=(code, b"private")) as post, \
                    patch.object(lab, "api") as api, patch("builtins.print") as write:
                with self.assertRaises(ValueError):
                    lab.subscribe(BASE, "owner", 8, hook, include_history=False)
                post.assert_called_once()
                api.assert_not_called()
                write.assert_called_once_with(json.dumps({"stage": "hook.create", "status": code}), flush=True)

    def test_hook_creation_only_labels_known_validation_errors(self):
        hook = lab.Hook(BASE, "synthetic")
        known = {
            "Invalid url given": "url",
            "Invalid branch filter given": "branch_filter",
            "Project can't be blank": "project",
            "Custom headers validation failed: must be a valid json schema": "custom_headers",
        }
        cases = [(422, json.dumps({"error": message}).encode(), code) for message, code in known.items()]
        cases.extend([
            (422, b'{"error":"Invalid url given"}', "url"),
            (400, b'{"error":"Invalid url given"}', None),
            (422, b'{"error":"Invalid url given","error":"Invalid url given"}', None),
            (422, b'{"error":"Invalid url given","extra":"private"}', None),
            (422, b'{"error":"Invalid url given: private"}', None),
            (422, b'{"error":["Invalid url given"]}', None),
            (422, b'{"message":"Invalid url given"}', None),
            (422, b'{"error":"private"}', None),
        ])
        for status, data, code in cases:
            with self.subTest(status=status, code=code), patch.object(lab, "api") as api, \
                    patch.object(lab, "request", return_value=(status, data)) as post, patch("builtins.print") as write:
                with self.assertRaises(ValueError):
                    lab.subscribe(BASE, "owner", 8, hook, include_history=False)
                post.assert_called_once()
                api.assert_not_called()
                expected = {"stage": "hook.create", "status": status}
                if code:
                    expected["validation"] = code
                write.assert_called_once_with(json.dumps(expected), flush=True)

    def test_idle_control_cannot_start_with_an_already_paused_registration(self):
        created = {"id": 8, "token": "fixture"}
        active = {"id": 8, "runner_type": "project_type", "access_level": "ref_protected",
                  "run_untagged": False, "tag_list": [lab.TAG], "paused": False}
        for change in ({}, {"id": 9}, {"paused": True}, {"paused": 0}):
            replies = [created, active | change, [{"id": 8}]]
            with self.subTest(change=change), patch.object(lab, "api", side_effect=replies):
                with self.assertRaises(ValueError) if change else nullcontext():
                    self.assertEqual(lab.register(BASE, "owner", 12), ("/api/v4/runners/8", created))

    def test_idle_only_retries_a_ce_queue_conflict_and_requires_an_active_unassigned_runner(self):
        registration = {"id": 8, "token": "fixture"}
        active = {"id": 8, "paused": False, "job_execution_status": "idle"}

        def wait(read, _, timeout):
            self.assertEqual(timeout, 30)
            for _ in range(2):
                if read():
                    return True
            raise AssertionError("deadline")

        for statuses, detail, failure in (
                ((204,), None, None), ((409, 204), active, None), ((409, 409, 204), active, None),
                ((409, 409, 409), None, AssertionError), ((201,), None, ValueError),
                ((409, 201), None, ValueError), ((409, 403), None, ValueError), ((429,), None, ValueError),
                ((409, 204), active | {"id": 9}, ValueError), ((409, 204), active | {"paused": True}, ValueError),
                ((409, 204), active | {"job_execution_status": "active"}, ValueError)):
            replies = [(code, b"private") for code in statuses]
            with self.subTest(statuses=statuses, detail=detail), \
                    patch.dict("sys.modules", {"ci_migration_drain": Mock(wait_for=wait)}), \
                    patch.object(lab, "coordinator", side_effect=replies) as request, \
                    patch.object(lab, "api", return_value=detail) as read:
                with self.assertRaises(failure) if failure else nullcontext():
                    lab.idle(BASE, registration, ce_owner="owner")
                self.assertEqual(request.call_args_list, [request.call_args_list[0]] * len(statuses))
                if detail:
                    read.assert_called_once_with(BASE, "owner", "/api/v4/runners/8")
                else:
                    read.assert_not_called()
        # A paused registration or the converted coordinator must still return 204 immediately.
        with patch.object(lab, "coordinator", return_value=(409, b"")) as request, self.assertRaises(ValueError):
            lab.idle(BASE, registration)
        request.assert_called_once()

    def test_source_progress_stops_before_the_failed_check_without_printing_inputs(self):
        private = {"FORGE_TEST_CE_URL": BASE, "QA_TOKEN": "owner-secret", "QA_PEER_TOKEN": "peer-secret"}
        stages = ("image.pinned", "ce.history-captured", "ce.archive-verified", "ce.commit-prepared",
                  "ce.receiver-listening", "ce.receiver-allowed", "ce.push-subscribed")
        for index, last in enumerate(stages):
            with self.subTest(last=last), patch.object(lab, "disposable") as disposable, \
                    patch.object(lab.history, "capture", return_value=({"project_id": 8, "sha": BEFORE}, 3, b"archive")) as capture, \
                    patch.object(lab, "archive_evidence") as archive, patch.object(lab, "seed", return_value=SHA) as seed, \
                    patch.object(lab, "receiver") as receiver, patch.object(lab, "allow_receiver") as allow, \
                    patch.object(lab, "subscribe") as subscribe, patch.object(lab, "push") as push, \
                    patch("builtins.print") as emitted:
                disposable.return_value.__enter__.return_value = private, "c" * 64
                failed = (capture, archive, seed, receiver.return_value.__enter__, allow, subscribe, push)[index]
                failed.side_effect = ValueError("private response")
                with self.assertRaises(ValueError):
                    lab.paired(MagicMock(), "image-id")
                disposable.return_value.__exit__.assert_called_once()
                if last in ("ce.receiver-listening", "ce.receiver-allowed", "ce.push-subscribed"):
                    receiver.return_value.__exit__.assert_called_once()
                if last != "ce.push-subscribed":
                    push.assert_not_called()
                self.assertEqual(emitted.call_args_list, [
                    call(json.dumps({"stage": name, "confirmed": 1}), flush=True) for name in stages[:index + 1]
                ])

    def test_both_ce_registrations_stay_revoked_during_conversion_and_restart(self):
        # The drained runner never ran the jobs. The replacement did.
        live, paused = {"id": 8, "token": "worker"}, {"id": 9, "token": "drained"}
        state = (None, None, None, {}, live, paused)
        target = (None, None, None, {}, {"token": "new"}, {"token": "other"})
        private = {"FORGE_TEST_CE_URL": "ce", "QA_TOKEN": "owner", "QA_PEER_TOKEN": "peer"}
        for accepted in (None, ("ce", "worker"), ("target", "worker"), ("restart", "worker"),
                         ("target", "drained"), ("restart", "drained")):
            smoke = MagicMock()
            smoke.application.side_effect = [nullcontext(s) for s in ("first", "target", "restart")]
            smoke.run.return_value.stdout = b'{"snapshot_sha256":"synthetic"}'
            probes = []

            def coordinator(base, path, body):
                self.assertEqual(path, gate.VERIFY)
                probes.append((base, body["token"]))
                if probes[-1] == accepted:
                    return 200, json.dumps({"id": 8 if body["token"] == "worker" else 9}).encode()
                return 403, b""

            with (self.subTest(accepted=accepted), patch.dict("sys.modules", {"run": Mock(smoke=smoke)}),
                  patch.object(lab, "disposable", return_value=nullcontext((private, "ce-container"))),
                  patch.object(lab.history, "capture", return_value=({"project_id": 8, "user_id": 7, "sha": BEFORE}, 3, b"archive")),
                  patch.object(lab.history, "receipt"), patch.object(lab, "receiver", MagicMock()) as hooks,
                  patch.object(lab, "push", side_effect=[(state, {}, "/runners/8", True),
                                                         (target, {}, "/runners/11", True)]),
                  patch.object(lab, "coordinator", side_effect=coordinator),
                  patch.object(lab, "stage") as stage,
                  patch.multiple(lab, api=Mock(), inventory=Mock(return_value=({}, [23, 7, 31])),
                                 archive_evidence=Mock(),
                                 seed=Mock(return_value=SHA), allow_receiver=Mock(), subscribe=Mock(), idle=Mock(),
                                 evidence=Mock(return_value={}))):
                hooks.return_value.__enter__.return_value.observe.return_value = 31
                if accepted:
                    with self.assertRaises(ValueError):
                        lab.paired(MagicMock(), "image")
                    self.assertEqual(probes[-1], accepted)
                else:
                    lab.paired(MagicMock(), "image")
                    self.assertEqual(hooks.call_args_list, [call(8, BEFORE, SHA, "image", "ce-container"),
                                                           call(8, BEFORE, SHA, "image")])
                    observed = hooks.return_value.__enter__.return_value.observe.call_args_list
                    self.assertEqual([entry.args[0] for entry in observed], ["ce", "target", "restart"])
                    self.assertEqual(probes, [("ce", "worker"), ("target", "worker"),
                                              ("target", "drained"), ("restart", "worker"),
                                              ("restart", "drained")])
                late = ["ce.live-verified", "ce.archive-rechecked"]
                if accepted != ("ce", "worker"):
                    late.extend(["ce.worker-retired", "ce.journal-verified", "ce.receiver-verified"])
                start = stage.call_args_list.index(call("ce.push-subscribed", 1)) + 1
                self.assertEqual(stage.call_args_list[start:start + len(late)], [call(name, 1) for name in late])
                if accepted == ("ce", "worker"):
                    self.assertEqual(stage.call_count, start + len(late))

    def test_ce_only_allows_the_assigned_loopback_receiver(self):
        cid = "a" * 64
        with patch.object(lab, "run", return_value="LAB_CACHE_SECONDS=60\n") as call, patch("time.sleep") as sleep:
            for origin in ("http://example.invalid:12345", BASE + "/redirect",
                           "http://127.0.0.1:65536", "http://127.0.0.1:0"):
                with self.assertRaises(ValueError):
                    lab.allow_receiver(cid, origin)
            call.assert_not_called()
            sleep.assert_not_called()
            lab.allow_receiver(cid, BASE)
            call.assert_called_once()
            sleep.assert_called_once_with(61)
            self.assertIn("LAB_RECEIVER=127.0.0.1:12345", call.call_args.args)
            self.assertIn(b"outbound_local_requests_whitelist: [ENV.fetch('LAB_RECEIVER')]",
                          call.call_args.kwargs["data"])

    def test_receiver_wait_uses_one_bounded_ce_cache_interval(self):
        for value in ("", "-1", "0", "30.5", "121", "1\nLAB_CACHE_SECONDS=1", "other", "7", "120"):
            with self.subTest(value=value), patch.object(lab, "run", return_value="LAB_CACHE_SECONDS=" + value + "\n"), \
                    patch("time.sleep") as sleep, patch("builtins.print") as output:
                if value in ("7", "120"):
                    lab.allow_receiver("c" * 64, BASE)
                    sleep.assert_called_once_with(int(value) + 1)
                else:
                    with self.assertRaises(ValueError):
                        lab.allow_receiver("c" * 64, BASE)
                    sleep.assert_not_called()
                output.assert_not_called()

    def test_requires_hosted_main_and_one_native_regression(self):
        valid = {"GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
                 "LAB_ENVIRONMENT": "github-hosted", "GITHUB_SHA": SHA, "GITHUB_WORKSPACE": str(lab.ROOT)}
        for change in ({"GITHUB_REF": "refs/heads/demo"}, {"GITHUB_EVENT_NAME": "push"}, {"GITHUB_SHA": "b" * 40},
                       {"LAB_ENVIRONMENT": "self-hosted"}, {"GITHUB_WORKSPACE": "/tmp"}, {}):
            with patch.dict(lab.os.environ, valid | change), patch.object(lab.os, "chdir"), \
                    patch.object(lab, "run", side_effect=[SHA, "dirty checkout"]), \
                    patch.object(lab, "baseline") as baseline, patch.object(gate, "image") as image:
                with self.assertRaises(ValueError):
                    lab.exercise()
                baseline.assert_not_called()
                image.assert_not_called()
        summary = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 90 filtered out\n"
        with patch.object(lab, "run", return_value=summary) as run, patch("builtins.print"):
            lab.baseline()
        self.assertEqual(run.call_args.args[:8], (
            "cargo", "test", "--offline", "--locked", "--package", "forge-server", "--test", "server"))
        for bad in ("", summary * 2, summary.replace("1 passed", "0 passed"), summary.replace("0 ignored", "1 ignored")):
            with patch.object(lab, "run", return_value=bad), self.assertRaises(ValueError):
                lab.baseline()

    def test_only_authenticated_fixture_push_delivery(self):
        headers = {"X-Gitlab-Event": "Push Hook", "X-Gitlab-Token": "proof"}
        data = {"object_kind": "push", "event_name": "push", "project_id": 8, "before": BEFORE, "after": SHA,
                "ref": "refs/heads/main", "ref_protected": True, "checkout_sha": SHA,
                "commits": [{"id": SHA, "title": "Runner lab"}], "total_commits_count": 1}
        self.assertTrue(receiver.valid(headers, data, 8, BEFORE, SHA, "proof"))
        for change in ({"after": BEFORE}, {"project_id": 9}, {"ref_protected": False}, {"ref": "refs/heads/other"},
                       {"event_name": "tag_push"}, {"before": "0" * 40}, {"checkout_sha": BEFORE},
                       {"commits": []}, {"commits": [{"id": BEFORE}]}, {"commits": data["commits"] * 2},
                       {"commits": [None]}, {"commits": None}, {"total_commits_count": 2},
                       {"total_commits_count": True}, {"total_commits_count": 1.0}, {"project_id": 8.0}):
            with self.subTest(change=change):
                self.assertFalse(receiver.valid(headers, data | change, 8, BEFORE, SHA, "proof"))
        self.assertFalse(receiver.valid(headers, data, 8, BEFORE, SHA, "other"))

    def test_relay_requires_unmodified_assignments_and_no_redirects(self):
        with patch.object(gate, "HTTPConnection") as connector:
            reply = connector.return_value.getresponse.return_value
            reply.getheader.side_effect = lambda field: "0-5" if field == "Range" else None
            reply.getheaders.return_value = []
            reply.status = 201
            policy = fixture()
            reply.read.return_value = json.dumps(assignment() | {"steps": []}).encode()
            with self.assertRaises(ValueError):
                policy.forward("POST", gate.ASSIGN, {}, b"{}")
            self.assertFalse(policy.observed)
            reply.read.return_value = json.dumps(assignment()).encode()
            reply.status = 302
            with self.assertRaises(ValueError):
                policy.forward("POST", gate.ASSIGN, {}, b"{}")
            self.assertFalse(policy.observed)
            for verb, path, status, data in (
                    ("POST", gate.VERIFY, 200, b"{}"), ("POST", gate.ASSIGN, 201, json.dumps(assignment()).encode()),
                    ("POST", gate.PACK, 200, b"pack"), ("PATCH", "/api/v4/jobs/13/trace", 202, b""),
                    ("POST", "/api/v4/jobs/13/artifacts", 201, b""), ("PUT", "/api/v4/jobs/13", 200, b"")):
                reply.status = status
                reply.read.return_value = data
                headers = {"job-token": "synthetic"}
                if verb == "PATCH":
                    headers["content-range"] = "0-4"
                    self.assertIsNone(policy.forward(verb, path, headers, b"trace"))
                    self.assertNotIn("trace", policy.observed)
                    with self.assertRaises(ValueError):
                        policy.complete()
                    self.assertEqual(policy.forward(verb, path, headers, b"trace")[0], 202)
                else:
                    policy.forward(verb, path, headers, b'{"state":"success","token":"synthetic"}')
                connector.assert_called_with("127.0.0.1", 12345, timeout=70)
            policy.complete()
            for verb, path in (("GET", "/api/v4/jobs/13/artifacts"), ("PATCH", "/api/v4/jobs/14/trace"),
                               ("POST", gate.ASSIGN)):
                with self.assertRaises(ValueError):
                    policy.forward(verb, path, {}, b"")

    def test_real_runner_must_resume_and_commit_overlapping_trace_exactly_once(self):
        for longer in (True, False):
            trace = gate.Trace(interrupt=True)
            for interval in ("0-3", "0-5"):
                with self.assertRaises(ValueError):
                    trace.record(interval, b"first", 202, "0-5")
            self.assertTrue(trace.record("0-4", b"first", 202, "0-5"))
            with self.assertRaises(ValueError):
                trace.proof()
            for bad in [("0-4", b"other", 202, "0-5"), ("0-3", b"firs", 202, "0-5"),
                        ("5-8", b"tail", 202, "0-9"), ("0-4", b"first", 202, "0-10")]:
                with self.assertRaises(ValueError):
                    trace.record(*bad)
            if longer:
                self.assertFalse(trace.record("0-8", b"firsttail", 416, "0-5"))
                with self.assertRaises(ValueError):
                    trace.proof()
                with self.assertRaises(ValueError):
                    trace.record("5-8", b"oops", 202, "0-9")
            else:
                self.assertFalse(trace.record("0-4", b"first", 202, "0-5"))
            self.assertFalse(trace.record("5-8", b"tail", 202, "0-9"))
            self.assertEqual(trace.proof(), sha256(b"firsttail").hexdigest())

    def test_box_drops_only_one_connection_without_sending_a_status(self):
        handler = Mock(command="PATCH", path="/api/v4/jobs/13/trace", headers={"Content-Length": "3"},
                       rfile=BytesIO(b"abc"), close_connection=False)
        with patch.object(box.sys, "stdin", Mock(buffer=BytesIO(b"null\nnull\n"))), patch("builtins.print"):
            box.Handler.relay(handler)
            self.assertTrue(handler.close_connection)
            handler.command = "POST"
            handler.rfile.seek(0)
            with self.assertRaises(ValueError):
                box.Handler.relay(handler)
        handler.send_response_only.assert_not_called()
        handler.wfile.write.assert_not_called()

    def test_wrong_job_token_cannot_supply_a_trace_or_access_the_archive(self):
        policy = fixture()
        policy.assignment(assignment())
        policy.observed.add("assigned")
        with patch.object(gate, "HTTPConnection") as connector:
            for path, verb in (("/api/v4/jobs/13/trace", "PATCH"), ("/api/v4/jobs/13/artifacts", "POST")):
                for headers in ({}, {"job-token": "wrong"}):
                    with self.assertRaises(ValueError):
                        policy.forward(verb, path, headers, b"example")
            for header, body in (("synthetic", "wrong"), ("wrong", "synthetic")):
                with self.assertRaises(ValueError):
                    policy.forward("PUT", "/api/v4/jobs/13", {"job-token": header},
                                   json.dumps({"token": body, "state": "success"}).encode())
            connector.assert_not_called()

    def test_wait_for_a_real_matching_queue_before_testing_wrong_project_or_tag(self):
        rows = [{"id": 13, "name": "producer", "stage": "build", "tag_list": [lab.TAG], "status": "pending"},
                {"id": 14, "name": "consumer", "stage": "test", "tag_list": [lab.TAG], "status": "created"},
                {"id": 15, "name": "untagged", "stage": "stop", "tag_list": [], "status": "created"}]
        self.assertEqual(lab.queued(rows), {"producer": 13, "consumer": 14, "untagged": 15})
        self.assertIsNone(lab.queued([rows[0] | {"status": "created"}, *rows[1:]]))
        for bad in (rows + [rows[0]], [*rows[:2], rows[2] | {"tag_list": [lab.TAG]}],
                    [rows[0], rows[1] | {"stage": "build"}, rows[2]], [rows[0], rows[1] | {"status": "pending"}, rows[2]]):
            with self.assertRaises(ValueError):
                lab.queued(bad)

    def test_restart_requires_the_exact_traces_seen_on_the_runner_channel(self):
        archive = BytesIO()
        with ZipFile(archive, "w") as data:
            data.writestr("proof.txt", SHA + "\n")
        jobs = {"producer": 13, "consumer": 14, "untagged": 15}
        rows = [{"id": number, "name": name, "status": "canceled" if number == 15 else "success",
                 "pipeline": {"id": 11, "project_id": 8, "sha": SHA}, "stage": lab.JOBS[name]["stage"],
                 "tag_list": lab.JOBS[name].get("tags", [])}
                for name, number in jobs.items()]
        rows[2].update(runner=None, runner_manager=None, started_at=None)
        details = {str(row["id"]): deepcopy(row) | {"commit": {"id": SHA}, "runner": {"id": 9},
                   "runner_manager": {"version": "19.6.0", "system_id": "test"}} for row in rows[:2]}
        details["15"] = deepcopy(rows[2])
        profile = {"username": "reader"}
        profile_status, canceled_access = 200, 404
        traces = {"producer": ("produced-" + SHA + "\ntest-value=[MASKED]\n").encode(),
                  "consumer": ("consumed-" + SHA + "\n").encode()}
        report = {name: sha256(trace).hexdigest() for name, trace in traces.items()}
        state = ("/api/v4/projects/8", SHA, 11, jobs, {"id": 9, "token": "test-runner"},
                 {"token": "removed"}, "test-mask", archive.getvalue(), report, 22)
        policy = {"id": 9, "runner_type": "project_type", "access_level": "ref_protected",
                  "run_untagged": False, "tag_list": [lab.TAG], "paused": False}
        registration = {"/api/v4/runners/9": policy, "/api/v4/projects/8/runners": [{"id": 9}],
                        "/api/v4/projects/22/runners": [],
                        "/api/v4/projects/8/repository/branches/main": {"protected": True}}
        credentials = {"removed": (403, b""), "test-runner": (200, b'{"id":9}')}
        checks = []

        live = {"id": 11, "source": "push", "sha": SHA, "ref": "main", "status": "canceled"}

        def api(base, token, path):
            if path in registration:
                return registration[path]
            if "/pipelines?" in path:
                return [live]
            if "/pipelines/11/jobs" in path:
                return rows
            return details[path.rsplit("/", 1)[1]]

        def request(base, token, path):
            if path == "/api/v4/user":
                self.assertEqual(token, "outsider")
                return profile_status, json.dumps(profile).encode()
            if token == "outsider":
                if path == "/api/v4/projects/8/jobs/15":
                    return canceled_access, b""
                if path == "/api/v4/projects/8/jobs/14/trace":
                    checks.append("consumer denial")
                return 404, b""
            if path.endswith("/artifacts"):
                return 200, archive.getvalue()
            return 200, traces["producer" if "/jobs/13/" in path else "consumer"]

        def inspect(*, converted=True):
            return lab.evidence(BASE, "owner", "outsider", state, converted=converted)

        def verify(base, path, body):
            self.assertEqual(path, gate.VERIFY)
            checks.append(body["token"])
            return credentials[body["token"]]

        with patch.object(lab, "coordinator", side_effect=verify), patch.object(lab, "api", side_effect=api), \
                patch.object(lab, "request", side_effect=request):
            result = inspect()
            self.assertEqual(checks, ["removed", "consumer denial", "test-runner"])
            self.assertEqual(result["job_ids"], jobs)
            self.assertEqual(result["artifact"], sha256(archive.getvalue()).hexdigest())
            with self.subTest(converted=False, username="reader"), self.assertRaises(ValueError):
                inspect(converted=False)
            with patch.dict(profile, username="rollbackpeer"), patch("builtins.print") as emitted:
                self.assertEqual(inspect(converted=False), result)
                expected = [call(json.dumps({"stage": "ce." + name + "-readback", "confirmed": 1}), flush=True)
                            for name in ("canceled", "producer", "consumer")]
                self.assertEqual(emitted.call_args_list, expected)
                for index, name in enumerate(("producer", "consumer"), 1):
                    emitted.reset_mock()
                    with patch.dict(traces, {name: b"private trace"}), self.assertRaises(ValueError):
                        inspect(converted=False)
                    self.assertEqual(emitted.call_args_list, expected[:index])
            profile_status = 401
            with self.subTest(profile_status=profile_status), self.assertRaises(ValueError):
                inspect()
            profile_status = 200
            for canceled_access in (200, 401, 403):
                with self.subTest(canceled_access=canceled_access), self.assertRaises(ValueError):
                    inspect()
            canceled_access = 404
            for row, field, changed in (
                    (credentials, "removed", (200, b'{"id":7}')), (credentials, "test-runner", (403, b"")),
                    (credentials, "test-runner", (200, b'{"id":7}')),
                    (registration, "/api/v4/projects/8/runners", []),
                    (registration, "/api/v4/projects/22/runners", [{"id": 9}]),
                    (registration, "/api/v4/projects/22/runners", [{"id": "9"}]),
                    (registration, "/api/v4/projects/8/repository/branches/main", {"protected": False}),
                    (registration, "/api/v4/projects/8/repository/branches/main", {"protected": 1}),
                    (policy, "run_untagged", True), (policy, "paused", True), (policy, "tag_list", ["other"]),
                    (policy, "access_level", "not_protected"), (policy, "runner_type", "instance_type"),
                    (profile, "username", "root"), (profile, "username", "rollbackpeer"),
                    (details["15"], "status", "running"), (details["15"], "id", 13),
                    (details["15"], "runner", {"id": 9}), (details["15"], "runner_manager", {"id": 1}),
                    (details["15"], "started_at", "started"), (details["15"]["pipeline"], "id", 12),
                    (details["13"], "id", 14), (details["14"], "name", "producer"),
                    (details["14"], "status", "running"), (details["13"]["pipeline"], "id", 12),
                    (rows[0]["pipeline"], "sha", "f" * 40), (rows[0]["pipeline"], "project_id", 7),
                    (rows[1], "stage", "build"),
                    (rows[2], "tag_list", [lab.TAG]), (rows[2], "runner", {"id": 9}),
                    (rows[2], "runner_manager", {"system_id": "test"}), (rows[2], "started_at", "started")):
                with self.subTest(field=field), patch.dict(row, {field: changed}), self.assertRaises(ValueError):
                    inspect()
            live["status"] = "running"
            with self.assertRaises(ValueError):
                inspect()
            live["status"] = "canceled"
            traces["producer"] += b"extra bytes"
            checks.clear()
            with self.assertRaises(ValueError):
                inspect()
            self.assertEqual(checks, ["removed"])
            report["producer"] = sha256(traces["producer"]).hexdigest()
            rows.append(rows[0])
            with self.assertRaises(ValueError):
                inspect()

    def test_history_stays_distinct_from_the_followup_push(self):
        saved = {"id": 9, "iid": 3, "project_id": 8, "sha": "c" * 40, "ref": lab.history.TAG,
                 "tag": True, "status": "success", "created_at": "2026-01-02T03:04:05Z",
                 "updated_at": "2026-01-02T03:04:08Z", "started_at": None, "finished_at": "2026-01-02T03:04:07Z"}
        job = {"id": 10, "name": "proof", "ref": lab.history.TAG, "tag": True, "status": "success",
               "stage": "test", "created_at": saved["created_at"], "started_at": None,
               "finished_at": saved["finished_at"], "artifacts_expire_at": None}
        source = saved | {"jobs": [job | {"artifacts": [{"type": 1, "filename": "artifacts.zip"}]}]}
        live = {"pipeline_id": 11, "job_ids": {"producer": 13, "consumer": 14, "untagged": 15}}
        scope = "/api/v4/projects/8"
        archive = b"private synthetic archive"
        metadata = {"file_type": "archive", "file_format": "zip", "filename": "artifacts.zip", "size": len(archive)}
        returned = job | {"pipeline": saved, "artifacts": [{"file_type": "trace"}, metadata]}
        rows = {"/pipelines": [saved], "/jobs": [job], "/pipelines/9": saved,
                "/pipelines/9/jobs?include_retried=true": [returned]}
        payloads = {"/jobs/10/trace": lab.history.TRACE, "/jobs/10/artifacts": archive}

        def request(base, token, path, method="GET"):
            if method == "POST":
                self.assertIn(path, (scope + "/pipelines/9/retry", scope + "/jobs/10/retry"))
                return 403, b"Imported CI history cannot be executed"
            return (404, b"") if token == "outsider" else (200, payloads[path.removeprefix(scope)])

        def inspect(*, target=True, pushed=True):
            return lab.archive_evidence(BASE, "owner", "outsider", source, archive, converted=target,
                                        live=live if pushed else None)

        with patch.object(lab, "api", side_effect=lambda base, token, path: rows[path.removeprefix(scope)]), \
                patch.object(lab, "request", side_effect=request) as call:
            source_result = inspect(target=False, pushed=False)
            self.assertTrue(all(len(item.args) == 3 for item in call.call_args_list))
            self.assertEqual(inspect(pushed=False), source_result)
            with self.assertRaises(ValueError):
                inspect()
            rows["/pipelines"].append({"id": 11})
            rows["/jobs"] += [{"id": number} for number in live["job_ids"].values()]
            self.assertEqual(inspect(), source_result)
            for target in (False, True):
                for bad in (None, [], [None], [metadata, metadata], [metadata | {"file_format": "raw"}],
                            [metadata | {"filename": "other.zip"}], [metadata | {"size": len(archive) - 1}],
                            [metadata | {"size": float(len(archive))}]):
                    with self.subTest(target=target, bad=bad), patch.dict(returned, artifacts=bad):
                        with self.assertRaises(ValueError):
                            inspect(target=target)
            for path in ("/pipelines", "/jobs", "/pipelines/9/jobs?include_retried=true"):
                rows[path].append(rows[path][0])
                with self.assertRaises(ValueError):
                    inspect()
                rows[path].pop()
            rows["/jobs"][-1] = {"id": 17}
            with self.assertRaises(ValueError):
                inspect()
            rows["/jobs"][-1] = {"id": 15}
            payloads["/jobs/10/trace"] += b"replayed"
            with self.assertRaises(ValueError):
                inspect()
            payloads["/jobs/10/trace"] = lab.history.TRACE
            with patch.object(lab, "request", side_effect=lambda *args: (201, b"") if len(args) == 4 else request(*args)):
                with self.assertRaises(ValueError):
                    inspect()

    def test_inventory_rejects_retried_jobs_or_extra_deliveries_in_every_phase(self):
        def read(counts, records, hook):
            data = json.dumps(counts | {"records": records})
            with patch.object(lab, "run", return_value=data):
                return lab.inventory({"DATABASE_URL": "local"}, hook_id=hook)

        for hook in (None, 7):
            count = int(hook is not None)
            totals = {"imported": 1, "live": count, "jobs": 1 + 3 * count, "pushes": count,
                      "events": count, "accepted": count, "queued": 0}
            records = [23, 7, 31] if hook else None
            self.assertEqual(read(totals, records, hook), (totals, records))
            for key, value in totals.items():
                with self.subTest(key=key, hook=hook), self.assertRaises(ValueError):
                    read(totals | {key: value + 1}, records, hook)
            with self.assertRaises(ValueError):
                read(totals | {"events": bool(count)}, records, hook)
            if hook is None:
                with self.assertRaises(ValueError):
                    read(totals, [23, 7, 31], hook)
                continue
            with self.assertRaises(ValueError):
                read(totals, [23, 1, 31], True)
            for invalid in (None, [23, 8, 31], [True, 7, 31], [23, 7], [23, 7, 0]):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    read(totals, invalid, hook)
            for changed in ([24, 7, 31], [23, 7, 32]):
                self.assertNotEqual(read(totals, changed, hook), (totals, records))

    def test_push_receiver_must_match_the_recorded_event_and_restart(self):
        headers = {"webhook-id": "synthetic-id", "Idempotency-Key": "synthetic-id"}
        data = {"object_kind": "push", "event_name": "push", "project_id": 8, "before": BEFORE, "after": SHA,
                "ref": "refs/heads/main", "ref_protected": True, "checkout_sha": SHA,
                "commits": [{"id": SHA}], "total_commits_count": 1}
        event = {"id": 31, "url": BASE + "/hooks", "trigger": "push_hooks", "response_status": "200",
                 "request_headers": headers, "request_data": data}
        hook = lab.Hook(BASE, "synthetic")
        digest = sha256(b"synthetic-id").hexdigest()
        self.assertEqual(receiver.delivery_digest(headers), digest)
        for malformed in ({}, {"webhook-id": "other"}, headers | {"Webhook-ID": "duplicate"},
                          headers | {"Idempotency-Key": "other"}, {"webhook-id": "", "Idempotency-Key": ""}):
            self.assertIsNone(receiver.delivery_digest(malformed))
        with self.assertRaises(ValueError):
            hook.finish(json.dumps([digest]))
        with patch.dict("sys.modules", {"ci_migration_drain": Mock(wait_for=lambda poll, *a, **k: poll())}), \
                patch.object(lab, "api", return_value=[event]) as api:
            def observe():
                return hook.observe(BASE, "owner", 8, 7, BEFORE, SHA)

            self.assertEqual(observe(), 31)
            api.assert_called_once_with(BASE, "owner", "/api/v4/projects/8/hooks/7/events")
            self.assertEqual(observe(), 31)
            wrong = {"webhook-id": "other", "Idempotency-Key": "other"}
            for invalid in ([], [event, event], [event | {"request_headers": wrong}], [event | {"id": 32}],
                            [event | {"response_status": "503"}], [event | {"trigger": "pipeline_hooks"}],
                            [event | {"url": BASE + "/other"}], [event | {"request_data": data | {"before": SHA}}]):
                api.return_value = invalid
                with self.assertRaises(ValueError):
                    observe()
        for received in ([], [True], [None], ["other"], [digest, digest]):
            with self.assertRaises(ValueError):
                hook.finish(json.dumps(received))
        self.assertNotIn(digest, repr(hook))
        hook.finish(json.dumps([digest]))
        self.assertEqual(hook.deliveries, 1)

    def test_only_completed_receiver_and_recovered_live_phases_count(self):
        for result in ([], [False], [True, True], [1], True):
            with self.assertRaises(ValueError):
                lab.Hook(BASE, "synthetic").finish(json.dumps(result))
        hook = lab.Hook(BASE, "synthetic")
        self.assertNotIn(hook.token, repr(hook))
        hook.observed = (31, sha256(b"synthetic-id").hexdigest())
        hook.finish(json.dumps([hook.observed[1]]))
        phase = {"pipeline_id": 11, "job_ids": {"producer": 13, "consumer": 14, "untagged": 15},
                 "statuses": {"producer": "success", "consumer": "success", "untagged": "canceled"},
                 "deliveries": hook.deliveries, "trace_recovered": True}
        # IDs can be identical in two fresh installations. An archived or restarted copy is no extra push.
        totals = lab.live_totals(phase, deepcopy(phase))
        self.assertEqual(totals, {"pushes": 2, "pipelines": 2, "executed_jobs": 4,
                                  "canceled_untagged": 2, "deliveries": 2,
                                  "trace_acknowledgments_lost_and_recovered": 2})
        for change in ({"pipeline_id": 0}, {"deliveries": 0}, {"deliveries": 2}, {"trace_recovered": False},
                       {"statuses": phase["statuses"] | {"archived": "success"}},
                       {"job_ids": phase["job_ids"] | {"consumer": 13}}):
            with self.assertRaises(ValueError):
                lab.live_totals(phase, phase | change)

    def test_import_hook_subscription_must_cover_both_job_and_pipeline_events(self):
        hook = lab.Hook(BASE, "synthetic")
        settings = {"url": BASE + "/hooks", "push_events": True, "job_events": True, "pipeline_events": True}
        row = settings | {"id": 3, "project_id": 8, "token_present": True}
        with patch.object(lab, "api", return_value=row) as api, \
                patch.object(lab, "request", return_value=(201, json.dumps(row).encode())) as post, \
                patch("builtins.print") as write:
            self.assertEqual(lab.subscribe(BASE, "owner", 8, hook, include_history=True), 3)
            write.assert_called_once_with(json.dumps({"stage": "hook.create", "status": 201}), flush=True)
            self.assertEqual(post.call_args.args[3], "POST")
            self.assertEqual(json.loads(post.call_args.args[4]), settings | {"token": hook.token})
            for change in ({"pipeline_events": False}, {"job_events": False}, {"push_events": False}, {"id": 4}):
                api.return_value = row | change
                with self.assertRaises(ValueError):
                    lab.subscribe(BASE, "owner", 8, hook, include_history=True, existing=3)
            api.return_value = row | {"pipeline_events": False, "job_events": False}
            lab.subscribe(BASE, "owner", 8, hook, include_history=False, existing=3)
            self.assertEqual(api.call_args_list[-2].args[3], "PUT")

    def test_only_exact_scripts_and_scopes(self):
        fixture().assignment(assignment())
        for field in ("hooks", "run", "secrets", "cache", "services", "image"):
            with self.assertRaises(ValueError):
                fixture().assignment(assignment() | {field: ["other"]})
        for key, update in (("job_info", {"project_id": 9}), ("job_info", {"pipeline_id": 10}),
                            ("job_info", {"name": "consumer"}), ("git_info", {"ref": "other"}),
                            ("job_info", {"project_full_path": "other/proof"}), ("job_info", {"tag_list": []}),
                            ("job_info", {"stage": "test"}), ("git_info", {"ref_type": "tag"}),
                            ("git_info", {"sha": "1" * 40}), ("git_info", {"repo_url": "https://example.invalid"})):
            bad = assignment()
            bad[key].update(update)
            with self.assertRaises(ValueError):
                fixture().assignment(bad)
        for key, extra in (("steps", {"name": "after_script", "script": ["unexpected"]}),
                           ("variables", {"key": "BASH_ENV", "value": "other"}),
                           ("variables", {"key": "CI_PROJECT_PATH", "value": "other/path"}),
                           ("variables", {"key": "CI_COMMIT_SHA", "value": "1" * 40}),
                           ("variables", {"key": "CI_PIPELINE_SOURCE", "value": "schedule"}),
                           ("variables", {"key": "CI_COMMIT_REF_PROTECTED", "value": "false"}),
                           ("dependencies", {"id": 9}), ("artifacts", {"paths": ["/tmp/config.toml"]})):
            bad = assignment()
            bad[key].append(extra)
            with self.assertRaises(ValueError):
                fixture().assignment(bad)
        bad = assignment()
        bad["steps"][0]["script"].append("other")
        with self.assertRaises(ValueError):
            fixture().assignment(bad)

    def test_consumer_requires_the_right_dependency(self):
        data = assignment()
        data["id"] = 14
        data["job_info"].update(name="consumer", stage="test")
        data["artifacts"] = []
        data["steps"][0]["script"] = gate.SCRIPTS["consumer"]
        with self.assertRaises(ValueError):
            fixture("consumer").assignment(data)
        data["dependencies"] = [{"id": 13, "token": data["token"]}]
        fixture("consumer").assignment(data)
        data["dependencies"][0]["id"] = 16
        with self.assertRaises(ValueError):
            fixture("consumer").assignment(data)

    def test_no_arbitrary_destinations_headers_or_cross_job_tokens(self):
        gatekeeper = fixture()
        with patch.object(gate, "HTTPConnection") as connector:
            for path in ("/api/v4/projects", "https://example.invalid/", "/root/other.git/git-upload-pack",
                         "/api/v4/jobs/13/trace", "/api/v4/jobs/14/artifacts", "/api/v4/jobs/request/../projects"):
                with self.assertRaises(ValueError):
                    gatekeeper.forward("POST", path, {}, b"")
            with self.assertRaises(ValueError):
                gatekeeper.forward("POST", "/api/v4/jobs/request", {"host": "other"}, b"")
            connector.assert_not_called()
        for bad in ("http://127.0.0.2:90", "https://example.invalid", BASE + "/admin", BASE + "@example.invalid"):
            with self.assertRaises(ValueError):
                gate.Policy(bad, SHA, 8, 11, {}, "producer", "example-mask")

    def test_private_umask_keeps_only_the_two_bootstraps_readable_by_the_runner(self):
        def check_build(*args, **kwargs):
            self.assertEqual(args[:2], ("docker", "build"))
            root = Path(args[-1])
            scripts = ("runner_box.py", "runner_receiver.py")
            self.assertEqual({p.name for p in root.iterdir()}, {"Dockerfile", *scripts})
            for name in scripts:
                self.assertEqual((root / name).read_bytes(), Path(gate.__file__).with_name(name).read_bytes())
            steps = (root / "Dockerfile").read_text().splitlines()
            self.assertEqual([line for line in steps if line.startswith("COPY ")],
                             ["COPY --chown=0:10001 --chmod=0440 runner_box.py runner_receiver.py /"])
            self.assertLess(steps.index("USER 10001:10001"),
                            steps.index("RUN test -r /runner_box.py && test -r /runner_receiver.py"))
            raise InterruptedError

        previous = os.umask(0o077)
        try:
            with patch.object(gate, "run", side_effect=check_build), self.assertRaises(InterruptedError), gate.image():
                self.fail("unexpected image build")
        finally:
            os.umask(previous)

    def test_container_requires_network_none_unprivileged_and_read_only(self):
        args = gate.create_args("image", "label")
        for value in ("--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                      "--user=10001:10001", "--log-driver=none"):
            self.assertIn(value, args)
        self.assertFalse(any(flag.startswith(("--volume", "--mount", "--privileged", "--device", "--env")) for flag in args))
        details = {"Image": "test", "Config": {"User": "10001:10001"},
                   "Mounts": [], "HostConfig": {"NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False,
                   "Binds": [], "CapAdd": [], "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges"],
                   "Tmpfs": {"/tmp": gate.TMPFS}}}
        gate.isolated(details, "test")
        for change in ({"NetworkMode": "bridge"}, {"ReadonlyRootfs": False}, {"Privileged": True},
                       {"Binds": ["/var/run/docker.sock"]}, {"SecurityOpt": []}, {"CapAdd": ["NET_ADMIN"]}):
            bad = deepcopy(details)
            bad["HostConfig"].update(change)
            with self.assertRaises(ValueError):
                gate.isolated(bad, "test")

    def test_chunked_reader_requires_complete_bounded_requests(self):
        self.assertEqual(box.chunks(BytesIO(b"3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n")), b"abcde")
        for data in (b"3\r\nab", b"50000000\r\n", b"-1\r\n", b"0\r\nX: value\r\n\r\n"):
            with self.assertRaises(ValueError):
                box.chunks(BytesIO(data))

    def test_real_runner_needs_checkout_and_downstream_evidence(self):
        with self.assertRaises(ValueError):
            fixture().complete()
        job = fixture("consumer")
        job.observed = {"verified", "assigned", "checkout", "trace", "success"}
        job.trace.record("0-2", b"job", 202, "0-3")
        with self.assertRaises(ValueError):
            job.complete()
        job.observed.add("download")
        job.complete()

    def test_archive_requires_only_the_expected_sha(self):
        def archive(name, body):
            stream = BytesIO()
            with ZipFile(stream, "w") as data:
                data.writestr(name, body)
            return stream.getvalue()
        lab.proof(archive("proof.txt", SHA + "\n"), SHA)
        for path, body in (("../proof.txt", SHA + "\n"), ("proof.txt", "other")):
            with self.assertRaises(ValueError):
                lab.proof(archive(path, body), SHA)


if __name__ == "__main__":
    unittest.main()
