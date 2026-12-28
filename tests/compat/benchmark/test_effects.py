"""Offline controls for the W10 receiver, journal and effect reconciliation."""

from copy import deepcopy
import unittest
from uuid import UUID

import effects
import effects_receiver as r
import effects_local as local
import inventory
import ledger

KEY = str(UUID(int=20))


def message():
    return dict(
        object_kind="issue",
        event_type="issue",
        project=dict(id=7),
        user=dict(id=3),
        object_attributes=dict(
            action="open", title=effects.TITLE, id=38, iid=2, project_id=7, confidential=False
        ),
    )


def receipt(n):
    return r.parse(
        {
            "webhook-id": KEY,
            "idempotency-key": KEY,
            "x-gitlab-webhook-uuid": str(UUID(int=n)),
            "x-gitlab-event": "Issue Hook",
            "x-gitlab-token": "PRIVATE",
        },
        ledger.encode(message()),
        "PRIVATE",
    )


def log(number, code):
    return dict(
        id=number,
        trigger="issue_hooks",
        response_status=str(code),
        request_data=message(),
        request_headers={
            "X-Gitlab-Token": "[REDACTED]",
            "X-Gitlab-Event": "Issue Hook",
            "Idempotency-Key": KEY,
        },
    )


class TestEffects(unittest.TestCase):
    def test_routes(self):
        base, _ = inventory.catalogs({})
        self.assertLessEqual(set(effects.ROUTES.values()), set(base["rest"]))
        self.assertEqual(len(effects.ROUTES), len(set(effects.ROUTES.values())))

    def test_path(self):
        self.assertEqual(
            effects.target("resend", 7, 8, 9), "/api/v4/projects/7/hooks/8/events/9/resend"
        )
        for args in ((1, True, 3), (1, -2, 3), (1, "8", 3), (1, 2)):
            with self.assertRaises(ValueError):
                effects.target("resend", *args)

    def test_strict_ids(self):
        self.assertFalse(effects.matches(dict(id=True), dict(id=1)))
        self.assertFalse(effects.matches({}, dict(value=None)))

    def test_payload(self):
        self.assertTrue(effects.identity(message(), 7, 3, 38, 2))
        for key in ("object_attributes", "project", "user"):
            item = message()
            item[key]["id"] = 1
            self.assertFalse(effects.identity(item, 7, 3, 38, 2))
        item = message()
        item["object_attributes"]["confidential"] = True
        self.assertFalse(effects.identity(item, 7, 3, 38, 2))

    def test_receipt_identity(self):
        event = receipt(1)
        self.assertNotIn(b"PRIVATE", ledger.encode(event))
        self.assertTrue(r.same([event, receipt(2), receipt(3)], 3))
        self.assertFalse(r.same([event, event], 2))
        self.assertFalse(r.same([event], 2))
        self.assertFalse(r.same([event, receipt(2), receipt(3)], 2))

    def test_changed_receipt(self):
        event = receipt(2)
        for key in ("key", "digest", "valid"):
            self.assertFalse(r.same([receipt(1), dict(event, **{key: False})], 2))

    def test_bad_receipt(self):
        for body in (b"[]", b"bad", b"{}", ledger.encode(message())):
            self.assertFalse(r.parse({}, body, "PRIVATE")["valid"])

    def test_journal(self):
        rows = [log(9, 200), log(6, 503)]
        self.assertTrue(effects.journal(rows, receipt(1), ["200", "503"]))
        for wrong in (
            rows[::-1],
            rows * 2,
            rows[:1],
            [dict(rows[0], id=6), rows[1]],
            [dict(rows[0], response_status=200), rows[1]],
        ):
            self.assertFalse(effects.journal(wrong, receipt(1), ["200", "503"]))

    def test_log_secrets_and_wrong_event(self):
        for k, bad in (
            ("X-Gitlab-Token", "PRIVATE"),
            ("Idempotency-Key", "wrong"),
            ("X-Gitlab-Event", "Push Hook"),
        ):
            item = log(6, 503)
            item["request_headers"][k] = bad
            self.assertFalse(effects.journal([item], receipt(1), ["503"]))
        item = log(6, 503)
        item["request_data"]["object_attributes"]["action"] = "close"
        self.assertFalse(effects.journal([item], receipt(1), ["503"]))

    def test_drift(self):
        before = dict(selector="initial.verify.x", status=200, differences=[])
        after = dict(before, selector="restart.verify.x")
        self.assertEqual(local.drift([before, after]), [])
        self.assertEqual(local.drift([before, dict(after, status=404)]), ["x"])
        with self.assertRaises(ValueError):
            local.drift([before])

    def test_failure_no_raw_evidence(self):
        item = dict(body=dict(message="PRIVATE"), headers={}, status=500, transport=True)
        client = effects.Lab(lambda *_: deepcopy(item), None, 7, 3)
        client.request("read", "hooks", 7)
        self.assertEqual(local.summarize(client.rows), {"difference": 1})
        self.assertNotIn(b"PRIVATE", ledger.encode(client.rows))
        with self.assertRaises(ValueError):
            client.request("read", "hooks", 7)

    def test_durable_queue(self):
        client = effects.Lab(None, None, 7, 3)
        client.queue("pending", lambda: (1, 0), (1, 0))
        client.queue("failure", lambda: (0, 0), (0, 1))
        client.queue("repeated", lambda: (0, 3), (0, 2))
        self.assertEqual(local.summarize(client.rows), {"observed": 1, "difference": 2})

    def test_wrong_event_preference(self):
        client = effects.Lab(None, None, 7, 3)
        client.start("settings", None, "owner", 200)
        client.row["status"] = 200
        client.custom(
            dict(
                level="custom",
                events=dict(new_note=False, moved_project=True, fixed_pipeline=False),
            )
        )
        self.assertEqual(client.row["differences"], ["custom-events"])

    def test_masking_on_api_output(self):
        sink = r.Sink()
        reply = dict(
            status=200,
            transport=True,
            headers={"content-type": "application/json"},
            body=[{"debug": sink.token}],
        )
        client = effects.Lab(lambda *_: reply, sink, 7, 3)
        client.request("read", "hooks", 7)
        self.assertEqual(client.row["differences"], ["masked"])
        self.assertNotIn(sink.token.encode(), ledger.encode(client.rows))

    def test_blocked_never_posts(self):
        client = effects.Lab(lambda *_: self.fail("unexpected request"), None, 7, 3)
        client.request("replay", "resend", 7, 9, None, data={})
        self.assertEqual(local.summarize(client.rows), {"blocked": 1})


if __name__ == "__main__":
    unittest.main()
