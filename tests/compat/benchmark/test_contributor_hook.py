"""Offline R00 controls for binding a webhook to its contribution."""
import unittest
from unittest.mock import patch
from uuid import UUID

import contributor as c
import contributor_hook as hook
import effects_receiver
import inventory
import ledger

ISSUE = dict(id=11, project_id=7, iid=2)
KEY = str(UUID(int=20))
ACTOR = 3
MARKER = "Merged commit " + "a" * 40


def receipt(number, **attrs):
    headers = {"webhook-id": KEY, "idempotency-key": KEY, "x-gitlab-event": "Issue Hook",
               "x-gitlab-webhook-uuid": str(UUID(int=number)), "x-gitlab-token": "unit"}
    data = dict(object_kind="issue", event_type="issue", project=dict(id=7), user=dict(id=ACTOR),
                object_attributes=dict(**ISSUE, action="update", author_id=ACTOR,
                                       updated_by_id=ACTOR, confidential=False, title=c.TITLE,
                                       state="opened", description=MARKER) | attrs,
                changes=dict(description=dict(current=MARKER)))
    return effects_receiver.parse(headers, ledger.encode(data), "unit")


def entry(number, code):
    return dict(id=number, trigger="issue_hooks", response_status=str(code),
                request_data=receipt(1)["body"], request_headers={
                    "X-Gitlab-Token": "[REDACTED]", "X-Gitlab-Event": "Issue Hook", "Idempotency-Key": KEY})


class ContributorCallbacks(unittest.TestCase):
    def test_inventory(self):
        self.assertLessEqual(set(hook.ROUTES.values()), set(inventory.catalogs({})[0]["rest"]))

    def test_positive(self):
        items = [receipt(i) for i in range(1, 4)]
        hook.event(items, 3, ISSUE, 7, ACTOR, MARKER)
        rows = [entry(12, 200), entry(11, 503)]
        self.assertEqual(hook.history(rows, items[0], ["200", "503"], [11]), [11, 12])

    def test_wrong_issue_even_when_accepted(self):
        item = receipt(1, id=10, iid=1)
        self.assertTrue(item["valid"])
        with self.assertRaisesRegex(c.Handoff, "event_to_issue"):
            hook.event([item], 1, ISSUE, 7, ACTOR, MARKER)

    def test_event_fields(self):
        for attrs in (dict(id=True), dict(project_id=8), dict(description="other"),
                      dict(action="open"), dict(author_id=1), dict(updated_by_id=1)):
            with self.subTest(attrs=attrs), self.assertRaises(c.Handoff):
                hook.event([receipt(1, **attrs)], 1, ISSUE, 7, ACTOR, MARKER)

    def test_target_identity(self):
        for pid, actor, marker in ((8, ACTOR, MARKER), (7, 4, MARKER), (7, ACTOR, "unrelated")):
            with self.assertRaises(c.Handoff):
                hook.event([receipt(1)], 1, ISSUE, pid, actor, marker)

    def test_retry_attempts(self):
        for tail in ([], [receipt(2)], [receipt(1), receipt(3)],
                     [receipt(2, iid=1), receipt(3)], [receipt(2), receipt(3), receipt(4)]):
            with self.assertRaisesRegex(c.Handoff, "delivery_identity"):
                hook.event([receipt(1)] + tail, 3, ISSUE, 7, ACTOR, MARKER)

    def test_changed_journal(self):
        for rows in ([entry(13, 503), entry(12, 200)], [entry(11, 200), entry(12, 503)],
                     [entry(13, 200), entry(12, 503)], [entry(12, 200)]):
            with self.assertRaises(c.Handoff):
                hook.history(rows, receipt(1), ["200", "503"], [11])

    def test_delayed_effect_after_removal(self):
        observer = hook.Observer({}, None, lambda: (1, 2))
        with patch.object(hook.time, "sleep"), self.assertRaisesRegex(c.Handoff, "delivery_queue"):
            observer.queue((0, 2))

    def test_out_of_order(self):
        observer = hook.Observer(hook.start("none")["hooks"], None, None)
        with self.assertRaisesRegex(c.Handoff, "phase_order"):
            observer("reloaded", None, None, None, None, None)

    def test_partial_sequence(self):
        result = hook.start("none")
        hook.summarize(result)
        self.assertEqual(result["hooks"]["requested_routes"], [])
        self.assertEqual(result["blocked_legs"], list(ledger.LEGS))
        with self.assertRaisesRegex(c.Handoff, "callback_sequence"):
            hook.complete(result)

    def test_independent_fault(self):
        result = hook.start("wrong-issue")
        self.assertEqual(result["fault"], "none")
        self.assertEqual(result["hooks"]["fault"], "wrong-issue")
        self.assertFalse(result["paired"])
        self.assertEqual(result["component_votes"], 0)
        self.assertEqual(result["behavioral_passes"], 0)
        with self.assertRaises(ValueError):
            hook.start("unknown")
