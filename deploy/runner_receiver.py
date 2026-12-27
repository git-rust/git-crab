"""Count only authenticated push deliveries on a disposable loopback interface."""
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import sys
import threading


def delivery_digest(headers):
    # The private pipe carries no raw request header. Header names on the
    # connection are case-insensitive, unlike the stored JSON object.
    ids = [value for name, value in headers.items() if name.lower() == "webhook-id"]
    keys = [value for name, value in headers.items() if name.lower() == "idempotency-key"]
    if len(ids) != 1 or ids != keys or not isinstance(ids[0], str) or not ids[0].strip():
        return None
    return sha256(ids[0].encode()).hexdigest()


def valid(headers, data, project, before, sha, token):
    return (headers.get("X-Gitlab-Event") == "Push Hook" and headers.get("X-Gitlab-Token") == token
            and matching_push(data, project, before, sha))


def matching_push(data, project, before, sha):
    if not isinstance(data, dict):
        return False
    commits = data.get("commits")
    count = data.get("total_commits_count")
    return (data.get("object_kind") == data.get("event_name") == "push"
            and type(data.get("project_id")) is int and data["project_id"] == project
            and data.get("ref") == "refs/heads/main" and data.get("ref_protected") is True
            and data.get("before") == before and data.get("after") == data.get("checkout_sha") == sha
            and type(count) is int and count == 1 and isinstance(commits, list) and len(commits) == 1
            and isinstance(commits[0], dict) and commits[0].get("id") == sha)


def main():
    project, before, sha, token = json.loads(sys.stdin.readline())
    results = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            results.append(False)
            length = int(self.headers["Content-Length"])
            if self.path == "/hooks" and 0 < length < 128 * 1024:
                data = json.loads(self.rfile.read(length))
                if valid(self.headers, data, project, before, sha, token):
                    results[-1] = delivery_digest(self.headers)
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
