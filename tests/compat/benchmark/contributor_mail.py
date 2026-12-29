"""Reconcile the contributor's local mail with the published file and callback."""
from contextlib import contextmanager
from queue import Empty
import time

import contributor as c
import effects
import ledger
import mail_effects as mail
import mail_effects_local as local
import mail_effects_smtp as smtp
import snapshot

POST = mail.ROUTES["note"]
READ = "GET " + POST.split()[1] + "/:note_id"


def delivery(rows, record, origin, issue, note, body):
    mail.check(len(rows) == 1 and effects.positive(rows[0].get("qid")), "mail_count")
    row = rows[0]
    iid = issue["iid"]
    mail.fields(row, dict(actor=c.NAMES[c.OWNER], recipient=c.NAMES[c.DEV], pid=issue["project_id"],
                          iid=iid, note=note, event="new_note", mentioned=True, attempts=1,
                          state="delivered", sent=True, pending=False, target="issue", object_id=iid),
                "mail_effect")
    ledger.hexadecimal(row["digest"])
    target = f"{origin}/{c.PATH}/-/issues/{iid}#note_{note}"
    mail.fields(record, dict(code=250, digest=row["digest"],
                             message=f"<forge-notification-{row['qid']}@127.0.0.1>",
                             subject=f"{c.PROJECT} | {c.TITLE} (#{iid})", reason="mentioned",
                             body=f"@{c.NAMES[c.OWNER]}\n\n{body}\n\n-- \nView it on GitCrab: {target}"),
                "smtp_message")


@contextmanager
def receiver(root, report, binary, env):
    with smtp.receiver(root, replies=(250,)) as (program, items):
        env["FORGE_SENDMAIL"] = program
        yield Observer(report, binary, env, items)
    mail.check(items.empty(), "extra_mail")


def complete(report, expected, phases):
    mail.check(report["verified"] == list(phases), "mail_checkpoints")
    mail.check(report["sha256"] == expected, "mail_to_package")
    sequence = []
    for phase, count, status in zip(phases, (1, 1, 2, 3), (200, 200, 404, 404), strict=True):
        if phase != "reloaded":
            sequence.append((phase, "mention", POST, c.OWNER, 201))
        sequence.extend([(phase, "read", READ, c.OWNER, 200),
                         (phase, "recipient", READ, c.DEV, status)] * count)
    expected_steps = [dict(owner="W10", selector=f"mail.{phase}.{name}.{n}", role=actor,
                           route=route, status=code)
                      for n, (phase, name, route, actor, code) in enumerate(sequence, 1)]
    mail.check(report["steps"] == expected_steps, "mail_sequence")


class Observer:
    def __init__(self, report, binary, env, items):
        self.report, self.binary, self.env, self.items = report, binary, env, items
        self.notes = {}

    def rows(self):
        return [ledger.decode(row) for row in local.sql(self.env, local.QUERY)]

    def capture(self):
        try:
            self.record = self.items.get(timeout=10)
        except Empty:
            raise c.Handoff("W10", "missing_mail") from None
        mail.check(isinstance(self.record, dict), "smtp_transport")
        for _ in range(40):
            rows = self.rows()
            if len(rows) == 1 and rows[0]["sent"]:
                self.initial = rows
                return
            time.sleep(0.1)
        raise c.Handoff("W10", "mail_commit")

    def verify(self):
        mail.check(self.rows() == self.initial, "changed_mail")
        mail.check(self.items.empty(), "extra_mail")

    def __call__(self, phase, journey, origin, marker):
        api = c.Journey(self.report, journey.routes)
        api.values = dict(id=journey.values["id"], noteable_id=journey.issue["iid"])
        api.phase("mail."+phase, journey.request)
        if phase == "merged":
            mail.check(self.rows() == [] and self.items.empty(), "initial_mail")
            snapshot.invoke(self.env, str(self.binary), "set-primary-email", c.NAMES[c.DEV], smtp.MEMBER)
            self.body = f"@{c.NAMES[c.DEV]} {marker}"
        mail.check(self.body == f"@{c.NAMES[c.DEV]} {marker}", "mail_revision")
        denied = phase.startswith("after_")
        author = dict(id=journey.actors[c.OWNER])
        if phase == "merged" or denied:
            text = self.body + (" " + phase if denied else "")
            row = api.call("W10", "mention", c.OWNER, *POST.split(), dict(body=text), status=201)
            mail.fields(row, dict(body=text, author=author), "mail_note")
            note = row.get("id")
            mail.check(effects.positive(note) and note not in self.notes, "mail_note_id")
            self.notes[note] = text
            if phase == "merged":
                self.note = note
                self.capture()
        for note, text in self.notes.items():
            expected = dict(id=note, body=text, author=author)
            owner = api.call("W10", "read", c.OWNER, *READ.split(), note_id=note)
            mail.fields(owner, expected, "persisted_note")
            member = api.call("W10", "recipient", c.DEV, *READ.split(),
                              note_id=note, status=404 if denied else 200)
            if not denied:
                mail.fields(member, expected, "recipient_note")
        self.verify()
        delivery(self.initial, self.record, origin, journey.issue, self.note, self.body)
        self.report["sha256"] = self.body.rsplit(" ", 1)[-1]
        self.report["verified"].append(phase)
