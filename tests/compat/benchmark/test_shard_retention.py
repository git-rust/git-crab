"""Reproduce HTTP publications from actual private shard files under a fixed retention clock."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
import io
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import ingest
import ledger
import publication
import retention
import shard_retention as tool
import shards
import shard_watch
import test_publication
import test_reproduce
import test_retention


class ShardRetention(unittest.TestCase):
    def prepare(self, outcomes=("match", "match"), *, previous=False, attempt="run-1"):
        source = test_publication.Publication()
        source.setUp()
        self.addCleanup(source.doCleanups)
        original = test_publication.test_ledger.fixture()
        original[0]["run_id"] = attempt
        with patch.object(test_publication.test_ledger, "fixture", return_value=original):
            source.prepare(outcomes, old=previous)
        args = dict(zip(source.args[::2], source.args[1::2]))
        root = source.home
        bundle = root / "ledger"
        run, scope, profile, observations = ledger.verify(bundle, args["--receipt"])
        bindings = {}
        for index, case in enumerate(profile):
            bindings[case["case_id"]] = dict(needs=[profile[index-1]["case_id"]] if index else [],
                                            inputs=[f"src/{index}.rs"], issues=[890], attempts=1, timeout_s=10)
        (root / "bindings.json").write_bytes(ledger.encode(bindings))
        plan = shards.schedule(run, scope, profile, bindings)
        incoming = root / "incoming"
        incoming.mkdir()
        for case in reversed(profile):
            key = case["case_id"]
            rows = [(e, data) for e, data in observations if e["case_id"] == key]
            envelope = shards.envelope(plan, key, ingest.shard(run, case["driver"], rows))
            (incoming / (publication.alias(key) + ".json")).write_bytes(ledger.encode(envelope))
        return dict(run=bundle / "run.json", profile=bundle / "profile.json", scope=root,
                    rules=root / "rules", bindings=root / "bindings.json", incoming=incoming,
                    out=root / "retained", parallel=3, schedule_sha256=shards.digest(plan),
                    lock=args["--lock"], issued_at=1000, expires_at=2000)

    def execute(self, args, expected=0, *, receipt=None, now=1000, stored=False):
        argv = ["issue"] if receipt is None else ["verify", "--index-sha256", receipt]
        if "metadata" in args:
            argv[0] = "verify-store"
        for key, value in args.items():
            if key == "refresh_actions" and value is True:
                argv.append("--refresh-actions")
            else:
                argv.extend(["--" + key.replace("_", "-"), str(value)])
        timing = dict(side_effect=now) if isinstance(now, list) else dict(return_value=now)
        with patch.object(retention, "now", **timing), redirect_stdout(io.StringIO()) as out:
            code = tool.main(argv)
        self.assertEqual(code, expected, out.getvalue())
        text = out.getvalue().encode()
        for raw in (b"canary", b"private", b"historical", b"@example.org"):
            self.assertNotIn(raw, text)
        result = ledger.decode(text)
        self.assertIs(result["release"], False)
        self.assertIs(result["store_verified"], stored)
        return result

    def store(self, args):
        public = test_retention.Retention().artifact({
            "--ledger": args["out"] / "ledger", "--report": args["out"] / "report"})
        options = {key[2:].replace("-", "_"): v for key, v in public.items() if key not in ("--ledger", "--report")}
        # Copy the operator inputs outside the private bundle.
        for name in ("metadata", "archive"):
            path = Path(options[name])
            options[name] = path.rename(args["out"].parent / path.name)
        return dict(args, **options, store_issued_at=1000, store_expires_at=2000)

    def uploader(self, status="match", *, watched=False):
        create = self.collect if watched else self.prepare
        args = dict(create(["match", status]), issued_at=850, expires_at=2500)
        receipt = self.execute(args, 0 if status == "match" else 1)["index_sha256"]
        store = self.store(args)
        revision = ledger.decode(store["metadata"].read_bytes())["workflow_run"]["head_sha"]
        common = dict(head_sha=revision, status="completed", run_attempt=2, conclusion="success")
        run = dict(common, id=7, workflow_id=98, repository=dict(id=42), head_repository=dict(id=42),
                   run_started_at="1970-01-01T00:15:00Z", updated_at="1970-01-01T00:17:30Z")
        job = dict(common, id=56, run_id=7, name="canary", started_at="1970-01-01T00:16:30Z",
                   completed_at="1970-01-01T00:16:41Z")
        data = dict(run=run, job=job)
        path = store["metadata"].with_name("uploader.json")
        path.write_bytes(ledger.encode(data))
        return dict(store, uploader=path, uploader_sha256=ledger.digest(path.read_bytes()), workflow_id=98,
                    run_attempt=2, job_id=56), receipt, data

    def upload(self, outcome="match", *, watched=False):
        args, index, info = self.uploader(outcome, watched=watched)
        upload = dict(number=8, name="canary upload", status="completed", conclusion="success",
                      started_at="1970-01-01T00:16:40Z", completed_at="1970-01-01T00:16:40Z")
        info["job"]["steps"] = [dict(upload, number=3, name="prepare"), upload]
        args["uploader"].write_bytes(ledger.encode(info))
        args["uploader_sha256"] = ledger.digest(args["uploader"].read_bytes())
        outputs = dict(workflow_run_id=7, run_attempt=2, job_id=56, step_name=upload["name"], step_number=8,
                       index_sha256=index, artifact_id="29", artifact_digest=args["archive_sha256"])
        path = args["uploader"].with_name("upload.json")
        path.write_bytes(ledger.encode(outputs))
        args.update(upload_receipt=path, upload_receipt_sha256=ledger.digest(path.read_bytes()))
        return args, index, info, outputs

    def test_step_receipt_keeps_original_http_decision_and_handles_same_second(self):
        for outcome, code in (("match", 0), ("difference", 1), ("blocked", 1)):
            with self.subTest(outcome=outcome):
                args, index, _, _ = self.upload(outcome)
                result = self.execute(args, code, receipt=index, now=1500, stored=True)
                self.assertIs(result["upload_step_verified"], True)
                self.assertIs(result["uploader_verified"], True)
                self.assertEqual(result["upload_receipt_sha256"], args["upload_receipt_sha256"])
                self.assertIs(result["compatible"], code == 0)

    def test_step_outputs_do_not_survive_substitution_even_with_a_new_digest(self):
        args, index, _, outputs = self.upload()
        for key, value in (("artifact_id", "30"), ("artifact_id", 29), ("artifact_digest", "a"*64),
                           ("index_sha256", "0"*64), ("run_attempt", 1), ("job_id", 57),
                           ("workflow_run_id", 8), ("step_name", "prepare"), ("step_number", 3),
                           ("step_number", 8.0), ("step_number", True)):
            with self.subTest(field=key, value=value):
                changed = ledger.encode(dict(outputs, **{key: value}))
                args["upload_receipt"].write_bytes(changed)
                self.execute(dict(args, upload_receipt_sha256=ledger.digest(changed)), 2, receipt=index, now=1500)

    def test_successful_job_cannot_cover_a_missing_skipped_or_mistimed_upload(self):
        args, index, info, _ = self.upload()
        other, target = info["job"]["steps"]
        for steps in (None, [], [other], [target, target], [other, dict(target, number=3)],
                      [target, dict(other, name=target["name"])], [dict(target, number=8.0)],
                      [dict(target, conclusion="skipped")], [dict(target, status="in_progress")],
                      [dict(target, started_at=None)], [dict(target, completed_at="1970-01-01T00:16:39Z")],
                      [dict(target, started_at="1970-01-01T00:16:41Z")],
                      [dict(target, started_at="1970-01-01T00:16:29Z")],
                      [dict(target, completed_at="1970-01-01T00:16:42Z")]):
            with self.subTest(steps=steps):
                info["job"]["steps"] = steps
                raw = ledger.encode(info)
                args["uploader"].write_bytes(raw)
                self.execute(dict(args, uploader_sha256=ledger.digest(raw)), 2, receipt=index, now=1500)

    def test_step_receipt_requires_its_own_pin_and_the_uploader(self):
        args, index, _, _ = self.upload()
        for omitted in (("upload_receipt",), ("upload_receipt_sha256",),
                        ("uploader", "uploader_sha256", "job_id", "workflow_id", "run_attempt")):
            with self.subTest(omitted=omitted), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit) as failure:
                    self.execute({k: v for k, v in args.items() if k not in omitted}, receipt=index, now=1500)
                self.assertEqual(failure.exception.code, 2)
                self.assertIn("upload receipt", errors.getvalue())
        self.execute(dict(args, upload_receipt_sha256="0"*64), 2, receipt=index, now=1500)
        args["upload_receipt"].unlink()
        self.execute(args, 2, receipt=index, now=1500)

    def test_original_step_receipt_cannot_authorize_a_rerun_at_the_same_commit(self):
        args, index, info, _ = self.upload()
        self.execute(args, receipt=index, now=1500, stored=True)
        info["run"]["run_attempt"] = 3
        info["job"].update(run_attempt=3, id=57)
        raw = ledger.encode(info)
        args["uploader"].write_bytes(raw)
        retry = dict(args, job_id=57, run_attempt=3, uploader_sha256=ledger.digest(raw))
        self.execute(retry, 2, receipt=index, now=1500)

    def test_job_only_mode_never_claims_an_upload_step(self):
        args, index, _, _ = self.upload()
        job = {key: value for key, value in args.items() if not key.startswith("upload_receipt")}
        result = self.execute(job, receipt=index, now=1500, stored=True)
        self.assertIs(result["uploader_verified"], True)
        self.assertNotIn("upload_step_verified", result)
        self.assertNotIn("upload_receipt_sha256", result)

    def fresh(self, status="match", *, watched=False):
        args, index, info, _ = self.upload(status, watched=watched)
        artifact = ledger.decode(args["metadata"].read_bytes())
        return (
            dict(args, refresh_actions=True),
            index,
            [info["run"], info["job"], artifact, info["run"]],
        )

    def change_during_refresh(self, args, index, reads, change, *, expected=2, now=1500):
        sequence = iter(reads)

        def read(*_):
            item = next(sequence)
            if get.call_count == 4:
                change()
            return item

        with patch.object(tool, "actions_record", side_effect=read) as get:
            result = self.execute(args, expected, receipt=index, now=now)
        self.assertEqual(get.call_count, 4)
        self.assertFalse(result["current"])
        for key in ("collector_verified", "actions_refreshed", "compatible", "checked_at", "index_sha256"):
            self.assertNotIn(key, result)
        return result

    def test_removed_deliveries_during_the_last_refresh_keep_the_missing_plan(self):
        for watched in (False, True):
            with self.subTest(watched=watched):
                args, index, reads = self.fresh(watched=watched)
                paths = list(args["incoming"].iterdir())
                self.assertEqual([len(ingest.read(path)["batch"]["records"]) for path in paths], [2, 2])

                def remove():
                    for path in paths:
                        path.unlink()

                result = self.change_during_refresh(args, index, reads, remove, expected=1)
                first, second = map(publication.alias, ("canary-0", "canary-1"))
                self.assertEqual(result["missing"], [
                    dict(wave=1, case=first, expected_observations=2, missing_prerequisites=[]),
                    dict(wave=2, case=second, expected_observations=2, missing_prerequisites=[first]),
                ])

    def test_changed_bytes_or_an_extra_delivery_during_refresh_revoke_store_credit(self):
        for watched in (False, True):
            with self.subTest(watched=watched):
                args, index, reads = self.fresh(watched=watched)
                path = next(args["incoming"].iterdir())
                raw = path.read_bytes()
                self.change_during_refresh(args, index, reads, lambda: path.write_bytes(raw+b" "))
                path.write_bytes(raw)
                extra = args["incoming"]/"extra"
                self.change_during_refresh(args, index, reads, lambda: extra.write_bytes(raw))

    def test_collector_markers_still_bind_the_delivery_after_refresh(self):
        args, index, reads = self.fresh(watched=True)
        spool = args["incoming"].parent
        for name in ("status.json", "wave-1.json", "ledger/receipt.json"):
            with self.subTest(name=name):
                path = spool/name
                original = path.read_bytes()
                try:
                    self.change_during_refresh(args, index, reads, lambda: path.write_bytes(original+b" "))
                finally:
                    path.write_bytes(original)
        with patch.object(tool, "actions_record", side_effect=reads):
            result = self.execute(args, receipt=index, now=1500, stored=True)
        self.assertTrue(result["collector_verified"])

    def test_standalone_cannot_become_a_stopped_collector_during_refresh(self):
        args, index, reads = self.fresh()
        marker = args["incoming"].parent/"status.json"
        self.change_during_refresh(args, index, reads, lambda: marker.write_bytes(b"{}"))

    def test_redelivery_of_identical_bytes_cannot_extend_store_lifetime(self):
        args, index, reads = self.fresh(watched=True)
        path = next(args["incoming"].iterdir())

        def replace():
            data = path.read_bytes()
            path.unlink()
            path.write_bytes(data)

        self.change_during_refresh(args, index, reads, replace, now=[1500, 1500, 1500, 2000])

    def test_missing_shard_before_refresh_prevents_all_requests(self):
        args, index, _ = self.fresh(watched=True)
        original = tool.retain

        def remove(*a, **kw):
            result = original(*a, **kw)
            next(args["incoming"].iterdir()).unlink()
            return result

        with patch.object(tool, "retain", side_effect=remove), patch.object(tool, "actions_record") as get:
            self.execute(args, 2, receipt=index, now=1500)
        get.assert_not_called()

    def test_action_reads_need_a_pinned_uploader(self):
        args, index, _ = self.fresh()
        for key in (
            "uploader",
            "uploader_sha256",
            "workflow_id",
            "job_id",
            "run_attempt",
            "upload_receipt",
            "upload_receipt_sha256",
        ):
            del args[key]
        with (
            patch.object(tool, "actions_record") as get,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            self.execute(args, receipt=index, now=1500)
        get.assert_not_called()

    def test_fresh_times_must_match_local_metadata_and_not_expire_mid_read(self):
        args, index, reads = self.fresh()
        for position, field, stamp in (
            (0, "run_started_at", "1970-01-01T00:15:01Z"),
            (1, "started_at", "1970-01-01T00:16:31Z"),
        ):
            with self.subTest(field=field):
                changed = deepcopy(reads)
                changed[position][field] = stamp
                with patch.object(tool, "actions_record", side_effect=changed):
                    self.execute(args, 2, receipt=index, now=1500)
        with patch.object(tool, "actions_record", side_effect=reads):
            self.execute(args, 2, receipt=index, now=[1500, 1500, 1500, 2000])

    def test_latest_attempt_is_checked_on_both_sides_of_the_job_and_artifact(self):
        args, index, reads = self.fresh()
        with patch.object(tool, "actions_record", side_effect=reads) as get:
            result = self.execute(args, receipt=index, stored=True, now=1500)
        self.assertEqual(
            [call.args for call in get.call_args_list],
            [("runs", 7), ("jobs", 56), ("artifacts", 29), ("runs", 7)],
        )
        self.assertTrue(result["actions_refreshed"])
        self.assertTrue(result["upload_step_verified"])
        self.assertEqual(result["checked_at"], 1500)

    def test_local_bytes_cannot_hide_a_superseded_run_or_expired_artifact(self):
        args, index, reads = self.fresh()
        for position, field, changed in (
            (0, "run_attempt", 3),
            (3, "run_attempt", 3),
            (1, "run_attempt", 1),
            (1, "conclusion", "cancelled"),
            (1, "steps", []),
            (2, "expired", True),
            (2, "expires_at", "1970-01-01T00:33:21Z"),
            (2, "digest", "sha256:" + "b" * 64),
            (2, "size_in_bytes", reads[2]["size_in_bytes"] + 1),
            (2, "workflow_run", dict(reads[2]["workflow_run"], head_repository_id=43)),
            (3, "updated_at", "1970-01-01T00:17:31Z"),
        ):
            with self.subTest(field=field, position=position):
                stale = deepcopy(reads)
                stale[position] = dict(stale[position], **{field: changed})
                with patch.object(tool, "actions_record", side_effect=stale):
                    self.execute(args, 2, receipt=index, now=1500)

    def test_metadata_refresh_never_overrides_an_observed_difference(self):
        args, index, reads = self.fresh("difference")
        with patch.object(tool, "actions_record", side_effect=reads):
            result = self.execute(args, 1, receipt=index, now=1500, stored=True)
        self.assertTrue(result["actions_refreshed"])
        self.assertFalse(result["compatible"])

    def test_refresh_is_explicit_and_runs_only_after_local_verification(self):
        args, index, _ = self.fresh()
        with patch.object(tool, "actions_record") as get:
            offline = self.execute(
                {k: v for k, v in args.items() if k != "refresh_actions"},
                receipt=index,
                now=1500,
                stored=True,
            )
            self.assertNotIn("actions_refreshed", offline)
            self.execute(args, 2, receipt="a" * 64, now=1500)
            get.assert_not_called()

    def test_refresh_is_bounded_and_failures_are_private(self):
        args, index, _ = self.fresh()
        for exc in (
            FileNotFoundError(),
            subprocess.TimeoutExpired("gh", 15),
            subprocess.CalledProcessError(1, "gh", stderr=b"canary"),
        ):
            with (
                patch.object(tool.subprocess, "run", side_effect=exc),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.execute(args, 2, receipt=index, now=1500)
                self.assertEqual(err.getvalue(), "")

    def test_job_check_without_outputs_does_not_claim_a_specific_step(self):
        args, index, reads = self.fresh()
        del args["upload_receipt"], args["upload_receipt_sha256"]
        reads[1].pop("steps")
        with patch.object(tool, "actions_record", side_effect=reads):
            result = self.execute(args, receipt=index, stored=True, now=1500)
        self.assertTrue(result["actions_refreshed"])
        self.assertNotIn("upload_step_verified", result)

    def test_unusable_metadata_cannot_confirm_freshness(self):
        args, index, _ = self.fresh()
        for raw in (b"{}", b"canary", b'{"a":1,"a":1}', b" " * (1024 * 1024) + b"{}"):
            with patch.object(tool.subprocess, "run") as query:
                query.return_value.stdout = raw
                self.execute(args, 2, receipt=index, now=1500)
                self.assertGreater(query.call_count, 0)

    def test_reads_have_a_fixed_repository_and_no_arguments_from_artifact_names(self):
        with patch.object(tool.subprocess, "run") as query:
            query.return_value.stdout = b'{"id":29}'
            self.assertEqual(tool.actions_record("artifacts", 29), dict(id=29))
            command = query.call_args.args[0]
            self.assertIn("repos/git-rust/git-crab/actions/artifacts/29", command)
            self.assertEqual(command[command.index("--method") + 1], "GET")
            self.assertEqual(command[command.index("--hostname") + 1], "github.com")
            self.assertLessEqual(query.call_args.kwargs["timeout"], 15)
            for name, number in (
                ("bad", 29),
                ("jobs", 0),
                ("runs", True),
                ("runs", "30"),
            ):
                with self.assertRaises(ValueError):
                    tool.actions_record(name, number)
            query.assert_called_once()

    def test_exact_uploader_attempt_does_not_override_a_negative_decision(self):
        for status, code in (("match", 0), ("difference", 1), ("blocked", 1)):
            args, receipt, _ = self.uploader(status)
            result = self.execute(args, code, receipt=receipt, now=1500, stored=True)
            self.assertIs(result["uploader_verified"], True)
            self.assertEqual(result["uploader_sha256"], args["uploader_sha256"])
            self.assertIs(result["compatible"], code == 0)

    def test_wrong_or_superseded_uploader_even_after_rehash(self):
        args, receipt, data = self.uploader()
        for field, key, value in (
            ("run", "run_attempt", 3), ("job", "run_attempt", 1), ("job", "run_attempt", True),
            ("run", "workflow_id", 1), ("job", "id", 3), ("job", "run_id", 99),
            ("run", "id", 8), ("run", "head_repository", {"id": 88}), ("run", "repository", {"id": 99}),
            ("run", "head_sha", "0"*40), ("job", "head_sha", "f"*40), ("job", "conclusion", "skipped"),
            ("run", "status", "queued"), ("job", "status", "waiting"), ("run", "conclusion", "cancelled"),
            ("job", "started_at", "1970-01-01T00:16:41Z"), ("job", "completed_at", "1970-01-01T00:16:39Z"),
            ("run", "updated_at", "1970-01-01T00:30:00Z"), ("run", "run_started_at", "1970-01-01T00:16:31Z"),
        ):
            with self.subTest(field=field, key=key):
                edited = deepcopy(data)
                edited[field][key] = value
                raw = ledger.encode(edited)
                args["uploader"].write_bytes(raw)
                self.execute(dict(args, uploader_sha256=ledger.digest(raw)), 2, now=1500, receipt=receipt)

    def test_missing_and_substituted_uploader_snapshot(self):
        args, receipt, _ = self.uploader()
        for key in ("workflow_id", "run_attempt", "job_id", "uploader_sha256"):
            self.execute(dict(args, **{key: 42 if key != "uploader_sha256" else "0"*64}),
                         2, now=1500, receipt=receipt)
        args["uploader"].unlink()
        self.execute(args, 2, now=1500, receipt=receipt)

    def test_store_round_trip_retains_independent_windows_and_negative_comparison(self):
        for status, code in (("match", 0), ("difference", 1), ("blocked", 1)):
            with self.subTest(status=status):
                args = dict(self.prepare(["match", status]), issued_at=850, expires_at=2500)
                receipt = self.execute(args, code)["index_sha256"]
                store = self.store(args)
                result = self.execute(store, code, receipt=receipt, stored=True, now=1999)
                self.assertEqual(result["expires_at"], 2500)
                self.assertEqual(result["store_expires_at"], 2000)
                self.assertEqual(result["archive_sha256"], store["archive_sha256"])
                self.assertIs(result["compatible"], code == 0)
                self.assertEqual(self.execute(args, code, receipt=receipt)["index_sha256"], receipt)

    def test_no_store_receipt_after_local_or_remote_expiry(self):
        args = dict(self.prepare(), issued_at=900, expires_at=2500)
        receipt = self.execute(args)["index_sha256"]
        store = self.store(args)
        for now in (999, 2000, 2500, [1999, 1999, 1999, 2000], [1500, 1500, 1500, 1499]):
            with self.subTest(now=now):
                self.execute(store, 2, receipt=receipt, now=now)

    def test_actual_window_must_fit_the_predeclared_policy(self):
        for issued, expires in ((1100, 2100), (900, 1999)):
            args = dict(self.prepare(), issued_at=issued, expires_at=expires)
            receipt = self.execute(args, now=1500)["index_sha256"]
            self.execute(self.store(args), 2, receipt=receipt, now=1500)

    def test_store_cannot_replace_missing_or_mixed_shard(self):
        args = self.prepare()
        receipt = self.execute(args)["index_sha256"]
        store = self.store(args)
        path = next(args["incoming"].iterdir())
        changed = ingest.read(path)
        changed["batch"]["run_sha256"] = "a"*64
        path.write_bytes(ledger.encode(changed))
        self.execute(store, 2, receipt=receipt)
        path.unlink()
        missing = self.execute(store, 1, receipt=receipt)
        self.assertFalse(missing["current"])
        self.assertEqual(missing["missing"][0]["case"], path.stem)

    def test_changed_archive_and_store_identity_do_not_receive_credit(self):
        args = self.prepare()
        receipt = self.execute(args)["index_sha256"]
        store = self.store(args)
        for key, value in (("artifact_id", 1), ("workflow_run_id", 1), ("archive_sha256", "f"*64),
                           ("store_issued_at", 1001), ("store_expires_at", 1999)):
            with self.subTest(key=key):
                self.execute(dict(store, **{key: value}), 2, receipt=receipt, now=1500)
        store["archive"].write_bytes(b"invalid archive")
        record = ingest.read(store["metadata"])
        store["archive_sha256"] = ledger.digest(store["archive"].read_bytes())
        record.update(size_in_bytes=store["archive"].stat().st_size, digest="sha256:" + store["archive_sha256"])
        store["metadata"].write_bytes(ledger.encode(record))
        self.execute(store, 2, receipt=receipt)

    def test_prior_passing_archive_cannot_replace_a_current_difference(self):
        previous = self.prepare(attempt="run-1")
        self.execute(previous)
        old = self.store(previous)
        args = self.prepare(["match", "difference"], attempt="run-2")
        current = self.execute(args, 1)
        stale = {key: value for key, value in old.items() if key not in previous}
        self.execute(dict(args, **stale), 2, receipt=current["index_sha256"])

    def test_round_trip_links_every_delivery_to_ledger_and_public_directory(self):
        args = self.prepare()
        result = self.execute(args)
        self.assertTrue(result["current"] and result["compatible"])
        self.assertEqual(result["shards"], 2)
        root = args["out"]
        index = (root / "index.json").read_bytes()
        self.assertEqual(ledger.digest(index), result["index_sha256"])
        self.assertEqual(len(ledger.decode(index)["deliveries"]), 2)
        self.assertEqual(ledger.digest((root / "retention.json").read_bytes()), result["manifest_sha256"])
        self.assertEqual(len(list((root / "report").iterdir())), 7)
        self.assertEqual(len(ledger.verify(root / "ledger", result["ledger_sha256"])[3]), 4)
        self.assertEqual(self.execute(args, receipt=result["index_sha256"], now=1999), result)
        self.execute(args, 2)
        self.assertEqual((root / "index.json").read_bytes(), index)

    def test_missing_jobs_have_private_aliases_and_prerequisite_diagnostics(self):
        args = self.prepare()
        for path in args["incoming"].iterdir():
            path.unlink()
        result = self.execute(args, 1)
        self.assertFalse(result["current"])
        first, second = [publication.alias(f"canary-{i}") for i in range(2)]
        self.assertEqual(result["missing"], [
            dict(wave=1, case=first, expected_observations=2, missing_prerequisites=[]),
            dict(wave=2, case=second, expected_observations=2, missing_prerequisites=[first]),
        ])
        self.assertFalse(args["out"].exists())

    def test_retained_difference_or_blocked_attempt_is_not_a_pass(self):
        for status in ("difference", "blocked"):
            args = self.prepare(["match", status])
            result = self.execute(args, 1)
            self.assertTrue(result["current"])
            self.assertFalse(result["compatible"])
            self.assertEqual(self.execute(args, 1, receipt=result["index_sha256"]), result)
            for path in (args["out"] / "report").iterdir():
                self.assertNotIn(b"canary", path.read_bytes())

    def test_old_green_cannot_replace_the_new_release_or_its_attempt(self):
        old = self.prepare(previous=True)
        success = self.execute(old)["index_sha256"]
        current = self.prepare(["match", "difference"])
        self.execute(dict(current, incoming=old["incoming"]), 2)
        self.execute(dict(current, out=old["out"]), 2, receipt=success)
        self.execute(dict(current, out=old["out"], incoming=old["incoming"]), 2, receipt=success)
        result = self.execute(current, 1)
        self.execute(current, 2, receipt=success)
        self.assertFalse(result["compatible"])

    def test_green_from_same_revision_does_not_cover_a_new_attempt(self):
        old = self.prepare()
        success = self.execute(old)["index_sha256"]
        retry = self.prepare(["blocked", "match"], attempt="run-2")
        self.assertEqual(ingest.read(old["run"])["gitcrab_sha"], ingest.read(retry["run"])["gitcrab_sha"])
        self.execute(dict(retry, incoming=old["incoming"]), 2)
        self.execute(dict(retry, out=old["out"]), 2, receipt=success)

    def test_new_delivery_digest_cannot_cover_different_primary_observations(self):
        args = self.prepare()
        self.execute(args)
        path = next(args["incoming"].iterdir())
        batch = ingest.read(path)
        batch["batch"]["records"][1]["observation"]["body"]["ok"] = False
        path.write_bytes(ledger.encode(batch))
        index = args["out"] / "index.json"
        changed = ingest.read(index)
        changed["deliveries"][path.name] = ledger.digest(path.read_bytes())
        index.write_bytes(ledger.encode(changed))
        self.execute(args, 2, receipt=ledger.digest(index.read_bytes()))

    def collect(self, outcomes=("match", "match"), *, attempt="run-1"):
        args = self.prepare(outcomes, attempt=attempt)
        root = args["out"].parent / "spool"
        run, profile, bindings = map(ingest.read, (args["run"], args["profile"], args["bindings"]))
        scope = ledger.check_inventory(args["scope"], profile)

        def worker(_pause):
            ticket = max(root.glob("wave-*.json"), key=lambda item: int(item.stem.split("-")[-1]))
            for job in ingest.read(ticket)["jobs"]:
                name = publication.alias(job["case_id"]) + ".json"
                (root/"incoming"/name).write_bytes((args["incoming"]/name).read_bytes())

        with patch.object(shard_watch.time, "sleep", side_effect=worker):
            status = shard_watch.collect(root, run, scope, profile, bindings, parallel=args["parallel"],
                                         trusted=args["schedule_sha256"])
        return dict(args, incoming=root/"incoming", collector_status_sha256=ledger.digest(ledger.encode(status)),
                    collector_ledger_sha256=status["receipt"])

    def test_retained_index_carries_collector_status_and_verified_ledger(self):
        args = self.collect()
        issued = self.execute(args)
        index = ingest.read(args["out"]/"index.json")
        self.assertEqual(index["version"], 2)
        self.assertEqual(index["collector_status_sha256"], args["collector_status_sha256"])
        self.assertEqual(index["ledger_sha256"], args["collector_ledger_sha256"])
        self.assertTrue(issued["collector_verified"])
        self.assertEqual(self.execute(args, receipt=issued["index_sha256"]), issued)

    def test_one_collector_pin_never_issues_a_plain_index(self):
        args = self.collect()
        for key in ("collector_status_sha256", "collector_ledger_sha256"):
            with self.subTest(omitted=key), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit) as failure:
                    self.execute({k: v for k, v in args.items() if k != key})
                self.assertEqual(failure.exception.code, 2)
                self.assertIn("supply both collector pins", errors.getvalue())
                self.assertFalse(args["out"].exists())

    def test_collected_difference_stays_negative_in_store(self):
        args = self.collect(("match", "difference"))
        args.update(expires_at=2500)
        receipt = self.execute(args, 1)["index_sha256"]
        result = self.execute(self.store(args), 1, receipt=receipt, now=1500, stored=True)
        self.assertTrue(result["collector_verified"])
        self.assertFalse(result["compatible"])

    def test_watched_serial_success_cannot_cover_a_new_attempt(self):
        args = self.collect()
        serial = test_reproduce.series(ingest.read(args["run"]), args["scope"], memory=10, count=400)
        current = args | serial
        issued = self.execute(current)
        self.assertTrue(issued["collector_verified"])
        self.assertTrue(issued["serial_budget_met"])
        self.assertFalse(issued["capacity_verified"])
        receipt = issued["index_sha256"]
        replay = self.execute(self.store(current), receipt=receipt, stored=True)
        self.assertTrue(replay["serial_budget_met"])
        self.execute(args, 2, receipt=receipt)
        for key in serial:
            with self.subTest(omitted=key), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failure:
                self.execute({k: v for k, v in current.items() if k != key}, receipt=receipt)
            self.assertEqual(failure.exception.code, 2)
        retry = self.collect(attempt="next-run")
        self.execute(retry | serial, 2)
        self.assertFalse(retry["out"].exists())
        blocked = test_reproduce.series(ingest.read(retry["run"]), retry["scope"], memory=10, count=400, block="C")
        original = self.execute(retry | blocked, 1)
        stale = ingest.read(serial["serial"])
        stale["lock"] = blocked["serial_lock"]
        blocked["serial"].write_bytes(ledger.encode(stale))
        blocked["serial_receipt"] = ledger.digest(blocked["serial"].read_bytes())
        self.execute(retry | blocked, 2, receipt=original["index_sha256"])

    def test_blocked_serial_leg_stays_negative_despite_green_http_and_store(self):
        args = self.prepare()
        serial = test_reproduce.series(ingest.read(args["run"]), args["scope"], memory=12, block="B")
        args.update(serial)
        issued = self.execute(args, 1)
        result = self.execute(self.store(args), 1, receipt=issued["index_sha256"], stored=True)
        self.assertTrue(result["compatible"])
        self.assertFalse(result["serial_budget_met"])
        self.assertFalse(result["capacity_verified"])
        summary = ingest.read(args["out"] / "report/summary.json")
        self.assertEqual(summary["performance"]["legs"]["B"]["blockers"], ["transfer_failed"])

    def test_rehashed_mixed_serial_environment_never_issues_an_index(self):
        args = self.prepare()
        serial = test_reproduce.series(ingest.read(args["run"]), args["scope"], memory=10)
        path = serial["serial"]
        data = ingest.read(path)
        data["results"]["C"][0]["environment"]["host"] = "9"*64
        path.write_bytes(ledger.encode(data))
        serial["serial_receipt"] = ledger.digest(path.read_bytes())
        self.execute(args | serial, 2)
        self.assertFalse(args["out"].exists())

    def test_missing_collected_delivery_retains_diagnostics(self):
        args = self.collect()
        next(args["incoming"].iterdir()).unlink()
        result = self.execute(args, 1)
        self.assertEqual(len(result["missing"]), 1)
        self.assertNotIn("collector_verified", result)
        self.assertFalse(args["out"].exists())

    def test_replaced_ticket_after_issue_loses_store_credit(self):
        args = dict(self.collect(), expires_at=2500)
        receipt = self.execute(args)["index_sha256"]
        ticket = args["incoming"].parent/"wave-1.json"
        ticket.write_bytes(ticket.read_bytes()+b" ")
        self.execute(self.store(args), 2, receipt=receipt, now=1500)

    def test_changed_spool_during_reconstruction_never_publishes(self):
        args = self.collect()
        original = tool.retain

        def replace(*a, **kw):
            result = original(*a, **kw)
            path = args["incoming"].parent/"status.json"
            path.write_bytes(path.read_bytes()+b" ")
            return result

        with patch.object(tool, "retain", side_effect=replace):
            self.execute(args, 2)
        self.assertFalse(args["out"].exists())

    def test_same_release_prior_collector_pins_cannot_authorize_new_attempt(self):
        first = self.collect(attempt="first")
        args = self.collect(attempt="second")
        for key in ("collector_status_sha256", "collector_ledger_sha256"):
            self.execute(dict(args, **{key: first[key]}), 2)
            self.assertFalse(args["out"].exists())

    def test_collector_bound_index_cannot_be_downgraded_to_plain_envelopes(self):
        args = self.collect()
        receipt = self.execute(args)["index_sha256"]
        plain = {k: v for k, v in args.items() if not k.startswith("collector_")}
        plain["incoming"] = args["out"].parent / "incoming"
        self.execute(plain, 2, receipt=receipt)

    def test_independent_ledger_must_be_available_and_intact(self):
        args = self.collect()
        artifact = next((args["incoming"].parent/"ledger/artifacts").iterdir())
        artifact.write_bytes(artifact.read_bytes()+b" ")
        self.execute(args, 2)
        self.assertFalse(args["out"].exists())

    def test_spool_cannot_be_output_parent(self):
        args = self.collect()
        args["out"] = args["incoming"].parent/"retained"
        self.execute(args, 2)
        self.assertFalse(args["out"].exists())

    def test_same_plan_different_successful_rows_cannot_replace_collected_failure(self):
        args = self.collect(("match", "difference"))
        green = self.collect()
        self.assertEqual(args["schedule_sha256"], green["schedule_sha256"])
        self.execute(dict(args, incoming=green["incoming"]), 2)
        self.assertFalse(args["out"].exists())

    def test_real_clock_cli_retains_a_standard_http_manifest(self):
        now = int(time.time())
        args = dict(self.prepare(), issued_at=now - 60, expires_at=now + 600)

        def invoke(script, mode, **kwargs):
            command = [sys.executable, "-B", script.__file__, mode]
            for key, value in kwargs.items():
                command.extend(["--" + key.replace("_", "-"), str(value)])
            return ledger.decode(subprocess.check_output(command))

        issued = invoke(tool, "issue", **args)
        verified = invoke(tool, "verify", **args, index_sha256=issued["index_sha256"])
        self.assertEqual(verified, issued)
        out = args["out"]
        record = invoke(retention, "verify", ledger=out / "ledger", scope=args["scope"], rules=args["rules"],
                        report=out / "report", manifest=out / "retention.json",
                        run_sha256=ledger.digest(args["run"].read_bytes()), lock=args["lock"],
                        receipt=issued["ledger_sha256"], manifest_sha256=issued["manifest_sha256"],
                        issued_at=args["issued_at"], expires_at=args["expires_at"])
        self.assertTrue(record["current"])
        self.assertFalse(record["release"])

    def test_mix_environment_schedule_or_attempt_budget(self):
        args = self.prepare()
        path = next(args["incoming"].iterdir())
        original = ingest.read(path)
        for name in ("machine_sha256", "binary_sha256", "fixture_sha256", "run_id", "schedule", "partial"):
            changed = deepcopy(original)
            if name == "schedule":
                changed["schedule_sha256"] = "b"*64
            elif name == "partial":
                changed["batch"]["records"].pop()
            else:
                run = dict(ingest.read(args["run"]), **{name: "9"*64})
                changed["batch"]["run_sha256"] = shards.digest(run)
            path.write_bytes(ledger.encode(changed))
            with self.subTest(name=name):
                self.execute(args, 2)
                self.assertFalse(args["out"].exists())

    def test_expiry_policy_and_clock_change(self):
        args = self.prepare()
        self.execute(args, 2, now=999)
        result = self.execute(args)
        receipt = result["index_sha256"]
        self.execute(args, 2, receipt=receipt, now=2000)
        self.execute(dict(args, expires_at=3000), 2, receipt=receipt, now=2000)
        self.execute(dict(args, parallel=4), 2, receipt=receipt)
        self.execute(dict(args, lock="a"*64), 2, receipt=receipt)

    def test_expiry_during_reconstruction_never_commits_a_receipt(self):
        args = self.prepare()
        original = publication.rebuild
        clock = [1000]

        def delayed(*a, **kw):
            clock[0] = 2000
            return original(*a, **kw)

        with patch.object(publication, "rebuild", side_effect=delayed), \
                patch.object(retention, "now", side_effect=lambda: clock[0]), redirect_stdout(io.StringIO()):
            argv = ["issue"]
            for key, value in args.items():
                argv.extend(["--" + key.replace("_", "-"), str(value)])
            self.assertEqual(tool.main(argv), 2)
        self.assertFalse(args["out"].exists())

    def test_changed_ledger_retention_or_report_member(self):
        args = self.prepare()
        receipt = self.execute(args)["index_sha256"]
        root = args["out"]
        for path in (root / "index.json", root / "retention.json", root / "report/summary.json",
                     next((root / "ledger/artifacts").iterdir()), next(args["incoming"].iterdir())):
            raw = path.read_bytes()
            with self.subTest(file=path.name):
                path.write_bytes(raw + b" ")
                self.execute(args, 2, receipt=receipt)
                path.write_bytes(raw)
        for folder in (args["incoming"], root, root / "ledger", root / "ledger/artifacts", root / "report"):
            extra = folder / "private.log"
            extra.write_bytes(b"canary")
            self.execute(args, 2, receipt=receipt)
            extra.unlink()

    def test_renamed_indirect_or_deleted_input(self):
        args = self.prepare()
        receipt = self.execute(args)["index_sha256"]
        first, second = args["incoming"].iterdir()
        saved = args["scope"] / "saved"
        first.rename(saved)
        first.symlink_to(saved)
        self.execute(args, 2, receipt=receipt)
        first.unlink()
        first.write_bytes(second.read_bytes())
        self.execute(args, 2, receipt=receipt)
        first.unlink()
        result = self.execute(args, 1, receipt=receipt)
        self.assertEqual(result["missing"][0]["case"], first.stem)

    def test_omitting_both_pins_cannot_issue_an_unwatched_index_for_a_spool(self):
        args = self.collect()
        plain = {k: v for k, v in args.items() if not k.startswith("collector_")}
        self.execute(plain, 2)
        self.assertFalse(args["out"].exists())

    def test_late_complete_delivery_after_stop_cannot_issue_a_plain_report(self):
        for marker in ("status.json", "wave-1.json", "wave-2.json"):
            with self.subTest(marker=marker):
                args = self.prepare()
                (args["incoming"].parent / marker).write_bytes(b"{}")
                self.execute(args, 2)
                self.assertFalse(args["out"].exists())

    def test_check_the_resolved_spool_even_through_an_indirect_parent(self):
        args = self.collect()
        plain = {k: v for k, v in args.items() if not k.startswith("collector_")}
        alias = args["incoming"].parent.parent / "alias"
        alias.symlink_to(args["incoming"].parent, target_is_directory=True)
        plain["incoming"] = alias / "incoming"
        self.execute(plain, 2)
        self.assertFalse(args["out"].exists())

    def test_new_ticket_or_changed_input_during_standalone_rebuild(self):
        original = tool.retain
        for change in ("ticket", "rewrite", "extra", "gone"):
            with self.subTest(change=change):
                args = self.prepare()

                def replace(*a, **kw):
                    result = original(*a, **kw)
                    incoming = args["incoming"]
                    first = next(incoming.iterdir())
                    if change == "ticket":
                        (incoming.parent/"wave-1.json").write_bytes(b"{}")
                    elif change == "rewrite":
                        first.write_bytes(first.read_bytes()+b" ")
                    elif change == "extra":
                        (incoming/"extra").write_bytes(b"{}")
                    else:
                        first.unlink()
                    return result

                with patch.object(tool, "retain", side_effect=replace):
                    self.execute(args, 2)
                self.assertFalse(args["out"].exists())
