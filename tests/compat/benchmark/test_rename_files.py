"""R00. File lookup, role and history checks for the reused project path."""

from collections import Counter
from copy import deepcopy
from io import StringIO
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import ledger
import rename
import rename_data as data
import rename_files as files
import rename_local


ORIGINAL = "b" * 40
REPLACEMENT = "c" * 40
TARGETS = {
    "23": (ORIGINAL, {"owner", "maintainer"}),
    "qa-target%2Frenamed": (ORIGINAL, {"owner", "maintainer"}),
    "29": (ORIGINAL, {"owner"}),
    "swap-lab%2Fprivate-copy": (ORIGINAL, {"owner"}),
    "32": (REPLACEMENT, {"owner", "reporter"}),
    "qa-source%2Forigin": (REPLACEMENT, {"owner", "reporter"}),
}


def fixture():
    journey = rename.Journey(Mock(), {})
    journey.pid, journey.copy, journey.head = 23, 29, ORIGINAL
    journey.tracked.update(replacement=32, replacement_tip=REPLACEMENT)
    return journey


def run(*, fault=False, access=False, change=None):
    journey = fixture()

    def reply(method, url, actor):
        parsed = urlsplit(url)
        key = parsed.path.split("/")[4]
        head, readers = TARGETS[key]
        ref = head if key.isdigit() else "main"
        assert method == "GET" and url == f"/api/v4/projects/{key}/repository/files/proof.txt?ref={ref}"
        if actor in readers:
            body = dict(
                content="UjAwLW5lZWRsZQo=", encoding="base64", file_name="proof.txt",
                file_path="proof.txt", size=11, execute_filemode=False, ref=ref,
                blob_id="94cf361f015b6d72b4780a044996e1b0c5dba8cf",
                content_sha256=ledger.digest(b"R00-needle\n"),
                commit_id=head, last_commit_id=head,
            )
            response = dict(status=200, body=body)
        else:
            response = dict(status=404, body={"message": "404 Project Not Found"})
        response.update(location=None, type="application/json; charset=utf-8")
        if change:
            change(journey.prefix, key, actor, response)
        return response

    journey.client.request.side_effect = reply
    for journey.prefix in ("reclaimed.initial", "reclaimed.restart"):
        files.observe(journey, fault, access=access)
    return journey


class FileReadbacks(TestCase):
    def test_numeric_commits_and_branch_paths_for_all_readers(self):
        journey = run()
        self.assertEqual(files.check(journey.rows, False), [])
        self.assertEqual(journey.client.request.call_count, 20)
        self.assertEqual(Counter(r["role"] for r in journey.rows), dict(owner=12, reporter=4, maintainer=4))
        self.assertTrue(all(r["status"] == 200 and not r["differences"] for r in journey.rows))
        self.assertTrue(all(r["domain"] == "W03" and r["route"] == data.ROUTES["file"] for r in journey.rows))
        for value in (ORIGINAL, REPLACEMENT, "UjAwLW5lZWRsZQo=", "proof.txt"):
            self.assertNotIn(value.encode(), ledger.encode(journey.rows))

    def test_both_lookups_enforce_group_inheritance_and_private_fork(self):
        journey = run(access=True)
        self.assertEqual(files.check(journey.rows, False, access=True), [])
        self.assertEqual(journey.client.request.call_count, 48)
        self.assertEqual(Counter(r["status"] for r in journey.rows), {200: 20, 404: 28})
        self.assertFalse(any(r["differences"] for r in journey.rows))
        expected = Counter(
            (key, role, 200 if role in readers else 404)
            for key, (_, readers) in TARGETS.items()
            for role in ("owner", "reporter", "maintainer", "outsider")
        )
        for phase in ("reclaimed.initial", "reclaimed.restart"):
            actual = Counter(
                (call.args[1].split("/")[4], call.args[2], row["status"])
                for call, row in zip(journey.client.request.call_args_list, journey.rows, strict=True)
                if row["selector"].startswith(phase)
            )
            self.assertEqual(actual, expected)

    def test_actual_substitution_changes_only_history(self):
        journey = run(fault=True)
        self.assertEqual(files.check(journey.rows, True), ["claim_files.replacement.path.owner"])
        changed, = [r for r in journey.rows if r["differences"]]
        self.assertEqual(changed["selector"], "reclaimed.restart.claim_files.replacement.path.owner")
        self.assertEqual(changed["differences"], ["history"])
        identity = changed["status"], changed["requested_project"], changed["history"]
        self.assertEqual(identity, (200, "source", "source"))
        self.assertTrue(changed["bytes"] and changed["metadata"] and changed["direct"])
        reads = [c.args for c in journey.client.request.call_args_list if c.args[2] == "owner"]
        path = "/api/v4/projects/qa-target%2Frenamed/repository/files/proof.txt?ref=main"
        self.assertEqual(reads[-1], ("GET", path, "owner"))
        self.assertEqual(reads[-1], reads[-5])

    def test_commit_and_last_change_cannot_disagree_even_with_identical_bytes(self):
        for field in ("commit_id", "last_commit_id"):
            def corrupt(phase, key, actor, response):
                if phase == "reclaimed.restart" and key == "qa-source%2Forigin" and actor == "reporter":
                    response["body"][field] = ORIGINAL

            with self.subTest(field=field):
                rows = run(change=corrupt).rows
                self.assertEqual(files.check(rows, False), ["claim_files.replacement.path.reporter"])
                self.assertEqual(rows[-1]["history"], "unexpected")
                self.assertEqual(rows[-1]["differences"], ["history"])

    def test_typed_metadata_and_bytes_for_every_read(self):
        for field, value in (("size", 11.0), ("file_path", "other"), ("file_name", "proof.bin"),
                             ("execute_filemode", 0), ("blob_id", ORIGINAL), ("ref", "HEAD"),
                             ("extra", True), ("content_sha256", ORIGINAL), ("content", None),
                             ("content", "UjAwLW5lZWRsZQo=\n"), ("encoding", "text")):
            def corrupt(phase, key, actor, response):
                response["body"][field] = value

            with self.subTest(field=field):
                rows = run(change=corrupt).rows
                self.assertEqual(files.check(rows, False), [])
                expected = "bytes" if field in ("content", "encoding", "content_sha256") else "metadata"
                self.assertTrue(all(r["differences"] == [expected] for r in rows))

    def test_no_redirect_or_successful_wrong_media(self):
        for changes, verdict in ((dict(status=301), "status"), (dict(type="text/plain"), "json"),
                                 (dict(location="/projects/23"), "direct"), (dict(body=[]), "history")):
            def corrupt(phase, key, actor, response):
                if key == "29" and phase == "reclaimed.restart":
                    response.update(changes)

            with self.subTest(changes=changes):
                rows = run(change=corrupt).rows
                self.assertEqual(files.check(rows, False), ["claim_files.fork.id.owner"])
                self.assertEqual([r["role"] for r in rows if verdict in r["differences"]], ["owner"])

    def test_generic_denial_and_extra_fields_are_differences(self):
        for body, shape in (({"message": "Not found"}, "generic"), (None, "unexpected"),
                            ({"message": "404 Project Not Found", "content": "private"}, "unexpected")):
            def corrupt(phase, key, actor, response):
                if phase == "reclaimed.restart" and key == "29" and actor == "outsider":
                    response["body"] = body

            with self.subTest(shape=shape):
                rows = run(access=True, change=corrupt).rows
                self.assertEqual(files.check(rows, False, access=True), ["claim_files.fork.id.outsider"])
                changed, = [r for r in rows if r["differences"]]
                self.assertEqual(changed["differences"], ["hidden"])
                self.assertEqual(changed["denial_shape"], shape)
                self.assertNotIn(b"private", ledger.encode(rows))

    def test_stale_path_cannot_pass_even_when_both_phases_agree(self):
        def stale(phase, key, actor, response):
            if key == "qa-source%2Forigin":
                response["body"].update(commit_id=ORIGINAL, last_commit_id=ORIGINAL)

        rows = run(change=stale).rows
        self.assertEqual(files.check(rows, False), [])
        changed = [r for r in rows if r["differences"]]
        self.assertEqual(len(changed), 4)
        self.assertTrue(all(r["differences"] == ["history"] and r["bytes"] for r in changed))

    def test_revoked_reader_cannot_see_a_file_or_redirect(self):
        def visible(phase, key, actor, response):
            if phase == "reclaimed.restart" and key == "qa-target%2Frenamed" and actor == "reporter":
                response.update(status=200, location="/other", body={"content": "private"})

        rows = run(access=True, change=visible).rows
        self.assertEqual(files.check(rows, False, access=True), ["claim_files.source.path.reporter"])
        changed, = [r for r in rows if r["differences"]]
        self.assertEqual(changed["differences"], ["status", "direct", "hidden"])
        self.assertNotIn(b"private", ledger.encode(rows))

    def test_wrong_substitute_requires_a_real_direct_original_file(self):
        for change in (dict(status=404), dict(location="/other"), dict(type=None), dict(body={}),
                       dict(body=dict(commit_id=ORIGINAL, last_commit_id=ORIGINAL))):
            def corrupt(phase, key, actor, response):
                if phase == "reclaimed.restart" and key == "qa-target%2Frenamed" and actor == "owner":
                    calls.append(key)
                    if len(calls) == 2:
                        response.update(change)

            calls = []
            with self.subTest(change=change), self.assertRaises(ValueError):
                files.check(run(fault=True, change=corrupt).rows, True)

    def test_mixed_or_unrelated_failures_cannot_confirm_the_control(self):
        rows = run(fault=True).rows
        changed = next(r for r in rows if r["differences"])
        changed["history"] = "unexpected"
        with self.assertRaises(ValueError):
            files.check(rows, True)
        rows = run(fault=True).rows
        rows[0].update(bytes=False, differences=["bytes"])
        with self.assertRaises(ValueError):
            files.check(rows, True)
        with self.assertRaises(ValueError):
            files.check(run().rows, True)
        with self.assertRaises(ValueError):
            other = dict(selector="reclaimed.initial.reclaim.fetch", differences=["commit"])
            files.check([other, *run(fault=True).rows], True)

    def test_missing_duplicate_reordered_and_unrequested_probes(self):
        rows = run().rows
        for probes in (rows[1:], rows[:-1], rows + rows[-1:], rows[::-1], rows[:1] * 2 + rows[2:],
                       run(access=True).rows):
            with self.assertRaises(ValueError):
                files.check(probes, False)
        with self.assertRaises(ValueError):
            files.check(rows, False, access=True)

    def test_wrong_binding_or_fabricated_verdict_is_incomplete(self):
        rows = run().rows
        for field, value in (("domain", "W06"), ("role", "reporter"), ("expected_status", 200.0),
                             ("route", data.ROUTES["read"]), ("requested_project", "fork"),
                             ("status", 200.0), ("status", 1000), ("direct", 1), ("json", 1),
                             ("metadata", 1), ("bytes", 1), ("history", "fork"), ("history", "replacement"),
                             ("differences", ["bytes"]), ("body", "unprojected")):
            probes = deepcopy(rows)
            probes[0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                files.check(probes, False)

    def test_denial_verdict_and_shape_cannot_be_forged(self):
        for shape in ("generic", "unexpected", "anything"):
            rows = run(access=True).rows
            next(r for r in rows if r["status"] == 404)["denial_shape"] = shape
            with self.assertRaises(ValueError):
                files.check(rows, False, access=True)

    def test_unbound_claims_are_rejected_before_io(self):
        for phase, pid, head in (("before", 32, REPLACEMENT), ("reclaimed.initial", 23, REPLACEMENT),
                                 ("reclaimed.initial", True, REPLACEMENT), ("reclaimed.initial", 32, "main"),
                                 ("reclaimed.initial", 32, ORIGINAL)):
            journey = fixture()
            journey.prefix = phase
            journey.tracked.update(replacement=pid, replacement_tip=head)
            with self.subTest(phase=phase, pid=pid), self.assertRaises(ValueError):
                files.observe(journey, False)
            journey.client.request.assert_not_called()

    def test_cli_requires_the_parent_journey(self):
        args = ["rename_local.py", "--source-sha", "rev", "--binary-sha256", "digest",
                "--binary", "bin", "--scope", "lock", "--ce-source", "ce", "--out", "out"]
        for options in (["--reclaim-files"], ["--reclaim-file-access"], ["--fault", "wrong-reclaimed-file"]):
            with (self.subTest(options=options), patch("sys.argv", args + options),
                  patch("sys.stderr", StringIO()) as err):
                with self.assertRaises(SystemExit) as result:
                    rename_local.main()
                self.assertEqual(result.exception.code, 2)
                self.assertIn("requires", err.getvalue())
