use super::{
    Postgres,
    deploy_keys::{api, auth_for},
    header_value, request, request_with_headers, serve,
};
use serde_json::{Value, json};
use std::net::TcpListener;

#[test]
#[ignore = "requires PostgreSQL, Git and curl or two disposable CE accounts"]
fn project_issues_omit_previous_link_beyond_the_last_page() {
    super::paired::with_project(
        json!({"visibility":"private"}),
        |base, owner, outsider, project| {
            let issues = format!("/api/v4/projects/{}/issues", project["id"]);
            for title in ["first", "second"] {
                api(
                    base,
                    &issues,
                    owner,
                    "POST",
                    Some(json!({"title":title})),
                    201,
                );
            }
            let page =
                |number| format!("{issues}?order_by=created_at&sort=asc&per_page=1&page={number}");
            api(base, &page(3), outsider, "GET", None, 404);
            let file = tempfile::NamedTempFile::new().unwrap();
            for (number, previous) in [(2, "1"), (3, "")] {
                let (status, headers, body) = request_with_headers(
                    base,
                    &page(number),
                    &["-H", &format!("@{}", owner.path().display())],
                    file.path(),
                );
                assert_eq!(status, 200);
                let rows: Vec<serde_json::Value> = serde_json::from_str(&body).unwrap();
                if number == 2 {
                    assert_eq!(rows.len(), 1);
                    assert_eq!(rows[0]["title"], "second");
                } else {
                    assert!(rows.is_empty());
                }
                assert_eq!(header_value(&headers, "X-Total-Pages"), Some("2"));
                assert_eq!(header_value(&headers, "X-Prev-Page"), Some(previous));
                let links = header_value(&headers, "Link").unwrap();
                assert!(links.contains("rel=\"first\"") && links.contains("rel=\"last\""));
                assert_eq!(links.contains("rel=\"prev\""), number == 2);
            }
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or two disposable CE accounts"]
fn project_issues_filter_iids_before_pagination() {
    super::paired::with_project(
        json!({"visibility":"private"}),
        |base, owner, outsider, project| {
            let path = format!("/api/v4/projects/{}/issues", project["id"]);
            let [first, second, third] = ["first", "second", "third"].map(|title| {
                api(
                    base,
                    &path,
                    owner,
                    "POST",
                    Some(json!({"title":title})),
                    201,
                )["iid"]
                    .as_i64()
                    .unwrap()
            });
            let one = format!("iids%5B%5D={second}");
            api(base, &format!("{path}?{one}"), outsider, "GET", None, 404);
            let several = format!("iids%5B%5D={third}&{one}&{one}");
            let file = tempfile::NamedTempFile::new().unwrap();
            let check = |query: &str, page: u32, total: &str, expected: &[i64]| {
                let (status, headers, body) = request_with_headers(
                    base,
                    &format!("{path}?order_by=created_at&sort=asc&per_page=1&page={page}{query}"),
                    &["-H", &format!("@{}", owner.path().display())],
                    file.path(),
                );
                assert_eq!(status, 200);
                assert_eq!(header_value(&headers, "X-Total"), Some(total));
                let rows: Vec<Value> = serde_json::from_str(&body).unwrap();
                let iids: Vec<_> = rows
                    .iter()
                    .map(|row| row["iid"].as_i64().unwrap())
                    .collect();
                assert_eq!(iids, expected);
            };
            check(&format!("&{one}"), 1, "1", &[second]);
            check("&iids%5B%5D=0", 1, "0", &[]);
            check(&format!("&{several}"), 1, "2", &[second]);
            check(&format!("&{several}"), 2, "2", &[third]);
            check(&format!("&iids={third},{second}"), 2, "2", &[third]);
            check("", 1, "3", &[first]);
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or two disposable CE accounts"]
fn sidebar_issue_without_iid_uses_the_most_recent_visible_issue() {
    super::paired::with_project(
        json!({"visibility":"public","issues_access_level":"enabled"}),
        |base, owner, peer, project| {
            let query = |user, iid| {
                let body = api(
                    base,
                    "/api/graphql",
                    user,
                    "POST",
                    Some(json!({
                        "query":r#"query sidebar($path: ID!, $iid: String) {
                            project(fullPath: $path) {
                                latest: issue { title }
                                selected: issue(iid: $iid) { title }
                            }
                        }"#,
                        "variables":{"path":project["path_with_namespace"],"iid":iid}
                    })),
                    200,
                );
                assert!(body.get("errors").is_none(), "{body}");
                body["data"]["project"].clone()
            };
            assert_eq!(query(owner, None), json!({"latest":null,"selected":null}));
            let issues = format!("/api/v4/projects/{}/issues", project["id"]);
            for (title, confidential) in [("public", false), ("secret", true)] {
                api(
                    base,
                    &issues,
                    owner,
                    "POST",
                    Some(json!({"title":title,"confidential":confidential})),
                    201,
                );
            }
            let secret = json!({"title":"secret"});
            let public = json!({"title":"public"});
            assert_eq!(
                query(owner, None),
                json!({"latest":secret,"selected":secret})
            );
            assert_eq!(
                query(owner, Some("1")),
                json!({"latest":secret,"selected":public})
            );
            assert_eq!(
                query(peer, None),
                json!({"latest":public,"selected":public})
            );
            for iid in ["2", "999", "invalid"] {
                assert_eq!(
                    query(peer, Some(iid)),
                    json!({"latest":public,"selected":null})
                );
            }
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or two disposable CE accounts"]
fn project_issue_relative_references_follow_the_issue_iid() {
    super::paired::with_project(
        json!({"visibility":"private"}),
        |base, owner, outsider, project| {
            let root = format!("/api/v4/projects/{}", project["id"].as_i64().unwrap());
            api(base, &root, outsider, "GET", None, 404);
            let issues = format!("{root}/issues");
            let path = project["path_with_namespace"].as_str().unwrap();
            let check = |row: &serde_json::Value| {
                let iid = row["iid"].as_i64().unwrap();
                let short = format!("#{iid}");
                let url = format!("{base}{issues}/{iid}");
                assert_eq!(
                    row["_links"],
                    json!({
                        "self": url,
                        "notes": format!("{url}/notes"),
                        "award_emoji": format!("{url}/award_emoji"),
                        "project": format!("{base}{root}"),
                        "closed_as_duplicate_of": null
                    })
                );
                assert_eq!(
                    row["web_url"],
                    format!("{base}/{path}/-/work_items/{}", row["iid"])
                );
                assert_eq!(row["references"]["relative"], short);
                assert_eq!(row["references"]["short"], short);
                assert_eq!(row["references"]["full"], format!("{path}{short}"));
            };
            for title in ["First", "Second"] {
                let created = api(
                    base,
                    &issues,
                    owner,
                    "POST",
                    Some(json!({"title":title})),
                    201,
                );
                let issue = format!("{issues}/{}", created["iid"]);
                api(base, &issue, outsider, "GET", None, 404);
                check(&created);
                check(&api(base, &issue, owner, "GET", None, 200));
                check(&api(
                    base,
                    &issue,
                    owner,
                    "PUT",
                    Some(json!({"state_event":"close"})),
                    200,
                ));
            }
            let listed = api(base, &issues, owner, "GET", None, 200);
            let rows = listed.as_array().unwrap();
            assert_eq!(rows.len(), 2);
            for row in rows {
                check(row);
            }
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_issue_user_agent_detail_checks_admin_before_empty_record() {
    use super::{Api, GitAccount, checked};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let guest = GitAccount::create(&db, root.path(), &base, "guest");
    let owner = Api::new(&base, &owner);
    let guest = Api::new(&base, &guest);
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"tracker","visibility":"private"}),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    owner.post(
        &format!("{path}/members"),
        json!({"username":"guest","access_level":10}),
    );
    let issue = owner.post(&format!("{path}/issues"), json!({"title":"Probe"}));
    let iid = issue["iid"].as_i64().unwrap();
    let detail = format!("{path}/issues/{iid}/user_agent_detail");
    let absent = format!("{path}/issues/{}/user_agent_detail", iid + 1);
    let error = |body: String, message: &str| {
        assert!(serde_json::from_str::<Value>(&body).unwrap() == json!({"message":message}));
    };

    let (status, body) = request(&base, &detail, &[]);
    assert_eq!(status, 401);
    error(body, "401 Unauthorized");
    for member in [guest, owner] {
        assert_eq!(member.get(&format!("{path}/issues/{iid}"))["iid"], iid);
        for target in [&detail, &absent] {
            error(member.expect("GET", target, None, 403), "403 Forbidden");
        }
    }

    checked(db.forge().args(["grant-instance-admin", "owner"]));
    error(
        owner.expect("GET", &detail, None, 404),
        "404 UserAgentDetail Not Found",
    );
    let missing = owner.expect("GET", &absent, None, 404);
    assert_ne!(
        serde_json::from_str::<Value>(&missing).unwrap()["message"],
        "404 UserAgentDetail Not Found"
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_levels_restrict_existing_items_and_new_reports_after_revocation_and_restart() {
    let dir = tempfile::tempdir().unwrap();
    let db = Postgres::start(dir.path());
    let owner = auth_for(&db, "tracker");
    let guest = auth_for(&db, "reporter");
    let peer = auth_for(&db, "outside");
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let start = || {
        let mut command = db.forge();
        command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
        serve(command, dir.path())
    };
    let (app, base) = start();
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({
            "name":"desk","visibility":"public","issues_access_level":"disabled",
            "initialize_with_readme":true
        })),
        201,
    );
    assert_eq!(project["issues_enabled"], false);
    assert_eq!(project["issues_access_level"], "disabled");
    let path = format!("/api/v4/projects/{}", project["id"]);
    let issues = format!("{path}/issues");
    let id = api(&base, "/api/v4/user", &guest, "GET", None, 200)["id"].clone();
    api(
        &base,
        &format!("{path}/members"),
        &owner,
        "POST",
        Some(json!({"user_id":id,"access_level":10})),
        201,
    );
    let set = |value| api(&base, &path, &owner, "PUT", Some(value), 200);
    let create = |user, code| {
        api(
            &base,
            &issues,
            user,
            "POST",
            Some(json!({"title":"kept"})),
            code,
        )
    };
    create(&owner, 403);
    api(
        &base,
        &path,
        &owner,
        "PUT",
        Some(json!({"issues_access_level":"public"})),
        400,
    );
    api(
        &base,
        &path,
        &peer,
        "PUT",
        Some(json!({"issues_access_level":"enabled"})),
        403,
    );
    let web = |kind| {
        request(
            &base,
            &format!("/tracker/desk/-/{kind}/new"),
            &["-H", &format!("@{}", owner.path().display())],
        )
        .0
    };
    assert_eq!(web("issues"), 404);
    assert_eq!(web("work_items"), 404);
    let tracker = format!("{path}/integrations/redmine");
    api(
        &base,
        &tracker,
        &owner,
        "PUT",
        Some(json!({
            "project_url":format!("{origin}/p"),
            "issues_url":format!("{origin}/issues/:id"),
            "new_issue_url":format!("{origin}/new"),"push_events":false
        })),
        200,
    );
    let render = || {
        api(
            &base,
            "/api/v4/markdown",
            &owner,
            "POST",
            Some(json!({
                "gfm":true,"text":"See #123 and `#124`","project":"tracker/desk"
            })),
            201,
        )["html"]
            .as_str()
            .unwrap()
            .to_owned()
    };
    assert!(render().contains(&format!("{origin}/issues/123")));
    assert!(!render().contains("/issues/124"));
    let enabled = set(json!({"issues_enabled":true}));
    assert_eq!(enabled["issues_access_level"], "enabled");
    assert!(!render().contains(&format!("{origin}/issues/123")));
    assert_eq!(create(&guest, 201)["iid"], 1);
    let private = set(json!({"issues_access_level":"private","issues_enabled":false}));
    assert_eq!(private["issues_enabled"], true);
    let verify = |base: &str, user: &tempfile::NamedTempFile, level: &str, visible: bool| {
        let expected = usize::from(visible);
        let meta = api(base, &path, user, "GET", None, 200);
        assert_eq!(meta["issues_enabled"], visible);
        assert_eq!(meta["issues_access_level"], level);
        assert_eq!(meta.get("open_issues_count").is_some(), visible);
        let list = api(base, &issues, user, "GET", None, 200);
        assert_eq!(list.as_array().unwrap().len(), expected);
        api(
            base,
            &format!("{issues}/1"),
            user,
            "GET",
            None,
            if visible { 200 } else { 404 },
        );
        api(
            base,
            &format!("{path}/boards"),
            user,
            "GET",
            None,
            if visible { 200 } else { 403 },
        );
        let token = format!("@{}", user.path().display());
        let canonical = "/tracker/desk/-/work_items/1";
        let legacy = request(
            base,
            "/tracker/desk/-/issues/1",
            &[
                "-H",
                &token,
                "--output",
                "/dev/null",
                "--write-out",
                "%{redirect_url}\n%{http_code}",
            ],
        );
        if visible {
            assert_eq!(legacy, (302, format!("{base}{canonical}")));
        } else {
            assert_eq!(legacy, (404, String::new()));
        }
        let direct = request(base, canonical, &["-H", &token]);
        assert_eq!(direct.0, if visible { 200 } else { 404 });
        let body = api(
            base,
            "/api/graphql",
            user,
            "POST",
            Some(json!({"query":r#"{
          project(fullPath:"tracker/desk") {
            issuesAccessLevel{stringValue} userPermissions{createIssue} openIssuesCount
            issues(first:1){nodes{title}} issue(iid:"1"){title} workItems(first:1){nodes{title}}
          }
        }"#})),
            200,
        );
        assert!(body.get("errors").is_none(), "{body}");
        let p = &body["data"]["project"];
        assert_eq!(p["issuesAccessLevel"]["stringValue"], level.to_uppercase());
        assert_eq!(p["userPermissions"]["createIssue"], visible);
        assert_eq!(p["openIssuesCount"], json!(visible.then_some(1)));
        assert_eq!(p["issue"]["title"].is_string(), visible);
        for key in ["issues", "workItems"] {
            assert_eq!(p[key]["nodes"].as_array().unwrap().len(), expected);
        }
    };
    let report = |base: &str, user: &tempfile::NamedTempFile| {
        api(
            base,
            "/api/graphql",
            user,
            "POST",
            Some(json!({
                "query":r#"mutation { createIssue(input:{projectPath:"tracker/desk",title:"GraphQL"}) { issue { iid title } errors } }"#
            })),
            200,
        )
    };
    verify(&base, &guest, "private", true);
    verify(&base, &peer, "private", false);
    api(
        &base,
        &format!("{path}/members/{id}"),
        &owner,
        "DELETE",
        None,
        204,
    );
    verify(&base, &guest, "private", false);
    create(&guest, 403);
    for (iid, code) in [(1, 403), (100, 403)] {
        api(
            &base,
            &format!("{issues}/{iid}"),
            &guest,
            "PUT",
            Some(json!({"title":"revoked"})),
            code,
        );
    }
    let denied = report(&base, &guest);
    assert!(denied["data"]["createIssue"].is_null());
    assert_eq!(denied["errors"][0]["path"], json!(["createIssue"]));
    set(json!({"issues_access_level":"disabled"}));
    verify(&base, &owner, "disabled", false);
    api(
        &base,
        &format!("{issues}/100"),
        &owner,
        "PUT",
        Some(json!({"title":"missing"})),
        404,
    );
    for user in [&owner, &guest] {
        api(&base, &format!("{issues}/1"), user, "DELETE", None, 403);
    }
    drop(app);
    let (_app, restarted) = start();
    verify(&restarted, &owner, "disabled", false);
    assert!(report(&restarted, &owner)["data"]["createIssue"].is_null());
    api(
        &restarted,
        &path,
        &owner,
        "PUT",
        Some(json!({"issues_access_level":"enabled"})),
        200,
    );
    verify(&restarted, &guest, "enabled", true);
    assert_eq!(
        report(&restarted, &guest)["data"]["createIssue"],
        json!({
            "issue":{"iid":"2","title":"GraphQL"},"errors":[]
        })
    );
    api(
        &restarted,
        &issues,
        &owner,
        "POST",
        Some(json!({"title":"secret","confidential":true})),
        201,
    );
    let meta = api(&restarted, &path, &owner, "GET", None, 200);
    assert_eq!(meta["open_issues_count"], 2);
    let body = api(
        &restarted,
        "/api/graphql",
        &owner,
        "POST",
        Some(
            json!({"query":r#"{project(fullPath:"tracker/desk"){openIssuesCount issues{count}}}"#}),
        ),
        200,
    );
    assert_eq!(
        body["data"]["project"],
        json!({"openIssuesCount":2,"issues":{"count":3}})
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or two disposable CE accounts"]
fn project_search_filters_before_pagination_even_without_repository_access() {
    super::paired::with_project(
        json!({"visibility":"private","initialize_with_readme":true}),
        |base, owner, peer, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            let encoded = project["path_with_namespace"]
                .as_str()
                .unwrap()
                .replace('/', "%2F");
            let project_path = format!("/api/v4/projects/{encoded}");
            let peer_id = api(base, "/api/v4/user", peer, "GET", None, 200)["id"].clone();
            for (title, description, confidential) in [
                ("Crimson first", "ordinary", false),
                ("Second", "One CRIMSON token", false),
                ("Crimson third", "crimson extra", false),
                ("Secret crimson", "private", true),
                ("Crimson crimson", "First", false),
                ("Unrelated", "no match", false),
            ] {
                api(
                    base,
                    &format!("{path}/issues"),
                    owner,
                    "POST",
                    Some(
                        json!({"title":title,"description":description,"confidential":confidential}),
                    ),
                    201,
                );
            }
            for (page, count, previous) in [(2, 3, "1"), (3, 0, "")] {
                let headers = tempfile::NamedTempFile::new().unwrap();
                let (code, response, body) = super::request_with_headers(
                    base,
                    &format!("{path}/issues?per_page=3&page={page}"),
                    &["-H", &format!("@{}", owner.path().display())],
                    headers.path(),
                );
                assert_eq!(code, 200);
                assert_eq!(
                    serde_json::from_str::<Vec<Value>>(&body).unwrap().len(),
                    count
                );
                assert_eq!(
                    super::header_value(&response, "x-prev-page"),
                    Some(previous)
                );
                let links = super::header_value(&response, "link").unwrap();
                assert_eq!(links.contains(r#"rel="prev""#), page == 2);
                for rel in ["first", "last"] {
                    assert!(links.contains(&format!(r#"rel="{rel}""#)));
                }
            }
            let search = |project: &str, user: &tempfile::NamedTempFile, query: &str, status| {
                api(
                    base,
                    &format!("{project}/search?scope=issues&search={query}"),
                    user,
                    "GET",
                    None,
                    status,
                )
            };
            let iids = |body: serde_json::Value| {
                body.as_array()
                    .unwrap()
                    .iter()
                    .map(|item| item["iid"].as_i64().unwrap())
                    .collect::<Vec<_>>()
            };
            let results = search(&project_path, owner, "CRIMSON", 200);
            let first = &results[0];
            assert_eq!(first["title"], "Crimson crimson");
            assert_eq!(first["type"], "ISSUE");
            assert_eq!(first["issue_type"], "issue");
            assert!(
                first["web_url"]
                    .as_str()
                    .unwrap()
                    .ends_with("/-/work_items/5")
            );
            assert_eq!(first["time_stats"]["time_estimate"], 0);
            assert_eq!(
                first["task_completion_status"],
                json!({"count":0,"completed_count":0})
            );
            assert_eq!(first["merge_requests_count"], 0);
            assert!(first.get("user_permissions").is_none() && first.get("references").is_none());
            assert_eq!(iids(results), [5, 4, 3, 2, 1]);
            for (query, expected) in [
                ("crimson+crimson", vec![5, 4, 3, 2, 1]),
                ("crim", vec![5, 4, 3, 2, 1]),
                ("rims", vec![]),
                ("first+crimson", vec![5, 1]),
                ("crimson&order_by=created_at&sort=asc", vec![1, 2, 3, 4, 5]),
                ("crimson&confidential=true", vec![4]),
                ("crimson&state=closed", vec![]),
                ("%232", vec![2]),
                ("tokens", vec![2]),
                ("absent", vec![]),
                ("c", vec![]),
            ] {
                assert_eq!(iids(search(&path, owner, query, 200)), expected, "{query}");
            }
            search(&path, peer, "crimson", 404);
            let set = |body| api(base, &path, owner, "PUT", Some(body), 200);
            set(json!({"visibility":"public"}));
            assert_eq!(
                request(
                    base,
                    &format!("{path}/search?scope=issues&search=crimson"),
                    &[]
                )
                .0,
                401
            );
            assert_eq!(iids(search(&path, peer, "crimson", 200)), [5, 3, 2, 1]);
            set(json!({"issues_access_level":"private"}));
            assert_eq!(search(&path, peer, "crimson", 200), json!([]));
            set(json!({"visibility":"private","issues_access_level":"enabled"}));
            api(
                base,
                &format!("{path}/members"),
                owner,
                "POST",
                Some(json!({"user_id":peer_id,"access_level":10})),
                201,
            );
            let headers = tempfile::NamedTempFile::new().unwrap();
            let (code, response) = request(
                base,
                &format!("{path}/search?scope=issues&search=crimson&per_page=2&page=2"),
                &[
                    "-H",
                    &format!("@{}", peer.path().display()),
                    "-D",
                    headers.path().to_str().unwrap(),
                ],
            );
            assert_eq!(code, 200);
            assert_eq!(iids(serde_json::from_str(&response).unwrap()), [2, 1]);
            let headers = std::fs::read_to_string(headers.path())
                .unwrap()
                .to_lowercase();
            assert!(headers.contains("x-search-type: basic"));
            assert!(headers.contains("x-prev-page: 1"));
            assert!(!headers.contains("x-total") && !headers.contains("rel=\"next\""));
            assert_eq!(
                search(&path, peer, "crimson&confidential=true", 200),
                json!([])
            );
            api(
                base,
                &format!("{path}/members/{peer_id}"),
                owner,
                "PUT",
                Some(json!({"access_level":40})),
                200,
            );
            assert_eq!(iids(search(&path, peer, "crimson", 200)), [5, 4, 3, 2, 1]);
            set(json!({"issues_access_level":"disabled"}));
            assert_eq!(search(&path, owner, "crimson", 200), json!([]));
            assert_eq!(search(&path, peer, "crimson", 200), json!([]));
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or two disposable CE accounts"]
fn issue_participants_use_iid_and_paginate_distinct_users() {
    super::paired::with_project(
        json!({"visibility":"private"}),
        |base, owner, peer, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            let me = api(base, "/api/v4/user", owner, "GET", None, 200);
            let other = api(base, "/api/v4/user", peer, "GET", None, 200);
            let member = api(
                base,
                &format!("{path}/members"),
                owner,
                "POST",
                Some(json!({"user_id":other["id"],"access_level":20})),
                201,
            );
            assert_eq!(member["access_level"], 20);
            let auth = format!("@{}", peer.path().display());
            super::wait_for(10, "reporter project access", || {
                let (code, body) = request(base, &path, &["-H", &auth]);
                (code == 200
                    && serde_json::from_str::<Value>(&body).is_ok_and(|p| p["id"] == project["id"]))
                .then_some(())
            });
            let issue = api(
                base,
                &format!("{path}/issues"),
                owner,
                "POST",
                Some(json!({"title":"Participants","assignee_ids":[other["id"]]})),
                201,
            );
            assert_eq!(issue["assignee"]["id"], other["id"]);
            let item = format!("{path}/issues/{}", issue["iid"]);
            let route = format!("{item}/participants");
            for body in ["First note", "Second note"] {
                api(
                    base,
                    &format!("{item}/notes"),
                    peer,
                    "POST",
                    Some(json!({"body":body})),
                    201,
                );
            }
            for user in [owner, peer] {
                let people = api(base, &route, user, "GET", None, 200);
                let people = people.as_array().unwrap();
                assert_eq!(people.len(), 2);
                for account in [&me, &other] {
                    let person = people.iter().find(|p| p["id"] == account["id"]).unwrap();
                    assert_eq!(person["name"], account["name"]);
                    assert_eq!(person["username"], account["username"]);
                    assert!(person["id"].as_i64().is_some_and(|id| id > 0));
                }
                let file = tempfile::NamedTempFile::new().unwrap();
                for page in 1..=3 {
                    let (status, headers, body) = request_with_headers(
                        base,
                        &format!("{route}?page={page}&per_page=1"),
                        &["-H", &format!("@{}", user.path().display())],
                        file.path(),
                    );
                    assert_eq!(status, 200);
                    assert_eq!(header_value(&headers, "X-Total"), Some("2"));
                    assert_eq!(header_value(&headers, "X-Total-Pages"), Some("2"));
                    let rows: Vec<Value> = serde_json::from_str(&body).unwrap();
                    assert_eq!(rows.len(), usize::from(page <= 2));
                    assert_eq!(
                        rows.first().map(|p| &p["id"]),
                        people.get(page - 1).map(|p| &p["id"])
                    );
                }
            }
            api(
                base,
                &format!("{path}/issues/99999/participants"),
                owner,
                "GET",
                None,
                404,
            );
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_participants_include_a_visible_note_author_without_assignment_or_mentions() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let reporter = auth_for(&db, "reporter");
    let (_app, base) = serve(db.forge(), root.path());
    let create = |path: &str, body| api(&base, path, &owner, "POST", Some(body), 201);
    let get = |path: &str, user| api(&base, path, user, "GET", None, 200);
    let group = create(
        "/api/v4/groups",
        json!({"name":"Team","path":"team","visibility":"private"}),
    );
    create(
        "/api/v4/projects",
        json!({"name":"sample","namespace_id":group["id"],"visibility":"private",
               "builds_access_level":"disabled"}),
    );
    let project = "/api/v4/projects/team%2Fsample";
    let owner_id = get("/api/v4/user", &owner)["id"].as_i64().unwrap();
    let reporter_id = get("/api/v4/user", &reporter)["id"].as_i64().unwrap();
    assert_ne!(owner_id, reporter_id);
    let grant = create(
        &format!("{project}/members"),
        json!({"user_id":reporter_id,"access_level":20}),
    );
    assert_eq!(grant["access_level"], 20);
    let issue = create(
        &format!("{project}/issues"),
        json!({"title":"Sample issue"}),
    );
    assert_eq!(issue["assignees"], json!([]));
    let item = format!("{project}/issues/{}", issue["iid"]);
    let note = api(
        &base,
        &format!("{item}/notes"),
        &reporter,
        "POST",
        Some(json!({"body":"A regular note"})),
        201,
    );
    assert_eq!(note["internal"], false);
    for viewer in [&owner, &reporter] {
        assert_eq!(get(&item, viewer)["author"]["id"], owner_id);
        let visible = get(&format!("{item}/notes/{}", note["id"]), viewer);
        assert_eq!(visible["author"]["id"], reporter_id);
        assert_eq!(visible["body"], "A regular note");
        let people = get(&format!("{item}/participants"), viewer);
        let people = people.as_array().unwrap();
        assert_eq!(people.len(), 2);
        for id in [owner_id, reporter_id] {
            assert!(people.iter().any(|person| person["id"] == id));
        }
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_participants_filter_internal_notes_and_recheck_membership() {
    let dir = tempfile::tempdir().unwrap();
    let db = Postgres::start(dir.path());
    let owner = auth_for(&db, "owner");
    let guest = auth_for(&db, "guestuser");
    let reporter = auth_for(&db, "reporter");
    let (_app, base) = serve(db.forge(), dir.path());
    // Allocate an issue elsewhere so the target's global ID differs from its IID.
    let public = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"another","visibility":"public"})),
        201,
    );
    let list = format!("/api/v4/projects/{}/issues", public["id"]);
    let first = api(
        &base,
        &list,
        &owner,
        "POST",
        Some(json!({"title":"Other project"})),
        201,
    );
    let (status, body) = request(&base, &format!("{list}/{}/participants", first["iid"]), &[]);
    assert_eq!(status, 200);
    let people: Vec<Value> = serde_json::from_str(&body).unwrap();
    assert_eq!(people.len(), 1);
    assert_eq!(people[0]["username"], "owner");
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"participants","visibility":"private"})),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let create = |confidential| {
        api(
            &base,
            &format!("{path}/issues"),
            &owner,
            "POST",
            Some(json!({"title":"Visibility","confidential":confidential})),
            201,
        )
    };
    let regular = create(false);
    assert_ne!(regular["id"], regular["iid"]);
    api(
        &base,
        &format!("{path}/issues/{}/participants", regular["id"]),
        &owner,
        "GET",
        None,
        404,
    );
    let secret = create(true);
    let item = format!("{path}/issues/{}", regular["iid"]);
    let route = format!("{item}/participants");
    api(&base, &route, &guest, "GET", None, 404);
    for (actor, level) in [(&guest, 10), (&reporter, 20)] {
        let user = api(&base, "/api/v4/user", actor, "GET", None, 200);
        api(
            &base,
            &format!("{path}/members"),
            &owner,
            "POST",
            Some(json!({"user_id":user["id"],"access_level":level})),
            201,
        );
    }
    let private = format!("{path}/issues/{}/participants", secret["iid"]);
    api(&base, &private, &guest, "GET", None, 404);
    api(&base, &private, &reporter, "GET", None, 200);
    let users = |actor: &tempfile::NamedTempFile| {
        let reply = api(&base, &route, actor, "GET", None, 200);
        let mut names: Vec<_> = reply
            .as_array()
            .unwrap()
            .iter()
            .map(|u| u["username"].as_str().unwrap().to_owned())
            .collect();
        names.sort();
        names
    };
    let note = |internal| {
        api(
            &base,
            &format!("{item}/notes"),
            &reporter,
            "POST",
            Some(json!({"body":"Update","internal":internal})),
            201,
        )
    };
    assert_eq!(note(true)["internal"], true);
    assert_eq!(users(&owner), ["owner", "reporter"]);
    assert_eq!(users(&guest), ["owner"]);
    assert_eq!(note(false)["internal"], false);
    assert_eq!(users(&guest), ["owner", "reporter"]);
    let id = api(&base, "/api/v4/user", &reporter, "GET", None, 200)["id"].clone();
    api(
        &base,
        &format!("{path}/members/{id}"),
        &owner,
        "DELETE",
        None,
        204,
    );
    api(&base, &route, &reporter, "GET", None, 404);
    assert_eq!(users(&owner), ["owner"]);
    assert_eq!(users(&guest), ["owner"]);
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or two disposable CE accounts"]
fn project_issue_type_tracks_the_stored_kind_after_edit() {
    super::paired::with_project(
        json!({"visibility":"private"}),
        |base, owner, outsider, project| {
            let issues = format!("/api/v4/projects/{}/issues", project["id"]);
            let created = api(
                base,
                &issues,
                owner,
                "POST",
                Some(json!({"title":"Investigate outage"})),
                201,
            );
            let issue = format!("{issues}/{}", created["iid"]);
            api(base, &issue, outsider, "GET", None, 404);
            assert_eq!(created["issue_type"], "issue");
            assert_eq!(created["type"], "ISSUE");

            let edited = api(
                base,
                &issue,
                owner,
                "PUT",
                Some(json!({"issue_type":"incident"})),
                200,
            );
            let saved = api(base, &issue, owner, "GET", None, 200);
            let listed = api(base, &issues, owner, "GET", None, 200);
            for row in [&edited, &saved, &listed[0]] {
                assert_eq!(row["id"], created["id"]);
                assert_eq!(row["issue_type"], "incident");
                assert_eq!(row["type"], "INCIDENT");
            }
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or two disposable CE accounts"]
fn issue_search_counts_visible_unmerged_closing_references() {
    check_closing_references(ReviewChange::Description);
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or two disposable CE accounts"]
fn issue_search_follows_retargeting_a_closed_merge_request() {
    check_closing_references(ReviewChange::ClosedTarget);
}

enum ReviewChange {
    Description,
    ClosedTarget,
}

fn check_closing_references(change: ReviewChange) {
    super::paired::with_project(
        json!({"visibility":"private","default_branch":"main","initialize_with_readme":true,
               "builds_access_level":"disabled","merge_requests_access_level":"enabled"}),
        |base, owner, reader, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            let create = |suffix: &str, body: Value| {
                api(
                    base,
                    &format!("{path}/{suffix}"),
                    owner,
                    "POST",
                    Some(body),
                    201,
                )
            };
            let user = api(base, "/api/v4/user", reader, "GET", None, 200);
            create("members", json!({"user_id":user["id"],"access_level":20}));
            let first = create("issues", json!({"title":"Reference target"}));
            let other = create("issues", json!({"title":"Mention only"}));
            let check = |expected: u64| {
                for role in [owner, reader] {
                    for (word, issue, count) in [
                        ("Reference", &first, expected),
                        ("Mention", &other, 0),
                        ("Reference", &first, expected),
                    ] {
                        let query = format!("{path}/search?scope=issues&search={word}");
                        let hit = api(base, &query, role, "GET", None, 200);
                        assert_eq!(hit.as_array().unwrap().len(), 1);
                        assert_eq!(hit[0]["id"], issue["id"]);
                        assert_eq!(hit[0]["state"], "opened");
                        assert_eq!(hit[0]["merge_requests_count"].as_u64(), Some(count));
                    }
                }
            };
            check(0);
            let head = create(
                "repository/commits",
                json!({
                    "branch":"topic","start_branch":"main","commit_message":"Add work",
                    "actions":[{"action":"create","file_path":"work","content":"one"}]
                }),
            );
            let linked = format!("Closes #{}\n\nSee #{}", first["iid"], other["iid"]);
            let mr = create(
                "merge_requests",
                json!({
                    "title":"Related work","source_branch":"topic","target_branch":"main","description":linked
                }),
            );
            let item = format!("{path}/merge_requests/{}", mr["iid"]);
            super::wait_for(30, "prepared merge request", || {
                let row = api(base, &item, owner, "GET", None, 200);
                if row["prepared_at"].is_string() && row["diff_refs"]["head_sha"] == head["id"] {
                    return Some(());
                }
                std::thread::sleep(std::time::Duration::from_millis(400));
                None
            });
            let direct_path = format!("{item}/closes_issues");
            let mention = json!({"description":format!("See #{}",first["iid"])});
            let steps = match change {
                ReviewChange::Description => vec![
                    (None, 1),
                    (Some(mention), 0),
                    (Some(json!({"description":linked})), 1),
                    (Some(json!({"state_event":"close"})), 1),
                    (Some(json!({"state_event":"reopen"})), 1),
                ],
                ReviewChange::ClosedTarget => {
                    create(
                        "repository/branches",
                        json!({"branch":"release","ref":"main"}),
                    );
                    vec![
                        (None, 1),
                        (Some(json!({"state_event":"close"})), 1),
                        (Some(json!({"target_branch":"release"})), 1),
                        (Some(json!({"target_branch":"main"})), 1),
                        (Some(json!({"state_event":"reopen"})), 1),
                        (Some(mention), 0),
                        (Some(json!({"state_event":"close"})), 0),
                        (Some(json!({"target_branch":"release"})), 0),
                    ]
                }
            };
            for (edit, expected) in steps {
                if let Some(edit) = edit {
                    let target = edit.get("target_branch").cloned();
                    let row = api(base, &item, owner, "PUT", Some(edit), 200);
                    if let Some(target) = target {
                        assert_eq!(row["target_branch"], target);
                        assert_eq!(row["state"], "closed");
                        if target == "release" && expected == 1 {
                            let member = format!("{path}/members/{}", user["id"]);
                            let visible = api(base, &direct_path, reader, "GET", None, 200);
                            assert_eq!(visible[0]["id"], first["id"]);
                            api(base, &member, owner, "DELETE", None, 204);
                            api(base, &direct_path, reader, "GET", None, 404);
                            create("members", json!({"user_id":user["id"],"access_level":20}));
                        }
                    }
                }
                let direct = api(base, &direct_path, owner, "GET", None, 200);
                assert_eq!(direct.as_array().unwrap().len() as u64, expected);
                if expected == 1 {
                    assert_eq!(direct[0]["id"], first["id"]);
                }
                check(expected);
            }
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_issue_statistics_count_visible_issues_across_states() {
    use super::{Api, GitAccount};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let peer = GitAccount::create(&db, root.path(), &base, "peer");
    let owner = Api::new(&base, &owner);
    let peer = Api::new(&base, &peer);
    let project = |name| {
        let row = owner.post(
            "/api/v4/projects",
            json!({"name":name,"visibility":"private"}),
        );
        format!("/api/v4/projects/{}", row["id"])
    };
    let path = project("desk");
    let other = project("other");
    owner.post(&format!("{other}/issues"), json!({"title":"Unrelated"}));

    let issues = format!("{path}/issues");
    let regular = owner.post(&issues, json!({"title":"Regular"}));
    owner.post(&issues, json!({"title":"Restricted","confidential":true}));
    let stats = format!("{path}/issues_statistics");
    let encoded = "/api/v4/projects/owner%2Fdesk/issues_statistics";
    let counts = |user: Api<'_>, route: &str, query: &str, opened: i64, closed: i64| {
        let response = user.get(&format!("{route}{query}"));
        assert_eq!(
            response["statistics"]["counts"],
            json!({"all":opened + closed,"opened":opened,"closed":closed})
        );
    };
    counts(owner, &stats, "", 2, 0);
    owner.put(
        &format!("{issues}/{}", regular["iid"]),
        json!({"state_event":"close"}),
    );
    counts(owner, encoded, "?state=closed", 1, 1);
    counts(owner, &stats, "?search=Regular", 0, 1);

    let members = format!("{path}/members");
    let id = peer.get("/api/v4/user")["id"].as_i64().unwrap();
    owner.post(&members, json!({"user_id":id,"access_level":10}));
    counts(peer, encoded, "", 0, 1);
    counts(peer, &stats, "?confidential=true", 0, 0);
    owner.put(&format!("{members}/{id}"), json!({"access_level":20}));
    counts(peer, &stats, "", 1, 1);
    counts(peer, encoded, "?confidential=true", 1, 0);
    counts(peer, encoded, "?scope=created_by_me", 0, 0);
    peer.expect("GET", &format!("{other}/issues_statistics"), None, 404);
}
