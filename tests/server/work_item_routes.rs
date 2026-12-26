use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::fs;

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn work_item_aliases_preserve_queries_and_private_namespace_access() {
    let root = tempfile::Builder::new()
        .prefix("work-items-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let token = |user: &str| {
        String::from_utf8(checked(postgres.forge().args(["create-user", user])))
            .unwrap()
            .trim()
            .to_owned()
    };
    let authorization = |name: &str, credential: &str| {
        let file = root.path().join(name);
        fs::write(&file, format!("Authorization: {credential}\n")).unwrap();
        format!("@{}", file.display())
    };
    let owner = token("owner");
    let owner_api = authorization("owner-api", &format!("Bearer {owner}"));
    let owner_web = authorization(
        "owner-web",
        &format!("Basic {}", STANDARD.encode(format!("owner:{owner}"))),
    );
    let outsider = token("outsider");
    let outsider_web = authorization(
        "outsider-web",
        &format!("Basic {}", STANDARD.encode(format!("outsider:{outsider}"))),
    );

    let (_app, base) = serve(postgres.forge(), root.path());
    let post = |path: &str, input: Value| {
        let input = input.to_string();
        let (status, body) = request(
            &base,
            &format!("/api/v4{path}"),
            &["--header", &owner_api, "--json", &input],
        );
        assert_eq!(status, 201, "unexpected creation status");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let group = post(
        "/groups",
        json!({"name": "team", "path": "team", "visibility": "private"}),
    );
    let child = post(
        "/groups",
        json!({"name": "sub", "path": "sub", "parent_id": group["id"]}),
    );
    let project = post(
        "/projects",
        json!({"name": "demo", "namespace_id": child["id"]}),
    );
    let project_api = format!("/projects/{}", project["id"]);
    let milestone = post(
        &format!("{project_api}/milestones"),
        json!({"title": "Release checkpoint"}),
    );
    let issue = post(
        &format!("{project_api}/issues"),
        json!({"title": "Private task", "confidential": true, "milestone_id": milestone["id"]}),
    );

    post(
        &format!("{project_api}/issues"),
        json!({"title": "Private task without milestone"}),
    );
    let filtered = |route: &str, credential: &str| {
        let query = "scope=all&search=Private%20task&milestone=Release%20checkpoint";
        let (status, body) = request(
            &base,
            &format!("/api/v4/{route}?{query}"),
            &["--header", credential],
        );
        assert_eq!(status, 200, "unexpected list status");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let listed = filtered("issues", &owner_api);
    assert_eq!(listed.as_array().unwrap().len(), 1);
    assert_eq!(listed[0]["id"], issue["id"]);
    assert_eq!(
        filtered("issues_statistics", &owner_api)["statistics"]["counts"],
        json!({"all": 1, "opened": 1, "closed": 0})
    );
    assert_eq!(filtered("issues", &outsider_web), json!([]));

    let detail = format!("/{}", issue["iid"]);
    let edit = format!("{detail}?edit=true");
    let scope = "/team/sub/demo/-";
    assert_eq!(
        issue["web_url"],
        format!("{base}{scope}/work_items{detail}")
    );

    let visit = |path: &str, credentials: &str| {
        request(
            &base,
            path,
            &[
                "--header",
                credentials,
                "--location",
                "--output",
                "/dev/null",
                "--write-out",
                "%{url_effective}\n%{http_code}",
            ],
        )
    };
    for alias in ["work_items", "issues"] {
        let path = format!("{scope}/{alias}");
        for suffix in ["", "?state=closed&search=r+%26+d", "/new", &detail, &edit] {
            assert_eq!(
                visit(&format!("{path}{suffix}"), &owner_web),
                (200, format!("{base}{scope}/work_items{suffix}")),
                "{alias}{suffix}"
            );
        }
        for (suffix, actor) in [
            ("/new", &outsider_web),
            (detail.as_str(), &outsider_web),
            ("/999999", &owner_web),
            ("/0", &owner_web),
        ] {
            assert_eq!(
                visit(&format!("{path}{suffix}"), actor).0,
                404,
                "{alias}{suffix}"
            );
        }
    }

    let public = post(
        "/projects",
        json!({"name": "public", "visibility": "public", "initialize_with_readme": true,
               "merge_requests_access_level": "enabled"}),
    );
    let public_project = format!("/projects/{}", public["id"]);
    let public_issues = format!("/projects/{}/issues", public["id"]);
    let regular = post(&public_issues, json!({"title": "Public task"}));
    let confidential = post(
        &public_issues,
        json!({"title": "Confidential task", "confidential": true}),
    );
    let api = format!("/api/v4{public_issues}/{}", regular["iid"]);
    let (status, body) = request(&base, &api, &[]);
    assert_eq!(status, 200);
    let public_issue: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(public_issue["issue_type"], "issue");
    post(
        &format!("{public_issues}/{}/notes", regular["iid"]),
        json!({"body": "Public note"}),
    );
    let canonical = format!("/owner/public/-/work_items/{}", regular["iid"]);
    assert_eq!(public_issue["web_url"], format!("{base}{canonical}"));
    let legacy = format!("/owner/public/-/issues/{}", regular["iid"]);
    let (status, page) = request(&base, &format!("{legacy}?tab=activity"), &["--location"]);
    assert_eq!(status, 200);
    assert!(page.contains("user-logged-out"));
    assert!(page.contains(r#"data-page="projects:work_items:show""#));
    assert!(!page.contains("current_user_id"));
    let (status, page) = request(&base, &canonical, &[]);
    assert_eq!(status, 200);
    assert!(page.contains("user-logged-out"));
    assert!(page.contains(r#"data-page="projects:work_items:show""#));
    assert!(!page.contains("current_user_id"));
    for path in [
        format!("/owner/public/-/work_items/{}", confidential["iid"]),
        format!("{scope}/work_items{detail}"),
        format!("/api/v4{public_issues}/{}/activity", confidential["iid"]),
    ] {
        assert_eq!(request(&base, &path, &[]).0, 404);
    }
    let (status, activity) = request(&base, &format!("{api}/activity"), &[]);
    assert_eq!(status, 200);
    let notes: Value = serde_json::from_str(&activity).unwrap();
    assert_eq!(notes[0]["body"], "Public note");

    post(
        &format!("{public_project}/repository/branches"),
        json!({"branch": "proposal", "ref": "main"}),
    );
    post(
        &format!("{public_project}/repository/files/proposal.txt"),
        json!({"branch": "proposal", "content": "Proposal", "commit_message": "Add proposal"}),
    );
    let review = post(
        &format!("{public_project}/merge_requests"),
        json!({"title": "Public change <em>", "source_branch": "proposal", "target_branch": "main"}),
    );
    post(
        &format!("{public_issues}/{}/notes", regular["iid"]),
        json!({"body": format!("Development reference !{}", review["iid"])}),
    );
    let (status, related) = request(&base, &format!("{api}/related_merge_requests"), &[]);
    let related: Value = serde_json::from_str(&related).unwrap();
    assert_eq!(status, 200);
    assert_eq!(related[0]["iid"], review["iid"]);
    assert_eq!(
        request(
            &base,
            &format!(
                "/api/v4{public_issues}/{}/related_merge_requests",
                confidential["iid"]
            ),
            &[],
        )
        .0,
        404
    );
    let review_path = format!("/owner/public/-/merge_requests/{}", review["iid"]);
    let (status, review_page) = request(&base, &review_path, &[]);
    assert_eq!(status, 200);
    assert!(review_page.contains(r#"data-testid="title-content">Public change &lt;em&gt;</h1>"#));
    assert!(!review_page.contains("Public change <em>"));
    for level in ["private", "disabled", "enabled"] {
        let payload = json!({"merge_requests_access_level": level}).to_string();
        assert_eq!(
            request(
                &base,
                &format!("/api/v4{public_project}"),
                &[
                    "--header",
                    &owner_api,
                    "--request",
                    "PUT",
                    "--json",
                    &payload
                ],
            )
            .0,
            200,
            "{level}"
        );
        let (related_status, links) = request(&base, &format!("{api}/related_merge_requests"), &[]);
        assert_eq!(related_status, 200);
        let links: Value = serde_json::from_str(&links).unwrap();
        let expected = if level == "enabled" {
            assert_eq!(links[0]["iid"], review["iid"]);
            200
        } else {
            assert_eq!(links, json!([]));
            404
        };
        assert_eq!(request(&base, &review_path, &[]).0, expected, "{level}");
    }
    assert_eq!(
        request(&base, "/team/sub/demo/-/merge_requests/1", &[]).0,
        404
    );
    assert_eq!(
        request(
            &base,
            &format!("/api/v4{public_project}/merge_requests/{}", review["iid"]),
            &[
                "--request",
                "PUT",
                "--json",
                r#"{"title":"Anonymous edit"}"#
            ],
        )
        .0,
        401
    );

    let (status, _) = request(
        &base,
        &format!("{api}/notes"),
        &["--json", r#"{"body":"Anonymous note"}"#],
    );
    assert_eq!(status, 401);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl or a disposable local CE pair"]
fn project_issue_rest_does_not_add_client_permission_hints() {
    use super::{deploy_keys::api, paired::with_project};

    if let Ok(url) = std::env::var("FORGE_TEST_CE_URL") {
        assert!(
            url.trim_end_matches('/')
                .strip_prefix("http://127.0.0.1:")
                .and_then(|port| port.parse::<u16>().ok())
                .is_some_and(|port| port > 0)
        );
    }

    with_project(
        json!({"visibility":"private","issues_access_level":"enabled"}),
        |base, owner, peer, project| {
            let path = format!("/api/v4/projects/{}/issues", project["id"]);
            let post = |title: &str| {
                api(
                    base,
                    &path,
                    owner,
                    "POST",
                    Some(json!({"title":title})),
                    201,
                )
            };
            let check = |row: &Value| {
                assert!(row["iid"].is_i64() && row["title"].is_string());
                assert!(row.get("user_permissions").is_none());
            };
            let first = post("Verify guide");
            check(&first);
            let detail = format!("{path}/{}", first["iid"]);
            api(base, &detail, peer, "GET", None, 404);
            let reader = api(base, "/api/v4/user", peer, "GET", None, 200);
            api(
                base,
                &format!("/api/v4/projects/{}/members", project["id"]),
                owner,
                "POST",
                Some(json!({"user_id":reader["id"],"access_level":20})),
                201,
            );
            check(&api(base, &detail, peer, "GET", None, 200));
            for (event, state) in [("close", "closed"), ("reopen", "opened")] {
                let item = api(
                    base,
                    &detail,
                    owner,
                    "PUT",
                    Some(json!({"state_event":event})),
                    200,
                );
                check(&item);
                assert_eq!(item["state"], state);
            }
            let current = api(base, &detail, owner, "GET", None, 200);
            check(&current);
            assert_eq!(current["state"], "opened");
            let second = post("Check permissions");
            check(&second);
            let mut observed = Vec::new();
            for page in [1, 2] {
                let items = api(
                    base,
                    &format!("{path}?scope=all&per_page=1&page={page}"),
                    owner,
                    "GET",
                    None,
                    200,
                );
                assert_eq!(items.as_array().unwrap().len(), 1);
                check(&items[0]);
                observed.push(items[0]["id"].as_i64().unwrap());
            }
            observed.sort_unstable();
            let mut expected = [
                first["id"].as_i64().unwrap(),
                second["id"].as_i64().unwrap(),
            ];
            expected.sort_unstable();
            assert_eq!(observed, expected);
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn issue_edits_recheck_reporter_access_and_public_authorship() {
    let root = tempfile::Builder::new()
        .prefix("reporter-assignment-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let credential = |user: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", user]))).unwrap();
        let file = root.path().join(user);
        fs::write(&file, format!("Authorization: Bearer {}\n", token.trim())).unwrap();
        format!("@{}", file.display())
    };
    let owner = credential("owner");
    let direct = credential("direct");
    let inherited = credential("inherited");
    let outsider = credential("outsider");
    let (_app, base) = serve(postgres.forge(), root.path());

    let call = |actor: &str, method: &str, endpoint: &str, input: Option<Value>, expected| {
        let body = input.map(|value| value.to_string());
        let mut args = vec!["--header", actor, "--request", method];
        if let Some(body) = &body {
            args.extend(["--json", body]);
        }
        let (status, response) = request(&base, &format!("/api/v4{endpoint}"), &args);
        assert_eq!(status, expected, "unexpected {method} status");
        serde_json::from_str::<Value>(&response).unwrap_or(Value::Null)
    };
    let post = |path: &str, input: Value| call(&owner, "POST", path, Some(input), 201);
    let group = post(
        "/groups",
        json!({"name":"team","path":"team","visibility":"private"}),
    );
    let child = post(
        "/groups",
        json!({"name":"nested","path":"nested","parent_id":group["id"]}),
    );
    let project = post(
        "/projects",
        json!({"name":"reporter","namespace_id":child["id"],"visibility":"private"}),
    );
    let scope = format!("/projects/{}", project["id"]);
    let ids = [&owner, &direct, &inherited].map(|actor| {
        call(actor, "GET", "/user", None, 200)["id"]
            .as_i64()
            .unwrap()
    });
    post(
        &format!("{scope}/members"),
        json!({"user_id":ids[1],"access_level":20}),
    );
    post(
        &format!("/groups/{}/members", group["id"]),
        json!({"user_id":ids[2],"access_level":20}),
    );
    let create_issue = |confidential| {
        let issue = post(
            &format!("{scope}/issues"),
            json!({"title":"Ordinary fixture","description":"Description to keep","confidential":confidential}),
        );
        format!("{scope}/issues/{}", issue["iid"])
    };
    let issue = create_issue(false);
    let write =
        |actor: &str, path: &str, fields, status| call(actor, "PUT", path, Some(fields), status);
    for actor in [&direct, &inherited] {
        assert_eq!(
            write(actor, &issue, json!({"assignee_id":ids[0]}), 200)["assignee"]["id"],
            ids[0]
        );
        assert!(write(actor, &issue, json!({"assignee_ids":[]}), 200)["assignee"].is_null());
        let changed = write(actor, &issue, json!({"title":"Reporter title"}), 200);
        assert_eq!(changed["title"], "Reporter title");
        assert_eq!(changed["description"], "Description to keep");
        assert!(changed["assignee"].is_null());
        assert_eq!(
            call(&owner, "GET", &issue, None, 200)["title"],
            "Reporter title"
        );
        let combined = write(
            actor,
            &issue,
            json!({"title":"Reporter title and assignment","assignee_id":ids[0]}),
            200,
        );
        assert_eq!(combined["title"], "Reporter title and assignment");
        assert_eq!(combined["description"], "Description to keep");
        assert_eq!(combined["assignee"]["id"], ids[0]);
        let persisted = call(&owner, "GET", &issue, None, 200);
        assert_eq!(persisted["title"], combined["title"]);
        assert_eq!(persisted["assignee"], combined["assignee"]);
        let cleared = write(
            actor,
            &issue,
            json!({"title":"Ordinary fixture","assignee_id":0}),
            200,
        );
        assert_eq!(cleared["title"], "Ordinary fixture");
        assert!(cleared["assignee"].is_null());
    }

    for actor in [&direct, &inherited] {
        let target = create_issue(false);
        let mixed = json!({
            "title":"Changed title","description":"Changed description","assignee_id":ids[0],
            "add_labels":["Test label"],"due_date":"2031-02-01","state_event":"close"
        });
        write(actor, &target, mixed, 200);
        let saved = call(&owner, "GET", &target, None, 200);
        assert_eq!(saved["title"], "Changed title");
        assert_eq!(saved["description"], "Changed description");
        assert_eq!(saved["state"], "closed");
        assert_eq!(saved["assignee"]["id"], ids[0]);
        assert_eq!(saved["labels"], json!(["Test label"]));
        assert_eq!(saved["due_date"], "2031-02-01");
    }
    let outsider_id = call(&outsider, "GET", "/user", None, 200)["id"]
        .as_i64()
        .unwrap();
    let assigned = write(&owner, &issue, json!({"assignee_id":ids[0]}), 200);
    for fields in [
        json!({"assignee_id":0,"title":""}),
        json!({"assignee_id":0,"title":"x".repeat(256)}),
        json!({"assignee_id":outsider_id,"title":"Changed title"}),
        json!({"assignee_id":i64::MAX,"title":"Changed title"}),
    ] {
        write(&direct, &issue, fields, 400);
        let after = call(&owner, "GET", &issue, None, 200);
        assert_eq!(after["title"], assigned["title"]);
        assert_eq!(after["assignee"], assigned["assignee"]);
    }
    write(&owner, &issue, json!({"assignee_id":0}), 200);

    let confidential = create_issue(true);
    write(&direct, &confidential, json!({"assignee_id":ids[0]}), 200);
    write(
        &inherited,
        &confidential,
        json!({"title":"Confidential edit"}),
        200,
    );
    let saved = call(&owner, "GET", &confidential, None, 200);
    assert_eq!(saved["title"], "Confidential edit");
    assert_eq!(saved["assignee"]["id"], ids[0]);
    assert_eq!(saved["confidential"], true);
    for target in [&issue, &confidential] {
        write(
            &outsider,
            target,
            json!({"title":"Denied","assignee_id":ids[0]}),
            404,
        );
    }

    let other = create_issue(false);
    let ready = std::sync::Barrier::new(2);
    std::thread::scope(|threads| {
        threads.spawn(|| {
            ready.wait();
            write(&direct, &issue, json!({"assignee_id":ids[2]}), 200);
        });
        threads.spawn(|| {
            ready.wait();
            write(&inherited, &other, json!({"assignee_id":ids[1]}), 200);
        });
    });

    call(&owner, "POST", &format!("{scope}/archive"), None, 201);
    write(&direct, &issue, json!({"assignee_id":0}), 403);
    write(
        &direct,
        &issue,
        json!({"title":"Changed title","assignee_id":0}),
        403,
    );
    assert_eq!(
        call(&owner, "GET", &issue, None, 200)["assignee"]["id"],
        ids[2]
    );
    call(&owner, "POST", &format!("{scope}/unarchive"), None, 201);

    let owned = call(
        &direct,
        "POST",
        &format!("{scope}/issues"),
        Some(json!({"title":"Private author"})),
        201,
    );
    let owned = format!("{scope}/issues/{}", owned["iid"]);
    call(
        &owner,
        "DELETE",
        &format!("{scope}/members/{}", ids[1]),
        None,
        204,
    );
    write(&direct, &owned, json!({"title":"No access"}), 404);
    write(
        &direct,
        &confidential,
        json!({"description":"No access"}),
        404,
    );
    assert_eq!(
        call(&owner, "GET", &owned, None, 200)["title"],
        "Private author"
    );
    write(&direct, &issue, json!({"assignee_id":ids[0]}), 404);
    write(
        &direct,
        &issue,
        json!({"title":"Changed title","assignee_id":ids[0]}),
        404,
    );
    call(
        &owner,
        "DELETE",
        &format!("/groups/{}/members/{}", group["id"], ids[2]),
        None,
        204,
    );
    let remaining = call(&owner, "GET", &issue, None, 200)["assignee"].clone();
    write(&inherited, &issue, json!({"assignee_id":ids[0]}), 404);
    write(
        &inherited,
        &issue,
        json!({"title":"Changed title","assignee_id":ids[0]}),
        404,
    );
    assert_eq!(
        call(&owner, "GET", &issue, None, 200)["assignee"],
        remaining
    );
    assert_eq!(
        call(&owner, "GET", &issue, None, 200)["title"],
        "Ordinary fixture"
    );

    let public = post(
        "/projects",
        json!({"name":"public-author","visibility":"public"}),
    );
    let public = format!("/projects/{}", public["id"]);
    let member = format!("{public}/members/{}", ids[1]);
    post(
        &format!("{public}/members"),
        json!({"user_id":ids[1],"access_level":20}),
    );
    let targets = [false, true].map(|secret| {
        let created = call(
            &direct,
            "POST",
            &format!("{public}/issues"),
            Some(json!({"title":"My issue","confidential":secret})),
            201,
        );
        (secret, format!("{public}/issues/{}", created["iid"]))
    });
    call(&owner, "DELETE", &member, None, 204);
    for (secret, target) in targets {
        let edit = json!({
            "title":"Author edit","description":"Body","state_event":"close",
            "confidential":!secret,"issue_type":"incident","assignee_id":ids[0],
            "labels":["Ignored"],"due_date":"2031-02-01"
        });
        write(&direct, &target, edit, 200);
        write(
            &outsider,
            &target,
            json!({"title":"Denied"}),
            if secret { 404 } else { 403 },
        );
        let saved = call(&owner, "GET", &target, None, 200);
        assert_eq!(saved["title"], "Author edit");
        assert_eq!(saved["description"], "Body");
        assert_eq!(saved["state"], "closed");
        assert_eq!(saved["confidential"], secret);
        assert_eq!(saved["issue_type"], "issue");
        assert_eq!(saved["labels"], json!([]));
        assert!(saved["assignee"].is_null() && saved["due_date"].is_null());
        // The author can still change text but cannot set metadata or delete the issue.
        // Check the actual operation after removal from the project.
        call(&direct, "DELETE", &target, None, 404);
        let after = call(&direct, "GET", &target, None, 200);
        assert!(after.get("user_permissions").is_none());
        assert_eq!(after["title"], "Author edit");
    }
    call(&owner, "GET", &member, None, 404);
}
