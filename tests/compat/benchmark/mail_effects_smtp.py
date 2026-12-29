"""Private W10 sendmail adapter and one-message SMTP receiver. No forwarding."""
from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import default
from queue import Queue
from socketserver import StreamRequestHandler, TCPServer
import sys
from threading import Thread

import ledger

SENDER = "w10@example.invalid"
MEMBER = "mailmember@example.invalid"
LIMIT = 32768
REPLIES = (451, 250, None, 250)

# GitCrab launches FORGE_SENDMAIL with stdin, -i and -t. Pin both the socket
# and the envelope here. An unexpected address must never reach a mail relay.
ADAPTER = r'''import os
import signal
import smtplib
import sys
from email.parser import BytesParser

raw = sys.stdin.buffer.read(32769)
letter = BytesParser().parsebytes(raw, headersonly=True)
if sys.argv[1:] != ["-i", "-t"] or len(raw) > 32768 or b"\r" in raw:
    sys.exit(65)
if letter.get_all("To") != ["mailmember@example.invalid"] or "Cc" in letter or "Bcc" in letter:
    sys.exit(65)
try:
    with smtplib.SMTP("127.0.0.1", @PORT@, local_hostname="w10.invalid", timeout=5) as conn:
        conn.sendmail("w10@example.invalid", ["mailmember@example.invalid"],
                      raw.replace(b"\n", b"\r\n"))
except smtplib.SMTPServerDisconnected:
    # Only the disposable adapter is interrupted. As in notification_mail.rs
    # the application has no definitive local acknowledgement.
    os.kill(os.getpid(), signal.SIGTERM)
except smtplib.SMTPDataError:
    sys.exit(75)
'''


def install(root, port):
    ledger.require(type(port) is int and 1024 <= port <= 65535, "invalid SMTP port")
    ledger.require(sys.executable.startswith("/") and not any(ch.isspace() for ch in sys.executable),
                   "unsupported interpreter path")
    path = root / "sendmail"
    with path.open("x") as stream:
        stream.write(f"#!{sys.executable} -I\n" + ADAPTER.replace("@PORT@", str(port)))
    path.chmod(0o700)
    return str(path)


def receipt(raw, reply):
    mail = BytesParser(policy=default).parsebytes(raw)
    fields = ("To", "Subject", "Message-ID", "X-GitLab-NotificationReason", "Auto-Submitted")
    ledger.require(not mail.defects and not mail.is_multipart() and
                   all(len(mail.get_all(name, [])) == 1 for name in fields) and
                   mail["To"] == MEMBER and "Cc" not in mail and "Bcc" not in mail and
                   mail["Auto-Submitted"] == "auto-generated", "unexpected notification")
    body = mail.get_content().split("\nUnsubscribe: ", 1)[0]
    return dict(code=reply, digest=ledger.digest(raw), message=str(mail["Message-ID"]),
                subject=str(mail["Subject"]), reason=str(mail["X-GitLab-NotificationReason"]),
                body=body)


class Sink(TCPServer):
    def __init__(self, replies=REPLIES):
        self.replies = replies
        self.items = Queue()
        self.index = 0
        super().__init__(("127.0.0.1", 0), Handler)

    def handle_error(self, request, client_address):
        self.items.put(None)


class Handler(StreamRequestHandler):
    timeout = 5

    def send(self, line):
        self.wfile.write(line.encode("ascii") + b"\r\n")

    def read(self):
        line = self.rfile.readline(LIMIT + 1)
        ledger.require(len(line) <= LIMIT and line.endswith(b"\r\n"), "invalid line")
        return line[:-2]

    def expect(self, command, status="250 OK"):
        ledger.require(self.read().lower() == command.lower().encode("ascii"), "unexpected SMTP command")
        self.send(status)

    def handle(self):
        self.send("220 w10.invalid")
        self.expect("EHLO w10.invalid")
        self.expect(f"MAIL FROM:<{SENDER}>")
        self.expect(f"RCPT TO:<{MEMBER}>")
        self.expect("DATA", "354 proceed")
        raw = bytearray()
        while (line := self.read()) != b".":
            raw.extend(line.removeprefix(b".") + b"\n")
            ledger.require(len(raw) <= LIMIT, "oversized mail")
        index = self.server.index
        self.server.index += 1
        reply = self.server.replies[index]
        self.server.items.put(receipt(bytes(raw), reply))
        if reply is None:
            return
        self.send(f"{reply} fixture")
        if reply == 451:
            self.expect("RSET")
        self.expect("QUIT", "221 bye")


@contextmanager
def receiver(root, *, replies=REPLIES):
    with Sink(replies) as server:
        program = install(root, server.server_address[1])
        worker = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield program, server.items
        finally:
            server.shutdown()
            worker.join(timeout=6)
            ledger.require(not worker.is_alive(), "SMTP receiver did not stop")
