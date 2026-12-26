use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    request, serve,
};
use serde_json::json;
use std::process::Command;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn workspace_autocomplete_limits_results_to_current_memberships() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "autowner");
    let reader = auth_for(&db, "autreader");
    let guest = auth_for(&db, "autguest");
    let (_app, base) = serve(db.forge(), root.path());
    let create = |path, data| api(&base, path, &owner, "POST", Some(data), 201);
    let group = create(
        "/api/v4/groups",
        json!({"name":"tools","path":"tools","visibility":"private"}),
    );
    let project = create(
        "/api/v4/projects",
        json!({"name":"docs","namespace_id":group["id"],"visibility":"private"}),
    );
    let reader_id = api(&base, "/api/v4/user", &reader, "GET", None, 200)["id"].clone();
    let guest_id = api(&base, "/api/v4/user", &guest, "GET", None, 200)["id"].clone();
    let members = format!("/api/v4/groups/{}/members", group["id"]);
    create(&members, json!({"user_id":reader_id,"access_level":20}));
    create(
        &format!("/api/v4/projects/{}/members", project["id"]),
        json!({"user_id":guest_id, "access_level":10}),
    );
    checked(Command::new("psql").args([
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE accounts SET display_name='Cedar Elm', primary_email='hidden@example.test'
         WHERE username='autguest'",
    ]));
    let list = |search: &str| {
        let query = r#"query ($search: String!, $isProject: Boolean = true) {
            skipped: group(fullPath:"tools") @skip(if:$isProject) { id }
            group(fullPath:"tools") { users:autocompleteUsers(search:$search) { ...Person } }
            project(fullPath:"tools/docs") {
                users:autocompleteUsers(search:$search) {
                    __typename compositeIdentityEnforced ...Person ...Status
                }
            }
        }
        fragment Person on User { id username name webPath avatarUrl webUrl status { availability } }
        fragment Status on AutocompletedUser { id }"#;
        let body = json!({"query":query,"variables":{"search":search}});
        let reply = api(&base, "/api/graphql", &reader, "POST", Some(body), 200);
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"].clone()
    };
    let all = list("");
    assert!(all.get("skipped").is_none(), "{all}");
    for scope in ["group", "project"] {
        assert_eq!(all[scope]["users"].as_array().unwrap().len(), 3, "{all}");
    }
    let guest_result = list("cedAR");
    let person = &guest_result["project"]["users"][0];
    assert_eq!(person["__typename"], "AutocompletedUser");
    assert_eq!(person["username"], "autguest");
    assert_eq!(person["webPath"], "/autguest");
    assert_eq!(guest_result["group"]["users"][0]["id"], person["id"]);
    assert_eq!(list("hidden@example.test")["project"]["users"], json!([]));
    assert_eq!(list("%")["group"]["users"], json!([]));
    let headers = format!("@{}", owner.path().display());
    assert_eq!(
        request(
            &base,
            &format!("{members}/{reader_id}"),
            &["-H", &headers, "-X", "DELETE"]
        )
        .0,
        204
    );
    assert_eq!(list("aut"), json!({"group":null,"project":null}));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn basic_search_branch_options_are_recent_scoped_and_agree_with_review_counts() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let other = auth_for(&db, "outsider");
    let (_app, base) = serve(db.forge(), root.path());
    let create = |path: &str, data| api(&base, path, &owner, "POST", Some(data), 201);
    let project = create(
        "/api/v4/projects",
        json!({
            "name":"branch-search","visibility":"private","default_branch":"main","initialize_with_readme":true
        }),
    );
    let id = &project["id"];
    let scope = format!("/api/v4/projects/{id}");
    for branch in ["alpha", "zulu/docs+v2"] {
        create(
            &format!("{scope}/repository/commits"),
            json!({
                "branch":branch,"start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide.txt","content":branch}]
            }),
        );
        create(
            &format!("{scope}/merge_requests"),
            json!({
                "title":format!("Review {branch}"),"source_branch":branch,"target_branch":"main"
            }),
        );
    }
    let get = |url: &str| api(&base, url, &owner, "GET", None, 200);
    let endpoint = |side: &str| format!("/-/autocomplete/merge_request_{side}_branches.json");
    for side in ["source", "target"] {
        let path = endpoint(side);
        api(&base, &path, &owner, "GET", None, 400);
        let scoped = format!("{path}?project_id={id}");
        assert_eq!(api(&base, &scoped, &other, "GET", None, 200), json!([]));
        assert_eq!(get(&format!("{scoped}&search=unknown")), json!([]));
    }
    let source = format!("{}?project_id={id}", endpoint("source"));
    let target = format!("{}?project_id={id}", endpoint("target"));
    assert_eq!(
        get(&source),
        json!([{"title":"zulu/docs+v2"},{"title":"alpha"}])
    );
    assert_eq!(
        get(&format!("{source}&search=DOCS%2Bv2")),
        json!([{"title":"zulu/docs+v2"}])
    );
    assert_eq!(get(&target), json!([{"title":"main"}]));
    let header = format!("@{}", owner.path().display());
    let query = format!("project_id={id}&scope=merge_requests&state=opened&search=Review");
    for (filter, count) in [
        ("source_branch=zulu%2Fdocs%2Bv2", 1),
        ("target_branch=main", 2),
    ] {
        let rest = get(&format!("{scope}/merge_requests?{filter}"));
        let reviews = rest.as_array().unwrap();
        assert_eq!(reviews.len(), count);
        let url = format!("/search?{query}&{filter}");
        let sidebar = format!("/search/count?{query}&{filter}");
        assert_eq!(get(&sidebar)["count"], count.to_string());
        api(&base, &sidebar, &other, "GET", None, 404);
        for _ in 0..2 {
            let (code, html) = request(&base, &url, &["-H", &header]);
            assert_eq!(code, 200);
            assert!(html.contains(filter));
            assert_eq!(html.matches("class=\"search-result-row ").count(), count);
            for row in reviews {
                assert!(html.contains(&format!(
                    "href=\"/owner/branch-search/-/merge_requests/{}\"",
                    row["iid"]
                )));
            }
        }
    }
    api(
        &base,
        &scope,
        &owner,
        "PUT",
        Some(json!({"merge_requests_access_level":"disabled"})),
        200,
    );
    assert_eq!(get(&source), json!([]));
    assert_eq!(get(&target), json!([]));
    assert_eq!(
        get(&format!("/search/count?{query}&target_branch=main"))["count"],
        "0"
    );
}
