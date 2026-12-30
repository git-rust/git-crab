"""Exercise CE repository links against pushed Git data, project ACLs and Chromium."""
import os
import re
import zipfile
from pathlib import Path
import tempfile
from urllib.parse import quote, urlsplit

import gitlab
import requests
from playwright.sync_api import sync_playwright, expect

import smoke


def assert_commit_downloads(url, env, clone, sha):
    def raw_git(*args):
        return smoke.git(env, *args, cwd=clone).stdout

    revision = url + "/-/commit/" + sha
    parents = raw_git("show", "-s", "--format=%P", sha).decode().split()
    diff = (["diff", parents[0], sha] if parents else ["diff-tree", "--root", "-r", "--no-commit-id", sha])
    expected = {
        "diff": raw_git(*diff, "--full-index", "--find-renames", "--patch", "--"),
        "patch": raw_git("format-patch", "--stdout", "--signature=GitLab",
                         *([parents[0] + ".." + sha] if parents else ["--root", "-1", sha]), "--"),
    }
    for fmt, content in expected.items():
        for path in (revision + "." + fmt, revision + "?format=" + fmt,
                     url + "/-/commit/" + sha[:7] + "." + fmt):
            response = requests.get(path, timeout=10, allow_redirects=False)
            assert response.status_code == 200, (path, response.status_code)
            assert response.headers["Content-Type"] == "text/plain; charset=utf-8"
            assert response.headers["Content-Disposition"] == "inline"
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert response.content == content, (fmt, sha, len(content), len(response.content))


def pipeline_template(page, project, base):
    desktop = page.viewport_size
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(project.web_url)
    buttons = page.get_by_test_id("project-buttons")
    setup = buttons.get_by_role("link", name="Set up CI/CD")
    expect(setup).to_have_attribute("href", f"/{project.path_with_namespace}/-/ci/editor")
    for action in ("Enable Auto DevOps", "Add Kubernetes cluster"):
        unavailable = buttons.get_by_role("button", name=action)
        expect(unavailable).to_be_disabled()
        assert unavailable.bounding_box()["height"] == setup.bounding_box()["height"]
    page.set_viewport_size(desktop)
    page.goto(project.web_url + "/-/pipelines")
    expect(page.get_by_role("heading", name="Get started with GitCrab CI/CD")).to_be_visible()
    names = page.get_by_test_id("template-name")
    expect(names).to_have_count(32)
    cpp = page.get_by_role("listitem").filter(has=page.get_by_text("C++", exact=True))
    expect(cpp.get_by_test_id("template-link")).to_have_attribute("href", re.compile(r"template=C%2B%2B$"))
    rust = page.get_by_role("listitem").filter(has=page.get_by_text("Rust", exact=True))
    logo = rust.get_by_test_id("template-logo")
    expect(logo).to_have_js_property("complete", True)
    assert logo.evaluate("img => img.naturalWidth") > 0
    rust.get_by_role("link", name="Use template").click()
    expect(page).to_have_url(project.web_url + "/-/ci/editor?template=Rust")
    expect(page.locator(".monaco-editor").first).to_contain_text("rust:latest")
    page.goto(project.web_url + "/-/pipelines")
    with page.context.expect_event(
        "request", predicate=lambda r: r.url.endswith("/api/graphql") and "getPipelineIid" in (r.post_data or "")
    ) as pipeline, page.expect_popup() as popup:
        page.get_by_role("link", name="Try test template").click()
    revision = pipeline.value.post_data_json["variables"]["sha"]
    assert revision == project.branches.get(project.default_branch).commit["id"]
    editor = popup.value
    expect(editor).to_have_url(project.web_url + "/-/ci/editor?template=Getting-Started")
    expect(editor.get_by_test_id("source-branch-field")).to_have_value(project.default_branch)
    template = requests.get(base + "/api/v4/templates/gitlab_ci_ymls/Getting-Started", timeout=5).json()["content"]
    monaco = editor.locator(".monaco-editor").first
    expect(monaco).to_contain_text(template.splitlines()[0][:24])
    with editor.expect_response(lambda r: r.url.endswith("/api/graphql") and "commitCIFile" in r.request.post_data) as saved:
        editor.get_by_test_id("commit-changes-button").click()
    assert saved.value.request.post_data_json["variables"]["lastCommitId"] == revision
    assert saved.value.ok and not saved.value.json().get("errors"), saved.value.json()
    assert project.files.raw(".gitlab-ci.yml", ref=project.default_branch).decode() == template
    editor.goto(project.web_url)
    editor.get_by_test_id("project-buttons").get_by_role("link", name="CI/CD configuration").click()
    expect(monaco).to_contain_text(template.splitlines()[0][:24])
    editor.close()


def topic_links(browser, project):
    for width, height in ((1440, 900), (390, 844)):
        with browser.new_context(locale="en-US", viewport={"width": width, "height": height}) as context:
            page = context.new_page()
            page.goto(project.web_url)
            topics = page.get_by_test_id("project_topic_list")
            expect(topics.locator("a:visible")).to_have_count(3)
            more = topics.get_by_role("button", name="Show 2 more")
            more.focus()
            more.press("Enter")
            expect(topics.locator("a:visible")).to_have_count(5)
            expect(more).not_to_be_visible()
            link = topics.get_by_role("link", name="language/rus...")
            expect(link).to_have_attribute("href", "/explore/projects/topics/language%252Frust%252Bweb")
            link.click()
            expect(page.get_by_role("heading", name="Projects with this topic")).to_be_visible()
            project_link = page.get_by_test_id("projects-list").locator('a.project[href="/owner/repository-browser"]')
            expect(project_link).to_have_attribute("href", "/owner/repository-browser")
            field = page.get_by_role("searchbox", name="Filter by name")
            field.fill("missing")
            field.press("Enter")
            expect(project_link).to_have_count(0)
            field.fill("browser")
            field.press("Enter")
            expect(project_link).to_have_count(1)
            readme = project.web_url + ("/-/blob/main/README.md" if width == 390 else "")
            page.goto(readme)
            table = page.locator("table[data-markdown-table-applied]")
            for _ in range(2):
                column = table.locator("th")
                expect(table.locator("tbody td")).to_have_text(["C", "A", "B"])
                for direction, order in (("ascending", ["A", "B", "C"]), ("descending", ["C", "B", "A"])):
                    column.get_by_role("button").click()
                    expect(column).to_have_attribute("aria-sort", direction)
                    expect(table.locator("tbody td")).to_have_text(order)
                page.reload()


def exercise(root):
    env = os.environ | {
        "GIT_AUTHOR_NAME": "File Owner", "GIT_AUTHOR_EMAIL": "owner@example.invalid",
        "GIT_COMMITTER_NAME": "File Owner", "GIT_COMMITTER_EMAIL": "owner@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    with smoke.cluster(root, env) as db:
        env["DATABASE_URL"] = db
        tokens = {u: smoke.run(smoke.BINARY, "create-user", u, env=env).stdout.decode().strip()
                  for u in ("owner", "visitor")}
        with smoke.application(root, env) as base, sync_playwright() as pw:
            gl = gitlab.Gitlab(base, private_token=tokens["owner"])
            project = gl.projects.create({
                "name": "repository-browser", "visibility": "public", "initialize_with_readme": True,
                "topics": ["alpha", "beta", "docs", "language/rust+web", "test"],
            })
            git_auth = smoke.auth("owner", tokens["owner"])
            clone = root / "checkout"
            smoke.git(env, "clone", project.http_url_to_repo, clone, credentials=git_auth)

            def git(*args):
                return smoke.git(env, *args, cwd=clone, credentials=git_auth).stdout.decode().strip()

            unusual = "unUsually/topic#1"
            name = "line #1 <note>.txt"
            (clone / "docs").mkdir()
            (clone / "docs" / name).write_text("old\n")
            (clone / "README.md").write_text(
                "# Read me\n\nAn **example**\n\n[Install](#install)\n\n"
                "| Name |\n| ---- |\n| C |\n| A |\n| B |\n\n"
                + "A paragraph.\n\n" * 60 + "## Install\n\nRun the installer.\n"
            )
            git("add", ".")
            smoke.git(env | {"GIT_COMMITTER_DATE": "2020-01-01T10:00:00Z"},
                      "commit", "-m", "Add README and docs", cwd=clone)
            old = git("rev-parse", "HEAD")
            git("tag", unusual)
            git("checkout", "-b", unusual)
            (clone / "docs" / name).write_text("<example> & value\nsecond line\n")
            git("commit", "-am", "Change unusual file")
            tip = git("rev-parse", "HEAD")
            git("push", "origin", "main", "refs/heads/" + unusual, "refs/tags/" + unusual)
            ref_api = f"{base}/api/v4/projects/{project.id}/repository"
            branches = requests.get(ref_api + "/branches", params={"sort": "updated_desc"}, timeout=5)
            branches.raise_for_status()
            assert [ref["name"] for ref in branches.json()] == [unusual, "main"]
            for kind in ("branches", "tags"):
                response = requests.get(ref_api + "/" + kind,
                                        params={"search": unusual.upper()}, timeout=5)
                response.raise_for_status()
                assert [ref["name"] for ref in response.json()] == [unusual]

            # Merge exports compare the first parent for .diff and send the
            # introduced non-merge commit(s) in .patch, including binary data.
            git("checkout", "-b", "binary-side", old)
            (clone / "binary.dat").write_bytes(b"before\x00after\xff\n")
            git("add", "binary.dat")
            git("commit", "-m", "Add binary fixture")
            side = git("rev-parse", "HEAD")
            git("checkout", "-b", "merge-check", tip)
            git("merge", "--no-ff", "-m", "Merge binary fixture", side)
            merged = git("rev-parse", "HEAD")
            git("push", "origin", "merge-check", "binary-side")
            initial = git("rev-list", "--max-parents=0", old)
            for revision in (initial, old, tip, side, merged):
                assert_commit_downloads(project.web_url, env, clone, revision)
            for invalid in (tip[:6], "main", "HEAD", "f" * 40):
                assert requests.get(project.web_url + "/-/commit/" + invalid + ".diff", timeout=5).status_code == 404

            url = project.web_url
            encoded_ref, encoded_file = quote(unusual), quote(name)
            tree = f"{url}/-/tree/{encoded_ref}/docs?ref_type=heads"
            blob = f"{url}/-/blob/{encoded_ref}/docs/{encoded_file}?ref_type=heads"
            raw = blob.replace("/blob/", "/raw/")
            assert requests.get(raw, timeout=5).text == "<example> & value\nsecond line\n"
            assert requests.get(raw.replace("heads", "tags"), timeout=5).text == "old\n"
            assert requests.get(raw.replace(encoded_ref, old).split("?")[0], timeout=5).text == "old\n"
            assert requests.get(raw.replace(encoded_ref, tip).split("?")[0], timeout=5).status_code == 200
            directory_blob = requests.get(tree.replace("/tree/", "/blob/"), allow_redirects=False, timeout=5)
            assert directory_blob.status_code == 302
            assert directory_blob.headers["Location"] == urlsplit(tree).path + "?ref_type=heads"
            assert requests.get(blob.replace("/blob/", "/tree/"), timeout=5).status_code == 404

            git("checkout", "-b", "large-directory", old)
            (clone / "many").mkdir()
            # CE prefetches up to 1000 entries before showing the pagination button.
            for index in range(1001):
                (clone / "many" / f"page-{index:04}.txt").write_text(f"file {index}\n")
            git("add", "many")
            git("commit", "-m", "<docs> Add a larger directory")
            git("push", "origin", "large-directory")

            (clone / "large.txt").write_bytes(b"large file " * (1 << 20))
            (clone / "empty.txt").touch()
            git("add", "large.txt", "empty.txt")
            git("commit", "-m", "Add large and empty files")
            git("push", "origin", "large-directory")

            names = [unusual, "large-directory"]
            diverging = requests.get(
                base + "/api/projects/owner/repository-browser/repository/branch-divergence",
                params=[("names[]", name) for name in [*names, "missing"]],
                timeout=5,
            )
            assert diverging.status_code == 200
            distances = {}
            for ref in names:
                comparison = "refs/heads/main...refs/heads/" + ref
                behind, ahead = map(int, git("rev-list", "--left-right", "--count", comparison).split())
                distances[ref] = {"behind": behind, "ahead": ahead}
            assert diverging.json() == distances, (diverging.json(), distances)

            expect.set_options(timeout=20000)
            browser = pw.chromium.launch(executable_path=os.environ["CHROMIUM"])
            topic_links(browser, project)
            context = browser.new_context(locale="en-US")
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            graph = f"{url}/-/graphs/{encoded_ref}"
            for kind, count in (("heads", 3), ("tags", 2)):
                data = requests.get(graph + ".json", params={"ref_type": kind}, timeout=5)
                data.raise_for_status()
                assert len(data.json()) == count
                assert data.json()[-2]["date"] == "2020-01-01"
            page.goto(graph + "?ref_type=heads")
            expect(page.get_by_role("heading", name="Contributor analytics")).to_be_visible()
            expect(page.get_by_test_id("history-button")).to_have_attribute(
                "href", urlsplit(url).path + "/-/commits/" + encoded_ref + "?ref_type=heads"
            )
            network = f"{url}/-/network/{encoded_ref}"
            full = requests.get(network + ".json", params={"ref_type": "heads"}, timeout=5)
            full.raise_for_status()
            nodes = {item["id"]: item for item in full.json()["commits"]}
            assert [parent[0] for parent in nodes[merged]["parents"]] == [tip, side]
            assert nodes[tip]["space"] != nodes[side]["space"]
            assert nodes[tip]["author"]["name"] == "File Owner"
            for kind, revision in (("heads", tip), ("tags", old)):
                date = git("show", "-s", "--format=%ct", revision)
                expected = git("rev-list", "--topo-order", "--branches", "--tags", f"--until=@{date}").splitlines()
                history = requests.get(network, params={"format": "json", "ref_type": kind, "filter_ref": 1}, timeout=5)
                history.raise_for_status()
                assert [item["id"] for item in history.json()["commits"]] == expected
            page.goto(network + "?ref_type=heads")
            figure = page.get_by_role("figure")
            expect(figure.get_by_role("link", name="Merge binary fixture", exact=False)).to_be_visible()
            search = page.get_by_placeholder("Enter a Git revision")
            search.fill(old[:9])
            search.press("Enter")
            expect(figure).to_have_attribute("data-commit-id", old)
            page.goto(url)
            sidebar = page.get_by_test_id("project-page-sidebar")
            expect(sidebar.get_by_role("link", name="README", exact=True)).to_have_attribute(
                "href", urlsplit(url).path + "/-/blob/main/README.md"
            )
            expect(sidebar.get_by_role("link", name="Add LICENSE")).to_have_count(0)
            expect(sidebar).not_to_contain_text("Project Storage")
            menu = page.get_by_test_id("code-dropdown")
            menu.get_by_role("button", name="Code").click()
            expect(menu.locator("input#copy-http-url-input")).to_have_value(project.http_url_to_repo)
            expect(menu.locator("input#copy-ssh-url-input")).to_have_value(project.ssh_url_to_repo)
            with page.expect_download() as archive:
                menu.get_by_role("link", name="zip", exact=True).click()
            with zipfile.ZipFile(archive.value.path()) as contents:
                assert any(name.endswith("/README.md") for name in contents.namelist())
            page.goto(tree)
            menu = page.get_by_test_id("code-dropdown")
            menu.get_by_role("button", name="Code").click()
            folder_archive = menu.get_by_role("link", name="zip", exact=True).last
            expect(folder_archive).to_have_attribute("href", re.compile(r"[&?]path=docs(?:&|$)"))
            with page.expect_download() as archive:
                folder_archive.click()
            with zipfile.ZipFile(archive.value.path()) as contents:
                assert not any(name.endswith("/README.md") for name in contents.namelist())
                assert any(member.endswith("/docs/" + name) for member in contents.namelist())
            page.goto(url)
            table = page.get_by_test_id("file-tree-table")
            expect(table.get_by_role("link", name="docs", exact=True)).to_be_visible()
            readme = page.get_by_test_id("blob-viewer-content").locator(".file-content.js-markup-content.md")
            expect(readme.get_by_role("heading", name="Read me")).to_be_visible()
            readme.get_by_role("link", name="Install", exact=True).click()
            expect(page).to_have_url(url + "/#install")
            heading = readme.locator("h2#user-content-install")
            expect(heading).to_be_in_viewport()
            bookmark = page.url
            assert page.reload().status == 200
            expect(heading).to_be_visible()
            fresh = page.context.new_page()
            assert fresh.goto(bookmark).status == 200
            expect(fresh.locator("h2#user-content-install")).to_be_visible()
            fresh.goto(url + "/-/blob/main/README.md")
            search = fresh.get_by_test_id("file-tree-search-input")
            expect(search).to_have_attribute("aria-keyshortcuts", "f")
            fresh.keyboard.press("f")
            expect(search).to_be_focused()
            search.fill("line")
            match = fresh.get_by_role("option").filter(has_text=name)
            expect(match).to_be_visible()
            search.press("ArrowDown")
            expect(match).to_be_focused()
            match.press("Enter")
            expect(fresh.get_by_test_id("file-title-content")).to_have_text(name)
            fresh.close()
            expect(table.get_by_text("Add README and docs").first).to_be_visible()
            table.get_by_role("link", name="Add README and docs").first.click()
            expect(page).to_have_url(url + "/-/commit/" + old)
            expect(page.get_by_test_id("page-heading")).to_have_text("Add README and docs")
            expect(page.locator(".info-well a.commit-sha")).to_have_text(initial[:8])
            expect(page.get_by_test_id("rd-diff-file")).to_have_count(2)
            expect(page.locator(".rd-diff-file-link").filter(has_text=name)).to_have_count(1)
            expect(page.locator(".rd-line-content[data-change=added]").first).to_be_visible()
            page.get_by_test_id("commit-options-dropdown").get_by_test_id("base-dropdown-toggle").click()
            expect(page.get_by_test_id("plain-diff-link")).to_have_attribute("href", url.replace(base,"") + "/-/commit/" + old + ".diff")
            with page.expect_download() as download:
                page.get_by_test_id("email-patches-link").click()
            assert Path(download.value.path()).read_bytes() == requests.get(url + "/-/commit/" + old + ".patch", timeout=5).content
            page.goto(tree)
            parent = table.get_by_role("link", name="Go to parent")
            parent.focus()
            page.keyboard.press("Enter")
            expect(page).to_have_url(url + "/-/tree/" + encoded_ref + "?ref_type=heads")
            page.goto(tree)
            table.get_by_test_id("file-name-link").filter(has_text=name).click()
            expect(page).to_have_url(blob)
            expect(page.get_by_test_id("file-title-content")).to_have_text(name)
            expect(page.locator("#blob-content pre code")).to_have_text("<example> & value\nsecond line\n")
            # A reload replaces the tree router with a standalone blob document.
            for reload_blob in (False, True):
                if reload_blob:
                    page.reload()
                    expect(page.locator("#blob-content pre code")).to_contain_text("second line")
                page.evaluate("history.back()")
                expect(page).to_have_url(tree)
                row = table.get_by_test_id("file-name-link").filter(has_text=name)
                expect(row).to_be_visible()
                expect(page.locator("#blob-content pre code")).to_have_count(0)
                row.click()
                expect(page).to_have_url(blob)
                expect(page.get_by_test_id("file-title-content")).to_have_text(name)
            page.get_by_test_id("blame-button").click()
            expect(page.locator("main")).to_contain_text("File Owner")
            page.get_by_role("button", name="Find file", exact=True).click()
            page.get_by_role("dialog").get_by_role("searchbox").fill("~README")
            page.get_by_role("dialog").get_by_role("link", name="README.md").first.click()
            expect(page.get_by_test_id("blob-viewer-file-content")).to_contain_text("An example")
            page.get_by_test_id("simple-blob-viewer-button").click()
            expect(page.locator("main")).to_contain_text("**example**")

            # A tag and branch share an encoded name but point to different commits.
            page.goto(tree.replace("heads", "tags"))
            page.get_by_role("button", name="Find file", exact=True).click()
            finder = page.get_by_role("dialog")
            finder.get_by_role("searchbox").fill("~line")
            result = finder.get_by_role("link").filter(has_text=name).first
            expect(result).to_be_visible()
            assert f"/-/blob/{old}/" in result.get_attribute("href")
            result.click()
            expect(page.locator("#blob-content pre code")).to_have_text("old")
            page.reload()
            expect(page.locator("#blob-content pre code")).to_have_text("old")

            page.goto(url + "/-/blob/binary-side/binary.dat")
            expect(page.get_by_role("link", name="Download (14 B)")).to_have_attribute("href", "/owner/repository-browser/-/raw/binary-side/binary.dat")
            page.goto(url + "/-/blob/large-directory/large.txt")
            expect(page.locator("main")).to_contain_text("too large")
            page.goto(url + "/-/blob/large-directory/empty.txt")
            expect(page.locator("main")).to_contain_text("Empty file")

            page.goto(url + "/-/tree/large-directory/many?ref_type=heads")
            expect(table.get_by_role("link", name="page-0000.txt")).to_be_visible()
            expect(table.get_by_role("link", name="<docs> Add a larger directory").first).to_be_visible()
            last_page = table.get_by_role("link", name="page-1000.txt")
            expect(last_page).to_have_count(0)
            table.get_by_role("button", name="Show more").click(timeout=30000)
            expect(last_page).to_have_attribute("href", re.compile(r"/many/page-1000\.txt\?ref_type=heads$"))
            expect(table.get_by_role("button", name="Show more")).to_have_count(0)

            with browser.new_context(locale="en-US", viewport={"width": 390, "height": 844}) as handheld:
                mobile = handheld.new_page()
                mobile.goto(tree)
                entries = mobile.get_by_test_id("file-tree-table")
                expect(entries.locator("thead #last-commit")).to_be_hidden()
                expect(entries.get_by_role("link", name=name)).to_be_visible()

            with browser.new_context(locale="en-US", extra_http_headers={"Authorization":git_auth}) as writer:
                first = writer.new_page()
                first.on("pageerror", lambda exc: errors.append(str(exc)))
                pipeline_template(first, gl.projects.create({"name": "ci-starter", "initialize_with_readme": True}), base)
                first.goto(url)
                sidebar = first.get_by_test_id("project-page-sidebar")
                expect(sidebar).to_contain_text("Project Storage")
                sidebar.get_by_role("link", name="Add LICENSE").click()
                expect(first.get_by_test_id("file-name-field")).to_have_value("LICENSE")
                first.goto(url)
                first.get_by_test_id("ref-dropdown-container").get_by_test_id("base-dropdown-toggle").click()
                first.get_by_test_id("listbox-search-input").fill("unUsually")
                first.get_by_role("group", name=re.compile("^Branches")).get_by_role("option", name=unusual, exact=True).click()
                expect(first).to_have_url(url + "/-/tree/" + encoded_ref + "?ref_type=heads")
                first.get_by_role("button", name="Add to tree", exact=True).click()
                first.get_by_test_id("new-file-menu-item").filter(visible=True).click()
                first.get_by_test_id("file-name-field").fill("build/.gitlab-ci.yml")
                first.get_by_test_id("template-selector").click()
                first.get_by_text("Julia", exact=True).first.click()
                template = requests.get(base+"/api/v4/templates/gitlab_ci_ymls/Julia", timeout=5).json()["content"]
                monaco = "#editor .monaco-editor"
                expect(first.locator(monaco).first).to_contain_text(template.splitlines()[0][:24])
                # CE fills the canonical template name. Save the selected content in a subdirectory.
                first.get_by_test_id("file-name-field").fill("build/.gitlab-ci.yml")
                first.get_by_test_id("blob-edit-header-commit-button").click()
                first.get_by_test_id("commit-change-modal-commit-button").click()
                expect(first.get_by_test_id("file-title-content")).to_have_text(".gitlab-ci.yml")
                assert project.files.raw("build/.gitlab-ci.yml", ref=unusual).decode() == template
                first.get_by_test_id("action-dropdown").get_by_test_id("base-dropdown-toggle").click()
                expect(first.get_by_test_id("ide-menu-item")).to_have_count(0)
                first.get_by_test_id("edit-menu-item").filter(visible=True).click()
                first.wait_for_url(re.compile(r"/-/edit/"))
                second = writer.new_page()
                second.goto(first.url)
                expect(second.locator(monaco).first).to_contain_text(template.splitlines()[0][:24])
                for tab, content in ((first, "stages: [test]\n"), (second, "stale change\n")):
                    tab.locator(monaco).first.click()
                    tab.keyboard.press("ControlOrMeta+a")
                    tab.keyboard.insert_text(content)
                    tab.get_by_test_id("blob-edit-header-commit-button").click()
                    tab.get_by_test_id("commit-change-modal-commit-button").click()
                    if tab is first:
                        expect(tab.get_by_test_id("file-title-content")).to_have_text(".gitlab-ci.yml")
                    else:
                        expect(tab.get_by_test_id("error")).to_contain_text("File changed")
                assert project.files.raw("build/.gitlab-ci.yml", ref=unusual).decode() == "stages: [test]\n"
                git("fetch", "origin", "refs/heads/" + unusual)
                assert git("show", "FETCH_HEAD:build/.gitlab-ci.yml") == "stages: [test]"
                edited = first.url
                first.get_by_test_id("last-commit-history").click()
                expect(first.get_by_test_id("commit-title-link").first).to_have_text("Edit .gitlab-ci.yml")
                first.goto(edited)
                first.get_by_test_id("blob-overflow-menu").get_by_test_id("base-dropdown-toggle").click()
                first.get_by_test_id("delete").click()
                first.get_by_test_id("commit-change-modal-commit-button").click()
                first.wait_for_url(re.compile(r"/-/tree/"))
                git("fetch", "origin", "refs/heads/" + unusual)
                assert not git("ls-tree", "FETCH_HEAD", "build/.gitlab-ci.yml")
            private = gl.projects.create({"name": "private-browser", "visibility": "private"})
            git("push", private.http_url_to_repo, "main", "refs/heads/" + unusual)
            private_raw = raw.replace(project.web_url, private.web_url)
            private_blob = blob.replace(project.web_url, private.web_url)
            assert requests.get(private_raw, timeout=5).status_code == 404
            assert requests.get(private.web_url, auth=("visitor", tokens["visitor"]), timeout=5).status_code == 404
            assert requests.get(private_blob, auth=("owner", tokens["owner"]), timeout=5).status_code == 200
            for suffix in ("", ".json"):
                for route in ("graphs", "network"):
                    private_graph = f"{private.web_url}/-/{route}/main{suffix}"
                    assert requests.get(private_graph, auth=("visitor", tokens["visitor"]), timeout=5).status_code == 404
                private_files = private.web_url + "/-/files/main" + suffix
                assert requests.get(private_files, timeout=5).status_code == 404
                assert requests.get(private_files, auth=("visitor", tokens["visitor"]), timeout=5).status_code == 404
                assert "README.md" in requests.get(private_files, auth=("owner", tokens["owner"]), timeout=5).json()
            for suffix in ("", ".diff", ".patch"):
                commit_url = private.web_url + "/-/commit/" + old + suffix
                assert requests.get(commit_url, timeout=5).status_code == 404
                assert requests.get(commit_url, auth=("visitor", tokens["visitor"]), timeout=5).status_code == 404
                assert requests.get(commit_url, auth=("owner", tokens["owner"]), timeout=5).status_code == 200
            visitor = gitlab.Gitlab(base, private_token=tokens["visitor"])
            visitor.auth()
            private.members.create({"user_id": visitor.user.id, "access_level": 10})
            private.issues.create({"title": "Guest-visible issue"})
            private.issues.create({"title": "Confidential issue", "confidential": True})
            with browser.new_context(locale="en-US", extra_http_headers={"Authorization": smoke.auth("visitor", tokens["visitor"])}) as guest:
                tab = guest.new_page()
                tab.goto(private.web_url)
                activity = tab.locator(".project-show-activity")
                expect(activity).to_contain_text("Guest-visible issue")
                expect(activity).not_to_contain_text("Confidential issue")
                expect(tab.get_by_test_id("file-tree-table")).to_have_count(0)
                assert requests.get(private_blob, auth=("visitor", tokens["visitor"]), timeout=5).status_code == 404
            assert not errors, errors
            context.close()
            browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-repository-browser-") as temp:
        exercise(Path(temp))
    print("PASS: public and private repository ACLs, nested branch/tag names, pinned SHA, raw bytes, tree navigation, commit metadata, finder, README and blame in Chromium")
