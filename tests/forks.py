"""Exercise private forks over the GitLab API, HTTP, SSH and Git LFS."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import tempfile

import gitlab
from playwright.sync_api import expect, sync_playwright

import lfs
import smoke
from work_item_session import password, sign_in


def exercise(root):
    env = os.environ | {
        "GIT_CONFIG_GLOBAL": str(root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Owner", "GIT_AUTHOR_EMAIL": "owner@local.invalid",
        "GIT_COMMITTER_NAME": "Owner", "GIT_COMMITTER_EMAIL": "owner@local.invalid",
        "GIT_TERMINAL_PROMPT": "0",
    }
    live, restored = root / "live", root / "restored"
    live.mkdir()
    restored.mkdir()
    smoke.git(env, "lfs", "install", "--skip-repo")
    with smoke.cluster(live, env) as db:
        env["DATABASE_URL"] = db
        tokens = {u: smoke.run(smoke.BINARY, "create-user", u, env=env).stdout.decode().strip()
                  for u in ("owner", "reader", "colleague", "outside")}
        auth = {u: smoke.auth(u, token) for u, token in tokens.items()}
        with smoke.application(live, env) as base:
            clients = {u: gitlab.Gitlab(base, private_token=t) for u, t in tokens.items()}
            for client in clients.values():
                client.auth()
            owner, reader = clients["owner"], clients["reader"]
            source = owner.projects.create({"name":"Design notes", "path":"code", "description":"Project notes",
                                            "initialize_with_readme":True, "default_branch":"trunk"})
            source.members.create({"user_id":reader.user.id, "access_level":20})
            shared = reader.groups.create({"name":"Contributors", "path":"contributors"})
            shared.members.create({"user_id":clients["colleague"].user.id, "access_level":20})
            hidden = owner.groups.create({"name":"Locked", "path":"restricted", "project_creation_level":"maintainer"})
            hidden.members.create({"user_id":reader.user.id, "access_level":30})
            source.issues.create({"title":"Internal discussion"})
            source.protectedbranches.create({"name":"stable/*", "push_access_level":40})
            work = root/"work"
            smoke.git(env, "clone", source.http_url_to_repo, work, credentials=auth["owner"])
            def git(*args):
                return smoke.git(env, *args, cwd=work, credentials=auth["owner"]).stdout.strip()
            trunk = git("rev-parse","HEAD")
            git("switch","-c","design/topic")
            git("lfs","install","--local")
            git("lfs","track","*.bin")
            contents = b"forked asset\x00" * 7000
            (work/"design.bin").write_bytes(contents)
            git("add",".")
            git("commit","-m","Design file in LFS")
            topic = git("rev-parse","HEAD")
            git("tag","-a","release-v1","-m","Release")
            git("push","origin","HEAD","refs/tags/release-v1")
            project_path = f"/api/v4/projects/{source.id}"
            def post(data, user="reader"):
                return smoke.api(base,project_path+"/fork",auth[user],"POST",data)
            def bare_for(owner_slug, name):
                ident = smoke.run("psql","-XAtq",db,"-c",
                                  f"SELECT storage_id FROM projects WHERE owner='{owner_slug}' AND path='{name}'",env=env).stdout.decode().strip()
                return live/"repos"/(ident+".git")
            original = bare_for("owner","code")
            # Simulate a server-owned review ref whose commit is unreachable from branches and tags.
            git("commit","--allow-empty","-m","Review-only commit")
            review_only = git("rev-parse","HEAD").decode()
            smoke.git(env,"--git-dir",original,"fetch","--no-write-fetch-head",str(work),"HEAD:refs/forge/reviews/9")
            extra = b"uploaded before a push"
            unused = hashlib.sha256(extra).hexdigest()
            batch = source.http_url_to_repo+"/info/lfs/objects/batch"
            obj = {"oid":unused,"size":len(extra)}
            actions=json.loads(lfs.request(batch,auth["owner"],"POST",{"operation":"upload","objects":[obj]})[2])
            assert lfs.request(actions["objects"][0]["actions"]["upload"]["href"], auth["owner"], "PUT", extra)[0]==200

            assert post({"path":"copy"},"outside")[0]==404
            assert post({"path":"wrong-source","id":str(source.id+1)})[0]==400
            assert post({"namespace_id":hidden.id})[0]==403
            assert post({"namespace_path":"contributors","branches":"absent"})[0]==404
            assert post({"branches":"bad..ref"})[0]==400
            assert post({"path":"code"},"owner")[0]==409
            origins = reader.projects.get(source.id)
            full = origins.forks.create({"namespace_path":"contributors","visibility":"public"})
            assert (full.path_with_namespace,full.name,full.description,full.visibility,full.default_branch)==(
                "contributors/code",source.name,source.description,"private","trunk")
            assert full.forked_from_project["id"]==source.id and full.import_status=="finished"
            fork = reader.projects.get(full.id)
            assert fork.issues.list()==[] and fork.protectedbranches.list()==[]
            assert source.forks.list()==[] and owner.projects.get(source.id).forks_count==0
            assert smoke.api(base,f"/api/v4/projects/{full.id}",auth["owner"])[0]==404
            assert "forked_from_project" not in clients["colleague"].projects.get(full.id).attributes
            assert smoke.api(base,project_path+"/forks",auth["colleague"])[0]==404
            paths=smoke.git(env,"ls-remote",fork.http_url_to_repo,credentials=auth["colleague"]).stdout
            assert paths==smoke.git(env,"ls-remote",source.http_url_to_repo,credentials=auth["reader"]).stdout
            copy = bare_for("contributors","code")
            assert not smoke.git(env,"--git-dir",copy,"for-each-ref","refs/forge/").stdout
            assert smoke.git(env,"--git-dir",copy,"cat-file","-e",review_only,check=False).returncode
            assert not (copy/"objects/info/alternates").exists()
            assert not (copy/"forge-lfs"/unused[:2]/unused[2:]).exists()
            oid = hashlib.sha256(contents).hexdigest()
            obj_path = Path("forge-lfs")/oid[:2]/oid[2:]
            assert (original/obj_path).stat().st_ino != (copy/obj_path).stat().st_ino
            original_file=original/obj_path
            held=original_file.with_name("test-corrupt-lfs-source")
            original_file.rename(held)
            try:
                original_file.write_bytes(b"x"*len(contents))
                assert post({"path":"bad-asset"})[0]==500
                assert smoke.api(base,"/api/v4/projects/reader%2Fbad-asset",auth["reader"])[0]==404
                assert not any((live/"repos/.forge-fork-staging").iterdir())
            finally:
                held.replace(original_file)
            key,_ = smoke.register_key(live,env,base,"colleague",auth["colleague"])
            host = smoke.run("ssh-keygen","-y","-f",live/"repos/.forge-ssh-host-key",env=env).stdout
            (live/"known-hosts").write_bytes(b"forge-test "+host)
            ssh = smoke.ssh_context(live,env,key)
            checkout = root/"ssh-clone"
            smoke.git(ssh,"clone","-b","design/topic",fork.ssh_url_to_repo,checkout)
            assert (checkout/"design.bin").read_bytes()==contents
            smoke.git(ssh,"lfs","fsck",cwd=checkout)
            assert smoke.git(ssh,"push","origin","HEAD:new-topic",cwd=checkout,check=False).returncode

            # The CE form offers all branches or the default branch. The REST API
            # additionally accepts arbitrary branch names, including paths with slashes.
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=env.get("CHROMIUM","chromium"), args=["--no-sandbox"])
                page = browser.new_page()
                sign_in(page,base,"reader",password(env,"reader"))
                page_errors=[]
                page.on("pageerror",lambda error: page_errors.append(str(error)))
                page.goto(source.web_url+"/-/forks")
                expect(page.locator("body")).to_have_attribute("data-page","projects:forks:index")
                expect(page.get_by_test_id("project-content")).to_have_count(1)
                page.get_by_role("link",name="Fork",exact=True).click()
                expect(page.locator("body")).to_have_attribute("data-page","projects:forks:new")
                expect(page.get_by_test_id("fork-name-input")).to_have_value(source.name)
                for width in (390,1280):
                    page.set_viewport_size({"width":width,"height":844})
                    expect(page.get_by_test_id("fork-project-button")).to_be_visible()
                    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
                assert not page_errors, page_errors
                page.get_by_role("button",name="Select a namespace").click()
                expect(page.get_by_role("option",name="contributors",exact=True)).to_be_visible()
                expect(page.get_by_role("option",name="restricted",exact=True)).to_have_count(0)
                page.get_by_role("option",name="reader",exact=True).click()
                page.get_by_test_id("fork-slug-input").fill("web-only")
                page.get_by_text("Only the default branch",exact=False).first.click()
                expect(page.get_by_test_id("radio-trunk")).to_be_checked()
                expect(page.get_by_test_id("radio-public")).to_be_disabled()
                page.get_by_test_id("fork-project-button").click()
                page.wait_for_url("**/reader/web-only")
                page.goto(source.web_url+"?view=forks")
                page.wait_for_url(source.web_url+"/-/forks")
                expect(page.get_by_test_id("project-content")).to_have_count(2)
                page.locator("#filter_projects").fill("web-only")
                page.locator("#filter_projects").press("Enter")
                expect(page.get_by_test_id("project-content")).to_have_count(1)
                expect(page.locator('a[href="/reader/web-only"] .project-name')).to_have_text(source.name)
                page.locator(".reverse-sort-btn").click()
                page.wait_for_url("**/forks?filter_projects=web-only&sort=created_asc")
                expect(page.get_by_test_id("project-content")).to_have_count(1)
                browser.close()
            web=reader.projects.get("reader/web-only")
            assert web.forked_from_project["id"]==source.id
            assert web.default_branch=="trunk" and [b.name for b in web.branches.list()]==["trunk"]
            assert web.tags.list()==[] and web.visibility=="private"
            web.delete_fork_relation()
            selected=reader.projects.get(origins.forks.create({"path":"topic-only","branches":"design/topic"}).id)
            assert selected.default_branch=="design/topic"
            assert [b.name for b in selected.branches.list()]==["design/topic"] and selected.tags.list()==[]
            assert smoke.git(env,"ls-remote",selected.http_url_to_repo,"HEAD",credentials=auth["reader"]).stdout.split()[0]==topic
            assert [r.id for r in origins.forks.list(get_all=True,per_page=1,sort="asc")]==[full.id,selected.id]
            assert [r.id for r in origins.forks.list(search="topic-only")]==[selected.id]
            assert reader.projects.get(source.id).forks_count==2
            with ThreadPoolExecutor(2) as pool:
                responses=list(pool.map(lambda _:post({"path":"parallel","branches":"trunk"})[0],range(2)))
            assert sorted(responses)==[201,409],responses
            parallel=reader.projects.get("reader/parallel")
            assert smoke.git(env,"ls-remote",parallel.http_url_to_repo,"HEAD",credentials=auth["reader"]).stdout.split()[0]==trunk
            assert not (bare_for("reader","parallel")/"forge-lfs").exists()
            empty=reader.projects.create({"name":"unborn","default_branch":"next"})
            empty_fork=empty.forks.create({"path":"unborn-copy"})
            assert empty_fork.default_branch=="next" and not smoke.git(env,"ls-remote",empty_fork.http_url_to_repo,credentials=auth["reader"]).stdout

            nested=selected.forks.create({"path":"next-generation"})
            assert reader.projects.get(nested.id).forked_from_project["id"]==selected.id
            assert smoke.api(base,f"/api/v4/projects/{full.id}/fork",auth["colleague"],"DELETE")[0]==403
            selected.delete_fork_relation()
            assert "forked_from_project" not in reader.projects.get(selected.id).attributes
            assert "forked_from_project" not in reader.projects.get(nested.id).attributes
            assert smoke.api(base,f"/api/v4/projects/{selected.id}/fork",auth["reader"],"DELETE")[0]==304
            # A fork stays writable and its LFS content stays readable after losing upstream access.
            source.members.delete(reader.user.id)
            assert "forked_from_project" not in reader.projects.get(full.id).attributes
            assert smoke.api(base,project_path,auth["reader"])[0]==404
            smoke.git(env,"push",fork.http_url_to_repo,"HEAD:refs/heads/fork-only",cwd=checkout,credentials=auth["reader"])
            assert b"fork-only" not in smoke.git(env,"ls-remote",source.http_url_to_repo,credentials=auth["owner"]).stdout
            assert smoke.api(base,f"/api/v4/projects/{full.id}",auth["outside"])[0]==404
        smoke.run(smoke.BINARY,"backup","--repos",live/"repos","--destination",root/"backup",env=env)
    with smoke.cluster(restored,env) as db:
        env["DATABASE_URL"]=db
        smoke.run(smoke.BINARY,"restore","--source",root/"backup","--repos",restored/"repos",env=env)
        with smoke.application(restored,env) as base:
            owner=gitlab.Gitlab(base,private_token=tokens["owner"])
            owner.projects.get(source.id).members.create({"user_id":reader.user.id,"access_level":20})
            client=gitlab.Gitlab(base,private_token=tokens["reader"])
            assert client.projects.get(full.id).forked_from_project["id"]==source.id
            assert "forked_from_project" not in client.projects.get(nested.id).attributes
            restored_clone=root/"restored-clone"
            smoke.git(env,"clone","-b","fork-only",client.projects.get(full.id).http_url_to_repo,restored_clone,credentials=auth["reader"])
            assert (restored_clone/"design.bin").read_bytes()==contents
    print("PASS: private SDK/browser forks, selected branches, isolated Git and LFS objects, independent permissions, SSH, concurrent creates, unlink, backup and restore")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-forks-") as directory:
        exercise(Path(directory))
