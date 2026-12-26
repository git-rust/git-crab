use super::{
    Postgres,
    deploy_keys::{api, auth_for},
    serve,
};
use serde_json::{Value, json};
use tempfile::NamedTempFile;

fn fixture(check: impl FnOnce(&str, &str, &str, &NamedTempFile, &NamedTempFile)) {
    let dir = tempfile::tempdir().unwrap();
    let db = Postgres::start(dir.path());
    let owner = auth_for(&db, "owner");
    let other = auth_for(&db, "outsider");
    let (_app, base) = serve(db.forge(), dir.path());
    let post = |path: &str, data| api(&base, path, &owner, "POST", Some(data), 201);
    let project = post(
        "/api/v4/projects",
        json!({
            "name":"history", "visibility":"private","default_branch":"main","initialize_with_readme":true
        }),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let change = post(
        &format!("{scope}/repository/commits"),
        json!({
            "branch":"feature", "start_branch":"main","commit_message":"Add guide",
            "actions":[{"action":"create","file_path":"docs/qa scenario.txt","content":"one\n"}]
        }),
    );
    check(
        &base,
        &scope,
        change["id"].as_str().unwrap(),
        &owner,
        &other,
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_detail_includes_legacy_and_detailed_merge_status() {
    fixture(|base, scope, _, owner, other| {
        let post = |path: &str, data: Value| api(base, path, owner, "POST", Some(data), 201);
        post(
            &format!("{scope}/repository/branches"),
            json!({"branch":"development","ref":"main"}),
        );
        let mr = post(
            &format!("{scope}/merge_requests"),
            json!({"title":"Update guide","source_branch":"feature","target_branch":"development"}),
        );
        let path = format!("{scope}/merge_requests/{}", mr["iid"]);
        api(base, &path, other, "GET", None, 404);
        let detail = api(base, &path, owner, "GET", None, 200);
        assert!(detail["detailed_merge_status"].is_string());
        assert!(matches!(
            detail["merge_status"].as_str(),
            Some("can_be_merged" | "cannot_be_merged" | "unchecked" | "checking")
        ));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn commit_discussions_include_flat_comments_and_keep_replies_together() {
    fixture(|base, scope, sha, owner, other| {
        let commit = format!("{scope}/repository/commits/{sha}");
        let url = format!("{commit}/discussions");
        let post = |path: &str, data: Value| api(base, path, owner, "POST", Some(data), 201);
        let get = |path: &str| api(base, path, owner, "GET", None, 200);
        post(
            &format!("{commit}/comments"),
            json!({"note":"Fixture note"}),
        );
        assert_eq!(
            get(&format!("{commit}/comments"))[0]["note"],
            "Fixture note"
        );
        let thread = post(&url, json!({"body":"Fixture discussion"}));
        let id = thread["id"].as_str().unwrap();
        let path = format!("{url}/{id}");
        assert_eq!(thread["individual_note"], false);
        assert_eq!(thread["notes"][0]["body"], "Fixture discussion");
        assert_eq!(thread["notes"][0]["noteable_type"], "Commit");
        assert_eq!(thread["notes"][0]["commit_id"], sha);
        assert_eq!(get(&path), thread);
        let list = get(&url);
        assert_eq!(list.as_array().unwrap().len(), 2);
        assert_eq!(list[0]["individual_note"], true);
        assert_eq!(list[0]["notes"][0]["body"], "Fixture note");
        assert_eq!(list[1], thread);
        api(base, &path, other, "GET", None, 404);
        let unrelated = format!("{scope}/repository/commits/main/discussions/{id}");
        api(base, &unrelated, owner, "GET", None, 404);
        api(
            base,
            &format!("{unrelated}/notes"),
            owner,
            "POST",
            Some(json!({"body":"wrong commit"})),
            404,
        );
        let reply = post(&format!("{path}/notes"), json!({"body":"reply"}));
        let note = format!("{path}/notes/{}", reply["id"]);
        let notes = format!("{path}/notes");
        assert_eq!(get(&notes), json!([thread["notes"][0], reply]));
        assert_eq!(get(&note), reply);
        api(base, &notes, other, "GET", None, 404);
        api(base, &note, other, "GET", None, 404);
        let wrong = format!("{unrelated}/notes/{}", reply["id"]);
        for method in ["GET", "DELETE"] {
            api(base, &wrong, owner, method, None, 404);
        }
        let peer = api(base, "/api/v4/user", other, "GET", None, 200);
        post(
            &format!("{scope}/members"),
            json!({"user_id":peer["id"],"access_level":20}),
        );
        api(base, &note, other, "DELETE", None, 403);
        assert_eq!(get(&note), reply);
        let edited = api(
            base,
            &note,
            owner,
            "PUT",
            Some(json!({"body":"updated"})),
            200,
        );
        assert_eq!(edited["body"], "updated");
        let updated = get(&path);
        assert_eq!(updated["notes"].as_array().unwrap().len(), 2);
        assert_eq!(updated["notes"][1], edited);
        assert_eq!(get(&format!("{url}?per_page=1&page=2")), json!([updated]));
        assert_eq!(get(&note), edited);
        api(base, &note, owner, "DELETE", None, 204);
        api(base, &note, owner, "GET", None, 404);
        api(base, &note, owner, "DELETE", None, 404);
        assert_eq!(get(&notes), thread["notes"]);
        assert_eq!(get(&path), thread);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn commit_merge_requests_distinguish_missing_unlinked_and_introduced_commits() {
    fixture(|base, scope, sha, owner, other| {
        let url =
            |reference: &str| format!("{scope}/repository/commits/{reference}/merge_requests");
        let get = |reference: &str| api(base, &url(reference), owner, "GET", None, 200);
        assert_eq!(get(sha), json!([]));
        api(base, &url(&"0".repeat(40)), owner, "GET", None, 404);
        api(base, &url(sha), other, "GET", None, 404);
        let second = api(
            base,
            &format!("{scope}/repository/commits"),
            owner,
            "POST",
            Some(json!({
                "branch":"feature", "commit_message":"Update guide",
                "actions":[{"action":"update","file_path":"docs/qa scenario.txt","content":"two\n"}]
            })),
            201,
        );
        let mr = api(
            base,
            &format!("{scope}/merge_requests"),
            owner,
            "POST",
            Some(json!({
                "title":"Review guide","source_branch":"feature","target_branch":"main"
            })),
            201,
        );
        for reference in [sha, second["id"].as_str().unwrap()] {
            let found = get(reference);
            assert_eq!(found.as_array().unwrap().len(), 1);
            assert_eq!(found[0]["iid"], mr["iid"]);
            assert_eq!(found[0]["title"], "Review guide");
        }
        assert_eq!(get("main"), json!([]));
        assert_eq!(
            api(
                base,
                &format!("{}?state=merged", url(sha)),
                owner,
                "GET",
                None,
                200
            ),
            json!([])
        );
        api(
            base,
            scope,
            owner,
            "PUT",
            Some(json!({"merge_requests_access_level":"disabled"})),
            200,
        );
        api(base, &url(sha), owner, "GET", None, 403);
    });
}
