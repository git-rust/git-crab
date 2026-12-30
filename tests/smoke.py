#!/usr/bin/env python3
"""Exercise the installed Git client and a disposable PostgreSQL cluster."""
import argparse
import re
import base64
import concurrent.futures
from datetime import datetime
import contextlib
import fcntl
import getpass
import json
import os
from pathlib import Path
import secrets
import shlex
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import v4
import import_repo
import issues
import issue_metadata
import milestones
import review_api
import review_metadata

BINARY = str(Path(os.environ.get("FORGE_BIN", "target/debug/forge-server")).resolve())

def run(*args, env=None, cwd=None, check=True):
    result = subprocess.run(args, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    if check and result.returncode:
        # Command arguments can include credentials. Never print them.
        raise RuntimeError(f"{args[0]} exited {result.returncode}: {result.stderr.decode(errors='replace')}")
    return result

@contextlib.contextmanager
def process(args, env, log, *, guard=contextlib.nullcontext):
    with log.open("wb") as output:
        proc = None
        try:
            with guard():
                proc = subprocess.Popen(args, env=env, stdout=output, stderr=output)
            yield proc
        finally:
            with guard():
                if proc is not None and proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                    try:
                        proc.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()

def wait_for(probe, proc, log):
    for _ in range(200):
        if proc.poll() is not None:
            raise RuntimeError(log.read_text())
        if probe():
            return
        time.sleep(.05)
    raise TimeoutError(log.read_text())

@contextlib.contextmanager
def cluster(root, env, *, guard=contextlib.nullcontext):
    data, sock = root / "pg", root / "socket"
    sock.mkdir(mode=0o700)
    args = ["initdb", "-D", data, "-A", "trust", "-E", "UTF8", "--no-locale"]
    if directory := env.get("PGSHAREDIR"):
        args.extend(["-L", directory])
    run(*args, env=env)
    log = root / "pg.log"
    with process(["postgres", "-D", data, "-k", sock, "-c", "listen_addresses="], env, log, guard=guard) as pg:
        wait_for(lambda: run("pg_isready", "-h", sock, env=env, check=False).returncode == 0, pg, log)
        yield f"postgresql://{urllib.parse.quote(getpass.getuser())}@localhost/postgres?host={urllib.parse.quote(str(sock),safe='')}"

@contextlib.contextmanager
def application(root, env, repos=None, with_process=False, *, binary=None, port=0, guard=contextlib.nullcontext):
    log = root / "app.log"
    args = [binary or BINARY, "serve", "--listen", f"127.0.0.1:{port}", "--ssh-listen", "127.0.0.1:0",
            "--repos", repos or (root / "repos")]
    with process(args, env, log, guard=guard) as app:
        def listeners_ready():
            output = log.read_text()
            return re.search(r"^SSH listening on 127\.0\.0\.1:\d+ .+\n",output,re.M) and re.search(r"^Listening on 127\.0\.0\.1:\d+\n",output,re.M)
        wait_for(listeners_ready, app, log)
        port = re.search(r"^Listening on 127\.0\.0\.1:(\d+)\n",log.read_text(),re.M).group(1)
        base = f"http://127.0.0.1:{int(port)}"
        yield (base, app) if with_process else base

def auth(user, token):
    return "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode()

def api(base, path, credentials=None, method="GET", payload=None):
    headers = {"Content-Type": "application/json"}
    if credentials:
        headers["Authorization"] = credentials
    request = urllib.request.Request(base + path, headers=headers, method=method,
                                     data=json.dumps(payload).encode() if payload is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()

def git(env, *args, credentials=None, cwd=None, check=True):
    settings = dict(env)
    if credentials:
        settings.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                        GIT_CONFIG_VALUE_0="Authorization: " + credentials)
    return run("git", *args, env=settings, cwd=cwd, check=check)

def ssh_url(root):
    port = int((root/"app.log").read_text().split("SSH listening on 127.0.0.1:")[1].split()[0])
    return f"ssh://git@127.0.0.1:{port}/alice/demo.git"

def ssh_context(root, env, key):
    args = ["ssh","-F","/dev/null","-i",str(key),"-o","IdentitiesOnly=yes","-o","BatchMode=yes",
            "-o","HostKeyAlias=forge-test","-o","StrictHostKeyChecking=yes","-o","GlobalKnownHostsFile=/dev/null",
            "-o","UserKnownHostsFile="+str(root/"known-hosts"),"-o","ConnectTimeout=5"]
    return env | {"GIT_SSH_COMMAND":shlex.join(args),"GIT_SSH_VARIANT":"ssh"}

def register_key(root, env, base, user, auth_value):
    path = root/("client-key-"+user)
    run("ssh-keygen","-q","-t","ed25519","-N","","-f",path,env=env)
    payload = {"title":user,"public_key":path.with_suffix(".pub").read_text()}
    status, data = api(base,"/api/ssh-keys",auth_value,"POST",payload)
    assert status == 201, (status,data)
    key = json.loads(data)
    assert key["fingerprint"].startswith("SHA256:")
    assert api(base,"/api/ssh-keys",auth_value,"POST",payload)[0] == 409
    return path, key

def verify_merge_commit(root,env,base,url,owner,work,first):
    fixture=root/"merge-branches"
    git(env,"clone",str(work),str(fixture))
    def branch(branch_name, files):
        git(env,"switch","-c",branch_name,first,cwd=fixture)
        for name,content in files.items():
            (fixture/name).write_text(content)
        git(env,"add",".",cwd=fixture)
        git(env,"commit","-m",branch_name,cwd=fixture)
    odd_path = "имя с пробелом\nстрока.txt"
    branch("integrate-left",{"left.txt":"left\n","README.md":"edited on target\n",odd_path:"ours\n"})
    branch("integrate-right",{"right.txt":"right\n"})
    branch("integrate-conflict",{"README.md":"edited on source\n",odd_path:"theirs\n"})
    git(env,"push","--atomic",url,"integrate-left","integrate-right","integrate-conflict",cwd=fixture,credentials=owner)
    path="/api/projects/alice/demo/reviews"
    def create(source):
        status,data=api(base,path,owner,"POST",{"title":"Integration","source_branch":source,"target_branch":"integrate-left"})
        assert status==201
        review = json.loads(data)
        detail_url = path + "/" + review["id"]
        revisions = json.loads(api(base, detail_url, owner)[1])["revisions"]
        return detail_url, revisions, review["iid"]
    clean,tips,_=create("integrate-right")
    assert api(base,clean+"/merge",owner,"POST",tips)[0]==409
    assert json.loads(api(base,clean+"/mergeability",owner)[1]) == {"status":"merge_commit","revisions":tips,"conflicts":[]}
    request=tips|{"strategy":"merge_commit"}
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        def merge(_):
            return api(base,clean+"/merge",owner,"POST",request)[0]
        assert list(pool.map(merge,range(2)))==[204,204]
    summary=json.loads(api(base,clean,owner)[1])
    result=summary["merge_sha"]
    assert summary["state"]=="merged" and summary["strategy"]=="merge_commit"
    git(env,"fetch",url,"integrate-left",cwd=fixture,credentials=owner)
    assert git(env,"rev-list","--parents","-n","1",result,cwd=fixture).stdout.decode().split()==[result,tips["base"],tips["head"]]
    assert git(env,"show",result+":left.txt",cwd=fixture).stdout==b"left\n"
    assert git(env,"show",result+":right.txt",cwd=fixture).stdout==b"right\n"
    assert api(base,clean+"/merge",owner,"POST",tips)[0]==409
    assert json.loads(api(base,clean+"/mergeability",owner)[1])["status"] == "merged"
    conflict,revs,iid=create("integrate-conflict")
    preview=json.loads(api(base,conflict+"/mergeability",owner)[1])
    assert preview["status"]=="conflicts" and preview["revisions"]==revs
    assert set(preview["conflicts"])=={"README.md",odd_path}
    status,message=api(base,conflict+"/merge",owner,"POST",revs|{"strategy":"merge_commit"})
    assert status==409 and b"conflict" in message.lower(), (status,message)
    v4_merge = f"/api/v4/projects/alice%2Fdemo/merge_requests/{iid}/merge"
    status, message = api(
        base, v4_merge, owner, "PUT", {"sha": revs["head"], "strategy": "merge_commit"},
    )
    assert status == 405 and json.loads(message) == {"message": "405 Method Not Allowed"}, (status, message)
    assert json.loads(api(base,conflict,owner)[1])["state"]=="open"
    assert git(env,"ls-remote",url,"refs/heads/integrate-left",credentials=owner).stdout.decode().split()[0]==result
    # All files share the same tree, but the orphan commit has no common ancestry.
    tree=git(env,"rev-parse",first+"^{tree}",cwd=fixture).stdout.decode().strip()
    orphan=git(env,"commit-tree",tree,"-m","Independent root",cwd=fixture).stdout.decode().strip()
    git(env,"push",url,orphan+":refs/heads/unrelated",first+":refs/heads/integrated",cwd=fixture,credentials=owner)
    for source,reason in [("unrelated","unrelated"),("integrated","already_integrated")]:
        endpoint,tips,_=create(source)
        preview=json.loads(api(base,endpoint+"/mergeability",owner)[1])
        assert preview=={"status":reason,"revisions":tips,"conflicts":[]}, preview
        assert api(base,endpoint+"/merge",owner,"POST",tips|{"strategy":"merge_commit"})[0]==409
    git(env,"push",url,"--delete","integrated",cwd=fixture,credentials=owner)
    # The push worker closes the review after Git has acknowledged the deletion.
    deadline = time.monotonic() + 10
    while (state := json.loads(api(base,endpoint,owner)[1])["state"]) == "open" and time.monotonic() < deadline:
        time.sleep(.05)
    assert state == "closed", state
    assert json.loads(api(base,endpoint+"/mergeability",owner)[1])=={"status":"closed","revisions":None,"conflicts":[]}
    return clean,result

def protect_ref(page, kind, pattern, role):
    """Exercise CE's repository settings forms and return the persisted table row."""
    from playwright.sync_api import expect

    branch = kind == "branch"
    area = page.get_by_test_id("protected-branches-settings-content" if branch else "protected-tag-settings-content")
    area.get_by_role("button", name="Expand").click()
    area.get_by_test_id("add-protected-branch-button" if branch else "crud-action-toggle").click()
    form = area.get_by_test_id("crud-form")
    form.get_by_test_id("protected-branch-dropdown" if branch else "tags-dropdown").click()
    form.get_by_role("searchbox").fill(pattern)
    if "*" in pattern:
        form.get_by_role("button", name="Create wildcard " + pattern, exact=True).click()
    else:
        form.get_by_role("link", name=pattern, exact=True).click()
    submit = form.get_by_test_id("protect-button" if branch else "protect-tag-button")
    expect(submit).to_be_disabled()
    for key, choice in ([("push", role), ("merge", "Maintainers")] if branch else [("create", role)]):
        dropdown = form.get_by_test_id(f"allowed-to-{key}-dropdown")
        toggle = dropdown.get_by_role("button").first
        toggle.click()
        dropdown.get_by_role("menuitem", name=choice, exact=True).click()
        if dropdown.get_by_role("menu").is_visible():
            toggle.click()
    submit.click()
    row = area.get_by_role("row").filter(has=page.get_by_text(pattern, exact=True))
    expect(row.get_by_role("link", name="Unprotect " + kind)).to_be_visible(timeout=15000)
    return row


def unprotect_ref(page, kind, row):
    action = "Unprotect " + kind
    row.get_by_role("link", name=action).click()
    page.get_by_role("dialog").get_by_role("button", name=action, exact=True).click()
    row.wait_for(state="detached")


def browser_flow(base, owner, public_key, env):
    from playwright.sync_api import sync_playwright, expect
    import work_item_session
    login = base64.b64decode(owner.split(" ",1)[1]).decode().split(":",1)[0]
    password = work_item_session.password(env, login)
    with sync_playwright() as driver:
        options = {"executable_path": os.environ["CHROMIUM"]} if "CHROMIUM" in os.environ else {}
        browser = driver.chromium.launch(**options)
        try:
            page = browser.new_page(locale="ru-RU", viewport={"width":1440,"height":960})
            work_item_session.sign_in(page, base, login, password)
            page.goto(base + "/-/user_settings/ssh_keys")
            page.get_by_role("heading",name="SSH keys",exact=True).wait_for()
            page.get_by_role("button",name="Add new key").click()
            page.get_by_test_id("key-public-key-field").fill(public_key)
            page.get_by_test_id("key-title-field").fill("Browser key")
            page.get_by_test_id("add-key-button").click()
            expect(page.get_by_test_id("page-heading")).to_have_text("SSH Key: Browser key")
            page.get_by_test_id("delete-ssh-key-button").click()
            page.get_by_role("dialog").get_by_role("button",name="Delete",exact=True).click()
            expect(page).to_have_url(base+"/-/user_settings/ssh_keys")
            expect(page.get_by_role("link",name="Browser key",exact=True)).to_have_count(0)
            page.get_by_role("link", name="Homepage", exact=True).click()
            page.get_by_test_id("super-sidebar").get_by_role("link", name="Projects", exact=True).click()
            page.get_by_test_id("projects-dashboard-tab-title").filter(has_text="Member").click()
            page.get_by_role("main").locator('a[href="/alice/demo"]').first.click()
            page.get_by_test_id("file-tree-table").get_by_role("link",name="docs",exact=True).click()
            page.get_by_test_id("file-tree-table").get_by_role("link",name="тест #1.txt",exact=True).click()
            page.get_by_text("test & <file>", exact=True).wait_for()
            expect(page.locator("#blob-content pre code")).to_have_text("test & <file>\n")
            page.route("**/alice/demo/-/refs",lambda route:route.abort(),times=1)
            page.goto(base + "/alice/demo?view=compare&from=main&to=main")
            expect(page).to_have_url(base + "/alice/demo/-/compare?from=main&to=main")
            page.get_by_text("There was an error while loading the branch/tag list.",exact=False).wait_for()
            page.get_by_test_id("compare-button").click()
            page.get_by_text("There isn't anything to compare",exact=True).wait_for()
            source=page.get_by_test_id("sourceRevisionCard")
            source.get_by_role("button",name="main",exact=True).click()
            page.get_by_role("option",name="topic",exact=True).click()
            page.get_by_text("Include changes to target after source was created",exact=True).click()
            page.get_by_test_id("compare-button").click()
            expect(page.locator("body")).to_have_attribute("data-page","projects:compare:show")
            page.get_by_test_id("rd-diff-file").first.wait_for()
            page.goto(base + "/alice/demo")
            page.get_by_test_id("ref-dropdown-container").get_by_test_id("base-dropdown-toggle").click()
            page.get_by_role("group", name=re.compile("^Tags")).get_by_role("option", name="v1", exact=True).click()
            page.get_by_test_id("file-tree-table").get_by_role("link",name="README.md",exact=True).click()
            page.get_by_test_id("simple-blob-viewer-button").click()
            expect(page.locator("main")).to_contain_text("hello from Rust")
            def project_menu(section, path):
                sidebar = page.get_by_test_id("super-sidebar")
                selector = f'[data-qa-section-name="{section}"]'
                button = sidebar.locator('[data-testid="menu-section-button"]' + selector)
                if button.get_attribute("aria-expanded") != "true":
                    button.click()
                sidebar.locator('[data-testid="menu-section"]' + selector + f' a[href="/alice/demo{path}"]').click()

            project_menu("Settings", "/-/settings/repository")
            tag_rule = protect_ref(page, "tag", "web-tags/*", "Developers + Maintainers")
            tag_rule.get_by_role("button", name="Developers + Maintainers").wait_for()
            unprotect_ref(page, "tag", tag_rule)
            rule = protect_ref(page, "branch", "web/*", "No one")
            unprotect_ref(page, "branch", rule)
            project_menu("Manage", "/-/project_members")
            page.get_by_role("button",name="Invite members",exact=True).click()
            dialog=page.get_by_role("dialog",name="Invite members")
            dialog.get_by_test_id("members-token-select-input").fill("other")
            dialog.get_by_role("option",name="other").first.click()
            dialog.get_by_role("combobox",name="Role Guest").click()
            dialog.get_by_role("option",name="Developer").click()
            dialog.get_by_test_id("invite-modal-submit").click()
            member=page.get_by_role("row").filter(has_text="@other")
            expect(member.get_by_role("button",name="Developer",exact=True)).to_be_visible(timeout=12000)
            member.get_by_role("button",name="More actions").click()
            page.get_by_text("Remove member",exact=True).filter(visible=True).click()
            with page.expect_navigation():
                page.get_by_test_id("remove-member-button").click()
            expect(member).to_have_count(0)
            project_menu("Plan", "/-/milestones")
            page.get_by_test_id("new-project-milestone-link").click()
            page.get_by_test_id("milestone-title-field").fill("Browser launch")
            page.get_by_test_id("due-date-field").fill("2027-01-24")
            page.get_by_test_id("due-date-field").press("Tab")
            page.get_by_test_id("create-milestone-button").click()
            expect(page.get_by_test_id("milestone-title-content")).to_have_text("Browser launch")
            expect(page.get_by_test_id("due-date-content")).to_contain_text("2027")
            project_menu("Plan", "/-/labels")
            page.get_by_role("link",name="New label",exact=True).click()
            page.get_by_test_id("label-title-field").fill("Browser triage")
            page.get_by_test_id("label-color-field").fill("#663399")
            page.get_by_test_id("label-create-button").click()
            badge=page.get_by_role("link",name="Browser triage",exact=True)
            badge.wait_for()
            assert badge.locator(".gl-label-text").evaluate("el => getComputedStyle(el).backgroundColor") == "rgb(102, 51, 153)"
            row=page.locator(".js-label-list-item").filter(has=badge)
            row.get_by_role("button",name="Label actions dropdown").click()
            page.get_by_role("link",name="Edit",exact=True).click()
            page.get_by_test_id("label-title-field").fill("Browser ready")
            page.get_by_role("button",name="Save changes",exact=True).click()
            page.get_by_role("link",name="Browser ready",exact=True).click()
            expect(page.locator("body")).to_have_attribute("data-page","projects:work_items:index")
            page.get_by_role("link",name="New item",exact=True).first.click()
            page.get_by_test_id("work-item-title-input").fill("Browser issue")
            page.get_by_test_id("markdown-editor-form-field").fill("Steps to reproduce")
            page.get_by_test_id("assign-self").click()
            for widget, value in [("labels","Browser ready"),("milestone","Browser launch")]:
                page.get_by_test_id("work-item-"+widget).get_by_test_id("edit-button").click()
                page.get_by_role("option").filter(has_text=value).first.click()
                page.keyboard.press("Escape")
            page.get_by_test_id("create-button").click()
            page.get_by_role("link",name="View details",exact=True).click()
            page.get_by_role("heading",name="Browser issue",exact=False).wait_for()
            expect(page.get_by_test_id("work-item-assignees")).to_contain_text("alice")
            expect(page.get_by_test_id("work-item-labels")).to_contain_text("Browser ready")
            page.get_by_test_id("work-item-edit-form-button").click()
            page.get_by_test_id("work-item-title-input").fill("Updated browser issue")
            page.get_by_role("button",name="Save changes").click()
            page.get_by_role("heading",name="Updated browser issue",exact=False).wait_for()
            comment = page.get_by_test_id("markdown-editor-form-field")
            switch = page.get_by_role("button", name="Switch to plain text editing")
            comment.or_(switch).first.wait_for()
            if not comment.is_visible():
                switch.click()
            comment.fill("Checked in browser")
            page.get_by_role("button",name="Comment",exact=True).click()
            page.get_by_text("Checked in browser",exact=True).wait_for()
            page.get_by_role("button",name="Close issue").click()
            page.get_by_role("button",name="Reopen issue").click()
            page.get_by_role("button",name="Close issue").wait_for()
            browser_issue=page.url
            iid=urllib.parse.urlsplit(browser_issue).path.split("/")[-1]
            assert iid.isdigit()
            project_menu("Code", "/-/merge_requests")
            page.get_by_test_id("new-merge-request-button").click()
            for side, branch in [("source","main"),("target","browser-target")]:
                page.locator(".js-"+side+"-branch").click()
                page.get_by_role("option",name=branch,exact=True).click()
            page.get_by_test_id("compare-branches-button").click()
            page.get_by_test_id("issuable-form-title-field").fill("Browser review")
            page.locator("label[for=mark_as_draft]").click()
            page.locator(".issue-milestone button").first.click()
            page.get_by_text("Browser launch",exact=True).click()
            page.get_by_test_id("issuable-label-dropdown").click()
            page.get_by_text("Browser ready",exact=True).click()
            page.get_by_test_id("issuable-form-title-field").click()
            page.get_by_test_id("assign-to-me-link").click()
            description=page.locator('form.merge-request-form textarea:visible,form.merge-request-form [contenteditable="true"]:visible').first
            description.fill("Addresses #"+iid)
            page.get_by_test_id("issuable-create-button").click()
            page.get_by_role("heading",name="Draft: Browser review",exact=False).wait_for()
            review_url=page.url
            review_iid=urllib.parse.urlsplit(review_url).path.rsplit("/",1)[1]
            assert review_iid.isdigit()
            for query, target in [
                ("view=reviews&state=opened", base+"/alice/demo/-/merge_requests?state=opened"),
                ("review=new", base+"/alice/demo/-/merge_requests/new"),
                ("review="+review_iid, review_url),
            ]:
                redirect=page.request.get(base+"/alice/demo?"+query, max_redirects=0)
                assert redirect.status==307 and urllib.parse.urljoin(base,redirect.headers["location"])==target
            actions=page.get_by_test_id("merge-request-actions")
            expect(page.locator("main")).to_contain_text("Merge blocked")
            actions.get_by_test_id("dropdown-toggle").click()
            actions.get_by_role("button", name="Mark as ready", exact=True).click()
            expect(page.get_by_test_id("title-content")).to_have_text("Browser review")
            page.reload()
            actions.get_by_test_id("dropdown-toggle").click()
            actions.get_by_role("button", name="Mark as draft", exact=True).wait_for()
            page.keyboard.press("Escape")
            expect(page.get_by_test_id("assignee-block-container")).to_contain_text("alice")
            page.get_by_test_id("edit-title-button").click()
            description.fill("Updated in the browser. Addresses #"+iid)
            page.get_by_test_id("assignee-ids-dropdown-toggle").click()
            assignees = page.get_by_test_id("merge-request-assignee")
            assignees.get_by_text("@reader",exact=True).first.click()
            page.get_by_test_id("issuable-form-title-field").click()
            page.get_by_test_id("issuable-label-dropdown").click()
            page.get_by_text("triage-1",exact=True).click()
            page.get_by_test_id("issuable-form-title-field").click()
            page.get_by_role("button", name="Save changes", exact=True).click()
            expect(page.get_by_test_id("description-content")).to_contain_text("Updated in the browser.")
            expect(page.get_by_test_id("assignee-block-container")).to_contain_text("reader")
            listing=base+"/alice/demo/-/merge_requests?label_name[]=triage-1"
            page.goto(listing)
            page.get_by_role("link",name="Browser review",exact=False).first.wait_for()
            page.goto(listing+"&assignee_username[]=alice")
            expect(page.locator("main")).to_contain_text("No results found")
            page.goto(review_url)
            page.get_by_test_id("sidebar-milestones").get_by_role("link",name="Browser launch").click()
            page.locator("#tab-issues").get_by_role("link",name="Updated browser issue",exact=False).wait_for()
            page.locator('a[href="#tab-merge-requests"]').click()
            page.locator("#tab-merge-requests").get_by_role("link",name="Browser review",exact=False).wait_for()
            page.get_by_role("link",name="Close milestone",exact=True).click()
            page.get_by_role("link",name="Reopen milestone",exact=True).click()
            page.get_by_role("link",name="Close milestone",exact=True).wait_for()
            page.goto(review_url)

            for change, state in [("Close merge request", "Closed"), ("Reopen merge request", "Open")]:
                actions.get_by_test_id("dropdown-toggle").click()
                page.get_by_text(change,exact=True).click()
                page.locator("main").get_by_text(state,exact=True).first.wait_for()
            comment = page.get_by_test_id("comment-form").locator('[contenteditable="true"]')
            comment.fill("Approved in browser")
            page.get_by_role("button",name="Comment",exact=True).click()
            page.get_by_text("Approved in browser",exact=True).wait_for()
            expect(page.locator("main")).to_contain_text("Ready to merge!")
            with page.expect_response(lambda reply: reply.request.method=="POST" and reply.url.endswith("/merge")) as merged:
                page.get_by_role("button",name="Merge",exact=True).click()
            assert merged.value.ok, (merged.value.status, merged.value.text())
            page.locator("main").get_by_text("Merged",exact=True).first.wait_for()
            page.goto(browser_issue)
            page.locator("main a").filter(has_text="Browser review").first.click()
            page.locator("main").get_by_text("Merged",exact=True).first.wait_for()
            page.goto(base+"/dashboard/projects")
            page.get_by_test_id("new-project-button").click()
            page.get_by_test_id("panel-link").filter(has_text="Create blank project").click()
            page.get_by_test_id("project-name").fill("from-browser")
            page.get_by_test_id("select-namespace-dropdown").click()
            page.get_by_role("option").filter(has_text="alice").click()
            page.locator("label[for=project_initialize_with_readme]").click()
            page.get_by_test_id("project-create-button").click()
            page.get_by_role("heading",name="from-browser").wait_for()
            page.get_by_text("The repository for this project is empty").wait_for()
            page.set_viewport_size({"width":390, "height":844})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            browser.close()

def exercise(root, env, browser, client=False):
    reader, owner, stranger = [auth(name,run(BINARY, "create-user", name, env=env).stdout.decode().strip())
                               for name in ["reader","alice","other"]]
    with application(root, env) as base:
        project = "/api/projects/alice/demo"
        member = project + "/members/reader"
        url = base + "/alice/demo.git"
        assert api(base, "/api/projects")[0] == 401
        def create(_):
            return api(base, "/api/projects", owner, "POST", {"name":"demo"})[0]
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            assert sorted(pool.map(create, range(4))) == [200,200,200,201]
        (primary_bare,) = (root / "repos").glob("*.git")
        (root / "repos").rename(root / "disabled")
        try:
            assert api(base, "/api/projects", owner, "POST", {"name":"recovery"})[0] == 500
            assert all(p["name"] != "recovery" for p in json.loads(api(base,"/api/projects",owner)[1]))
        finally:
            (root / "disabled").rename(root / "repos")
        assert api(base, "/api/projects", owner, "POST", {"name":"recovery"})[0] == 200
        assert git(env,"ls-remote",base+"/alice/recovery.git",credentials=owner).returncode == 0
        assert api(base, member, owner, "PUT", {"role":"reader"})[0] == 204
        assert json.loads(api(base, "/api/projects", reader)[1]) == [{"owner":"alice","name":"demo"}]
        assert json.loads(api(base, "/api/projects", stranger)[1]) == []
        assert api(base, "/alice/demo.git/info/refs?service=git-upload-pack", stranger)[0] == 404
        assert api(base, "/alice/demo.git/info/refs?service=git-receive-pack", reader)[0] == 403
        assert api(base, "/alice/demo.git/git-receive-pack", reader, "POST")[0] == 403
        assert api(base, member, reader, "PUT", {"role":"writer"})[0] == 403
        assert api(base, "/alice/demo.git/info/refs?service=git-upload-pack", owner, "HEAD")[0] == 403
        work = root / "source"
        git(env, "clone", url, str(work), credentials=owner)
        (work / "README.md").write_text("hello from Rust\n")
        (work / "docs").mkdir()
        (work / "docs" / "тест #1.txt").write_text("test & <file>\n")
        (work / "sample.bin").write_bytes(secrets.token_bytes(2 * 1024 * 1024))
        git(env,"add",".",cwd=work)
        git(env,"commit","-m","First commit",cwd=work)
        git(env,"tag","-a","v1","-m","Release",cwd=work)
        git(env,"branch","topic",cwd=work)
        # Small postBuffer forces libcurl's chunked upload path.
        git(env,"-c","http.postBuffer=4096","push","--atomic","origin","main","topic","v1",cwd=work,credentials=owner)
        expected = git(env,"rev-parse","HEAD",cwd=work).stdout
        project_number=v4.check(base,owner,reader,stranger,work,env,git,client)
        imported_id,imported_tip=import_repo.check(root,env,BINARY,base,owner,stranger,git,run,api)
        saved_issue,saved_note=issues.check(base,owner,reader,stranger,api,client)
        metadata_path, label_id = issue_metadata.check(base, owner, reader, stranger, api, client)
        for version in (0,1,2):
            trace = root / f"packet-{version}"
            clone = root / f"clone-{version}"
            result = git(env | {"GIT_TRACE_PACKET":str(trace)}, "-c",f"protocol.version={version}",
                         "clone","--depth=1",url.removesuffix(".git"),str(clone),credentials=reader)
            assert result.returncode == 0 and git(env,"rev-parse","HEAD",cwd=clone).stdout == expected
            assert git(env,"rev-parse","--is-shallow-repository",cwd=clone).stdout.strip() == b"true"
            if version in (1,2):
                assert f"version {version}" in trace.read_text()
        assert git(env,"push","origin","HEAD:refs/heads/no-write",cwd=work,credentials=reader,check=False).returncode != 0
        assert api(base, member, owner, "PUT", {"role":"writer"})[0] == 204
        git(env,"push","origin","HEAD:refs/heads/reader-work",cwd=work,credentials=reader)
        (work / "README.md").write_text("second revision\n")
        git(env,"add",".",cwd=work)
        git(env,"commit","-m","Second commit",cwd=work)
        git(env,"push","origin","main",cwd=work,credentials=owner)
        git(env,"fetch","origin",cwd=root/"clone-2",credentials=reader)
        assert git(env,"rev-parse","origin/main",cwd=root/"clone-2").stdout == git(env,"rev-parse","HEAD",cwd=work).stdout
        rest = project + "/repository"
        assert api(base,rest+"/tree",stranger)[0] == 404
        refs = json.loads(api(base,rest+"/refs",reader)[1])
        assert "refs/tags/v1" in refs and "refs/heads/topic" in refs
        root_tree = json.loads(api(base,rest+"/tree",reader)[1])
        assert root_tree["entries"][0]["name"] == "docs"
        assert root_tree["commit"] == git(env,"rev-parse","HEAD",cwd=work).stdout.decode().strip()
        query = urllib.parse.urlencode({"ref":"refs/tags/v1", "path":"docs/тест #1.txt"})
        assert json.loads(api(base,rest+"/file?"+query,reader)[1])["text"] == "test & <file>\n"
        assert json.loads(api(base,rest+"/file?path=sample.bin",reader)[1])["text"] is None
        assert api(base,rest+"/tree?path=missing",reader)[0] == 404
        assert api(base,rest+"/tree?ref=refs/heads/absent",reader)[0] == 404
        history = json.loads(api(base,rest+"/commits",reader)[1])
        assert [c["title"] for c in history] == ["Second commit","First commit"]
        # Diverging simultaneous updates to one branch must produce one winner.
        first = expected.decode().strip()
        tree = git(env,"rev-parse",first+"^{tree}",cwd=work).stdout.decode().strip()
        candidates = [git(env,"commit-tree",tree,"-p",first,"-m",label,cwd=work).stdout.decode().strip()
                      for label in ("left","right")]
        git(env,"push","origin",first+":refs/heads/race",cwd=work,credentials=owner)
        def race(commit):
            return git(env,"push","origin",commit+":refs/heads/race",cwd=work,credentials=owner,check=False).returncode
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(race,candidates))
        assert results.count(0) == 1, results
        remote = git(env,"ls-remote",url,"refs/heads/race",credentials=reader).stdout.decode().split()[0]
        assert remote == candidates[results.index(0)]
        reviews_path = project+"/reviews"
        git(env,"push","origin",first+":refs/heads/review-base","HEAD:refs/heads/review-feature",cwd=work,credentials=owner)
        loser = next(commit for commit in candidates if commit != remote)
        git(env,"push","origin",loser+":refs/heads/diverged",cwd=work,credentials=owner)
        status,raw = api(base,reviews_path,owner,"POST",{"title":"Diverged","source_branch":"diverged","target_branch":"race"})
        assert status == 201
        divergent_created = json.loads(raw)
        divergent_url = reviews_path + "/" + divergent_created["id"]
        divergent_v4 = f"/api/v4/projects/{project_number}/merge_requests/{divergent_created['iid']}"
        divergent = json.loads(api(base,divergent_url,owner)[1])
        assert api(base,divergent_url+"/merge",owner,"POST",divergent["revisions"])[0] == 409
        assert git(env,"ls-remote",url,"refs/heads/race",credentials=owner).stdout.decode().split()[0] == remote
        policies = project+"/protected-branches"
        assert json.loads(api(base,policies,reader)[1]) == {"patterns":[],"can_manage":False}
        assert api(base,project+"/members",reader)[0] == 403
        assert api(base,policies,reader,"PUT",{"pattern":"main"})[0] == 403
        assert api(base,policies,stranger)[0] == 404
        assert api(base,policies,owner,"PUT",{"pattern":"bad name"})[0] == 400
        def protect(pattern):
            return api(base,policies,owner,"PUT",{"pattern":pattern})[0]
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            assert list(pool.map(protect,["review-base","release/*","review-base"])) == [204]*3
        assert json.loads(api(base,policies,owner)[1])["patterns"] == ["release/*","review-base"]
        for operation in [
            ["HEAD:refs/heads/review-base"],
            ["--delete","review-base"],
            ["--force", loser+":refs/heads/review-base"],
            ["HEAD:refs/heads/release/2026/stable","HEAD:refs/heads/free-ref"],
        ]:
            denied = git(env,"push","origin",*operation,cwd=work,credentials=owner,check=False)
            assert denied.returncode != 0 and b"protected branch" in denied.stderr
        assert git(env,"ls-remote",url,"refs/heads/free-ref",credentials=reader).stdout == b""
        assert git(env,"push","origin","--delete","main",cwd=work,credentials=owner,check=False).returncode != 0
        git(env,"push","origin","HEAD:refs/tags/release/test",cwd=work,credentials=reader)
        payload = {"title":"Review README","source_branch":"review-feature","target_branch":"review-base"}
        status, raw = api(base,reviews_path,reader,"POST",payload)
        assert status == 201
        review_created = json.loads(raw)
        review_url = reviews_path + "/" + review_created["id"]
        review_v4 = f"/api/v4/projects/{project_number}/merge_requests/{review_created['iid']}"
        assert api(base,review_url,stranger)[0] == 404
        assert api(base,review_url+"/mergeability",stranger)[0] == 404
        assert json.loads(api(base,review_url+"/mergeability",reader)[1])["status"] == "fast_forward"
        review = json.loads(api(base,review_url,reader)[1])
        assert review["state"] == "open" and "second revision" in review["patch"]
        assert api(base,review_url+"/comments",reader,"POST",{"body":"Looks good"})[0] == 201
        assert json.loads(api(base, review_v4, reader)[1])["closed_at"] is None
        started = time.time()
        assert api(base,review_url,reader,"PUT",{"state_event":"close"})[0] == 204
        close_time = json.loads(api(base, review_v4, reader)[1])["closed_at"]
        assert started <= datetime.fromisoformat(close_time).timestamp() <= time.time()
        assert api(base,review_url,reader,"PUT",{"state_event":"close"})[0] == 204
        assert json.loads(api(base, review_v4, reader)[1])["closed_at"] == close_time
        assert json.loads(api(base,review_url,owner)[1])["state"] == "closed"
        assert json.loads(api(base,review_url+"/mergeability",reader)[1])["status"] == "closed"
        assert api(base,review_url+"/merge",owner,"POST",review["revisions"])[0] == 409
        # Older installations used an empty tree as the closed marker.
        empty_tree = root / "legacy-close-tree"
        empty_tree.write_bytes(b"")
        marker = git(env, "--git-dir", primary_bare, "hash-object", "-t", "tree", "-w", empty_tree)
        closed_ref = f"refs/forge/closed/{review_created['id']}"
        git(env, "--git-dir", primary_bare, "update-ref", closed_ref, marker.stdout.decode().strip())
        legacy_close = json.loads(api(base, review_v4, reader)[1])
        assert legacy_close["state"] == "closed" and legacy_close["closed_at"] is None
        assert api(base,review_url,reader,"PUT",{"state_event":"reopen"})[0] == 204
        assert json.loads(api(base, review_v4, reader)[1])["closed_at"] is None
        status, closed = api(base, divergent_v4, owner, "PUT", {"state_event": "close"})
        assert status == 200 and json.loads(closed)["state"] == "closed"
        divergent_closed_at = json.loads(closed)["closed_at"]
        assert divergent_closed_at
        git(env,"push","origin","--delete","diverged",cwd=work,credentials=owner)
        assert api(base,divergent_url,owner,"PUT",{"state_event":"reopen"})[0] == 409
        previous = review["revisions"]
        reviewed_tip = git(env,"commit-tree",tree,"-p",previous["head"],"-m","Review update",cwd=work).stdout.decode().strip()
        git(env,"push","origin",reviewed_tip+":refs/heads/review-feature",cwd=work,credentials=owner)
        assert api(base,review_url+"/merge",owner,"POST",previous)[0] == 409
        review = json.loads(api(base,review_url,owner)[1])
        assert review["comments"] == [{"author":"reader","body":"Looks good"}]
        for body in ["one","two"]:
            assert api(base,review_url+"/comments",owner,"POST",{"body":body})[0] == 201
        page = json.loads(api(base,review_url+"/comments?limit=2",reader)[1])
        assert [item["body"] for item in page["items"]] == ["one","two"]
        earlier = json.loads(api(base,review_url+"/comments?limit=2&before="+str(page["next_before"]),reader)[1])
        assert [item["body"] for item in earlier["items"]] == ["Looks good"] and earlier["next_before"] is None
        assert api(base,review_url+"/comments?limit=0",owner)[0] == 400
        revisions = review["revisions"]
        assert api(base,review_url+"/merge",reader,"POST",revisions)[0] == 403
        def merge(_):
            return api(base,review_url+"/merge",owner,"POST",revisions)[0]
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            assert list(pool.map(merge,range(2))) == [204,204]
        git(env,"push","origin","--delete","review-feature",cwd=work,credentials=owner)
        review = json.loads(api(base,review_url,owner)[1])
        assert review["state"] == "merged" and review["revisions"]["head"] == reviewed_tip
        assert git(env,"ls-remote",url,"refs/heads/review-base",credentials=owner).stdout.decode().split()[0] == reviewed_tip
        assert b"refs/forge/" not in git(env,"ls-remote",url,credentials=owner).stdout
        assert api(base,review_url,owner,"PUT",{"state_event":"close"})[0] == 409
        assert json.loads(api(base, review_v4, reader)[1])["closed_at"] is None
        page1 = json.loads(api(base,reviews_path+"?limit=1",reader)[1])
        page2 = json.loads(api(base,reviews_path+"?limit=1&before="+page1["next_before"],reader)[1])
        assert [page1["items"][0]["state"],page2["items"][0]["state"]] == ["merged","closed"]
        assert page2["next_before"] is None
        git(env,"push","origin",first+":refs/heads/state-race",cwd=work,credentials=owner)
        status,data = api(base,reviews_path,owner,"POST",{"title":"Close or merge","source_branch":"main","target_branch":"state-race"})
        assert status==201
        racing = reviews_path+"/"+json.loads(data)["id"]
        tips = json.loads(api(base,racing,owner)[1])["revisions"]
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            close = pool.submit(api,base,racing,owner,"PUT",{"state_event":"close"})
            integrate = pool.submit(api,base,racing+"/merge",owner,"POST",tips)
            results = [close.result()[0],integrate.result()[0]]
        assert sorted(results)==[204,409], results
        state = json.loads(api(base,racing,owner)[1])["state"]
        tip = git(env,"ls-remote",url,"refs/heads/state-race",credentials=owner).stdout.decode().split()[0]
        assert (state,tip)==(("closed",tips["base"]) if results[0]==204 else ("merged",tips["head"]))
        integrated,merge_result=verify_merge_commit(root,env,base,url,owner,work,first)
        numbered_review=issues.check_merge_requests(base,owner,reader,stranger,work,env,first,api,git,client)
        changes_path, changes_view = review_api.exercise(base, owner, reader, stranger, root, env, api, git, client)
        milestone_data = milestones.exercise(base, owner, reader, stranger, api, client)
        mr_metadata = review_metadata.exercise(base,owner,reader,stranger,api,client)
        saved_tag_rule="/api/v4/projects/alice%2Fdemo/protected_tags"
        assert api(base,saved_tag_rule,owner,"POST",{"name":"backup-tags/*","create_access_level":0})[0]==201
        public_host = run("ssh-keygen","-y","-f",root/"repos"/".forge-ssh-host-key",env=env).stdout
        (root/"known-hosts").write_bytes(b"forge-test "+public_host)
        ssh_key, owner_key = register_key(root,env,base,"alice",owner)
        rkey, reader_key = register_key(root,env,base,"reader",reader)
        ssh_env = ssh_context(root,env,ssh_key)
        other_ssh = ssh_context(root,env,rkey)
        ssh_remote = ssh_url(root)
        ssh_copy = root/"ssh-copy"
        packet = root/"ssh-packet"
        git(ssh_env | {"GIT_TRACE_PACKET":str(packet)},"-c","protocol.version=2","clone",ssh_remote,str(ssh_copy))
        assert "version 2" in packet.read_text()
        assert git(ssh_env,"rev-parse","HEAD",cwd=ssh_copy).stdout == git(env,"rev-parse","HEAD",cwd=work).stdout
        (ssh_copy/"ssh.bin").write_bytes(secrets.token_bytes(1024*1024))
        git(env,"add","ssh.bin",cwd=ssh_copy)
        git(env,"commit","-m","Pushed over SSH",cwd=ssh_copy)
        git(other_ssh,"push",ssh_remote,"HEAD:refs/heads/from-ssh",cwd=ssh_copy)
        git(env,"fetch","origin","from-ssh",cwd=work,credentials=reader)
        assert git(env,"rev-parse","FETCH_HEAD",cwd=work).stdout == git(env,"rev-parse","HEAD",cwd=ssh_copy).stdout
        assert git(ssh_env,"ls-remote",ssh_remote).stdout == git(env,"ls-remote",url,credentials=owner).stdout
        result = git(ssh_env,"push",ssh_remote,"HEAD:refs/heads/release/ssh",cwd=ssh_copy,check=False)
        assert result.returncode != 0 and b"protected branch" in result.stderr
        control = str(root/"ssh-control")
        ssh_port = urllib.parse.urlsplit(ssh_remote).port
        command = shlex.split(other_ssh["GIT_SSH_COMMAND"])
        master = command + ["-M","-N","-S",control,"-p",str(ssh_port),"git@127.0.0.1"]
        with process(master,env,root/"ssh-master.log") as proc:
            wait_for(lambda: Path(control).exists(),proc,root/"ssh-master.log")
            reused = other_ssh | {"GIT_SSH_COMMAND":shlex.join(command+["-S",control])}
            assert api(base,member,owner,"PUT",{"role":"reader"})[0] == 204
            assert git(reused,"push",ssh_remote,"HEAD:refs/heads/no-ssh-write",cwd=ssh_copy,check=False).returncode != 0
            git(reused,"ls-remote",ssh_remote)
            assert api(base,"/api/ssh-keys/"+owner_key["id"],reader,"DELETE")[0] == 404
            assert api(base,"/api/ssh-keys/"+reader_key["id"],reader,"DELETE")[0] == 204
            assert git(other_ssh,"ls-remote",ssh_remote,check=False).returncode != 0
            assert git(reused,"ls-remote",ssh_remote,check=False).returncode != 0
        if browser:
            # Other fixtures may already have an open MR between main and topic.
            git(env,"push",url,"topic:refs/heads/browser-target",cwd=work,credentials=owner)
            browser_flow(base,owner,rkey.with_suffix(".pub").read_text(),env)
        before_restart = git(env,"ls-remote",url,credentials=owner).stdout
        assert b"refs/tags/v1^{}" in before_restart and b"refs/heads/topic" in before_restart
        assert api(base, member, owner, "DELETE")[0] == 204
        assert api(base, "/alice/demo.git/info/refs?service=git-upload-pack", reader)[0] == 404
        replacement = auth("alice",run(BINARY,"rotate-token","alice",env=env).stdout.decode().strip())
        assert api(base, "/api/projects",owner)[0] == 401
        assert v4.request(base+"/api/v4/projects",owner)[0]==401
    with application(root, env) as base:
        assert git(env,"ls-remote",base+"/alice/demo.git",credentials=replacement).stdout == before_restart
        assert api(base, member, replacement, "PUT", {"role":"reader"})[0] == 204
        assert run(BINARY,"backup","--repos",root/"repos","--destination",root/"during-serve",env=env,check=False).returncode != 0
        assert not (root/"during-serve").exists()
    snapshot = root / "backup"
    assert run(BINARY,"backup","--repos",root/"repos","--destination",root/"repos"/"inside",env=env,check=False).returncode != 0
    # A receive-pack child can outlive a stopped server. Hold its lock and finish a ref write.
    bare = min((root/"repos").glob("*.git"))
    fd = os.open(bare,os.O_RDONLY)
    try:
        fcntl.flock(fd,fcntl.LOCK_SH)
        log = root/"backup.log"
        with process([BINARY,"backup","--repos",root/"repos","--destination",snapshot],env,log) as copying:
            wait_for(lambda: (snapshot/"repositories").is_dir(),copying,log)
            try:
                copying.wait(timeout=.25)
                raise AssertionError("Backup completed before an active repository writer")
            except subprocess.TimeoutExpired:
                pass
            assert not (snapshot/"repositories"/bare.name).exists()
            late_ref = "refs/forge/backup-checkpoint"
            late_oid = git(env,"--git-dir",str(bare),"hash-object","-w",str(work/"README.md")).stdout.decode().strip()
            git(env,"--git-dir",str(bare),"update-ref",late_ref,late_oid)
            fcntl.flock(fd,fcntl.LOCK_UN)
            assert copying.wait(timeout=30)==0, log.read_text()
    finally:
        os.close(fd)
    assert git(env,"--git-dir",str(snapshot/"repositories"/bare.name),"rev-parse",late_ref).stdout.decode().strip()==late_oid
    assert (snapshot / "manifest.json").is_file()
    assert run(BINARY,"restore","--source",snapshot,"--repos",root/"should-not-exist",env=env,check=False).returncode != 0
    destination = root / "fresh"
    destination.mkdir()
    with cluster(destination, env) as fresh_db:
        fresh = env | {"DATABASE_URL":fresh_db}
        dump = snapshot/"database.dump"
        original = dump.read_bytes()
        dump.write_bytes(original[:-1])
        assert run(BINARY,"restore","--source",snapshot,"--repos",destination/"corrupt",env=fresh,check=False).returncode != 0
        assert not (destination/"corrupt").exists()
        dump.write_bytes(original)
        run(BINARY,"restore","--source",snapshot,"--repos",destination/"repos",env=fresh)
        with application(destination, fresh) as restored:
            url = restored+"/alice/demo.git"
            assert git(fresh,"ls-remote",url,credentials=reader).stdout == before_restart
            assert json.loads(v4.request(restored+"/api/v4/projects/"+str(project_number),reader)[2])["path_with_namespace"]=="alice/demo"
            assert json.loads(v4.request(restored+"/api/v4/projects/"+str(project_number)+"/repository/branches/review-base",replacement)[2])["protected"]
            restored_tag=json.loads(api(restored,saved_tag_rule+"/backup-tags%2F%2A",replacement)[1])
            assert restored_tag["create_access_levels"][0]["access_level"]==0
            assert api(restored,"/api/v4/projects/alice%2Fdemo/repository/tags",replacement,"POST",{"tag_name":"backup-tags/probe","ref":"main"})[0]==400
            assert api(restored, "/alice/demo.git/info/refs?service=git-receive-pack",reader)[0] == 403
            assert api(restored, "/api/projects",owner)[0] == 401
            assert git(fresh,"ls-remote",url,credentials=replacement).stdout == before_restart
            assert git(fresh,"ls-remote",restored+"/alice/recovery.git",credentials=replacement).stdout == b""
            milestones.restored(restored, milestone_data, reader, api)
            review_metadata.restored(restored,mr_metadata,reader,api)
            issue_metadata.restored(restored, metadata_path, label_id, reader, api)
            assert json.loads(api(restored,saved_issue,reader)[1])["title"]=="Support request"
            assert json.loads(api(restored,saved_note,reader)[1])["body"]=="Updated note"
            assert json.loads(api(restored,saved_issue+"/related_merge_requests",reader)[1])[0]["iid"]==numbered_review
            assert review_api.saved_view(restored, changes_path, reader) == changes_view
            imported=json.loads(v4.request(restored+"/api/v4/projects/"+str(imported_id),replacement)[2])
            assert imported["default_branch"]=="trunk" and imported["path"]=="archived"
            assert git(fresh,"ls-remote",restored+"/alice/archived.git","refs/heads/trunk",credentials=replacement).stdout.decode().split()[0]==imported_tip
            clone = destination/"clone"
            git(fresh,"clone",url,str(clone),credentials=reader)
            git(fresh,"fsck","--full",cwd=clone)
            assert git(ssh_env,"ls-remote",ssh_url(destination)).stdout == before_restart
            assert json.loads(api(restored,review_url,reader)[1])["state"] == "merged"
            assert json.loads(api(restored,divergent_url,reader)[1])["state"] == "closed"
            assert json.loads(api(restored, divergent_v4, reader)[1])["closed_at"] == divergent_closed_at
            assert json.loads(api(restored,integrated,reader)[1])["merge_sha"] == merge_result
            assert json.loads(api(restored,policies,reader)[1])["patterns"] == ["release/*","review-base"]
            result = git(fresh,"push",url,"HEAD:refs/heads/release/stable",cwd=clone,credentials=replacement,check=False)
            assert result.returncode != 0 and b"protected branch" in result.stderr
            assert api(restored,policies,replacement,"DELETE",{"pattern":"release/*"})[0] == 204
            git(fresh,"push",url,"HEAD:refs/heads/release/stable",cwd=clone,credentials=replacement)
    print("PASS: numbered merge requests, v4 accept/close/reopen, SHA checks, issue references both ways and restored links")
    print("PASS: project-local issue numbers, note permissions, search, update races and restored discussion")
    print("PASS: online bare import, refs and annotated tags, empty repo, concurrent and interrupted retries, updated target and backup")
    print("PASS: v4 projects by number and path, pagination links, private tokens, branches, tags and repository tree")
    if client: print("PASS: python-gitlab list, lookup, branch, tag and tree")
    print("PASS: two-parent merge, parallel retry, conflict filenames, unrelated histories and absent branches")
    print("PASS: close/reopen, missing branch, concurrent close/merge, review and comment pagination")
    print("PASS: OpenSSH Ed25519, pinned host identity, clone, push, protocol v2, permissions, revocation and restored SSH identity")
    print("PASS: protected branches, wildcard, multi-ref rejection, owner controls, backup and merge into protected target")
    print("PASS: merge request, diff, comment, stale review rejection, concurrent fast-forward and retry after source deletion")
    print("PASS: offline backup, corruption rejection, restore to fresh PostgreSQL + storage, refs, roles, tokens and git fsck")
    print("PASS: retry after storage failure, competing pushes, repository tree, previews and history")
    if browser:
        print("PASS: Chromium project creation, navigation, tag selection, source preview and mobile layout")
    print("PASS: concurrent creation, private projects, read/write roles, revocation, token rotation")
    print("PASS: clone/fetch/push, protocol v0/v1/v2, chunked push, shallow clones, branches and tags, restart")

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--gitlab-client",action="store_true",help="also test with the python-gitlab package")
    parser.add_argument("--browser", action="store_true", help="also test the web UI using Playwright/Chromium")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="forge-e2e-") as tmp:
        root = Path(tmp)
        env = os.environ | dict(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
                                GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                                GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
        with cluster(root, env) as url:
            exercise(root, env | {"DATABASE_URL":url}, args.browser,args.gitlab_client)

if __name__ == "__main__":
    main()
