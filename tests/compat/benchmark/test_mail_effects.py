"""Offline controls. The live SMTP socket and database belong to the manual driver."""
from io import BytesIO
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
import unittest

import contributor
import inventory
import ledger
import mail_effects as mail
import mail_effects_local as local
import mail_effects_smtp as smtp

ORIGIN = "http://127.0.0.1:8000"
NOTE = 37
ISSUE = 2


def raw(qid=1, note=None):
    text = mail.MENTION if note is None else mail.NOTES[0]
    suffix = f"#note_{note}" if note is not None else ""
    reason = "mentioned" if note is None else "subscribed"
    return (f"To: {smtp.MEMBER}\nSubject: {mail.PROJECT} | {mail.TITLE} (#{ISSUE})\n"
            f"Message-ID: <forge-notification-{qid}@127.0.0.1>\nAuto-Submitted: auto-generated\n"
            f"X-GitLab-NotificationReason: {reason}\n\n@{mail.OWNER}\n\n{text}\n\n-- \n"
            f"View it on GitCrab: {ORIGIN}{mail.path_for(ISSUE)}{suffix}\n"
            "Unsubscribe: hidden\n").encode()


def row(qid=1, note=None):
    return dict(qid=qid, actor=mail.OWNER, recipient=mail.MEMBER, pid=7, iid=ISSUE,
                note=note, event="new_note" if note else "new_issue", mentioned=not note,
                target="issue", object_id=ISSUE, attempts=1 if note else 2, pending=False,
                state="uncertain" if note else "delivered", sent=not note,
                digest=ledger.digest(raw(qid, note)))


def simulate(index, address=smtp.MEMBER):
    handler = smtp.Handler.__new__(smtp.Handler)
    handler.server = SimpleNamespace(items=Queue(), index=index, replies=smtp.REPLIES)
    data = (f"ehlo w10.invalid\r\nmail FROM:<{smtp.SENDER}>\r\nrcpt TO:<{address}>\r\ndata\r\n").encode()
    data += raw().replace(b"\n", b"\r\n") + b".\r\n"
    if index == 0:
        data += b"rset\r\n"
    handler.rfile = BytesIO(data + b"quit\r\n")
    handler.wfile = BytesIO()
    handler.handle()
    return handler.server.items.get_nowait(), handler.wfile.getvalue()


class MailEffects(unittest.TestCase):
    def test_inventory(self):
        self.assertLessEqual(set(mail.ROUTES.values()), set(inventory.catalogs({})[0]["rest"]))

    def test_loopback_only(self):
        for port in (False, 1023, 65536, "25", "remote.invalid:25"):
            with self.assertRaises(ValueError):
                smtp.install(Path(), port)

    def test_451_retry_and_lost_ack(self):
        for index, code in enumerate(smtp.REPLIES):
            record, replies = simulate(index)
            self.assertEqual(record["code"], code)
            self.assertEqual(record["digest"], ledger.digest(raw()))
            if code is None:
                self.assertTrue(replies.endswith(b"354 proceed\r\n"))
            else:
                self.assertIn(f"{code} fixture".encode(), replies)
                self.assertTrue(replies.endswith(b"221 bye\r\n"))

    def test_envelope(self):
        with self.assertRaises(ValueError):
            simulate(1, "other@example.invalid")

    def test_headers(self):
        for message in (raw().replace(b"mailmember", b"other", 1), b"Cc: other@example.invalid\n" + raw(),
                        b"To: mailmember@example.invalid\n" + raw(), raw().replace(b"Message-ID", b"Other")):
            with self.assertRaises(ValueError):
                smtp.receipt(message, 250)

    def test_retry_identity(self):
        for n in (0, 1):
            record = smtp.receipt(raw(), smtp.REPLIES[n])
            mail.letter(record, n, ORIGIN, ISSUE, row(), None)
            self.assertNotIn("hidden", str(record))

    def test_note_anchor(self):
        record = smtp.receipt(raw(3, NOTE), None)
        mail.letter(record, 2, ORIGIN, ISSUE, row(3, NOTE), NOTE)
        with self.assertRaisesRegex(contributor.Handoff, "smtp_message"):
            mail.letter(record, 2, ORIGIN, ISSUE, row(3, NOTE), NOTE + 1)

    def test_misrouted_letter(self):
        record = smtp.receipt(raw(), 250)
        for key in ("code", "reason", "message", "digest", "subject", "body"):
            with self.subTest(key=key), self.assertRaises(contributor.Handoff):
                mail.letter(record | {key: "mismatch"}, 1, ORIGIN, ISSUE, row(), None)

    def test_effects(self):
        first = row() | dict(state="retry", attempts=1, sent=False, pending=True)
        self.assertEqual(mail.validate([first], [], 7, ISSUE, [], True), [1])
        self.assertEqual(mail.validate([row(), row(3, NOTE)], [1], 7, ISSUE, [NOTE]), [1, 3])

    def test_delivered_to_wrong_person(self):
        for diff in (dict(recipient=mail.OTHER), dict(actor=mail.MEMBER), dict(pid=8),
                     dict(iid=True), dict(mentioned=False), dict(target="merge_request")):
            with self.assertRaisesRegex(contributor.Handoff, "durable_effect"):
                mail.validate([row() | diff], [], 7, ISSUE, [])

    def test_wrong_retry(self):
        for diff in (dict(sent=True), dict(attempts=2), dict(pending=True), dict(state="delivered")):
            with self.assertRaisesRegex(contributor.Handoff, "durable_effect"):
                mail.validate([row(), row(3, NOTE) | diff], [1], 7, ISSUE, [NOTE])

    def test_drop_duplicate_or_renumber(self):
        for rows in ([], [row(), row()], [row(3)]):
            with self.assertRaises(contributor.Handoff):
                mail.validate(rows, [1], 7, ISSUE, [])

    def test_settings_isolation(self):
        detail = ('<div class="js-vue-notification-dropdown" data-project-id="7" '
                  'data-notification-level="disabled"></div>')
        mail.preferences(detail, 7, "disabled")
        for page in ("", detail * 2, detail.replace("7", "8"), detail.replace("disabled", "watch")):
            with self.assertRaisesRegex(contributor.Handoff, "project_dropdown"):
                mail.preferences(page, 7, "disabled")

    def test_no_inferred_parity(self):
        report = local.start()
        self.assertFalse(report["paired"])
        self.assertEqual(report["component_votes"], 0)
        self.assertEqual(report["behavioral_passes"], 0)
        self.assertEqual(report["blocked_legs"], list(ledger.LEGS))
