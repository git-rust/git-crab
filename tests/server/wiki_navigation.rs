use super::{
    Api, GitAccount, Postgres, checked, header_value, request, request_bytes, request_with_headers,
    serve,
};
use serde_json::{Value, json};
use std::{fs, path::Path};
use url::Url;

fn between<'a>(text: &'a str, start: &str, end: &str) -> &'a str {
    let (_, tail) = text
        .split_once(start)
        .unwrap_or_else(|| panic!("missing {start}"));
    tail.split_once(end).unwrap().0
}

/// The slug and the link of every row in a wiki page list.
fn rows(list: &str) -> Vec<(String, String)> {
    list.split(r#"<a data-testid="wiki-page-link""#)
        .skip(1)
        .map(|row| {
            let slug = between(row, r#"data-qa-page-name=""#, "\"");
            let slug = slug.replace("&lt;", "<").replace("&gt;", ">");
            (slug, between(row, r#"href=""#, "\"").to_owned())
        })
        .collect()
}

fn slugs(list: &str) -> Vec<String> {
    rows(list).into_iter().map(|(slug, _)| slug).collect()
}

fn sort_link(list: &str) -> &str {
    let button = between(list, "reverse-sort-btn", ">");
    between(button, r#"href=""#, "\"")
}

/// A data attribute of the wiki application.
fn attribute(html: &str, name: &str) -> String {
    between(html, &format!(r#" data-{name}=""#), "\"").replace("&amp;", "&")
}

/// The page description that the wiki application receives, or None for any other page.
fn article(html: &str) -> Option<Value> {
    let (_, tail) = html.split_once(r#" data-page-info=""#)?;
    let info = tail.split_once('"')?.0;
    let info = info
        .replace("&quot;", "\"")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&amp;", "&");
    Some(serde_json::from_str(&info).unwrap())
}

struct Browser<'a> {
    api: Api<'a>,
    root: &'a Path,
}

impl Browser<'_> {
    fn open(&self, path: &str) -> String {
        self.api.expect("GET", path, None, 200)
    }

    fn location(&self, path: &str, options: &[&str], expected: u16) -> String {
        let mut all = vec!["--header", &self.api.user.basic];
        all.extend(options);
        let file = self.root.join("response-headers");
        let (status, headers, _) = request_with_headers(self.api.base, path, &all, &file);
        assert_eq!(status, expected, "unexpected redirect status");
        header_value(&headers, "location").unwrap().to_owned()
    }

    fn shows(&self, slug: &str, path: &str) -> bool {
        let (status, html) = self.api.send("GET", path, None);
        status == 200
            && article(&html).is_some_and(|info| {
                info["slug"] == slug && info["content"] == format!("Text of {slug}")
            })
    }

    /// Attaches a file through the wiki API and returns its path in the wiki and its Markdown.
    fn attach(&self, pages: &str, name: &str, bytes: &[u8]) -> (String, String) {
        let file = self.root.join(name);
        fs::write(&file, bytes).unwrap();
        let form = format!("file=@{}", file.display());
        let options = ["--header", &self.api.user.private, "--form", &form];
        let (status, body) = request(self.api.base, &format!("{pages}/attachments"), &options);
        assert_eq!(status, 201, "unexpected upload status");
        let saved: Value = serde_json::from_str(&body).unwrap();
        (
            saved["file_path"].as_str().unwrap().to_owned(),
            saved["link"]["markdown"].as_str().unwrap().to_owned(),
        )
    }

    /// The bytes behind a link that a browser follows from `page`, or None if it leads nowhere.
    fn follow(&self, page: &str, link: &str) -> Option<Vec<u8>> {
        let target = Url::parse(self.api.base).unwrap().join(page).unwrap();
        let target = target.join(link).unwrap();
        let options = ["--header", &self.api.user.basic];
        let (status, bytes) = request_bytes(self.api.base, target.path(), &options);
        (status == 200).then_some(bytes)
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_overview_offers_wiki_creation_only_to_writers() -> std::io::Result<()> {
    let temp = tempfile::tempdir()?;
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve(postgres.forge(), root);
    let owner = GitAccount::create(&postgres, root, &base, "owner");
    let reader = GitAccount::create(&postgres, root, &base, "reader");
    let owner = Api::new(&base, &owner);
    let reader = Api::new(&base, &reader);
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"manual","initialize_with_readme":true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    owner.post(
        &format!("{scope}/members"),
        json!({"username":"reader","access_level":20}),
    );
    let sidebar = |api: Api<'_>| {
        let html = api.expect("GET", "/owner/manual", None, 200);
        between(&html, r#"data-testid="project-page-sidebar">"#, "</aside>").to_owned()
    };
    let create = "/owner/manual/-/wikis/home?view=create";
    let readme = "/owner/manual/-/blob/main/README.md";
    let auxiliary = format!("{readme}?format=json&viewer=auxiliary");
    let empty = sidebar(owner);
    assert!(empty.contains("Add Wiki") && empty.contains(create));
    assert!(!sidebar(reader).contains("/-/wikis"));
    owner.expect("GET", create, None, 200);
    reader.expect("GET", create, None, 403);
    assert!(
        !owner
            .expect("GET", readme, None, 200)
            .contains("the wiki</a>")
    );
    owner.expect("GET", &auxiliary, None, 404);
    owner.post(
        &format!("{scope}/wikis"),
        json!({"title":"home","content":"Welcome"}),
    );
    for api in [owner, reader] {
        let links = sidebar(api);
        assert!(links.contains(r#"href="/owner/manual/-/wikis""#));
        assert!(!links.contains("Add Wiki"));
        let link = r#"href="/owner/manual/-/wikis/home">the wiki</a>"#;
        assert!(api.expect("GET", readme, None, 200).contains(link));
        assert!(
            api.get(&auxiliary)["html"]
                .as_str()
                .is_some_and(|html| html.contains(link))
        );
        let doc = r#"query { project(fullPath:"owner/manual") {
            repository { blobs(paths:["README.md"],ref:"main") {
                nodes { auxiliaryViewer { type } }
            } }
        } }"#;
        let result = api.graphql(doc, json!({}))?;
        assert_eq!(
            result["data"]["project"]["repository"]["blobs"]["nodes"][0]["auxiliaryViewer"]["type"],
            "auxiliary"
        );
    }
    owner.put(&scope, json!({"wiki_access_level":"disabled"}));
    assert!(!sidebar(owner).contains("/-/wikis"));
    reader.expect("GET", &auxiliary, None, 404);
    assert!(
        !reader
            .expect("GET", readme, None, 200)
            .contains("the wiki</a>")
    );
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn sorting_keeps_the_scope_of_a_wiki_page_list() {
    let temp = tempfile::Builder::new()
        .prefix("forge-wiki-sort-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve(postgres.forge(), root);
    let owner = GitAccount::create(&postgres, root, &base, "owner");
    let api = Api::new(&base, &owner);
    let project = api.post("/api/v4/projects", json!({"name": "manual"}));
    let pages = format!("/api/v4/projects/{}/wikis", project["id"]);
    for title in ["home", "templates/Outline", "templates/Report"] {
        api.post(&pages, json!({"title": title, "content": "Text"}));
    }
    let browser = Browser { api, root };
    let templates = ["templates/Outline", "templates/Report"].as_slice();
    let all = ["home", "templates/Outline", "templates/Report"].as_slice();
    for (scope, ascending) in [("templates", templates), ("pages", all)] {
        let address = format!("/owner/manual/-/wikis/{scope}");
        let descending = ascending.iter().rev().copied().collect::<Vec<_>>();
        let list = browser.open(&address);
        assert_eq!(slugs(&list), ascending);
        let reverse = sort_link(&list);
        assert_eq!(reverse, format!("{address}?direction=desc"));
        let list = browser.open(reverse);
        assert_eq!(slugs(&list), descending);
        let restore = sort_link(&list);
        assert_eq!(restore, format!("{address}?direction=asc"));
        let list = browser.open(restore);
        assert_eq!(slugs(&list), ascending);
        assert_eq!(sort_link(&list), reverse);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn every_listed_wiki_page_opens_when_its_slug_matches_a_route() {
    let temp = tempfile::Builder::new()
        .prefix("forge-wiki-routes-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve(postgres.forge(), root);
    let owner = GitAccount::create(&postgres, root, &base, "owner");
    let reader = GitAccount::create(&postgres, root, &base, "reader");
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name": "manual", "visibility": "private"}),
    );
    let project = format!("/api/v4/projects/{}", project["id"]);
    let pages = format!("{project}/wikis");
    let wiki = "/owner/manual/-/wikis";
    let browser = Browser { api, root };
    let upload = format!("uploads/{}/notes", "a".repeat(32));
    for slug in [
        "home",
        "Manual",
        "pages",
        "templates",
        "new",
        "git_access",
        "-/confluence",
        "Manual/history",
        "Manual/diff",
        "Manual/edit",
        "Manual/raw",
        "Orphan/history",
        "templates/history",
        "uploads/notes",
        "<b>/history",
        "A#B/history",
        "A%23B/history",
        "C?D/edit",
        &upload,
    ] {
        let saved = api.post(
            &pages,
            json!({"title": slug, "content": format!("Text of {slug}")}),
        );
        assert_eq!(saved["slug"], slug);
    }

    // Pages that arrive in a Git push follow the same rule.
    let clone = root.join("clone");
    checked(
        owner
            .git(root)
            .arg("clone")
            .arg(format!("{base}/owner/manual.wiki.git"))
            .arg(&clone),
    );
    fs::create_dir(clone.join("Guide")).unwrap();
    fs::write(clone.join("Guide/edit.md"), "Text of Guide/edit").unwrap();
    checked(owner.git(&clone).args(["add", "."]));
    checked(owner.git(&clone).args(["commit", "-m", "Add a guide"]));
    checked(owner.git(&clone).args(["push", "origin", "HEAD:main"]));

    let list = browser.open(&format!("{wiki}/pages"));
    let listed = rows(&list);
    assert_eq!(listed.len(), 20);
    let broken = listed
        .iter()
        .filter(|(slug, link)| !browser.shows(slug, link))
        .map(|(slug, _)| slug)
        .collect::<Vec<_>>();
    assert!(broken.is_empty(), "links without their article: {broken:?}");
    let link = |slug: &str| {
        let found = listed.iter().find(|(listed, _)| listed == slug);
        found
            .unwrap_or_else(|| panic!("{slug} is not listed"))
            .1
            .as_str()
    };
    let sidebar = api.get("/owner/manual/-/autocomplete_sources/wikis");
    for page in sidebar.as_array().unwrap() {
        assert_eq!(page["path"], link(page["slug"].as_str().unwrap()));
    }
    let special = ["<b>/history", "A#B/history", "A%23B/history", "C?D/edit"];
    for slug in special {
        browser.open(link(slug));
    }
    let recent = api.get("/api/dashboard/recent");
    let recent = recent.as_array().unwrap();
    let visited = recent
        .iter()
        .map(|item| {
            let (path, suffix) = (item["project_path"].as_str(), item["suffix"].as_str());
            format!("/{}{}", path.unwrap(), suffix.unwrap())
        })
        .collect::<Vec<_>>();
    assert!(
        visited
            .iter()
            .all(|path| listed.iter().any(|(_, link)| link == path)),
        "a recent item has another address than the list"
    );
    for (slug, path) in special.iter().rev().zip(&visited) {
        assert!(browser.shows(slug, path), "{slug} opens another article");
    }

    // The query alias names an article. The view alias names a list or an action.
    for (slug, query) in [
        ("home", "wiki=home"),
        ("pages", "wiki=pages"),
        ("new", "wiki=new"),
        ("Manual/history", "wiki=Manual%2Fhistory"),
        ("A#B/history", "wiki=A%23B%2Fhistory"),
    ] {
        let target = browser.location(&format!("/owner/manual?{query}"), &[], 307);
        assert_eq!(target, link(slug));
        assert!(browser.shows(slug, &target), "{slug} opens another article");
    }
    for (view, route) in [("wiki-pages", "pages"), ("wiki-new", "new")] {
        let target = browser.location(&format!("/owner/manual?view={view}"), &[], 307);
        assert_eq!(target, format!("{wiki}/{route}"));
    }

    // Ordinary pages and the routes themselves keep their addresses.
    for slug in ["home", "Manual", "git_access", "uploads/notes"] {
        assert_eq!(link(slug), format!("{wiki}/{slug}"));
    }
    let history = browser.open(&format!("{wiki}/Manual/history"));
    assert!(history.contains(r#"data-testid="wiki-history-table""#));
    assert!(history.contains(&format!(r#"href="{wiki}/Manual?version_id="#)));
    let raw = browser.open(&format!("{wiki}/Manual/raw"));
    assert_eq!(raw, "Text of Manual");
    let editor = browser.location(&format!("{wiki}/new"), &[], 307);
    assert!(editor.ends_with("?random_title=true&view=create"));

    // History, comparison and editing of such a page return to the article.
    let orphan = link("Orphan/history");
    let history = browser.open(&format!("{wiki}/Orphan/history/history"));
    let version =
        between(&history, r#"data-label="Version"><a href=""#, "\"").replace("&amp;", "&");
    assert!(version.starts_with(&format!("{orphan}?version_id=")));
    assert!(browser.shows("Orphan/history", &version));
    let diff = between(&history, r#"class="commit-content"><a title=""#, "</a>");
    let diff = browser.open(between(diff, r#"href=""#, "\""));
    assert!(diff.contains(&format!(r#"href="{orphan}?version_id="#)));
    assert_eq!(
        browser.location(&format!("{wiki}/Orphan/history/edit"), &[], 307),
        format!("{orphan}?edit=true")
    );

    // The form posts to the article address and its redirect leads back there.
    let info = article(&browser.open(orphan)).unwrap();
    assert_eq!(info["path"], orphan);
    let version = format!(
        "wiki[last_commit_sha]={}",
        info["last_commit_sha"].as_str().unwrap()
    );
    let update = [
        "--data-urlencode",
        "_method=put",
        "--data-urlencode",
        &version,
        "--data-urlencode",
        "wiki[title]=Orphan/diff",
        "--data-urlencode",
        "wiki[content]=Text of Orphan/diff",
    ];
    let renamed = browser.location(orphan, &update, 303);
    assert!(browser.shows("Orphan/diff", &renamed));
    let create = [
        "--data-urlencode",
        "wiki[title]=Fresh/raw",
        "--data-urlencode",
        "wiki[content]=Text of Fresh/raw",
    ];
    let created = browser.location(wiki, &create, 303);
    assert!(browser.shows("Fresh/raw", &created));

    // The article address applies the same access checks as an ordinary one.
    let reader = Api::new(&base, &reader);
    let directory = link("pages");
    reader.expect("GET", directory, None, 404);
    api.put(&project, json!({"visibility": "public"}));
    reader.expect("GET", directory, None, 200);
    reader.expect("GET", &format!("{directory}?edit=true"), None, 403);
    let mut denied = vec!["--header", reader.user.basic.as_str()];
    denied.extend(["--data-urlencode", "_method=delete"]);
    for address in [link("Manual"), directory] {
        assert_eq!(request(&base, address, &denied).0, 404);
    }
    assert!(browser.shows("pages", directory));
    let deleted = browser.location(directory, &["--data-urlencode", "_method=delete"], 303);
    assert_eq!(deleted, wiki);
    api.expect("GET", &format!("{pages}/pages"), None, 404);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn attachments_and_page_actions_keep_their_own_addresses() {
    let temp = tempfile::Builder::new()
        .prefix("forge-wiki-uploads-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve(postgres.forge(), root);
    let owner = GitAccount::create(&postgres, root, &base, "owner");
    let api = Api::new(&base, &owner);
    let project = api.post("/api/v4/projects", json!({"name": "manual"}));
    let pages = format!("/api/v4/projects/{}/wikis", project["id"]);
    let wiki = "/owner/manual/-/wikis";
    let browser = Browser { api, root };
    let image = b"\x89PNG\r\n\x1a\nimage fixture";
    let (_, notes) = browser.attach(&pages, "notes.txt", b"notes fixture");
    let (_, picture) = browser.attach(&pages, "picture.png", image);
    let (attached, _) = browser.attach(&pages, "history", b"history fixture");
    let text = format!("{notes} {picture}");

    let linked = |address: &str, html: &str| {
        let html = html.replace("&amp;", "&");
        let file = browser.follow(address, between(&html, r#"href=""#, "\""));
        assert_eq!(file.as_deref(), Some(b"notes fixture".as_slice()));
        let file = browser.follow(address, between(&html, r#"src=""#, "\""));
        assert_eq!(file.as_deref(), Some(image.as_slice()));
    };
    for title in ["home", "pages", "Manual/history", "_sidebar"] {
        api.post(&pages, json!({"title": title, "content": text}));
    }
    for address in ["home", ".page/pages", ".page/Manual/history"] {
        let address = format!("{wiki}/{address}");
        let current = browser.open(&address);
        let sidebar = attribute(&current, "custom-sidebar-content").replace("&quot;", "\"");
        linked(&address, &sidebar);
        let slug = article(&current).unwrap()["slug"]
            .as_str()
            .unwrap()
            .replace('/', "%2F");
        api.put(&format!("{pages}/{slug}"), json!({"content": "Replaced"}));
        let old = article(&current).unwrap()["last_commit_sha"].clone();
        let old = format!("{address}?version_id={}", old.as_str().unwrap());
        let historical = browser.open(&old);
        for html in [current, historical] {
            let content = attribute(&html, "content-api");
            let content = api.get(&format!("{content}&render_html=true"));
            linked(&address, content["content"].as_str().unwrap());
        }
        let content = api.get(&format!("{old}&render_html=true"));
        linked(&address, content["content"].as_str().unwrap());
        let preview = browser.api.expect(
            "POST",
            "/owner/manual/-/preview_markdown?target_type=Wiki",
            Some(json!({"text": text})),
            200,
        );
        let preview: Value = serde_json::from_str(&preview).unwrap();
        linked(&address, preview["body"].as_str().unwrap());
    }

    // An article can have the directory of an attachment as its slug.
    let (slug, _) = attached.rsplit_once('/').unwrap();
    let content = format!("Text of {slug}");
    api.post(&pages, json!({"title": slug, "content": content}));
    let address = format!("{wiki}/{slug}");
    assert!(browser.shows(slug, &address));
    let history = attribute(&browser.open(&address), "history-url");
    let table = browser.open(&history);
    let version = between(&table, r#"data-label="Version"><a href=""#, "\"").replace("&amp;", "&");
    assert!(browser.shows(slug, &version));
    let diff = between(&table, r#"class="commit-content"><a title=""#, "</a>");
    let diff = browser.open(between(diff, r#"href=""#, "\""));
    assert!(diff.contains(&content));
    let back = between(&diff, r#"data-testid="page-history-button""#, ">");
    assert_eq!(between(back, r#"href=""#, "\""), history);
    let action = |name: &str| format!("{}/{name}", history.strip_suffix("/history").unwrap());
    assert_eq!(browser.open(&action("raw")), content);
    assert_eq!(
        browser.location(&action("edit"), &[], 307),
        format!("{address}?edit=true")
    );
    let file = browser.follow(wiki, &format!("{wiki}/{attached}"));
    assert_eq!(file.as_deref(), Some(b"history fixture".as_slice()));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn wiki_activity_tracks_page_changes_and_respects_current_visibility() {
    let dir = tempfile::tempdir().expect("wiki fixture");
    let root = dir.path();
    let db = Postgres::start(root);
    let (_app, base) = serve(db.forge(), root);
    let owner = GitAccount::create(&db, root, &base, "owner");
    let reader = GitAccount::create(&db, root, &base, "reader");
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"manual","visibility":"public"}),
    );
    let project = format!("/api/v4/projects/{}", project["id"]);
    let pages = format!("{project}/wikis");
    let feed = |actor: &GitAccount| {
        let (status, body) = request(
            &base,
            "/owner/manual/-/activity",
            &["--header", &actor.basic, "--cookie", "event_filter=wiki"],
        );
        assert_eq!(status, 200);
        serde_json::from_str::<Value>(&body).expect("activity feed")
    };
    api.post(
        &format!("{project}/issues"),
        json!({"title":"Separate issue"}),
    );
    api.post(&pages, json!({"title":"Guide/Start","content":"first"}));
    api.put(
        &format!("{pages}/Guide%2FStart"),
        json!({"title":"Guide/Install","content":"second"}),
    );
    let visible = feed(&reader);
    assert_eq!(visible["count"], 2);
    let html = visible["html"].as_str().expect("wiki events");
    assert!(html.contains("created wiki page"));
    assert!(html.contains("updated wiki page"));
    assert!(html.contains(r#"href="/owner/manual/-/wikis/Guide/Install""#));
    assert!(!html.contains("Separate issue"));
    api.put(&project, json!({"wiki_access_level":"private"}));
    assert_eq!(feed(&reader)["count"], 0);
    api.post(
        &format!("{project}/members"),
        json!({"username":"reader","access_level":20}),
    );
    assert_eq!(feed(&reader)["count"], 2);
    api.expect("DELETE", &format!("{pages}/Guide%2FInstall"), None, 204);
    let deleted = feed(&reader);
    assert_eq!(deleted["count"], 3);
    assert!(
        deleted["html"]
            .as_str()
            .is_some_and(|html| html.contains("deleted wiki page"))
    );
    api.put(&project, json!({"wiki_access_level":"disabled"}));
    assert_eq!(feed(&owner)["count"], 0);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn wiki_html_links_only_visible_issue_references_across_restarts() {
    let dir = tempfile::tempdir().expect("wiki fixture");
    let root = dir.path();
    let db = Postgres::start(root);
    let (app, base) = serve(db.forge(), root);
    let owner = GitAccount::create(&db, root, &base, "owner");
    let member = GitAccount::create(&db, root, &base, "member");
    let owner_api = Api::new(&base, &owner);
    let api = Api::new(&base, &member);
    let project = owner_api.post("/api/v4/projects", json!({"name":"manual"}));
    let project = format!("/api/v4/projects/{}", project["id"]);
    owner_api.post(
        &format!("{project}/members"),
        json!({"user_id":api.get("/api/v4/user")["id"], "access_level":30}),
    );
    api.post(
        &format!("{project}/issues"),
        json!({"title":"Wiki reference"}),
    );
    let markdown = "#1 and `#1` and #404";
    api.post(
        &format!("{project}/wikis"),
        json!({"title":"references","content":markdown}),
    );
    let verify = |base: &str| {
        let api = Api::new(base, &member);
        let path = format!("{project}/wikis/references");
        assert_eq!(api.get(&path)["content"], markdown);
        let rendered = api.get(&format!("{path}?render_html=true"));
        let html = rendered["content"].as_str().expect("rendered page");
        assert!(
            html.contains(r#"/owner/manual/-/work_items/1">#1</a>"#),
            "{html}"
        );
        assert_eq!(html.matches("gfm-issue").count(), 1);
        assert!(html.contains("<code>#1</code>"));
    };
    verify(&base);
    drop(app);
    let (_app, restarted) = serve(db.forge(), root);
    verify(&restarted);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn nested_wiki_bookmark_follows_the_moved_page_identity() {
    let dir = tempfile::tempdir().expect("wiki fixture");
    let root = dir.path();
    let db = Postgres::start(root);
    let (app, base) = serve(db.forge(), root);
    let owner = GitAccount::create(&db, root, &base, "owner");
    let reader = GitAccount::create(&db, root, &base, "reader");
    let api = Api::new(&base, &owner);
    let project = api.post("/api/v4/projects", json!({"name":"manual"}));
    let project = format!("/api/v4/projects/{}", project["id"]);
    api.post(
        &format!("{project}/members"),
        json!({"user_id":Api::new(&base,&reader).get("/api/v4/user")["id"], "access_level":20}),
    );
    let pages = format!("{project}/wikis");
    let original = api.post(&pages, json!({"title":"Docs/Start Here","content":"first"}));
    api.put(
        &format!("{pages}/Docs%2FStart-Here"),
        json!({"title":"Guide/Install","content":"second"}),
    );
    api.post(&pages, json!({"title":"Unrelated","content":"second"}));
    let old = "/owner/manual/-/wikis/Docs/Start-Here";
    let verify = |base: &str| {
        let browser = Browser {
            api: Api::new(base, &reader),
            root,
        };
        let moved = browser.location(old, &[], 302);
        assert_eq!(
            moved,
            "/owner/manual/-/wikis/Guide/Install?redirected_from=Docs%2FStart-Here"
        );
        let page = browser.open(&moved);
        assert!(page.contains("moved from Docs/Start-Here"));
        assert_eq!(article(&page).expect("article")["content"], "second");
        let current = browser.api.get(&format!("{pages}/Guide%2FInstall"));
        assert_eq!(current["wiki_page_meta_id"], original["wiki_page_meta_id"]);
        browser
            .api
            .expect("GET", "/owner/manual/-/wikis/Unknown", None, 404);
    };
    verify(&base);
    drop(app);
    let (_app, restarted) = serve(db.forge(), root);
    verify(&restarted);
    let api = Api::new(&restarted, &owner);
    api.expect("DELETE", &format!("{pages}/Guide%2FInstall"), None, 204);
    api.post(&pages, json!({"title":"Guide/Install","content":"second"}));
    Api::new(&restarted, &reader).expect("GET", old, None, 404);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn wiki_rest_reads_resolve_a_slug_at_the_requested_revision() {
    let dir = tempfile::tempdir().expect("wiki fixture");
    let root = dir.path();
    let db = Postgres::start(root);
    let (_app, base) = serve(db.forge(), root);
    let owner = GitAccount::create(&db, root, &base, "owner");
    let reader = GitAccount::create(&db, root, &base, "reader");
    let api = Api::new(&base, &owner);
    let reporter = Api::new(&base, &reader);
    let browser = Browser {
        api: reporter,
        root,
    };
    let project = api.post("/api/v4/projects", json!({"name":"manual"}));
    let project = format!("/api/v4/projects/{}", project["id"]);
    api.post(
        &format!("{project}/members"),
        json!({"user_id":reporter.get("/api/v4/user")["id"], "access_level":20}),
    );
    let pages = format!("{project}/wikis");
    let original = api.post(&pages, json!({"title":"Docs/Start Here","content":"first"}));
    let revision = |slug: &str| {
        let html = browser.open(&format!("/owner/manual/-/wikis/{slug}"));
        article(&html).expect("article")["last_commit_sha"]
            .as_str()
            .expect("wiki commit")
            .to_owned()
    };
    let old = format!("{pages}/Docs%2FStart-Here");
    let before = revision("Docs/Start-Here");
    let moved = api.put(&old, json!({"title":"Guide/Install","content":"second"}));
    let after = revision("Guide/Install");
    for viewer in [api, reporter] {
        viewer.expect("GET", &old, None, 404);
        viewer.expect("GET", &format!("{old}?version={after}"), None, 404);
        assert_eq!(viewer.get(&format!("{old}?version={before}")), original);
        assert_eq!(viewer.get(&format!("{pages}/Guide%2FInstall")), moved);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn missing_wiki_pages_offer_creation_only_to_writers() {
    let dir = tempfile::tempdir().expect("wiki fixture");
    let root = dir.path();
    let db = Postgres::start(root);
    let (_app, base) = serve(db.forge(), root);
    let owner = GitAccount::create(&db, root, &base, "owner");
    let reader = GitAccount::create(&db, root, &base, "reader");
    let api = Api::new(&base, &owner);
    let reporter = Api::new(&base, &reader);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"manual","visibility":"private"}),
    );
    let project = format!("/api/v4/projects/{}", project["id"]);
    let browser = Browser { api, root };
    let missing = "/owner/manual/-/wikis/Unknown/Not-Here";
    let create = format!("{missing}?view=create");
    let html = |viewer: Api<'_>, path: &str, expected: u16| {
        let (status, page) = request(
            viewer.base,
            path,
            &[
                "--header",
                &viewer.user.basic,
                "--header",
                "Accept: text/html",
            ],
        );
        assert_eq!(status, expected);
        page
    };
    assert_eq!(
        browser.location(missing, &["--header", "Accept: text/html"], 307),
        create
    );
    api.post(
        &format!("{project}/wikis"),
        json!({"title":"home","content":"start"}),
    );
    let link = format!(r#"href="{create}""#);
    // A nonmember and a missing history route still receive the generic 404.
    for page in [
        html(reporter, missing, 404),
        html(api, &format!("{missing}/history"), 404),
    ] {
        assert!(page.contains("404: Page not found"));
        assert!(!page.contains("Wiki page not found"));
        assert!(!page.contains(&link));
    }
    api.post(
        &format!("{project}/members"),
        json!({"user_id":reporter.get("/api/v4/user")["id"], "access_level":20}),
    );
    for (viewer, writer) in [(api, true), (reporter, false)] {
        for page in [
            viewer.expect("GET", missing, None, 404),
            html(viewer, missing, 404),
        ] {
            assert!(page.contains("Wiki page not found"));
            assert!(page.contains("The wiki page you requested does not exist."));
            assert!(article(&page).is_none());
            assert_eq!(page.contains(&link), writer);
        }
    }
    let editor = article(&html(api, &create, 200)).expect("editor");
    assert_eq!(editor["slug"], "Unknown/Not-Here");
    assert_eq!(editor["persisted"], false);
    html(reporter, &create, 403);
}
