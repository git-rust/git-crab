"""Follow issue and release authors to real account profiles with a separate reader."""
import json
import os
import secrets
import subprocess
from pathlib import Path
import tempfile
from urllib import request
from xml.etree import ElementTree
from playwright.sync_api import expect, sync_playwright
import smoke


def exercise(root,env):
    with smoke.cluster(root,env) as dsn:
        env=env|{"DATABASE_URL":dsn}
        users={name:smoke.run(smoke.BINARY,"create-user",name,env=env).stdout.decode().strip() for name in ("alice","reader","visitor")}
        creds={name:smoke.auth(name,token) for name,token in users.items()}
        smoke.run("psql", "-Xq", dsn, "-v", "ON_ERROR_STOP=1", "-c",
                  """UPDATE accounts SET created_at=TIMESTAMPTZ '2022-05-04 01:02:03Z' WHERE username='alice';
                     UPDATE accounts SET created_at=TIMESTAMPTZ '2023-08-19 09:10:11.456789+03' WHERE username='reader'""")
        password=secrets.token_urlsafe(27)
        subprocess.run([smoke.BINARY,"set-password","reader"],input=password+"\n",text=True,env=env,check=True,stdout=subprocess.DEVNULL)
        with smoke.application(root,env) as base:
            def call(path,user="alice",method="GET",data=None,expected=200):
                code,raw=smoke.api(base,path,creds.get(user),method,data)
                assert code==expected,(path,code,expected)
                return json.loads(raw) if raw else None
            author=call("/api/v4/user")
            reader=call("/api/v4/user","reader")
            assert author["local_time"] is None and reader["local_time"] is None
            assert author["state"]=="active" and author["locked"] is False
            assert author["avatar_url"].startswith(base+"/") and author["avatar_url"]!=reader["avatar_url"]
            with request.urlopen(author["avatar_url"]) as response:
                assert response.headers.get_content_type()=="image/svg+xml"
                assert "A" in list(ElementTree.fromstring(response.read()).itertext())
            profile="/api/v4/users/"+str(author["id"])
            visible=call(profile,"reader")
            assert visible["web_url"]==base+"/alice" and "email" not in visible and "is_admin" not in visible
            assert all(author[key]==value for key,value in visible.items())
            reader_path = "/api/v4/users/" + str(reader["id"])
            reader_profile = call(reader_path)
            # Issues and releases embed the basic directory entry.
            [author] = call("/api/v4/users?username=alice", "reader")
            [reader] = call("/api/v4/users?username=reader")
            blank = dict.fromkeys((
                "github", "linkedin", "twitter", "discord",
                "bio", "location", "website_url", "organization", "job_title",
            ), "")
            blank["work_information"] = None
            for basic, detail in ((author, visible), (reader, reader_profile)):
                assert (set(blank) | {"created_at"}).isdisjoint(basic)
                assert detail == basic | blank
            call(profile,None,expected=401)
            call("/api/v4/users/999999",expected=404)
            p=call("/api/v4/projects",method="POST",data={"name":"handbook","initialize_with_readme":True},expected=201)
            call("/api/projects/alice/handbook/members/reader",method="PUT",data={"role":"reader"},expected=204)
            # Confirm both addresses. The Owner can now read the Reporter's
            # creation time, while embedded authors still match the directory.
            for name in ("alice", "reader"):
                smoke.run(smoke.BINARY, "set-primary-email", name, name+"@example.invalid", env=env)
            assert call(reader_path) == reader_profile | {"created_at": "2023-08-19T06:10:11.456Z"}
            assert call(profile, "reader") == visible | {"created_at": "2022-05-04T01:02:03.000Z"}
            assert call("/api/v4/users?username=alice", "reader") == [author]
            assert call("/api/v4/users?username=reader") == [reader]
            scope="/api/v4/projects/"+str(p["id"])
            issue=call(scope+"/issues",method="POST",data={"title":"Check proposal","assignee_id":reader["id"]},expected=201)
            release=call(scope+"/releases",method="POST",data={"tag_name":"v1","ref":"main","name":"First"},expected=201)
            assert issue["author"]==release["author"]==author and issue["assignee"]==reader
            visitor=call("/api/v4/user","visitor")
            call(scope+"/members",method="POST",data={"user_id":visitor["id"],"access_level":10},expected=201)
            call(scope+"/issues/"+str(issue["iid"]),"visitor","PUT",{"state_event":"close"},403)
            closed=call(scope+"/issues/"+str(issue["iid"]),method="PUT",data={"state_event":"close"})
            assert closed["closed_by"]==author
            with sync_playwright() as driver:
                browser=driver.chromium.launch(executable_path=env.get("CHROMIUM"))
                page=browser.new_page(locale="en-US")
                page.goto(base+"/users/sign_in")
                page.get_by_test_id("username-field").fill("reader")
                page.get_by_test_id("password-field").fill(password)
                page.get_by_test_id("sign-in-button").click()
                expect(page).to_have_url(base+"/")
                header=page.get_by_test_id("user-profile-header")
                for url in (issue["web_url"],base+"/alice/handbook/-/releases/v1"):
                    page.goto(url)
                    page.locator("main").get_by_role("link",name="alice").first.click()
                    expect(page).to_have_url(author["web_url"])
                    expect(page.locator("body")).to_have_attribute("data-page","users:show")
                    expect(header).to_contain_text("@alice")
                    expect(header.locator("img:visible")).to_have_attribute("src",f"/api/v4/users/{author['id']}/avatar")
                expect(page.locator(".cover-controls [title='Edit profile']")).to_have_count(0)
                expect(page.get_by_test_id("user-activity-content")).to_contain_text("Check proposal")
                expect(page.locator(".projects-block a[href='/alice/handbook']").last).to_be_visible()
                day=page.locator('[data-testid="user-contrib-cell"]:not([data-level="0"])').last
                day.click()
                expect(page.locator(".user-calendar-activities")).to_contain_text("Check proposal")
                page.get_by_role("link",name="View all activity").press("Enter")
                expect(page).to_have_url(base+"/users/alice/activity")
                expect(page.locator(".user-activity-content")).to_contain_text("Check proposal")
                page.goto(base+"/users/alice/projects")
                expect(page.get_by_test_id("project-content")).to_contain_text("handbook")
                page.goto(base+"/?profile="+str(author["id"]))
                expect(page).to_have_url(base+"/alice")
                page.goto(base+"/?profile=me")
                expect(page).to_have_url(base+"/reader")
                expect(header).to_contain_text("@reader")
                expect(page.locator(".cover-controls [title='Edit profile']")).to_have_attribute("href","/-/user_settings/profile")
                guest=browser.new_page(locale="en-US")
                guest.goto(base+"/alice")
                expect(guest.get_by_test_id("user-profile-header")).to_contain_text("@alice")
                expect(guest.get_by_test_id("user-activity-content")).to_contain_text("No activities found")
                expect(guest.locator(".projects-block")).to_have_count(0)
                assert guest.request.get(base+"/users/alice/calendar.json").json()=={}
                assert page.request.get(base+"/users/alice/activity?is_personal_homepage=1").status==404
                public=call("/api/v4/projects",method="POST",data={"name":"open","visibility":"public","initialize_with_readme":True},expected=201)
                call(f"/api/v4/projects/{public['id']}/issues",method="POST",data={"title":"Visible work"},expected=201)
                guest.reload()
                activity=guest.get_by_test_id("user-activity-content")
                expect(activity).to_contain_text("Visible work")
                expect(activity).not_to_contain_text("Check proposal")
                expect(guest.locator(".projects-block")).to_contain_text("open")
                expect(guest.locator(".projects-block")).not_to_contain_text("handbook")
                smoke.run("psql","-Xq",dsn,"-v","ON_ERROR_STOP=1","-c",
                          """UPDATE accounts SET profile_details='{"private_profile":true,"bio":"Hidden profile bio"}' WHERE username='alice'""")
                assert "created_at" not in call(profile, "reader")
                assert call(profile)["created_at"] == "2022-05-04T01:02:03.000Z"
                guest.reload()
                expect(guest.get_by_role("heading",name="This user has a private profile")).to_be_visible()
                expect(guest.locator("main")).not_to_contain_text("Hidden profile bio")
                for route in ("activity","calendar.json","calendar_activities?date=2026-01-01","projects","starred"):
                    assert guest.request.get(base+"/users/alice/"+route).status==404
                page.goto(base+"/alice")
                expect(page.get_by_role("heading",name="This user has a private profile")).to_be_visible()
                smoke.run("psql","-Xq",dsn,"-v","ON_ERROR_STOP=1","-c",
                          "UPDATE accounts SET blocked=true WHERE username='alice'")
                code, payload = smoke.api(base, "/api/v4/user", creds["alice"])
                assert code == 403 and b"local_time" not in payload
                guest.reload()
                expect(guest.get_by_role("heading",name="This user is blocked")).to_be_visible()
                expect(guest.get_by_test_id("detail-layout-sidebar")).to_have_count(0)
                browser.close()
    print("PASS: real user profiles, issue author/assignee/closer and release author, browser links and profile visibility, calendar, projects and activity ACL")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-profiles-") as directory:
        exercise(Path(directory),os.environ.copy())
