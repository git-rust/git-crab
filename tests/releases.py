"""Release metadata, Git publication and protection, web/SDK, concurrent requests and restore."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import quote
import gitlab
from playwright.sync_api import expect, sync_playwright
import requests
import smoke
from work_item_session import password, sign_in


def overview_links(context, project, base, credentials):
    endpoint = f"/api/v4/projects/{project.id}/environments"
    status, body = smoke.api(base, endpoint, credentials, "POST", {"name": "preview"})
    assert status == 201
    environment = json.loads(body)["id"]
    count = len(project.releases.list(get_all=True))
    assert count > 1
    for width, height in ((390, 844), (1440, 900)):
        view = context.new_page()
        view.set_viewport_size({"width": width, "height": height})
        stats = view.get_by_test_id("project-page-sidebar").locator("nav.project-stats")
        for route, label in (("releases", f"{count} Releases"), ("environments", "1 Environment")):
            view.goto(project.web_url)
            link = stats.get_by_role("link", name=label, exact=True)
            expect(link).to_be_visible(timeout=20000)
            bounds = link.bounding_box()
            assert bounds and 0 <= bounds["x"] and bounds["x"] + bounds["width"] <= width
            if width == 390:
                link.click()
            else:
                link.focus()
                expect(link).to_be_focused()
                link.press("Enter")
            view.wait_for_url(project.web_url + "/-/" + route)
            if route == "releases":
                expect(view.get_by_test_id("release-block").first).to_be_visible(timeout=20000)
            else:
                destination = view.locator(f'main a[href$="/-/environments/{environment}"]')
                expect(destination).to_be_visible(timeout=20000)
                expect(destination).to_have_text("preview")
        view.close()


def exercise(root):
    live,restored=root/"live",root/"restored"
    live.mkdir()
    restored.mkdir()
    env=os.environ|{"GIT_AUTHOR_NAME":"Owner","GIT_COMMITTER_NAME":"Owner",
                    "GIT_AUTHOR_EMAIL":"owner@test.invalid","GIT_COMMITTER_EMAIL":"owner@test.invalid"}
    with smoke.cluster(live,env) as db:
        env["DATABASE_URL"]=db
        tokens={name:smoke.run(smoke.BINARY,"create-user",name,env=env).stdout.decode().strip()
                for name in ("owner","writer","reader","outsider")}
        auth={u:smoke.auth(u,t) for u,t in tokens.items()}
        owner_password=password(env,"owner")
        with smoke.application(live,env) as base:
            users={u:gitlab.Gitlab(base,private_token=t) for u,t in tokens.items()}
            p=users["owner"].projects.create({"name":"releases","initialize_with_readme":True})
            for u,level in [("writer",30),("reader",20)]:
                users[u].auth()
                p.members.create({"user_id":users[u].user.id,"access_level":level})
            releases=f"/api/v4/projects/{p.id}/releases"
            def call(method="GET",suffix="",payload=None,user="owner"):
                return smoke.api(base,releases+suffix,auth[user],method,payload)
            assert call(suffix="/permalink/latest")[0]==404
            assert call(user="outsider")[0]==404
            assert call("POST",payload={"tag_name":"none"},user="reader")[0]==403
            assert call("POST",payload={"tag_name":"none"})[0]==422
            assert call("POST",payload={"tag_name":"invalid..name","ref":"HEAD"})[0]==400
            clone=root/"clone"
            smoke.git(env,"clone",p.http_url_to_repo,clone,credentials=auth["owner"])
            def git(*args):
                return smoke.git(env,*args,cwd=clone,credentials=auth["owner"]).stdout.decode().strip()
            git("tag","v1")
            git("push","origin","refs/tags/v1")
            sha=git("rev-parse","HEAD")
            p.protectedtags.create({"name":"stable/*","create_access_level":40})
            assert call("POST",payload={"tag_name":"stable/1","ref":"main"},user="writer")[0]==403
            assert p.tags.list()[0].release is None
            release=p.releases.create({"tag_name":"v1","description":"First","released_at":"2025-01-01T00:00:00Z"})
            assert release.name=="v1" and release.commit["id"]==sha and not release.upcoming_release
            assert release.author["username"]=="owner"
            assert p.tags.get("v1").release=={"tag_name":"v1","description":"First"}
            assert call("POST",payload={"tag_name":"v1"})[0]==409
            tag="stable/2%rc"
            encoded="/"+quote(tag,safe="")
            p.releases.create({"tag_name":tag,"ref":"main","tag_message":"RC\nnotes","name":"Release candidate",
                               "released_at":"2099-01-01T00:00:00Z"})
            assert p.tags.get(tag).message=="RC\nnotes"
            assert call("PUT",encoded,{"name":"Cannot modify"},"writer")[0]==403
            assert call("DELETE",encoded,user="writer")[0]==403
            r=p.releases.get(tag)
            assert r.upcoming_release and r.commit["id"]==sha
            r.description="Candidate";r.save()
            response=requests.get(base+releases+"/permalink/latest?order_by=released_at&x=1",
                                  headers={"PRIVATE-TOKEN":tokens["reader"]},allow_redirects=False,timeout=5)
            assert response.status_code==302 and response.headers["Location"].endswith(encoded+"?x=1"),response.headers
            assert json.loads(call(suffix="/permalink/latest",user="reader")[1])["tag_name"]==tag
            assert [r.tag_name for r in p.releases.list(iterator=True,per_page=1,sort="asc")]==["v1",tag]
            assert json.loads(call(suffix="?updated_before=1990-01-01T00%3A00%3A00Z")[1])==[]
            assert call("PUT","/v1",{"description":"Writer edited"},"writer")[0]==200
            assert p.tags.get("v1").release["description"]=="Writer edited"
            with ThreadPoolExecutor(2) as pool:
                def create(_):
                    return call("POST",payload={"tag_name":"race","ref":sha})[0]
                assert sorted(pool.map(create,range(2)))==[201,409]
            p.releases.delete("race")
            assert p.tags.get("race").commit["id"]==sha
            assert call("DELETE","/race")[0]==404

            # Release metadata pins an otherwise unreachable commit, even after tag movement and GC.
            git("switch","-c","temporary")
            git("commit","--allow-empty","-m","Published snapshot")
            pinned=git("rev-parse","HEAD")
            git("push","origin","HEAD")
            p.releases.create({"tag_name":"snapshot","ref":"temporary","tag_message":"Immutable"})
            git("push","origin",":refs/heads/temporary")
            # Moving a tag preserves its release. Deleting a tag retires the release.
            git("push","--force","origin","main:refs/tags/snapshot")
            assert call("POST",payload={"tag_name":"snapshot","ref":"main"})[0]==409
            p.releases.create({"tag_name":"retired","ref":"main"})
            p.tags.delete("retired")
            assert call("PUT","/retired",{"name":"Gone"})[0]==404
            assert not git("ls-remote","--tags","origin","refs/tags/retired")
            assert call("POST",payload={"tag_name":"retired","ref":"main"})[0]==201
            bare=next((live/"repos").glob("*.git"))
            smoke.git(env,"--git-dir",bare,"gc","--prune=now")
            assert p.tags.get("snapshot").commit["id"]==sha
            assert p.releases.get("snapshot").commit["id"]==pinned
            assert "refs/forge/" not in git("ls-remote","origin")
            with sync_playwright() as pw:
                browser=pw.chromium.launch(executable_path=os.environ["CHROMIUM"])
                page=browser.new_context().new_page()
                sign_in(page,base,"owner",owner_password)
                overview_links(page.context, p, base, auth["owner"])
                page.goto(p.web_url)
                deploy=page.locator('[data-testid="menu-section-button"][data-qa-section-name="Deploy"]')
                if deploy.get_attribute("aria-expanded")=="false":
                    deploy.click()
                page.locator('[data-testid="menu-section"][data-qa-section-name="Deploy"] a[href$="/-/releases"]').click()
                page.wait_for_url(p.web_url+"/-/releases")
                page.get_by_test_id("release-block").first.wait_for()
                page.locator('main a[href$="/-/releases/new"]').click()
                page.get_by_role("button", name="Tag name").click()
                page.get_by_role("searchbox", name="Search", exact=True).fill("web")
                page.get_by_role("button", name="Create tag web", exact=True).click()
                page.get_by_role("button", name="Save", exact=True).click()
                page.get_by_role("textbox", name="Release title").fill("Browser release")
                page.get_by_role("button", name="Create release", exact=True).click()
                page.get_by_role("heading", name="Browser release").wait_for()
                edit=page.get_by_role("link", name="Edit release (Browser release)")
                edit.click()
                plain=page.locator("main textarea:visible").first
                switch=page.get_by_role("button", name="Switch to plain text editing").first
                plain.or_(switch).first.wait_for()
                if not plain.is_visible():
                    switch.click()
                plain.fill("Release text")
                page.get_by_role("button", name="Save changes", exact=True).click()
                page.get_by_test_id("release-description").filter(has_text="Release text").wait_for()
                edit.click()
                page.get_by_role("button", name="Delete", exact=True).click()
                page.get_by_role("button", name="Delete release", exact=True).click()
                page.get_by_role("link", name="Release candidate", exact=True).wait_for()
                browser.close()
            assert p.tags.get("web").name=="web" and call(suffix="/web")[0]==404
        smoke.run(smoke.BINARY,"backup","--repos",live/"repos","--destination",root/"backup",env=env)
    with smoke.cluster(restored,env) as db:
        env["DATABASE_URL"]=db
        smoke.run(smoke.BINARY,"restore","--repos",restored/"repos","--source",root/"backup",env=env)
        with smoke.application(restored,env) as base:
            p=gitlab.Gitlab(base,private_token=tokens["owner"]).projects.get("owner/releases")
            assert p.releases.get("snapshot").commit["id"]==pinned
            assert p.releases.get(tag).description=="Candidate"
            p.releases.delete("snapshot")
            assert p.tags.get("snapshot").commit["id"]==sha
    print("PASS: GitLab release CRUD, protected Git tags, annotated publication, real Git GC, concurrent creation, permalink and pagination, ACL, Chromium, SDK and recovery from backup")

if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-releases-") as path:
        exercise(Path(path))
