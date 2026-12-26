use super::{Api, GitAccount, Postgres, serve};
use serde_json::{Value, json};

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn markdown_api_renders_gfm_and_names_a_missing_text() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let (_app, base) = serve(postgres.forge(), root.path());
    let owner = GitAccount::create(&postgres, root.path(), &base, "owner");
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"preview", "visibility":"private"}),
    );
    let render = |text: &str| {
        let request = json!({"gfm":true, "project":project["path_with_namespace"], "text":text});
        api.post("/api/v4/markdown", request)["html"]
            .as_str()
            .unwrap()
            .to_owned()
    };

    let table = render("| one | two |\n| --- | --- |\n| New | Updated |");
    assert!(table.contains("<th>one</th><th>two</th>"));
    assert!(table.contains("<td>New</td><td>Updated</td>"));
    let tasks = render("- [x] one\n- [ ] two");
    assert_eq!(tasks.matches(r#"type="checkbox""#).count(), 2);
    assert_eq!(tasks.matches(r#"checked="""#).count(), 1);
    assert!(render("~~local~~ paper").contains("<del>local</del> paper"));
    assert!(render("**local** paper").contains("<strong>local</strong>"));

    let body = api.expect("POST", "/api/v4/markdown", Some(json!({})), 400);
    let body: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(body, json!({"error":"text is missing"}));
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn markdown_api_links_only_readable_project_issues_in_gfm_prose() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let (_app, base) = serve(postgres.forge(), root.path());
    let owner = GitAccount::create(&postgres, root.path(), &base, "owner");
    let visitor = GitAccount::create(&postgres, root.path(), &base, "visitor");
    let api = Api::new(&base, &owner);
    let guest = Api::new(&base, &visitor);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"preview", "visibility":"private"}),
    );
    let path = &project["path_with_namespace"];
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let issues = format!("{scope}/issues");
    let first = api.post(&issues, json!({"title":"Calendar"}));
    assert_eq!(first["iid"], 1);
    let second = api.post(&issues, json!({"title":"Plans", "confidential":true}));
    let link = |issue: &Value| format!(r#"href="{}""#, issue["web_url"].as_str().unwrap());
    let markdown = "/api/v4/markdown";
    let render = |client: Api<'_>, request: Value| {
        client.post(markdown, request)["html"]
            .as_str()
            .unwrap()
            .to_owned()
    };
    let request = json!({"gfm":true,"project":path,"text":"See #1"});
    for _ in 0..2 {
        let html = render(api, request.clone());
        assert!(html.contains(&link(&first)), "{html}");
        assert!(html.contains(">#1</a>"));
    }
    for control in [
        json!({"gfm":true,"text":"See #1"}),
        json!({"gfm":false,"project":path,"text":"See #1"}),
        json!({"gfm":true,"project":path,"text":"`#1`\n\n    #1"}),
        json!({"gfm":true,"project":path,"text":"other/project#1 #1abc #999"}),
    ] {
        assert!(!render(api, control).contains("<a "));
    }
    let mixed = json!({"gfm":true,"project":path,
        "text":"#1 and #2 & <script> [#1](https://example.test/) ![#1](icon.png)"});
    let html = render(api, mixed.clone());
    assert_eq!(html.matches(&link(&first)).count(), 1);
    assert!(html.contains(&link(&second)));
    assert!(html.contains("&amp; &lt;script&gt;"));
    assert!(html.contains(r#"<a href="https://example.test/">#1</a>"#));
    assert!(html.contains(r##"alt="#1""##));

    guest.expect("POST", markdown, Some(request.clone()), 404);
    let id = guest.get("/api/v4/user")["id"].clone();
    api.post(
        &format!("{scope}/members"),
        json!({"user_id":id,"access_level":10}),
    );
    let html = render(guest, mixed);
    assert!(html.contains(&link(&first)));
    assert!(!html.contains(&link(&second)));
    assert!(html.contains(" and #2 "));
    api.expect("DELETE", &format!("{scope}/members/{id}"), None, 204);
    guest.expect("POST", markdown, Some(request), 404);
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn markdown_api_expands_gfm_emoji_with_and_without_project_context() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let (_app, base) = serve(postgres.forge(), root.path());
    let owner = GitAccount::create(&postgres, root.path(), &base, "owner");
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"preview", "visibility":"private"}),
    );
    api.post(
        &format!("/api/v4/projects/{}/issues", project["id"]),
        json!({"title":"Calendar"}),
    );
    let markdown = "/api/v4/markdown";
    let text = ":tada: Hello world! :100: #1";
    let mut request = json!({"text":text,"gfm":true});
    for with_project in [false, true] {
        if with_project {
            request["project"] = project["path_with_namespace"].clone();
        }
        let response = api.post(markdown, request.clone());
        let html = response["html"].as_str().unwrap();
        assert_eq!(html.matches("<gl-emoji ").count(), 2);
        for name in ["tada", "100"] {
            assert!(html.contains(&format!(r#"data-name="{name}""#)), "{html}");
            assert!(!html.contains(&format!(":{name}:")));
        }
        assert_eq!(html.contains(">#1</a>"), with_project);
    }
    let plain = api.post(markdown, json!({"text":text,"gfm":false}));
    assert_eq!(plain["html"], format!("<p>{text}</p>\n"));
}
