use super::{Postgres, checked, header_value, request, request_bytes, request_with_headers, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::io::Write;
use url::{Position, Url};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_rich_markdown_respects_code_access_and_ref_type() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let account = |username| {
        let bytes = checked(postgres.forge().args(["create-user", username]));
        let token = std::str::from_utf8(&bytes).unwrap().trim();
        let credential = STANDARD.encode(format!("{username}:{token}"));
        let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(headers, "Authorization: Basic {credential}").unwrap();
        let argument = format!("@{}", headers.path().display());
        (headers, argument)
    };
    let (_owner_headers, owner) = account("owner");
    let (_visitor_headers, visitor) = account("visitor");
    let (_app, base) = serve(postgres.forge(), root);
    let api = |actor: &str, method: &str, path: &str, data: Option<Value>, expected| {
        let mut options = vec!["-H", actor, "-X", method];
        let payload = data.map(|data| data.to_string());
        if let Some(payload) = payload.as_deref() {
            options.extend(["--json", payload]);
        }
        let (status, body) = request(&base, &format!("/api/v4{path}"), &options);
        assert_eq!(status, expected, "{method} {path}: {body}");
        if body.is_empty() {
            Value::Null
        } else {
            serde_json::from_str(&body).unwrap()
        }
    };
    let project = api(
        &owner,
        "POST",
        "/projects",
        Some(json!({
            "name":"rich-markdown", "visibility":"private", "default_branch":"main",
            "initialize_with_readme":false,
        })),
        201,
    );
    let scope = format!("/projects/{}", project["id"]);
    let path = project["path_with_namespace"].as_str().unwrap();
    let overview = format!("/{path}/");
    assert_eq!(request(&base, &overview, &["-H", &visitor]).0, 404);
    let source = "# Synthetic heading\n\n\
                  [guide](./guide.md) [unsafe](JaVaScRiPt&colon;alert%281%29)\n\n\
                  <script>synthetic()</script>\n\n\
                  Inline <img src=x onerror=synthetic()> HTML\n";
    api(
        &owner,
        "POST",
        &format!("{scope}/repository/files/README.md"),
        Some(json!({"branch":"main", "commit_message":"Add viewer fixture", "content":source})),
        201,
    );
    let view = |actor: &str, ref_type: &str| {
        request(
            &base,
            &format!("/{path}/-/blob/main/README.md?format=json&viewer=rich&ref_type={ref_type}"),
            &["-H", actor],
        )
    };
    let (status, body) = view(&owner, "heads");
    assert_eq!(status, 200, "{body}");
    let rendered: Value = serde_json::from_str(&body).unwrap();
    let html = rendered["html"].as_str().unwrap();
    assert!(
        html.starts_with(r#"<div class="file-content js-markup-content md">"#),
        "{html}"
    );
    assert!(
        html.contains(r##"<h1 id="user-content-synthetic-heading"><a class="anchor""##),
        "missing heading permalink"
    );
    assert!(
        html.contains(&format!(
            "<a href=\"/{path}/-/blob/main/guide.md?ref_type=heads\">guide</a>"
        )),
        "missing guide link"
    );
    assert!(
        html.contains("&lt;script&gt;") && html.contains("&lt;img"),
        "{html}"
    );
    assert!(
        !html.contains("<script") && !html.contains("<img"),
        "{html}"
    );
    assert_eq!(html.matches("href=").count(), 2, "{html}");

    let id = api(
        &owner,
        "GET",
        &format!("{scope}/repository/branches/main"),
        None,
        200,
    );
    let commit = id["commit"]["id"].as_str().unwrap();
    let log_url = format!("/{path}/-/refs/main/logs_tree/?format=json&ref_type=HEADS");
    let request_logs = |actor: &str| request(&base, &log_url, &["-H", actor]);
    let (status, logs) = request_logs(&owner);
    assert_eq!(status, 200, "{logs}");
    let rows: Value = serde_json::from_str(&logs).unwrap();
    assert_eq!(rows[0]["file_name"], "README.md");
    assert_eq!(rows[0]["commit"]["id"], commit);
    assert_eq!(rows[0]["commit_path"], format!("/{path}/-/commit/{commit}"));
    assert_eq!(rows[0]["commit_title_html"], "Add viewer fixture");
    assert_eq!(request_logs(&visitor).0, 404);

    let plain_url = format!("/{path}/-/blob/main/README.md?format=json&viewer=simple");
    let (status, plain) = request(&base, &plain_url, &["-H", &owner]);
    assert_eq!(status, 200);
    let plain: Value = serde_json::from_str(&plain).unwrap();
    let source_html = plain["html"].as_str().unwrap();
    assert!(source_html.contains("id=\"LC1\""));
    assert!(source_html.contains("&lt;script&gt;synthetic()&lt;/script&gt;"));
    assert_eq!(request(&base, &plain_url, &["-H", &visitor]).0, 404);

    let graph = |actor: &str, body: Value| {
        let payload = body.to_string();
        let (status, body) = request(&base, "/api/graphql", &["-H", actor, "--json", &payload]);
        assert_eq!(status, 200, "{body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let dismiss = json!({"query": "mutation { userCalloutCreate(input: {featureName: \"inline_blame_popover\"}) { errors userCallout { dismissedAt featureName } } }"});
    let saved = graph(&owner, dismiss.clone());
    let dismissed = &saved["data"]["userCalloutCreate"]["userCallout"];
    assert_eq!(dismissed["featureName"], "INLINE_BLAME_POPOVER", "{saved}");
    assert!(dismissed["dismissedAt"].as_str().is_some());
    assert_eq!(graph(&owner, dismiss), saved);
    let callouts =
        json!({"query": "{ currentUser { callouts { nodes { dismissedAt featureName } } } }"});
    assert_eq!(
        graph(&owner, callouts.clone())["data"]["currentUser"]["callouts"]["nodes"][0],
        *dismissed
    );
    assert_eq!(
        graph(&visitor, callouts)["data"]["currentUser"]["callouts"]["nodes"],
        json!([])
    );

    let hidden = |actor, ref_type| {
        let (status, body) = view(actor, ref_type);
        assert_eq!(status, 404, "{body}");
        assert!(!body.contains("Synthetic heading"));
    };
    hidden(&owner, "tags");
    hidden(&visitor, "heads");

    let id = api(&visitor, "GET", "/user", None, 200)["id"].clone();
    let members = format!("{scope}/members");
    api(
        &owner,
        "POST",
        &members,
        Some(json!({"user_id":id, "access_level":20})),
        201,
    );
    let (status, body) = view(&visitor, "heads");
    assert_eq!(status, 200, "{body}");
    assert_eq!(serde_json::from_str::<Value>(&body).unwrap(), rendered);
    assert_eq!(request_logs(&visitor), (200, logs));

    api(&owner, "DELETE", &format!("{members}/{id}"), None, 204);
    hidden(&visitor, "heads");
    assert_eq!(request_logs(&visitor).0, 404);
}

/// The `href` or `src` of the element that ends with `end`.
fn destination(html: &str, attribute: &str, end: &str) -> String {
    let before = &html[..html.find(end).unwrap_or_else(|| panic!("missing {end}"))];
    let start = before.rfind(&format!("{attribute}=\"")).unwrap() + attribute.len() + 2;
    let value = &before[start..];
    value[..value.find('"').unwrap_or(value.len())].replace("&amp;", "&")
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn signed_out_reader_follows_readme_links_from_every_repository_view() {
    const PNG: &[u8] = b"\x89PNG\r\n\x1a\nsynthetic";
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let bytes = checked(postgres.forge().args(["create-user", "owner"]));
    let token = std::str::from_utf8(&bytes).unwrap().trim();
    let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
    writeln!(headers, "PRIVATE-TOKEN: {token}").unwrap();
    let owner = format!("@{}", headers.path().display());
    let (_app, base) = serve(postgres.forge(), root);
    let post = |path: &str, data: Value| {
        let (status, body) = request(
            &base,
            &format!("/api/v4{path}"),
            &["-H", &owner, "--json", &data.to_string()],
        );
        assert_eq!(status, 201, "unexpected POST status");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let project = post(
        "/projects",
        json!({"name":"readme-links", "visibility":"public", "default_branch":"main",
               "initialize_with_readme":false}),
    );
    let scope = format!("/projects/{}", project["id"]);
    let path = project["path_with_namespace"].as_str().unwrap();
    let readme = "# Project\n\n[Install](#install) [Again](#install-1) [Translation](README.ru.md)\n\
                  [Tagged](README.ru.md?ref_type=tags&plain=1#top)\n\
                  [Guide](docs/guide.md#usage) [Folder](docs) [License](/LICENSE)\n\
                  [Above](../../../LICENSE) [Site](https://example.test/a) [Mail](mailto:a@example.test)\n\n\
                  ![Logo](docs/logo.png)\n\n## Install\n\n## Install\n\n\
                  ### [Linked](docs/guide.md)\n";
    let commit = |branch: &str, start: Option<&str>, label: &str| {
        let action = |file: &str, content: &str| {
            json!({"action": if start.is_some() { "update" } else { "create" },
                   "file_path":file, "content":content})
        };
        let mut actions = vec![
            action("README.md", readme),
            action("README.ru.md", &format!("Translation on {label}\n")),
            action("LICENSE", &format!("License on {label}\n")),
            action(
                "docs/guide.md",
                &format!(
                    "# Usage\n\nGuide on {label}. [Home](../README.ru.md) ![Logo](logo.png)\n"
                ),
            ),
        ];
        if start.is_none() {
            actions.push(json!({"action":"create", "file_path":"docs/logo.png",
                                "encoding":"base64", "content":STANDARD.encode(PNG)}));
        }
        // An unchanged README would make an empty update.
        if start.is_some() {
            actions.remove(0);
        }
        let mut body =
            json!({"branch":branch, "commit_message":"Add documents", "actions":actions});
        if let Some(start) = start {
            body["start_branch"] = json!(start);
        }
        post(&format!("{scope}/repository/commits"), body);
    };
    commit("main", None, "main");
    commit("topic/docs", Some("main"), "topic");

    // The tag also claims the path of every document in the `docs` folder of `main`.
    post(
        &format!("{scope}/repository/tags"),
        json!({"tag_name":"main/docs", "ref":"topic/docs"}),
    );

    let get = |path: &str| {
        let (status, body) = request(&base, path, &[]);
        assert_eq!(status, 200, "unexpected GET status");
        body
    };
    let rendered = |address: &str| {
        let body: Value = serde_json::from_str(&get(address)).unwrap();
        body["html"].as_str().unwrap().to_owned()
    };
    // CE's project and tree pages ask GraphQL for the address of the README.
    let listed = |reference: &str, file: &str| {
        let query = json!({
            "query": "query($path: ID!, $ref: String, $file: String!) {
                project(fullPath: $path) { repository {
                    blobs(paths: [$file], ref: $ref, refType: HEADS) { nodes { webPath } }
                } }
            }",
            "variables": {"path":path, "ref":reference, "file":file},
        });
        let (status, body) = request(&base, "/api/graphql", &["--json", &query.to_string()]);
        assert_eq!(status, 200, "unexpected GraphQL status");
        let body: Value = serde_json::from_str(&body).unwrap();
        let node = &body["data"]["project"]["repository"]["blobs"]["nodes"][0];
        let web_path = node["webPath"].as_str().unwrap();
        rendered(&format!("{web_path}&format=json&viewer=rich"))
    };
    let blob = |page: &str| rendered(&format!("{page}?format=json&viewer=rich"));
    let resolve = |page: &str, link: &str| {
        let url = Url::parse(&base).unwrap().join(page).unwrap();
        url.join(link).unwrap()
    };
    let read = |page: &str, link: &str, expected: &str| {
        let mut url = resolve(page, link);
        get(&url[Position::BeforePath..Position::AfterQuery]);
        url.query_pairs_mut()
            .append_pair("format", "json")
            .append_pair("viewer", "simple");
        let body = get(&url[Position::BeforePath..Position::AfterQuery]);
        assert!(body.contains(expected), "{expected}: wrong file");
    };
    let image = |page: &str, link: &str| {
        let url = resolve(page, link);
        let (status, bytes) = request_bytes(&base, &url[Position::BeforePath..], &[]);
        assert_eq!(status, 200, "unexpected image status");
        assert!(bytes == PNG, "wrong image");
    };

    let overview = format!("/{path}");
    // The CE router adds a slash when following a README fragment. A reload
    // fetches the overview first, then resolves the README through GraphQL.
    get(&format!("{overview}/#install"));
    assert!(listed("main", "README.md").contains(r#"<h2 id="user-content-install">"#));
    let main_tree = format!("/{path}/-/tree/main");
    let main_blob = format!("/{path}/-/blob/main/README.md");
    let topic_tree = format!("/{path}/-/tree/topic/docs");
    let topic_blob = format!("/{path}/-/blob/topic/docs/README.md");
    let tag_blob = format!("/{path}/-/blob/main/docs/README.md");
    for (page, html, reference, ref_type, label) in [
        (
            &overview,
            listed("main", "README.md"),
            "main",
            "heads",
            "main",
        ),
        (
            &main_tree,
            listed("main", "README.md"),
            "main",
            "heads",
            "main",
        ),
        (&main_blob, blob(&main_blob), "main", "heads", "main"),
        (
            &topic_tree,
            listed("topic/docs", "README.md"),
            "topic/docs",
            "heads",
            "topic",
        ),
        (
            &topic_blob,
            blob(&topic_blob),
            "topic/docs",
            "heads",
            "topic",
        ),
        (&tag_blob, blob(&tag_blob), "main/docs", "tags", "topic"),
    ] {
        get(page);
        let link = |text: &str| destination(&html, "href", &format!("\">{text}</a>"));
        for (text, file) in [
            ("Translation", "Translation"),
            ("Tagged", "Translation"),
            ("Guide", "Guide"),
            ("Linked", "Guide"),
            ("License", "License"),
            ("Above", "License"),
        ] {
            read(page, &link(text), &format!("{file} on {label}"));
        }
        image(page, &destination(&html, "src", "\" alt=\"Logo\""));

        let folder = resolve(page, &link("Folder"));
        let saved = root.join("folder-headers");
        let folder = &folder[Position::BeforePath..];
        let (status, headers, _) = request_with_headers(&base, folder, &[], &saved);
        assert_eq!(status, 302, "unexpected folder status");
        let tree = header_value(&headers, "location").unwrap();
        assert_eq!(
            tree,
            format!("/{path}/-/tree/{reference}/docs?ref_type={ref_type}")
        );
        get(tree);

        assert!(link("Tagged").ends_with(&format!("?plain=1&ref_type={ref_type}#top")));
        assert!(link("Guide").ends_with("#usage"));
        assert_eq!(link("Site"), "https://example.test/a");
        assert_eq!(link("Mail"), "mailto:a@example.test");
        for (text, slug) in [("Install", "install"), ("Again", "install-1")] {
            assert_eq!(link(text), format!("#{slug}"));
            let heading =
                format!(r##"<h2 id="user-content-{slug}"><a class="anchor" href="#{slug}""##);
            assert_eq!(html.matches(&heading).count(), 1, "{slug}");
        }
        assert!(
            html.contains(r##"<h3 id="user-content-linked"><a class="anchor" href="#linked""##)
        );
    }

    let html = listed("topic/docs", "docs/guide.md");
    for page in [
        format!("/{path}/-/tree/topic/docs/docs"),
        format!("/{path}/-/blob/topic/docs/docs/guide.md"),
    ] {
        read(
            &page,
            &destination(&html, "href", "\">Home</a>"),
            "Translation on topic",
        );
        image(&page, &destination(&html, "src", "\" alt=\"Logo\""));
    }

    post(
        &format!("{scope}/wikis"),
        json!({"title":"home", "content":"# Handbook\n\n## Setup\n\n## Setup\n"}),
    );
    let wiki = format!("/api/v4{scope}/wikis/home?render_html=true");
    let page: Value = serde_json::from_str(&get(&wiki)).unwrap();
    let html = page["content"].as_str().unwrap();
    for slug in ["handbook", "setup", "setup-1"] {
        assert!(
            html.contains(&format!(
                r##" id="user-content-{slug}"><a class="anchor" href="#{slug}""##
            )),
            "missing heading {slug}"
        );
    }
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn project_summary_links_load_safe_markdown_and_plain_readme_viewers() {
    use super::{Api, GitAccount};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_server, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"summary","visibility":"public","default_branch":"main"}),
    );
    let files = format!("/api/v4/projects/{}/repository/files", project["id"]);
    let summary =
        || api.get("/api/v4/projects?simple=true&search=summary")[0]["readme_url"].clone();
    assert!(summary().is_null());
    let preview = |filename: &str, viewer: &str| {
        let link = summary();
        let path = format!("/owner/summary/-/blob/main/{filename}");
        assert_eq!(link, format!("{base}{path}"));
        let (status, html) = request(&base, &path, &[]);
        assert_eq!(status, 200);
        assert!(
            html.contains("js-view-blob-app")
                && html.contains(&format!("data-blob-path=\"{filename}\""))
        );
        let (status, body) = request(&base, &format!("{path}?format=json&viewer={viewer}"), &[]);
        assert_eq!(status, 200);
        let view: Value = serde_json::from_str(&body).unwrap();
        let content = view["html"].as_str().unwrap();
        assert!(content.contains("&lt;script&gt;window.untrusted_readme=true&lt;/script&gt;"));
        assert!(!content.contains("<script"));
        content.to_owned()
    };
    let write = |name: &str, text: &str| {
        api.post(
            &format!("{files}/{name}"),
            json!({"branch":"main","commit_message":"Add project README",
            "content":format!("{text}\n\n<script>window.untrusted_readme=true</script>")}),
        );
    };
    write("readme.txt", "# A plain text edition");
    let plain = preview("readme.txt", "simple");
    assert!(plain.contains("A plain text edition"));
    let overview = preview("readme.txt", "rich");
    assert!(overview.contains("<pre># A plain text edition"));
    assert!(!overview.contains("<h1"));
    write("README.md", "# Seen by readers\n\nA safe README edition");
    let markdown = preview("README.md", "rich");
    assert!(
        markdown.contains("user-content-seen-by-readers")
            && markdown.contains("A safe README edition")
    );
    api.expect(
        "DELETE",
        &format!("{files}/README.md"),
        Some(json!({"branch":"main","commit_message":"Keep plain README"})),
        204,
    );
    assert_eq!(preview("readme.txt", "simple"), plain);
    assert_eq!(preview("readme.txt", "rich"), overview);
}
