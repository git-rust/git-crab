use super::{deploy_keys::api, paired::with_project, request};
use serde_json::{Value, json};
use tempfile::NamedTempFile;

fn me(base: &str, owner: &NamedTempFile) -> Value {
    api(base, "/api/v4/user", owner, "GET", None, 200)
}

fn anonymous(base: &str, path: &str) -> Value {
    let (status, body) = request(base, path, &[]);
    assert_eq!(status, 200);
    serde_json::from_str(&body).unwrap()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn personal_projects_by_id_or_username_respect_visibility() {
    with_project(json!({"visibility":"public"}), |base, owner, _, project| {
        let user = me(base, owner);
        let id = user["id"].to_string();
        let name = project["name"].as_str().unwrap();
        for key in [id.as_str(), user["username"].as_str().unwrap()] {
            let path = format!("/api/v4/users/{key}/projects?search={name}");
            assert_eq!(anonymous(base, &path)[0]["id"], project["id"]);
            assert_eq!(
                api(base, &path, owner, "GET", None, 200)[0]["id"],
                project["id"]
            );
            assert_eq!(anonymous(base, &format!("{path}-missing")), json!([]));
        }
    });
    with_project(
        json!({"visibility":"private"}),
        |base, owner, _, project| {
            let path = format!(
                "/api/v4/users/{}/projects?search={}",
                me(base, owner)["id"],
                project["name"].as_str().unwrap()
            );
            assert_eq!(anonymous(base, &path), json!([]));
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn starred_projects_follow_star_and_unstar() {
    with_project(json!({"visibility":"public"}), |base, owner, _, project| {
        let user = me(base, owner);
        let scope = format!("/api/v4/projects/{}", project["id"]);
        let saved = |key: &str| {
            anonymous(
                base,
                &format!(
                    "/api/v4/users/{key}/starred_projects?search={}",
                    project["name"].as_str().unwrap()
                ),
            )
        };
        let id = user["id"].to_string();
        assert_eq!(saved(&id), json!([]));
        api(
            base,
            &format!("{scope}/star"),
            owner,
            "POST",
            Some(json!({})),
            201,
        );
        assert_eq!(saved(&id)[0]["id"], project["id"]);
        assert_eq!(
            saved(user["username"].as_str().unwrap())[0]["id"],
            project["id"]
        );
        api(
            base,
            &format!("{scope}/unstar"),
            owner,
            "POST",
            Some(json!({})),
            201,
        );
        assert_eq!(saved(&id), json!([]));
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn starred_projects_distinguish_omitted_sort_from_null() {
    use super::{Postgres, deploy_keys::auth_for, serve};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let (_app, base) = serve(db.forge(), root.path());
    let post = |path: &str, body: Value| api(&base, path, &owner, "POST", Some(body), 201);
    let mut ids = Vec::new();
    for (name, path) in [("April", "path-b"), ("June", "path-c"), ("March", "path-a")] {
        let project = post(
            "/api/v4/projects",
            json!({"name":name,"path":path,"visibility":"private","default_branch":"main"}),
        );
        ids.push(project["id"].as_i64().unwrap());
    }
    assert!(ids.windows(2).all(|pair| pair[0] < pair[1]));
    for id in [ids[0], ids[2], ids[1]] {
        let starred = post(&format!("/api/v4/projects/{id}/star"), json!({}));
        assert_eq!(starred["id"], id);
    }

    // CE 19.6.2 defaults an omitted sort to NAME_ASC. Explicit null preserves ID_DESC.
    let query = r#"query($order: ProjectSort, $fallback: ProjectSort = ID_DESC, $clear: ProjectSort = null) {
        currentUser {
            selected: starredProjects(sort: $order) { nodes { path } }
            omitted: starredProjects { nodes { path } }
            cleared: starredProjects(sort: null) { nodes { path } }
            fallback: starredProjects(sort: $fallback) { nodes { path } }
            clear: starredProjects(sort: $clear) { nodes { path } }
        }
    }"#;
    let by_name = json!({"nodes":[{"path":"path-b"},{"path":"path-c"},{"path":"path-a"}]});
    let by_id = json!({"nodes":[{"path":"path-a"},{"path":"path-c"},{"path":"path-b"}]});
    for (variables, expected) in [
        (json!({"order":"NAME_ASC"}), &by_name),
        (json!({"order":"ID_DESC"}), &by_id),
        (json!({"order":null}), &by_id),
        (json!({}), &by_name),
    ] {
        let reply = api(
            &base,
            "/api/graphql",
            &owner,
            "POST",
            Some(json!({"query":query,"variables":variables})),
            200,
        );
        assert!(reply.get("errors").is_none(), "{reply}");
        let user = &reply["data"]["currentUser"];
        assert_eq!(&user["selected"], expected);
        assert_eq!(user["omitted"], by_name);
        assert_eq!(user["cleared"], by_id);
        assert_eq!(user["fallback"], by_id);
        assert_eq!(user["clear"], by_id);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn contributions_respect_issue_visibility() {
    with_project(
        json!({"visibility":"public"}),
        |base, owner, _, personal| {
            let user = me(base, owner);
            let group = api(
                base,
                "/api/v4/groups",
                owner,
                "POST",
                Some(json!({"name":"contrib","path":"contrib","visibility":"public"})),
                201,
            );
            let project = api(
                base,
                "/api/v4/projects",
                owner,
                "POST",
                Some(json!({"name":"book","namespace_id":group["id"],"visibility":"public"})),
                201,
            );
            let issue = |p: &Value, secret| {
                api(
                    base,
                    &format!("/api/v4/projects/{}/issues", p["id"]),
                    owner,
                    "POST",
                    Some(json!({"title":"Copper sample","confidential":secret})),
                    201,
                )
            };
            let path = format!("/api/v4/users/{}/contributed_projects", user["id"]);
            issue(personal, false);
            issue(&project, true);
            assert_eq!(anonymous(base, &path), json!([]));
            issue(&project, false);
            let rows = anonymous(base, &path);
            assert_eq!(rows.as_array().unwrap().len(), 1);
            assert_eq!(rows[0]["id"], project["id"]);
        },
    )
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn starrers_show_active_stars_only_to_project_readers() {
    with_project(
        json!({"visibility":"private"}),
        |base, owner, peer, project| {
            let scope = format!("/api/v4/projects/{}", project["id"]);
            let users = || api(base, &format!("{scope}/starrers"), owner, "GET", None, 200);
            assert_eq!(users(), json!([]));
            api(
                base,
                &format!("{scope}/star"),
                owner,
                "POST",
                Some(json!({})),
                201,
            );
            api(base, &format!("{scope}/starrers"), peer, "GET", None, 404);
            let rows = users();
            assert_eq!(rows[0]["user"]["id"], me(base, owner)["id"]);
            assert!(rows[0]["starred_since"].is_string());
            api(
                base,
                &format!("{scope}/unstar"),
                owner,
                "POST",
                Some(json!({})),
                201,
            );
            assert_eq!(users(), json!([]));
        },
    )
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn fetch_statistics_count_http_clones_once() {
    with_project(
        json!({"visibility":"public","initialize_with_readme":true}),
        |base, owner, _, project| {
            let route = format!("/api/v4/projects/{}/statistics", project["id"]);
            let stats = || api(base, &route, owner, "GET", None, 200);
            assert_eq!(request(base, &route, &[]).0, 401);
            assert_eq!(stats(), json!({"fetches":{"total":0,"days":[]}}));
            let root = tempfile::tempdir().unwrap();
            let url = format!(
                "{base}/{}.git",
                project["path_with_namespace"].as_str().unwrap()
            );
            super::checked(
                std::process::Command::new("git")
                    .env("GIT_CONFIG_GLOBAL", "/dev/null")
                    .env("GIT_TERMINAL_PROMPT", "0")
                    .current_dir(root.path())
                    .args(["-c", "protocol.version=2", "clone", &url, "clone"]),
            );
            let after = stats();
            assert_eq!(after["fetches"]["total"], 1);
            assert_eq!(after["fetches"]["days"][0]["count"], 1);
        },
    )
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn license_templates_paginate_and_fill_the_holder() {
    with_project(json!({}), |base, _, _, _| {
        let first = anonymous(base, "/api/v4/templates/licenses?per_page=3&page=1");
        let second = anonymous(base, "/api/v4/templates/licenses?per_page=3&page=2");
        assert_eq!(first.as_array().unwrap().len(), 3);
        assert_eq!(second.as_array().unwrap().len(), 3);
        assert_ne!(first[0]["key"], second[0]["key"]);
        let mit = anonymous(
            base,
            "/api/v4/templates/licenses/mit?fullname=Example%20Team",
        );
        assert_eq!(mit["name"], "MIT License");
        assert!(mit["content"].as_str().unwrap().contains("Example Team"));
        assert!(
            mit["permissions"]
                .as_array()
                .unwrap()
                .contains(&json!("commercial-use"))
        );
    })
}
