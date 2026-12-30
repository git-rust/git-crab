"""Offline checks for the local QA project webhook translations."""
from copy import deepcopy
import http.client
from urllib.parse import urlsplit
import unittest
from uuid import UUID

import effects_receiver
import ledger
import rspec_webhooks as hooks


class HookTests(unittest.TestCase):
    def test_single_delivery_is_acknowledged_and_legacy_issue_mode_is_strict(self):
        for event in ("Tag Push Hook", "Release Hook", "Deployment Hook"):
            with self.subTest(event=event), effects_receiver.receiver(acknowledge=event) as sink:
                headers = {"webhook-id": str(UUID(int=1)), "idempotency-key": str(UUID(int=1)),
                           "x-gitlab-webhook-uuid": str(UUID(int=2)), "x-gitlab-event": event,
                           "x-gitlab-token": sink.token}
                raw = ledger.encode(dict(project=dict(id=1)))
                self.assertFalse(effects_receiver.parse(headers, raw, sink.token)["valid"])
                conn = http.client.HTTPConnection("127.0.0.1", urlsplit(sink.url).port, timeout=3)
                try:
                    conn.request("POST", "/events", raw, headers)
                    self.assertEqual(conn.getresponse().status, 200)
                    self.assertTrue(sink.await_count(1)[0]["valid"])
                finally:
                    conn.close()

    def test_unknown_header_not_accepted(self):
        with self.assertRaises(ValueError), effects_receiver.receiver(acknowledge="unknown"):
            self.fail("unsupported event")


SHA = "a"*40
PROJECT = dict(name="example", id=12)
MILLIS = "2026-01-10T15:20:30.002"
COMMIT = dict(id=SHA, timestamp="2026-01-10T15:20:30+00:00", author=dict(email="swapowner@example.invalid"))


def delivery(kind, n=1):
    body = dict(project=PROJECT.copy(), object_kind=kind)
    if kind == "tag_push":
        body.update(ref="refs/tags/qa-v1", after=SHA, before="0"*40, checkout_sha=SHA, commits=[deepcopy(COMMIT)])
    elif kind == "release":
        body.update(tag=hooks.TAG, action="create", commit=deepcopy(COMMIT), created_at=MILLIS+"Z", released_at=MILLIS+"Z")
    else:
        body.update(deployment_id=99, ref="main", status="running" if n == 1 else "success",
                    status_changed_at=MILLIS+"+00:00", environment=hooks.ENVIRONMENT,
                    commit_url="http://example.invalid/-/commit/"+SHA)
    return dict(body=body, valid=True, key=str(UUID(int=n)), attempt=str(UUID(int=n+5)))


def log(kind, item, number):
    headers = {"X-Gitlab-Event": hooks.CASES[kind][2], "X-Gitlab-Token": "[REDACTED]",
               "Idempotency-Key": item["key"]}
    return dict(trigger=kind+"_hooks", request_headers=headers, request_data=hooks.journal_body(kind, item["body"]),
                id=number, response_status="200")


class CallbackChecks(unittest.TestCase):
    def test_tag_and_release_bind_exact_fixture(self):
        for kind, fields in (("tag_push", ["before", "after", "checkout_sha", "ref"]),
                             ("release", ["tag", "action"])):
            row = delivery(kind)
            self.assertEqual(hooks.differences(kind, [row], PROJECT, SHA), [])
            for key in fields+["object_kind", "project"]:
                changed = dict(row, body=row["body"] | {key: "other"})
                with self.assertRaises(ValueError):
                    hooks.differences(kind, [changed], PROJECT, SHA)
            commit = row["body"]["commits"][0] if kind == "tag_push" else row["body"]["commit"]
            commit["id"] = "b"*40
            with self.assertRaises(ValueError):
                hooks.differences(kind, [row], PROJECT, SHA)

    def test_three_release_timestamp_fields_have_different_formats(self):
        row = delivery("release")
        row["body"]["created_at"] = "2026-02-30T15:20:30.002Z"
        row["body"]["released_at"] = MILLIS+"+00:00"
        row["body"]["commit"]["timestamp"] = MILLIS+"Z"
        self.assertEqual(hooks.differences("release", [row], PROJECT, SHA),
                         ["created_at", "released_at", "commit.timestamp"])

    def test_distinct_lifecycle_events_and_success_precision(self):
        pair = [delivery("deployment", n) for n in (1, 2)]
        self.assertEqual(hooks.differences("deployment", pair[::-1], PROJECT, SHA, 99), [])
        for value in (None, MILLIS+"Z", MILLIS+"001+00:00", "2026-01-10T15:20:30+00:00"):
            pair[1]["body"]["status_changed_at"] = value
            self.assertEqual(hooks.differences("deployment", pair, PROJECT, SHA, 99), ["status_changed_at"])

    def test_no_merging_duplicate_or_unrelated_deliveries(self):
        pair = [delivery("deployment", n) for n in (1, 2)]
        for changed in (pair[:1], pair+pair, [pair[0], pair[0]]):
            with self.assertRaises(ValueError):
                hooks.differences("deployment", changed, PROJECT, SHA, 99)
        for key in ("key", "attempt"):
            changed = [pair[0], pair[1] | {key: pair[0][key]}]
            with self.assertRaises(ValueError):
                hooks.differences("deployment", changed, PROJECT, SHA, 99)
        for key in ("deployment_id", "environment", "commit_url", "ref", "status"):
            changed = deepcopy(pair)
            changed[0]["body"][key] = "other"
            with self.assertRaises(ValueError):
                hooks.differences("deployment", changed, PROJECT, SHA, 99)

    def test_journal_must_match_both_deliveries(self):
        items = [delivery("deployment", n) for n in (1, 2)]
        rows = [log("deployment", items[i], i+1) for i in (1, 0)]
        self.assertEqual(hooks.check_journal("deployment", items, rows), ledger.digest(ledger.encode(rows)))
        for bad in (rows[::-1], rows[:1], [rows[0], dict(rows[0], id=1)]):
            with self.assertRaises(ValueError):
                hooks.check_journal("deployment", items, bad)
        for key in ("trigger", "response_status", "request_data"):
            with self.assertRaises(ValueError):
                hooks.check_journal("deployment", items, [rows[0] | {key: "changed"}, rows[1]])

    def test_journal_redaction_is_narrow_and_does_not_change_original(self):
        for kind in ("release", "tag_push"):
            item = delivery(kind)
            row = log(kind, item, 2)
            self.assertNotIn("swapowner", str(row))
            self.assertIn("swapowner", str(item))
            self.assertEqual(hooks.check_journal(kind, [item], [row]), ledger.digest(ledger.encode([row])))
            with self.assertRaises(ValueError):
                hooks.check_journal(kind, [item], [row | dict(request_data=item["body"])])
            row["request_headers"]["X-Gitlab-Token"] = "unexpected"
            with self.assertRaises(ValueError):
                hooks.check_journal(kind, [item], [row])


if __name__ == "__main__":
    unittest.main()
