"""Execute a private branch pipeline with the official Runner shell executor on disposable fixtures."""
import argparse
import hashlib
import io
import zipfile
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
from uuid import uuid4

from ci_deployments import wait_for
from run import PIN, ce_tools, git as upstream_git, disposable_server, smoke


def claim_job(base, token, manager, *, retry_conflict=False, upload_multiple_artifacts=False):
    info = {'name': 'gitlab-runner', 'version': '19.6.0',
            'platform': 'linux', 'architecture': 'amd64', 'executor': 'shell'}
    # CE rejects jobs with reports before assignment unless the client supports separate uploads.
    if upload_multiple_artifacts:
        info['features'] = {'upload_multiple_artifacts': True}

    def request():
        status, raw = smoke.api(base, '/api/v4/jobs/request', None, 'POST', {
            'token': token, 'system_id': manager, 'info': info,
        })
        # CE can return 409 before assigning any job when its queue changes.
        if retry_conflict and status == 409:
            return None
        assert status in (201, 204), status
        return json.loads(raw) if status == 201 else None

    return wait_for(request, 'coordinator did not issue a job assignment')


def exercise(root, env, base, user, token, upstream=None, report=None, browser=False, artifacts=False):
    samples=[]
    def api(path, method="GET", body=None, expected=200):
        code, raw = smoke.api(base, "/api/v4" + path, "Bearer " + token, method, body)
        assert code == expected, (method, path, code)
        return json.loads(raw) if raw else None

    runner = env.get("GITLAB_RUNNER") or shutil.which("gitlab-runner")
    if not runner:
        raise SystemExit("Set GITLAB_RUNNER to the official runner binary.")
    project = api("/projects", "POST", {"name": "qa-runner-exec-" + uuid4().hex[:10],
                                        "initialize_with_readme": True}, 201)
    scope = "/projects/" + str(project["id"])
    tag = "qa-" + uuid4().hex
    registered = api("/user/runners", "POST", {"runner_type": "project_type", "project_id": project["id"],
                                                "tag_list": [tag], "run_untagged": False}, 201)
    config = root / "config.toml"
    runner_env = {"HOME": str(root), "PATH": env["PATH"], "LANG": "C.UTF-8", "CI_SERVER_URL": base,
                  "CONFIG_FILE": str(config), "CI_SERVER_TOKEN": registered["token"],
                  "RUNNER_BUILDS_DIR": str(root / "builds"), "RUNNER_CACHE_DIR": str(root / "cache")}
    def invoke(args, timeout):
        result = subprocess.run([runner, *args], env=runner_env, cwd=root, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=timeout, text=True)
        log = re.sub(r"(?i)gl(?:rt|cbt)-[^\s\x1b\x22]+", "[redacted]", result.stdout)
        log = re.sub(r"(token|runner)=[^\s]+", r"\1=[redacted]", log)
        assert result.returncode == 0, (args[0], result.returncode, log[-1800:])
        return log
    work = root / "client"
    creds = smoke.auth(user, token)
    def git(*args):
        return smoke.git(env, *args, cwd=work, credentials=creds).stdout.decode().strip()
    try:
        invoke(["register", "--non-interactive", "--executor", "shell", "--name", "qa-local"], 35)
        # Registration stores the private token in the temporary configuration.
        del runner_env["CI_SERVER_TOKEN"]
        smoke.git(env, "clone", base + "/" + project["path_with_namespace"] + ".git", str(work), credentials=creds)
        git("config", "user.name", "Runner QA")
        git("config", "user.email", "qa@example.invalid")
        def push(failure):
            check = "exit 17" if failure else "test -f README.md"
            (work / ".gitlab-ci.yml").write_text(
                "stages: [build, test]\n"
                f"default:\n  tags: [{tag}]\n"
                "compile:\n  stage: build\n  script:\n"
                "    - test \"$(git rev-parse HEAD)\" = \"$CI_COMMIT_SHA\"\n"
                "    - echo \"fixture-build-$CI_COMMIT_SHA\"\n"
                f"    - {check}\n"
                "  after_script: echo fixture-after-build\n"
                "verify:\n  stage: test\n  script: echo \"fixture-test-$CI_COMMIT_SHA\"\n")
            git("add", ".gitlab-ci.yml")
            git("commit", "-m", "Verify controlled Runner execution", "-m", "Cc: One\nCc: Два")
            git("push", "origin", "HEAD")
            sha = git("rev-parse", "HEAD")
            deadline = time.monotonic() + 80
            while time.monotonic() < deadline:
                rows = api(scope + "/pipelines?sha=" + sha)
                if rows and rows[0]["status"] in ("pending", "running"):
                    return sha, rows[0]["id"]
                time.sleep(.3)
            raise AssertionError("Pipeline did not reach the queue")
        for fail in (False, True):
            sha, pipeline = push(fail)
            count = 1 if fail else 2
            runner_log = invoke(["run-single", "-r", "qa-local", "--max-builds", str(count), "--wait-timeout", "45"], 160)
            url = scope + "/pipelines/" + str(pipeline)
            expected = "failed" if fail else "success"
            deadline = time.monotonic() + 45
            while True:
                status = api(url)["status"]
                if status == expected: break
                if status in ("success","failed") or time.monotonic() > deadline:
                    raise AssertionError((status, expected, runner_log[-1800:]))
                time.sleep(.4)
            jobs = {j["name"]: j for j in api(url + "/jobs")}
            assert jobs["compile"]["status"] == expected
            assert jobs["verify"]["status"] == ("skipped" if fail else "success")
            if upstream:
                history=api(scope+"/repository/commits?ref_name="+sha+"&per_page=2&trailers=true")
                assert history[0]["trailers"]["Cc"]=="Два"
                assert history[0]["extended_trailers"]["Cc"]==["One","Два"]
                commit_view=api(scope+"/repository/commits/"+sha)
                assert commit_view["trailers"]=={} and commit_view["status"]==expected
                assert commit_view["last_pipeline"]["id"]==pipeline and commit_view["last_pipeline"]["sha"]==sha
                branch=api(scope+"/repository/branches/main")
                assert branch["commit"]["trailers"]=={} and branch["commit"]["extended_trailers"]=={}
                for name in ("compile","verify"):
                    entity=api(scope+"/jobs/"+str(jobs[name]["id"]))
                    assert entity["name"]==name and entity["status"]==jobs[name]["status"] and entity["commit"]["id"]==sha
                    assert entity["commit"]["trailers"]=={} and entity["commit"]["extended_trailers"]=={}
                    if entity["status"]!="skipped":
                        assert entity["runner"]["id"]==registered["id"] and entity["runner_manager"]["system_id"]
                    samples.append({"route":f"/projects/:id/jobs/:job ({entity['status']})","schema":"public_api/v4/job.json",
                                    "http":200,"body":entity})
            def trace(job):
                path = "/api/v4" + scope + "/jobs/" + str(job["id"]) + "/trace"
                status, data = smoke.api(base, path, "Bearer " + token)
                assert status == 200 and registered["token"].encode() not in data
                return data
            assert ("fixture-build-"+sha).encode() in trace(jobs["compile"])
            assert b"fixture-after-build" in trace(jobs["compile"])
            if not fail:
                assert ("fixture-test-"+sha).encode() in trace(jobs["verify"])
                if browser:
                    from playwright.sync_api import sync_playwright,expect
                    with sync_playwright() as driver:
                        chromium=driver.chromium.launch(executable_path=env.get("CHROMIUM"))
                        page=chromium.new_page(http_credentials={"username":user,"password":token})
                        page.goto(api(url)["web_url"])
                        page.locator("#ci-list").get_by_role("link",name="compile").click()
                        expect(page.locator("#ci-log")).to_contain_text("fixture-build-"+sha)
                        expect(page.locator("#ci-summary")).to_contain_text("success")
                        page.locator("#ci-summary").get_by_role("link").click()
                        expect(page.locator("#ci-list")).to_contain_text("verify")
                        chromium.close()
        if artifacts:
            payload="archived-"+uuid4().hex
            (work/".gitlab-ci.yml").write_text(
                f"default:\n  tags: [{tag}]\n"
                "stages: [build,test]\n"
                "package:\n  stage: build\n  script:\n    - mkdir -p out\n"
                f"    - printf '%s' '{payload}' > out/data.txt\n"
                "  artifacts:\n    paths: [out/]\n"
                "consume:\n  stage: test\n  script: cat out/data.txt\n"
                "without:\n  stage: test\n  dependencies: []\n  script: test ! -e out/data.txt\n")
            git("add",".gitlab-ci.yml");git("commit","-m","Pass archive between stages");git("push","origin","HEAD")
            sha=git("rev-parse","HEAD")
            end=time.monotonic()+50
            while not (rows:=api(scope+"/pipelines?sha="+sha)):
                if time.monotonic()>end: raise AssertionError("artifact pipeline was not created")
                time.sleep(.3)
            if rows[0]["status"]=="failed": raise AssertionError("archive CI configuration was rejected")
            invoke(["run-single","-r","qa-local","--max-builds","3","--wait-timeout","45"],180)
            pid=rows[0]["id"]
            end=time.monotonic()+45
            while True:
                status=api(scope+"/pipelines/"+str(pid))["status"]
                if status=="success":break
                if status=="failed" or time.monotonic()>end:raise AssertionError(("artifact pipeline",status))
                time.sleep(.3)
            jobs={j["name"]:j for j in api(scope+"/pipelines/"+str(pid)+"/jobs")}
            assert set(jobs)=={"package","consume","without"} and all(j["status"]=="success" for j in jobs.values())
            path="/api/v4"+scope+"/jobs/"+str(jobs["package"]["id"])+"/artifacts"
            code,data=smoke.api(base,path,"Bearer "+token)
            assert code==200
            job=api(scope+"/jobs/"+str(jobs["package"]["id"]))
            archive=next(a for a in job["artifacts"] if a["file_type"]=="archive")
            assert archive["size"]==len(data) and job["artifacts_file"]["size"]==len(data)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                assert archive.read("out/data.txt")==payload.encode()
            assert hashlib.sha256(smoke.api(base,path,"Bearer "+token)[1]).digest()==hashlib.sha256(data).digest()
            assert payload.encode() in trace(jobs["consume"]) and payload.encode() not in trace(jobs["without"])
            assert smoke.api(base,path,None)[0] in (401,404)
            if browser:
                from playwright.sync_api import sync_playwright
                with sync_playwright() as driver:
                    chromium=driver.chromium.launch(executable_path=env.get("CHROMIUM"))
                    page=chromium.new_page(http_credentials={"username":user,"password":token})
                    page.goto(job["web_url"])
                    with page.expect_download() as event:
                        page.get_by_role("link",name="Скачать "+job["artifacts_file"]["filename"]).click()
                    destination=root/"downloaded.zip"
                    event.value.save_as(destination)
                    assert destination.read_bytes()==data
                    chromium.close()
            print("PASS: uploaded ZIP, SHA-256 stable on download, contents verified, prior-stage assets and explicit empty dependencies")
        if upstream:
            checkout=upstream.resolve()
            assert upstream_git(checkout,"rev-parse","HEAD")==PIN and not upstream_git(checkout,"diff","HEAD","--","spec/fixtures/api/schemas")
            contract = ce_tools.validate_schemas(checkout / "spec/fixtures/api/schemas", samples, env)
            if report:
                shapes=[{k:sorted(v) if isinstance(v,dict) else None for k,v in s["body"].items() if k in ("runner","runner_manager","project","pipeline","commit")} for s in samples]
                report.write_text(json.dumps({"schemas":contract,"keys":[sorted(s["body"]) for s in samples],"nested_keys":shapes},indent=2)+"\n")
            print("Original job schema differences by status:",[(r["route"],len(r["errors"])) for r in contract])
    finally:
        api("/runners/" + str(registered["id"]), "DELETE", expected=204)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="Disposable GitLab instance. Set QA_USERNAME and QA_TOKEN.")
    parser.add_argument("--upstream",type=ce_tools.schema_checkout)
    parser.add_argument("--output",type=Path)
    parser.add_argument("--artifacts",action="store_true",help="Test archive upload, download and stage dependencies.")
    parser.add_argument("--browser",action="store_true",help="Also test Forge job log navigation in Chromium.")
    args = parser.parse_args()
    with disposable_server(args.base, prefix='runner-execution-') as (root, env, base, user, token):
        exercise(root, env, base, user, token, args.upstream, args.output, args.browser, args.artifacts)
    print("PASS: official Runner cloned private SHA, ran two stages, streamed traces, and skipped the next stage after failure")
