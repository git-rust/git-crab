"""Offline R00 controls for binding a webhook to its contribution."""
from types import SimpleNamespace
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
    def published(self):
        item = hook.start("none", publication=True)
        digest = ledger.digest(b"merged")
        item.update(with_lfs=True, commits=dict(merged="a"*40), attachment_sha256=digest,
                    publication=dict(merge_sha="a"*40, sha256=digest,
                                     linked_sha256=dict.fromkeys(hook.publish.PHASES, digest)))
        item["hooks"]["delivered"] = dict.fromkeys(hook.PHASES, digest)
        return item

    def test_release_digest_survives_all_checkpoint_labels(self):
        item = self.published()
        hook.linked(ledger.decode(ledger.encode(item)))
        self.assertEqual(item["mode"], "composed_publication_hook")
        self.assertFalse(item["paired"])
        self.assertEqual(item["component_votes"], 0)
        self.assertEqual(item["behavioral_passes"], 0)

    def test_changed_file_at_each_delivery_is_a_handoff_failure(self):
        for phase in hook.PHASES:
            item = self.published()
            item["hooks"]["delivered"][phase] = ledger.digest(b"base")
            with self.subTest(phase=phase), self.assertRaisesRegex(c.Handoff, "event_to_package"):
                hook.linked(item)

    def test_missing_delivery_and_changed_lfs_or_revision(self):
        item = self.published()
        item["publication"]["merge_sha"] = "b"*40
        with self.assertRaisesRegex(c.Handoff, "published_revision"):
            hook.linked(item)
        item = self.published()
        item["attachment_sha256"] = ledger.digest(b"other")
        with self.assertRaisesRegex(c.Handoff, "published_attachment"):
            hook.linked(item)
        item = self.published()
        del item["hooks"]["delivered"]["after_restart"]
        with self.assertRaisesRegex(c.Handoff, "missing_delivery"):
            hook.linked(item)

    def test_wrong_file_is_a_real_baseline_not_a_fake_digest(self):
        artifact = SimpleNamespace(merged="a"*40, files={hook.publish.BINARY: b"merged", hook.publish.BASELINE: b"base"})
        for fault, raw in (("none", b"merged"), ("wrong-file", b"base")):
            marker = hook.marker(artifact.merged, artifact, fault)
            self.assertEqual(marker, MARKER + " package " + ledger.digest(raw))
            item = receipt(1, description=marker)
            item["body"]["changes"]["description"]["current"] = marker
            hook.event([item], 1, ISSUE, 7, ACTOR, marker)
            with self.assertRaisesRegex(c.Handoff, "event_to_issue"):
                hook.event([item], 1, ISSUE, 7, ACTOR, MARKER)
        with self.assertRaisesRegex(c.Handoff, "published_revision"):
            hook.marker("b"*40, artifact, "none")

    def test_wrong_file_requires_publication(self):
        with self.assertRaises(ValueError):
            hook.start("wrong-file")
        result = hook.start("wrong-file", publication=True)
        self.assertEqual(result["hooks"]["fault"], "wrong-file")
        self.assertEqual(result["fault"], "none")
        self.assertEqual(hook.marker("a"*40, None, "none"), MARKER)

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


class ContributorMail(unittest.TestCase):
    def setUp(self):
        self.body = "@r00dev " + MARKER + " package " + "c"*64
        self.origin = "http://127.0.0.1:1080"
        self.row = dict(qid=9, actor="r00owner", recipient="r00dev", pid=7, iid=2,
                        target="issue", object_id=2, note=5, event="new_note", mentioned=True,
                        attempts=1, state="delivered", pending=False, sent=True, digest="b"*64)
        self.record = dict(code=250, digest="b"*64, message="<forge-notification-9@127.0.0.1>",
                           reason="mentioned", subject="journey | Document a synthetic change (#2)",
                           body=f"@r00owner\n\n{self.body}\n\n-- \nView it on GitCrab: "
                                f"{self.origin}/r00owner/journey/-/issues/2#note_5")

    def delivery(self, rows, record):
        hook.notice.delivery(rows, record, self.origin, ISSUE, 5, self.body)

    def test_private_note_and_envelope(self):
        self.delivery([self.row], self.record)
        self.assertIn(hook.notice.READ, inventory.catalogs({})[0]["rest"])

    def test_durable_mail_scope_and_no_duplicate(self):
        for diff in (dict(pid=8), dict(iid=1), dict(note=6), dict(attempts=2), dict(pending=True),
                     dict(actor="r00dev"), dict(recipient="other"), dict(mentioned=False),
                     dict(state="uncertain"), dict(qid=True), dict(target="review")):
            with self.subTest(diff=diff), self.assertRaises(c.Handoff):
                self.delivery([self.row | diff], self.record)
        for rows in ([], [self.row, self.row]):
            with self.assertRaises(c.Handoff):
                self.delivery(rows, self.record)

    def test_wrong_note_link_file_subject_or_queue(self):
        for diff in (dict(subject="issue #1"), dict(message="other"), dict(digest="f"*64),
                     dict(code=451), dict(reason="subscribed"),
                     dict(body=self.record["body"].replace("note_5", "note_6")),
                     dict(body=self.record["body"].replace("c"*64, "d"*64))):
            with self.subTest(diff=diff), self.assertRaisesRegex(c.Handoff, "smtp_message"):
                self.delivery([self.row], self.record | diff)

    def test_mail_requires_release(self):
        for fault in ("none", "wrong-mail"):
            with self.assertRaises(ValueError):
                hook.start(fault, mail=True)
        with self.assertRaises(ValueError):
            hook.start("wrong-mail", publication=True)

    def test_wrong_mail_for_valid_package_and_hook(self):
        result = hook.start("wrong-mail", publication=True, mail=True)
        self.assertFalse(result["paired"])
        self.assertEqual(result["component_votes"], 0)
        section = result["mail"]
        section.update(verified=list(hook.PHASES), sha256="f"*64)
        with self.assertRaisesRegex(c.Handoff, "mail_to_package"):
            hook.notice.complete(section, "e"*64, hook.PHASES)
        with self.assertRaisesRegex(c.Handoff, "mail_sequence"):
            hook.notice.complete(section, "f"*64, hook.PHASES)
        section["verified"].pop()
        with self.assertRaisesRegex(c.Handoff, "mail_checkpoints"):
            hook.notice.complete(section, "f"*64, hook.PHASES)
