"""Verify real Git push events and issue transitions over HTTP and SSH, including replay after restart."""
import json
import os
from pathlib import Path
import tempfile
import time

import smoke


def exercise(root, env):
    env = env | {"GIT_AUTHOR_NAME": "Independent Author", "GIT_AUTHOR_EMAIL": "author@example.invalid",
                 "GIT_COMMITTER_NAME": "Committer", "GIT_COMMITTER_EMAIL": "committer@example.invalid"}
    with smoke.cluster(root, env) as dsn:
        env = env | {"DATABASE_URL": dsn}
        users = {u: smoke.auth(u, smoke.run(smoke.BINARY, "create-user", u, env=env).stdout.decode().strip())
                 for u in ("alice", "writer", "outsider")}
        local = root / "clone"
        smoke.git(env, "init", "-b", "main", str(local))
        prefix = "/api/v4/projects/alice%2Fdemo"
        def api(path, method="GET", body=None, user="alice"):
            status, data = smoke.api(base, prefix + path, users[user], method, body)
            assert status in (200, 201, 204), (status, path, data)
            return json.loads(data) if data else None
        def git(*args):
            return smoke.git(env, *args, cwd=local).stdout.decode().strip()
        def commit(message):
            git("commit", "--allow-empty", "-m", message)
            return git("rev-parse", "HEAD")
        def wait(action):
            for _ in range(150):
                value = action()
                if value:
                    return value
                time.sleep(.05)
            raise AssertionError("timed out waiting for a push event or issue state")
        with smoke.application(root, env) as base:
            assert smoke.api(base, "/api/projects", users["alice"], "POST", {"name": "demo"})[0] == 201
            native = "/api/projects/alice/demo"
            assert smoke.api(base, native + "/members/writer", users["alice"], "PUT", {"role": "writer"})[0] == 204
            def push(*args):
                smoke.git(env, "push", base + "/alice/demo.git", *args, credentials=users["writer"], cwd=local)
            def events():
                return api("/events?action=pushed")
            def get_issue(iid):
                return api("/issues/" + str(iid))
            ids = [api("/issues", "POST", {"title": title})["iid"] for title in ("First", "Second", "Third")]
            initial_title = "Начало " + "α" * 74
            first = commit(initial_title + "\nSecond line in the message")
            push("main")
            event = wait(lambda: next((x for x in events() if x["push_data"]["commit_to"] == first), None))
            assert event["author_username"] == "writer" and event["action_name"] == "pushed new"
            assert event["push_data"]["commit_count"] == 1 and event["push_data"]["commit_from"] is None
            assert event["push_data"]["commit_title"] == initial_title[:67] + "..."
            git("switch", "-c", "feature")
            second = commit(f"Closes #{ids[0]}")
            push("feature")
            event = wait(lambda: next((x for x in events() if x["push_data"]["ref"] == "feature"), None))
            assert event["push_data"]["commit_to"] == second
            assert event["push_data"]["commit_count"] == 1 and get_issue(ids[0])["state"] == "opened"
            (local / ".gitlab-ci.yml").write_text("checks: {script: echo verified}\n")
            git("add", ".gitlab-ci.yml")
            tip = commit(f"Fixes #{ids[1]}")
            git("switch", "main")
            git("merge", "--ff-only", "feature")
            key, _ = smoke.register_key(root, env, base, "writer", users["writer"])
            public_host = smoke.run("ssh-keygen", "-y", "-f", root / "repos" / ".forge-ssh-host-key", env=env).stdout
            (root / "known-hosts").write_bytes(b"forge-test " + public_host)
            ssh_env = smoke.ssh_context(root, env, key)
            smoke.git(ssh_env, "push", smoke.ssh_url(root), "main", cwd=local)
            wait(lambda: get_issue(ids[1])["state"] == "closed")
            assert get_issue(ids[0])["state"] == "closed" and get_issue(ids[2])["state"] == "opened"
            event = next(x for x in events() if x["push_data"]["commit_to"] == tip)
            assert event["push_data"] == {"action": "pushed", "ref_type": "branch", "ref": "main", "commit_count": 2,
                                           "commit_from": first, "commit_to": tip, "commit_title": f"Fixes #{ids[1]}", "ref_count": None}
            assert event["author_username"] == "writer" and get_issue(ids[1])["closed_by"]["username"] == "writer"
            push("--delete", "feature")
            wait(lambda: any(e["action_name"] == "deleted" for e in events()))
            assert smoke.api(base, prefix + "/events", users["outsider"])[0] == 404
            assert api("/events?before=2010-01-01") == [] and api("/events?after=2099-01-01") == []
            assert api("/events?sort=asc&per_page=1")[0]["push_data"]["commit_to"] == first
            assert api("/events?target_type=issue") == []
            # Save one genuine, already-applied receipt for the restart replay test.
            def sql(statement):
                return smoke.run("psql", dsn, "-AtX", "-c", statement, env=env).stdout.decode().strip()
            receipt = json.loads(sql(f"SELECT json_build_object('id', receipt, 'actor', actor, 'at', created_at, 'branch', branch, "
                                     f"'default', true, 'before', old_oid, 'after', new_oid, 'base', old_oid) FROM push_events WHERE new_oid='{tip}' AND branch='main'"))
            project_id = sql("SELECT storage_id FROM projects WHERE path='demo'")
            pipelines = api("/pipelines?sha=" + tip)
            assert len(pipelines) == 1
            pipeline_jobs = "/pipelines/" + str(pipelines[0]["id"]) + "/jobs"
            initial_jobs = api(pipeline_jobs)
            assert len(initial_jobs) == 1 and initial_jobs[0]["name"] == "checks"
            initial_base = base
            count = len(events())
            api(f"/issues/{ids[0]}", "PUT", {"state_event": "reopen"})
        queue = (root / "repos") / (project_id + ".git") / "forge-pending-pushes"
        staged = queue / receipt["id"]
        assert queue.is_dir(), queue
        staged.write_text(json.dumps(receipt))
        with smoke.application(root, env) as base:
            assert len(api("/events")) == count and not staged.exists()
            replayed = api("/pipelines?sha=" + tip)
            assert len(replayed) == 1 and replayed[0]["web_url"].startswith(base + "/")
            assert replayed[0]["web_url"] == base + pipelines[0]["web_url"][len(initial_base):]
            assert {k:v for k,v in replayed[0].items() if k != "web_url"} == {
                k:v for k,v in pipelines[0].items() if k != "web_url"}
            replayed_jobs = api(pipeline_jobs)
            assert len(replayed_jobs) == len(initial_jobs)
            for old, new in zip(initial_jobs, replayed_jobs, strict=True):
                assert old["status"] == new["status"] == "pending"
                assert 0 <= old["queued_duration"] <= new["queued_duration"]
                old = old.copy()
                new = new.copy()
                del old["queued_duration"], new["queued_duration"]
                # Only the origin changes when the fixture restarts on another port.
                for fields in (("web_url",), ("pipeline", "web_url"), ("commit", "web_url"),
                               ("user", "web_url"), ("user", "avatar_url")):
                    before, after = old, new
                    for key in fields[:-1]:
                        before, after = before[key], after[key]
                    key = fields[-1]
                    assert before[key].startswith(initial_base + "/")
                    assert after[key] == base + before[key][len(initial_base):]
                    after[key] = before[key]
                assert old == new
            assert api(f"/issues/{ids[0]}")["state"] == "opened"
    print("PASS: HTTP/SSH push events, account identity, default-branch issue closure, branch creation/deletion, pagination, restart replay and private access")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-push-events-") as directory:
        exercise(Path(directory), os.environ.copy())
