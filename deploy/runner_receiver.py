"""Count only authenticated push deliveries on a disposable loopback interface."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import sys
import threading


def valid(headers, data, project, sha, token):
    return (headers.get("X-Gitlab-Event") == "Push Hook" and headers.get("X-Gitlab-Token") == token
            and data["object_kind"] == "push" and data["project_id"] == project and data["after"] == sha
            and data["ref"] == "refs/heads/main" and data["ref_protected"] is True)


def main():
    project, sha, token = json.loads(sys.stdin.readline())
    results = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            results.append(False)
            length = int(self.headers["Content-Length"])
            if self.path == "/hooks" and 0 < length < 128 * 1024:
                data = json.loads(self.rfile.read(length))
                results[-1] = valid(self.headers, data, project, sha, token)
            self.send_response(200 if results[-1] else 400)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        print(server.server_port, flush=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        if sys.stdin.readline() != "stop\n":
            sys.exit(1)
        server.shutdown()
        print(json.dumps(results), flush=True)


if __name__ == "__main__":
    main()
