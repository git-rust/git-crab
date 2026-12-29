from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import contributor as c
import contributor_access as member
import ledger

REMOTE = "http://127.0.0.1:31001/r00owner/journey.git"
TIP = "7" * 40


def full():
    rows = [member.receipt(phase, TIP, role) for phase in member.PHASES for role in (c.DEV, c.OWNER)]
    return dict(
        with_lfs=True,
        member_reads=rows,
        commits=dict(topic=TIP),
        publication=dict(sha256=member.OID),
        attachment_sha256=member.OID,
    )


def response(code, stderr=b""):
    return SimpleNamespace(returncode=code, stderr=stderr)


class AccessTests(TestCase):
    def test_batch_is_the_exact_local_attachment(self):
        target = REMOTE + "/info/lfs/objects/" + member.OID
        obj = dict(member.OBJECT, actions=dict(download=dict(href=target)))
        member.validate_batch(REMOTE, dict(objects=[obj]), 200)
        for items in (
            [],
            [obj, obj],
            [obj | dict(size=True)],
            [obj | dict(oid="1" * 64)],
            [obj | dict(actions=dict(download=dict(href=target + "0")))],
        ):
            with self.assertRaises(c.Handoff):
                member.validate_batch(REMOTE, dict(objects=items), 200)

    def test_hidden_batch_must_be_a_project_denial(self):
        member.validate_batch(REMOTE, dict(message="Not found"), 404)
        for status, data in (
            (403, dict(message="Not found")),
            (401, dict(message="Not found")),
            (404, dict(message="unknown")),
            (404, dict(message="Not found", objects=[])),
        ):
            with self.assertRaises(c.Handoff):
                member.validate_batch(REMOTE, data, status)

    def test_failed_fetch_does_not_imply_denial(self):
        message = b"batch response: Not found\n" + (REMOTE + "/info/lfs").encode()
        member.verify_fetch(response(2, message), REMOTE, True)
        for result in (
            response(2),
            response(2, b"batch response: transport unavailable " + (REMOTE + "/info/lfs").encode()),
            response(128, message),
            response(0),
            response(2, message.replace(b"journey", b"other")),
        ):
            with self.assertRaises(c.Handoff):
                member.verify_fetch(result, REMOTE, True)
        with self.assertRaises(c.Handoff):
            member.verify_fetch(response(2, message), REMOTE, False)

    def test_only_exact_attachment_allowed(self):
        with tempfile.TemporaryDirectory() as name:
            store = Path(name).resolve()
            data = member.local.ARTIFACT
            oid = ledger.digest(data)
            file = store / "objects" / oid[:2] / oid[2:4] / oid
            file.parent.mkdir(parents=True)
            file.write_bytes(data)
            seen = member.timed_lfs.inspect_store(store, empty=False, expected=data)
            self.assertEqual(seen, dict(member.OBJECT, object_count=1))
            with self.assertRaises(ValueError):
                member.timed_lfs.inspect_store(store, empty=True)
            file.write_bytes(data[::-1])
            with self.assertRaises(ValueError):
                member.timed_lfs.inspect_store(store, empty=False, expected=data)

    def test_cached_reads_never_establish_access(self):
        report = full()
        member.complete(report)
        for i in (4, 6):
            row = report["member_reads"][i]
            self.assertEqual(
                (
                    row["phase"],
                    row["role"],
                    row["cache_control"],
                    row["batch"],
                    row["exit"],
                    row["cold_objects"],
                ),
                (member.PHASES[i // 2], c.DEV, 0, 404, 2, 0),
            )
            for mutation in (dict(exit=0), dict(cache_control=False), dict(cold_objects=1), dict(batch=200)):
                changed = full()
                changed["member_reads"][i].update(mutation)
                with self.assertRaises(c.Handoff):
                    member.complete(changed)

    def test_owner_remains_a_positive_control(self):
        for i in (1, 3, 5, 7):
            report = full()
            row = report["member_reads"][i]
            self.assertEqual((row["role"], row["batch"], row["cold_objects"]), (c.OWNER, 200, 1))
            row.update(batch=404, cold_objects=0, exit=2)
            with self.assertRaises(c.Handoff):
                member.complete(report)

    def test_missing_or_changed_identity(self):
        for mutation in (
            dict(tip="2" * 40),
            dict(oid="3" * 64),
            dict(role=c.OWNER),
            dict(size=0),
            dict(extra="leak"),
        ):
            report = full()
            report["member_reads"][0].update(mutation)
            with self.assertRaises(c.Handoff):
                member.complete(report)
        report = full()
        report["member_reads"].pop()
        with self.assertRaises(c.Handoff):
            member.complete(report)

    def test_published_digest_and_attachment_must_match(self):
        for mutation in (
            dict(publication=dict(sha256="0" * 64)),
            dict(attachment_sha256="1" * 64),
            dict(with_lfs=False),
        ):
            with self.assertRaises(c.Handoff):
                member.complete(full() | mutation)

    def test_reads_finish_before_callback_stops_the_process(self):
        events = []

        def sender(phase, *_):
            events.append(("callback", phase))

        with patch.object(member, "inspect", side_effect=lambda phase, *_: events.append(("probe", phase))):
            member.combine(sender)("merged", None, None, None, None, None)
        self.assertEqual(events, [("probe", "merged"), ("callback", "merged")])
