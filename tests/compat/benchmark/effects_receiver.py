"""Local webhook receiver with a lost first acknowledgement in issue replay mode."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import secrets
from threading import Condition, Event, Thread
from uuid import UUID

import ledger


def parse(headers, raw, token, *, expected="Issue Hook"):
    try:
        data = ledger.decode(raw)
        key = str(UUID(headers["webhook-id"]))
        attempt = str(UUID(headers["x-gitlab-webhook-uuid"]))
        valid = (
            isinstance(data, dict)
            and token.encode() not in raw
            and headers.get("idempotency-key") == key
            and headers.get("x-gitlab-event") == expected
            and headers.get("x-gitlab-token") == token
        )
        if valid:
            return dict(
                valid=True,
                key=key,
                attempt=attempt,
                digest=ledger.digest(ledger.encode(data)),
                wire=ledger.digest(raw),
                body=data,
            )
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        return dict(valid=False)
    return dict(valid=False)


def same(items, count):
    if not items or len(items) != count or not all(item.get("valid") is True for item in items):
        return False
    return (
        len({item["attempt"] for item in items}) == count
        and len({(item["key"], item["digest"], item["wire"]) for item in items}) == 1
    )


class Sink:
    def __init__(self):
        self.token = secrets.token_hex(24)
        self.release = Event()
        self.changed = Condition()
        self.items = []

    def append(self, item):
        with self.changed:
            self.items.append(item)
            self.changed.notify_all()
            return len(self.items)

    def await_count(self, count, timeout=10):
        with self.changed:
            self.changed.wait_for(lambda: len(self.items) >= count, timeout)
            return list(self.items)


@contextmanager
def receiver(*, acknowledge=None):
    ledger.require(acknowledge in (None, "Tag Push Hook", "Release Hook", "Deployment Hook"),
                   "unsupported callback")
    sink = Sink()
    event = acknowledge or "Issue Hook"

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(4)
            super().setup()

        def log_message(self, format, *args):
            return None

        def do_POST(self):
            length = self.headers.get("content-length", "")
            if (
                self.path != "/events"
                or not length.isascii()
                or not length.isdigit()
                or len(length) > 6
                or not 1 <= int(length) <= 131072
            ):
                sink.append(dict(valid=False))
                self.send_error(400)
                return
            raw = self.rfile.read(int(length))
            item = parse(self.headers, raw, sink.token, expected=event)
            index = sink.append(item)
            if not item["valid"]:
                self.send_error(400)
                return
            if acknowledge is None and index == 1:
                # The sender is stopped only after complete receipt, before any acknowledgement.
                sink.release.wait(20)
                self.close_connection = True
                return
            self.send_response(503 if acknowledge is None and index == 2 else 200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        sink.origin = f"http://127.0.0.1:{server.server_port}"
        sink.url = sink.origin + "/events"
        worker = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield sink
        finally:
            sink.release.set()
            server.shutdown()
            worker.join(timeout=5)
            ledger.require(not worker.is_alive(), "receiver did not stop")
