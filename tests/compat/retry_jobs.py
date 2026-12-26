"""Compare job and pipeline retries, old attempts and dependent stages with a stock GitLab Runner."""
import argparse
import json
import shlex
import subprocess
import time
from uuid import uuid4

from run import disposable_server, smoke


def exercise(root, env, base, token):
    def api(url, method="GET", payload=None, expected=200):
        status, raw = smoke.api(base, "/api/v4" + url, "Bearer " + token, method, payload)
        assert status == expected, (method, url, status, expected, raw[:160])
        return json.loads(raw) if raw else None

    def wait(get, timeout=80):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = get()
            if value:
                return value
            time.sleep(.3)
        raise TimeoutError("CI state did not converge")

    tag = "retry-" + uuid4().hex[:10]
    project = api("/projects", "POST", {"name":tag, "initialize_with_readme":True}, 201)
    scope = "/projects/" + str(project["id"])
    registered = api("/user/runners", "POST", {"project_id":project["id"], "runner_type":"project_type", "tag_list":[tag], "run_untagged":False}, 201)
    mark = shlex.quote(str(root / "succeed"))
    config = (f"default:\n  tags: [{tag}]\nstages: [build, test]\nproducer:\n  stage: build\n  script:\n"
              f"    - echo producer-$CI_JOB_ID\n    - test -f {mark}\n    - echo $CI_JOB_ID > result.txt\n"
              "  artifacts:\n    paths: [result.txt]\nconsumer:\n  stage: test\n  script: cat result.txt\n")
    runner_env = {"HOME":str(root), "PATH":env["PATH"], "LANG":"C.UTF-8", "CI_SERVER_URL":base,
                  "CI_SERVER_TOKEN":registered["token"], "CONFIG_FILE":str(root/"config.toml"),
                  "RUNNER_BUILDS_DIR":str(root/"builds"), "RUNNER_CACHE_DIR":str(root/"cache")}

    def runner(*arguments, seconds=100):
        result=subprocess.run([env["GITLAB_RUNNER"], *arguments], env=runner_env, cwd=root, capture_output=True, timeout=seconds)
        assert result.returncode == 0, ("runner command", arguments[0], result.returncode)

    def jobs(path, historical=False):
        return api(path + "/jobs" + ("?include_retried=true" if historical else ""))

    def trace(job):
        status, content=smoke.api(base, "/api/v4" + scope + "/jobs/" + str(job) + "/trace", "Bearer " + token)
        assert status == 200
        return content

    def run_count(count):
        runner("run-single", "-r", "qa-retry", "--max-builds", str(count), "--wait-timeout", "35")

    try:
        runner("register", "--non-interactive", "--executor", "shell", "--name", "qa-retry")
        del runner_env["CI_SERVER_TOKEN"]
        commit = api(scope+"/repository/commits", "POST", {"branch":"main", "commit_message":"Verify retry attempts",
                   "actions":[{"action":"create","file_path":".gitlab-ci.yml","content":config}]}, 201)
        first = wait(lambda:api(scope+"/pipelines?sha="+commit["id"]))[0]
        for method in ("pipeline", "job"):
            marker = root / "succeed"
            marker.unlink(missing_ok=True)
            row = first if method == "pipeline" else api(scope+"/pipeline", "POST", {"ref":"main"}, 201)
            path=scope+"/pipelines/"+str(row["id"])
            wait(lambda:any(j["status"]=="pending" for j in jobs(path)))
            run_count(1)
            wait(lambda:api(path)["status"]=="failed")
            orig = {j["name"]:j for j in jobs(path)}
            assert (orig["producer"]["status"],orig["consumer"]["status"]) == ("failed","skipped")
            old = orig["producer"]["id"]
            old_path=scope+"/jobs/"+str(old)
            old_trace=trace(old)
            marker.touch()
            attempt = api(path+"/retry" if method=="pipeline" else old_path+"/retry", "POST", expected=201)
            retry = wait(lambda:next((j for j in jobs(path) if j["name"]=="producer" and j["status"]=="pending"),None))
            assert retry["id"] != old and attempt["id"] == (row["id"] if method=="pipeline" else retry["id"])
            assert len(jobs(path, True)) == 3 and len(jobs(path)) == 2
            run_count(2)
            wait(lambda:api(path)["status"]=="success")
            latest={j["name"]:j for j in jobs(path)}
            assert all(j["status"]=="success" for j in latest.values())
            assert api(old_path)["status"]=="failed" and trace(old)==old_trace
            assert str(retry["id"]).encode() in trace(latest["consumer"]["id"])
            project_ids={j["id"] for j in api(scope+"/jobs?per_page=100")}
            assert old in project_ids and retry["id"] in project_ids
            api(old_path+"/retry","POST",expected=403)
            before_ids=[j["id"] for j in jobs(path,True)]
            api(path+"/retry","POST",expected=201)
            assert [j["id"] for j in jobs(path,True)] == before_ids
    finally:
        api("/runners/"+str(registered["id"]), "DELETE", expected=204)
    print("PASS: failed job and stage retried by official Runner, new ID and artifact, previous trace preserved, latest/history lists, successful pipeline retry idempotent")


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base")
    args=parser.parse_args()
    with disposable_server(args.base, prefix='retry-ci-') as (root, env, base, user, token):
        exercise(root, env, base, token)
