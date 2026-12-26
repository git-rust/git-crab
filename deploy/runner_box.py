"""Entrypoint in the networkless box. Its only upstream is a framed stdio channel."""
from base64 import b64decode, b64encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

LIMIT = 2 * 1024 * 1024
LOCK = threading.Lock()


def chunks(stream):
    data = bytearray()
    while True:
        size = int(stream.readline(64).split(b";", 1)[0], 16)
        if size < 0 or len(data) + size > LIMIT:
            raise ValueError()
        part = stream.read(size)
        if len(part) != size or stream.read(2) != b"\r\n":
            raise ValueError()
        data.extend(part)
        if size == 0:
            return bytes(data)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def relay(self):
        if self.headers.get("Transfer-Encoding") == "chunked":
            data = chunks(self.rfile)
        else:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 <= size <= LIMIT:
                raise ValueError()
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError()
        headers = {k.lower(): v for k, v in self.headers.items()
                   if k.lower() not in ("host", "content-length", "connection", "transfer-encoding",
                                        "expect", "accept-encoding")}
        with LOCK:
            print(json.dumps([self.command, self.path, headers, b64encode(data).decode()]), flush=True)
            reply = json.loads(sys.stdin.buffer.readline(4 * LIMIT))
        if reply is None:
            # Close this one socket before the Runner receives any status line.
            if self.command != "PATCH":
                raise ValueError()
            self.close_connection = True
            return
        status, headers, encoded = reply
        body = b64decode(encoded, validate=True)
        self.send_response_only(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_PATCH = relay


def main():
    # The Runner subprocess has no handles to the outer stdio channel.
    if os.getuid() != 10001 or set(os.listdir("/sys/class/net")) != {"lo"}:
        raise ValueError()
    port, token = json.loads(sys.stdin.buffer.readline(4096))
    home = Path("/tmp/runner")
    home.mkdir(mode=0o700)
    env = {"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
           "CONFIG_FILE": str(home / "config.toml"), "CI_SERVER_URL": f"http://127.0.0.1:{port}",
           "RUNNER_BUILDS_DIR": str(home / "builds"), "RUNNER_CACHE_DIR": str(home / "cache")}
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def run(*args, auth=False):
            child = env | ({"CI_SERVER_TOKEN": token} if auth else {})
            return subprocess.run(["gitlab-runner", *args], env=child, cwd=home, stdin=subprocess.DEVNULL,
                                  capture_output=True, check=True, timeout=165).stdout

        version = run("--version")
        if not (re.search(rb"^Version:\s+19\.6\.0$", version, re.M)
                and re.search(rb"^Git revision:\s+9e4c6b50$", version, re.M)):
            raise ValueError()
        run("register", "--non-interactive", "--executor", "shell", "--name", "lab", auth=True)
        run("run-single", "-r", "lab", "--max-builds", "1", "--wait-timeout", "65")
        print("done", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)
