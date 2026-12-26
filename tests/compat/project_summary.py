"""Exercise simple project fields against a disposable Forge or GitLab CE instance."""
import argparse
from base64 import b64decode
from contextlib import contextmanager
from datetime import datetime
import json
import time
from urllib.parse import urlsplit
from uuid import uuid4

from run import disposable_server, smoke


HEADING = "Seen by readers"
BODY = "A safe README edition"
PLAIN = "A plain text edition"
MARKDOWN = f"# {HEADING}\n\n{BODY}\n\n<script>window.untrusted_readme=true</script>"


@contextmanager
def fixture(base, token):
    def call(path,method="GET",data=None,expected=200):
        status,raw=smoke.api(base,"/api/v4"+path,"Bearer "+token,method,data)
        assert status==expected,(method,path,status,expected)
        return json.loads(raw) if raw else None
    name="qa-summary-"+uuid4().hex[:10]
    project=call("/projects","POST",{"name":name,"visibility":"public","topics":["Build Tools","git","git"]},201)
    scope="/projects/"+str(project["id"])
    def row(options=""):
        result=call("/projects?simple=true&search="+name+options)
        assert len(result)==1
        return result[0]
    def readme(expected):
        deadline=time.monotonic()+60
        while True:
            url=row()["readme_url"]
            if url and urlsplit(url).path.endswith("/-/blob/main/"+expected): return url
            if time.monotonic()>=deadline: raise AssertionError(("README did not refresh",expected,url))
            time.sleep(.5)
    def write(path,body):
        return call(scope+"/repository/files/"+path,"POST",{"branch":"main","content":body,"commit_message":"Add project README"},201)
    try:
        yield call, scope, project, readme, write, row
    finally:
        call(scope, "DELETE", expected=202)


def exercise(fixture, local):
    call, scope, project, readme, write, row = fixture
    name = project["name"]
    fields=set("avatar_url created_at default_branch description forks_count http_url_to_repo id last_activity_at name name_with_namespace namespace path path_with_namespace readme_url ssh_url_to_repo star_count tag_list topics visibility web_url".split())
    for detail in (project, call(scope)):
        assert detail["empty_repo"] is True and detail["readme_url"] is None
    empty=row()
    assert set(empty)==fields and empty["readme_url"] is None and empty["forks_count"]==0
    assert empty["topics"]==empty["tag_list"]==["Build Tools","git"]
    for field in ("last_activity_at","created_at"):
        assert datetime.fromisoformat(empty[field]).tzinfo is not None
    print("CE_CASE summary.empty", flush=True)
    assert call(scope+"/star","POST",expected=201)["star_count"]==1
    call(scope+"/star","POST",expected=304)
    assert row("&starred=true")["star_count"]==1
    assert call(scope+"/unstar","POST",expected=201)["star_count"]==0
    call(scope+"/unstar","POST",expected=304)
    assert call("/projects?simple=true&starred=true&search="+name)==[]
    updated=call(scope,"PUT",{"topics":["zeta","alpha","alpha"]})
    assert updated["topics"]==["alpha","zeta"]
    assert row("&topic=alpha")["id"]==project["id"]
    assert call("/projects?simple=true&search="+name+"&topic=missing")==[]
    print("CE_CASE summary.stars-topics", flush=True)
    write("readme.txt",PLAIN)
    readme("readme.txt")
    print("CE_CASE summary.plain", flush=True)
    write("README.md",MARKDOWN)
    readme("README.md")
    assert b64decode(call(scope+"/repository/files/README.md?ref=main")["content"]).decode()==MARKDOWN
    print("CE_CASE summary.markdown", flush=True)
    call(scope+"/repository/files/README.md","DELETE",{"branch":"main","commit_message":"Keep plain README"},204)
    readme("readme.txt")
    assert b64decode(call(scope+"/repository/files/readme.txt?ref=main")["content"]).decode()==PLAIN
    print("CE_CASE summary.fallback", flush=True)
    if local:
        # Forge publishes the activity timestamp when its durable push event is drained.
        deadline=time.monotonic()+5
        while time.monotonic()<deadline and row()["last_activity_at"]<=empty["last_activity_at"]:
            time.sleep(.1)
        assert row()["last_activity_at"]>empty["last_activity_at"]
        print("CE_CASE summary.activity", flush=True)


def browser_preview(env, base, fixture, local):
    """Check the client-rendered README independently of the simple project API."""
    from playwright.sync_api import expect, sync_playwright
    from work_item_session import password, sign_in

    if local:
        username = "summary-reader"
        peer = smoke.run(smoke.BINARY, "create-user", username, env=env).stdout.decode().strip()
        secret = password(env, username)
    else:
        username, peer, secret = env["QA_PEER_USERNAME"], env["QA_PEER_TOKEN"], env["QA_PEER_PASSWORD"]
    status, raw = smoke.api(base, "/api/v4/user", "Bearer " + peer)
    assert status == 200 and json.loads(raw)["username"] == username
    reader_id = json.loads(raw)["id"]
    call, scope, project, readme, write, _ = fixture
    call(scope + "/members", "POST", {"user_id": reader_id, "access_level": 20}, 201)
    overview = base + "/" + project["path_with_namespace"]

    def content(page, text):
        viewer = page.locator('[data-testid="blob-viewer-content"],[data-testid="blob-viewer-file-content"],#blob-content').filter(has_text=text).first
        expect(viewer).to_be_visible(timeout=15000)
        expect(viewer).to_contain_text(text)
        if text == BODY:
            expect(viewer.get_by_role("heading", name=HEADING)).to_be_visible()
            expect(viewer).not_to_contain_text(PLAIN)
        expect(viewer.locator("script, [onerror], [onload]")).to_have_count(0)
        assert not page.evaluate("Boolean(window.untrusted_readme)")

    def navigate(page, link, name, text):
        assert page.goto(overview).status == 200
        content(page, text)
        page.get_by_test_id("file-tree-table").get_by_role("link", name=name, exact=True).first.click()
        page.wait_for_url(lambda url: urlsplit(url).path == urlsplit(link).path)
        content(page, text)
        assert page.goto(base + urlsplit(link).path).status == 200
        content(page, text)

    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=env.get("CHROMIUM"))
        try:
            public, member = [browser.new_page(locale="en-US", service_workers="block") for _ in range(2)]
            for page in [public, member]:
                page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base+"/") else route.abort())
            if local:
                sign_in(member, base, username, secret)
            else:
                member.goto(base + "/users/sign_in")
                member.locator('[name="user[login]"]').fill(username)
                member.locator('[name="user[password]"]').fill(secret)
                member.get_by_test_id("sign-in-button").click()
                member.wait_for_url(lambda url: urlsplit(url).path != "/users/sign_in")
            for page in [public, member]:
                assert page.goto(overview).status == 200
                expect(page.get_by_text("The repository for this project is empty", exact=False).first).to_be_visible()
            print("CE_CASE dom.empty", flush=True)
            write("readme.txt", PLAIN)
            write("README.md", MARKDOWN)
            link = readme("README.md")
            for label, page in [("anonymous", public), ("reporter", member)]:
                navigate(page, link, "README.md", BODY)
                print(f"CE_CASE dom.markdown-{label}", flush=True)
            call(scope+"/repository/files/README.md","DELETE",{"branch":"main","commit_message":"Keep plain README"},204)
            link = readme("readme.txt")
            for role, page in [("signed out", public), ("reporter", member)]:
                navigate(page, link, "readme.txt", PLAIN)
                print("CE_CASE dom.plain-" + ("anonymous" if role == "signed out" else "reporter"), flush=True)
            call(scope, "PUT", {"visibility":"private"})
            navigate(member, link, "readme.txt", PLAIN)
            print("CE_CASE dom.private", flush=True)
            call(f"{scope}/members/{reader_id}", "DELETE", expected=204)
            for url in [overview, base + urlsplit(link).path]:
                assert member.goto(url).status in (403, 404)
                expect(member.locator("body")).not_to_contain_text(PLAIN)
            print("CE_CASE dom.revoked", flush=True)
        finally:
            browser.close()


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base",help="Disposable CE server, set QA_USERNAME and QA_TOKEN.")
    parser.add_argument("--browser",action="store_true",help="Run the Chromium README contract instead of API checks.")
    args=parser.parse_args()
    with disposable_server(args.base, prefix='project-summary-') as (root, env, base, user, token), fixture(base, token) as data:
        if args.browser:
            browser_preview(env, base, data, not args.base)
        else:
            exercise(data,not args.base)
            print("PASS simple project fields, README selection and fallback, stars, topics, visibility and filters")
