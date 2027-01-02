use super::{
    Postgres,
    deploy_keys::{api, auth_for},
    serve,
};
use serde_json::{Value, json};
use tempfile::NamedTempFile;

fn fixture(check: impl FnOnce(&str, &str, &str, &NamedTempFile, &NamedTempFile)) {
    fixture_with_db(|_, base, scope, sha, owner, other| check(base, scope, sha, owner, other));
}

fn fixture_with_db(
    check: impl FnOnce(&Postgres, &str, &str, &str, &NamedTempFile, &NamedTempFile),
) {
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
        &db,
        &base,
        &scope,
        change["id"].as_str().unwrap(),
        &owner,
        &other,
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn commit_create_action_without_content_writes_an_empty_file() {
    fixture(|base, scope, _, owner, other| {
        let commits = format!("{scope}/repository/commits");
        let commit = |actor: &NamedTempFile, action: &str, path: &str, content: Option<&str>| {
            let mut form = url::form_urlencoded::Serializer::new(String::new());
            form.append_pair("branch", "main")
                .append_pair("commit_message", "Add new file")
                .append_pair("actions[][action]", action)
                .append_pair("actions[][file_path]", path);
            if let Some(text) = content {
                form.append_pair("actions[][content]", text);
            }
            let header = format!("@{}", actor.path().display());
            super::request(base, &commits, &["-H", &header, "--data", &form.finish()]).0
        };
        let read = |name: &str| {
            let file = format!("{scope}/repository/files/{name}?ref=main");
            api(base, &file, owner, "GET", None, 200)
        };
        assert_eq!(commit(owner, "create", "filled", Some("one\n")), 201);
        assert_eq!(read("filled")["content"], "b25lCg==");
        assert_eq!(commit(other, "create", "empty", None), 404);
        assert_eq!(commit(owner, "create", "empty", None), 201);
        let empty = read("empty");
        assert_eq!(empty["size"], 0);
        assert_eq!(empty["content"], "");
        assert_eq!(commit(owner, "create", "empty", None), 400);
        assert_eq!(read("empty")["blob_id"], empty["blob_id"]);
        assert_eq!(commit(owner, "update", "filled", None), 400);
        assert_eq!(read("filled")["content"], "b25lCg==");
    });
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
        assert_eq!(thread["resolvable"], false);
        assert!(thread.get("resolved").is_none());
        assert_eq!(thread["notes"][0]["body"], "Fixture discussion");
        assert_eq!(thread["notes"][0]["noteable_type"], "Commit");
        assert_eq!(thread["notes"][0]["commit_id"], sha);
        assert_eq!(get(&path), thread);
        let list = get(&url);
        assert_eq!(list.as_array().unwrap().len(), 2);
        assert_eq!(list[0]["individual_note"], true);
        assert_eq!(list[0]["resolvable"], false);
        assert!(list[0].get("resolved").is_none());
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

fn web(
    base: &str,
    path: &str,
    auth: &NamedTempFile,
    data: Option<&str>,
    expected: u16,
) -> (String, String) {
    let header = format!("@{}", auth.path().display());
    let mut args = vec!["-H", &header];
    if let Some(data) = data {
        args.extend(["--data", data]);
    }
    let response_headers = NamedTempFile::new().unwrap();
    let (observed, headers, body) =
        super::request_with_headers(base, path, &args, response_headers.path());
    assert_eq!(observed, expected, "{path} returned {body}");
    (headers, body)
}

fn review_branch(
    base: &str,
    owner: &NamedTempFile,
    sha: &str,
    action: &str,
    branch: &str,
    description: Option<&str>,
) -> String {
    let path = format!("/owner/history/-/commit/{sha}/{action}");
    let mut form = format!("start_branch={branch}&create_merge_request=true");
    if description.is_some() {
        form.push_str("&copy_merge_request_description=on");
    }
    let (headers, _) = web(base, &path, owner, Some(&form), 303);
    let source = format!("{}-{}", action.replace('_', "-"), &sha[..8]);
    let url = headers
        .lines()
        .find_map(|line| {
            let (key, value) = line.split_once(": ")?;
            key.eq_ignore_ascii_case("location").then_some(value)
        })
        .unwrap();
    assert!(
        url.starts_with("/owner/history/-/merge_requests/new?"),
        "{url}"
    );
    assert!(url.contains(&format!("merge_request%5Bsource_branch%5D={source}")));
    assert!(url.contains(&format!("merge_request%5Btarget_branch%5D={branch}")));
    let (_, page) = web(base, url, owner, None, 200);
    assert!(page.contains(&source));
    if let Some(text) = description {
        assert!(url.contains("cherry_picked_merge_request_id="));
        assert!(page.contains(text));
    }
    web(base, &path, owner, Some(&form), 400);
    source
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn commit_options_apply_cherry_pick_and_revert_on_separate_review_branches() {
    fixture(|base, scope, sha, owner, other| {
        let path = format!("/owner/history/-/commit/{sha}");
        let pick = format!("{path}/cherry_pick");
        let revert = format!("{path}/revert");
        let get = |url: &str| {
            api(
                base,
                &format!("{scope}/repository/{url}"),
                owner,
                "GET",
                None,
                200,
            )
        };
        let head = |branch: &str| get(&format!("branches/{branch}"))["commit"]["id"].clone();
        let original = head("main");
        let form = "start_branch=main&create_merge_request=true";
        web(base, &pick, other, Some(form), 404);
        let peer = api(base, "/api/v4/user", other, "GET", None, 200);
        api(
            base,
            &format!("{scope}/members"),
            owner,
            "POST",
            Some(json!({"user_id":peer["id"],"access_level":20})),
            201,
        );
        for viewer in [owner, other] {
            let allowed = viewer.path() == owner.path();
            for _ in 0..2 {
                let (_, html) = web(base, &path, viewer, None, 200);
                for action in ["cherry-pick", "revert"] {
                    assert!(html.contains(&format!("data-can-{action}=\"{allowed}\"")));
                    assert_eq!(
                        html.contains(&format!("class=\"js-{action}-commit-modal\"")),
                        allowed
                    );
                }
                for ext in ["patch", "diff"] {
                    assert!(html.contains(&format!("{path}.{ext}")));
                }
            }
        }
        web(base, &pick, other, Some(form), 403);
        web(base, &revert, other, Some("start_branch=feature"), 403);
        web(
            base,
            &pick,
            owner,
            Some(&format!("{form}&target_project_id=-1")),
            404,
        );
        web(
            base,
            &pick,
            owner,
            Some("start_branch=feature&create_merge_request=true"),
            400,
        );
        let (_, names) = web(
            base,
            "/owner/history/-/refs?only_branches=true&search=feat",
            owner,
            None,
            200,
        );
        assert_eq!(
            serde_json::from_str::<Value>(&names).unwrap(),
            json!(["feature"])
        );
        let picked = review_branch(base, owner, sha, "cherry_pick", "main", None);
        let reverted = review_branch(base, owner, sha, "revert", "feature", None);
        assert_eq!(
            get(&format!("commits/{picked}"))["parent_ids"],
            json!([original])
        );
        assert_eq!(
            get(&format!("commits/{reverted}"))["parent_ids"],
            json!([sha])
        );
        let file = "files/docs%2Fqa%20scenario.txt";
        assert_eq!(get(&format!("{file}?ref={picked}"))["content"], "b25lCg==");
        api(
            base,
            &format!("{scope}/repository/{file}?ref={reverted}"),
            owner,
            "GET",
            None,
            404,
        );
        assert_eq!(head("main"), original);
        assert_eq!(head("feature"), sha);
        api(base, &format!("{scope}/archive"), owner, "POST", None, 201);
        let (_, html) = web(base, &path, owner, None, 200);
        assert!(html.contains("data-can-revert=\"false\""));
        web(base, &revert, owner, Some("start_branch=feature"), 403);
        assert_eq!(head("feature"), sha);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merged_request_offers_a_cherry_pick_of_the_recorded_result_to_writers() {
    fixture(|base, scope, sha, owner, other| {
        let post = |path: &str, data: Value| {
            api(
                base,
                &format!("{scope}/{path}"),
                owner,
                "POST",
                Some(data),
                201,
            )
        };
        let head = |branch: &str| {
            api(
                base,
                &format!("{scope}/repository/branches/{branch}"),
                owner,
                "GET",
                None,
                200,
            )["commit"]["id"]
                .clone()
        };
        let initial = head("main");
        post(
            "repository/branches",
            json!({"branch":"development","ref":"main"}),
        );
        let description = "Copy the guide to the release branch";
        let mr = post(
            "merge_requests",
            json!({"source_branch":"feature","target_branch":"development","title":"Update guide","description":description}),
        );
        let path = format!("/owner/history/-/merge_requests/{}", mr["iid"]);
        let widget = |user: &NamedTempFile| {
            let (_, body) = web(base, &format!("{path}/widget.json"), user, None, 200);
            let value: Value = serde_json::from_str(&body).unwrap();
            value["current_user"]["can_cherry_pick_on_current_merge_request"]
                .as_bool()
                .unwrap()
        };
        assert!(!widget(owner));
        let merged = api(
            base,
            &format!("{scope}/merge_requests/{}/merge", mr["iid"]),
            owner,
            "PUT",
            Some(json!({"sha":sha,"should_remove_source_branch":false})),
            200,
        );
        assert_eq!(merged["state"], "merged");
        let result = merged["merge_commit_sha"].as_str().unwrap();
        assert_eq!(head("development"), result);
        let peer = api(base, "/api/v4/user", other, "GET", None, 200);
        post("members", json!({"user_id":peer["id"],"access_level":20}));
        for _ in 0..2 {
            let (_, html) = web(base, &path, owner, None, 200);
            assert!(html.contains("js-cherry-pick-commit-modal"));
            assert!(html.contains(&format!("/owner/history/-/commit/{result}/cherry_pick")));
            assert!(widget(owner));
            let (_, html) = web(base, &path, other, None, 200);
            assert!(!html.contains("js-cherry-pick-commit-modal"));
            assert!(!widget(other));
        }
        let picked = review_branch(
            base,
            owner,
            result,
            "cherry_pick",
            "main",
            Some(description),
        );
        let file = api(
            base,
            &format!("{scope}/repository/files/docs%2Fqa%20scenario.txt?ref={picked}"),
            owner,
            "GET",
            None,
            200,
        );
        assert_eq!(file["content"], "b25lCg==");
        assert_eq!(head("main"), initial);
        assert_eq!(head("feature"), sha);
        assert_eq!(head("development"), result);
        api(base, &format!("{scope}/archive"), owner, "POST", None, 201);
        assert!(!widget(owner));
    });
}

fn get_error(base: &str, path: &str, auth: &NamedTempFile, expected: u16) -> Value {
    let (status, body) =
        super::request(base, path, &["-H", &format!("@{}", auth.path().display())]);
    assert_eq!(status, expected);
    serde_json::from_str(&body).expect("JSON API error")
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn invalid_commit_filters_report_parameter_errors() {
    fixture(|base, scope, sha, owner, _| {
        let path = format!("{scope}/repository/commits?ref_name=feature");
        for (invalid, message) in [
            ("since=invalid-date", "since is invalid"),
            ("until=invalid-date", "until is invalid"),
            ("order=created_at", "order does not have a valid value"),
        ] {
            assert_eq!(
                get_error(base, &format!("{path}&{invalid}"), owner, 400),
                json!({"error":message})
            );
            let commits = api(
                base,
                &format!("{path}&order=topo&since=2000-01-01T00:00:00Z"),
                owner,
                "GET",
                None,
                200,
            );
            assert_eq!(commits[0]["id"], sha);
            assert_eq!(commits.as_array().map(Vec::len), Some(2));
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn unsigned_object_signatures_report_a_specific_missing_signature() {
    fixture(|base, scope, sha, owner, other| {
        let commit = format!("{scope}/repository/commits/{sha}");
        let tags = format!("{scope}/repository/tags");
        let tag = format!("{tags}/qa-0138");
        api(
            base,
            &tags,
            owner,
            "POST",
            Some(json!({"tag_name":"qa-0138","ref":sha,"message":"Unsigned tag"})),
            201,
        );
        for _ in 0..2 {
            assert_eq!(api(base, &commit, owner, "GET", None, 200)["id"], sha);
            assert_eq!(
                get_error(base, &format!("{commit}/signature"), owner, 404),
                json!({"message":"404 Signature Not Found"})
            );
            assert_eq!(
                api(base, &tag, owner, "GET", None, 200)["commit"]["id"],
                sha
            );
            assert_eq!(
                get_error(base, &format!("{tag}/signature"), owner, 404),
                json!({"message":"404 Signature Not Found"})
            );
        }
        for path in [commit, tag] {
            assert_ne!(
                get_error(base, &format!("{path}/signature"), other, 404)["message"],
                "404 Signature Not Found"
            );
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn protected_tag_access_levels_keep_ids_across_reads() {
    fixture(|base, scope, _, owner, _| {
        let path = format!("{scope}/protected_tags");
        let detail = format!("{path}/v%2A");
        let get = |url: &str| api(base, url, owner, "GET", None, 200);
        let create = |name: &str| api(base, &path, owner, "POST", Some(json!({"name":name})), 201);
        assert_eq!(get(&path), json!([]));
        let rule = create("v*");
        let access = &rule["create_access_levels"][0];
        assert!(access["id"].as_u64().is_some_and(|id| id > 0));
        assert_eq!(access["access_level"], 40);
        assert_eq!(access["access_level_description"], "Maintainers");
        assert_eq!(access.get("deploy_key_id"), Some(&Value::Null));
        assert_eq!(get(&detail), rule);
        assert_eq!(get(&path)[0], rule);
        let other = create("alpha*");
        assert_ne!(other["create_access_levels"][0]["id"], access["id"]);
        assert_eq!(get(&detail), rule);
        api(
            base,
            &format!("{path}/alpha%2A"),
            owner,
            "DELETE",
            None,
            204,
        );
        api(base, &detail, owner, "DELETE", None, 204);
        assert_eq!(get(&path), json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn tag_creation_returns_a_string_message_and_null_creation_time() {
    fixture(|base, scope, sha, owner, _| {
        let path = format!("{scope}/repository/tags");
        api(
            base,
            &format!("{scope}/protected_tags"),
            owner,
            "POST",
            Some(json!({"name":"v*"})),
            201,
        );
        for (name, message) in [("v1.1", None), ("v1.2", Some("QA release"))] {
            let mut input = json!({"tag_name":name,"ref":sha});
            if let Some(text) = message {
                input["message"] = json!(text);
            }
            let created = api(base, &path, owner, "POST", Some(input), 201);
            assert_eq!(created.get("created_at"), Some(&Value::Null));
            let detail = api(base, &format!("{path}/{name}"), owner, "GET", None, 200);
            assert_eq!(detail["created_at"].is_string(), message.is_some());
            for tag in [created, detail] {
                assert_eq!(tag["message"], message.unwrap_or_default());
                assert_eq!(tag["protected"], true);
                assert_eq!(tag["commit"]["id"], sha);
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn branch_list_reports_invalid_per_page_by_id_and_path() {
    fixture(|base, scope, sha, owner, _| {
        for project in [scope, "/api/v4/projects/owner%2Fhistory"] {
            let path = format!("{project}/repository/branches");
            assert_eq!(
                get_error(base, &format!("{path}?per_page=a"), owner, 400),
                json!({"error":"per_page is invalid"})
            );
            for page in ["0", "-1"] {
                assert_eq!(
                    get_error(base, &format!("{path}?page={page}"), owner, 400),
                    json!({"error":"page does not have a valid value"}),
                    "page={page}"
                );
            }
            let list = api(
                base,
                &format!("{path}?per_page=1&search=feature"),
                owner,
                "GET",
                None,
                200,
            );
            assert_eq!(list.as_array().map(Vec::len), Some(1));
            assert_eq!(list[0]["commit"]["id"], sha);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_branch_list_hides_the_project_from_anonymous_readers() {
    fixture(|base, scope, _, owner, _| {
        for project in [scope, "/api/v4/projects/owner%2Fhistory"] {
            let path = format!("{project}/repository/branches");
            let list = api(base, &path, owner, "GET", None, 200);
            assert_eq!(list.as_array().map(Vec::len), Some(2));
            let (status, body) = super::request(base, &path, &[]);
            assert_eq!(status, 404);
            assert_eq!(
                serde_json::from_str::<Value>(&body).expect("JSON API error"),
                json!({"message":"404 Project Not Found"})
            );
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_error_body_hides_private_projects() {
    fixture(|base, scope, _, owner, outsider| {
        let expected = json!({"message":"404 Project Not Found"});
        for project in ["/api/v4/projects/owner%2Fhistory", scope] {
            for route in [
                "branches/main",
                "commits",
                "commits/main",
                "commits/main/refs",
                "commits/main/sequence",
                "commits/main/diff",
                "commits/main/comments",
                "commits/main/merge_requests",
            ] {
                let path = format!("{project}/repository/{route}");
                api(base, &path, owner, "GET", None, 200);
                assert_eq!(
                    get_error(base, &path, outsider, 404),
                    expected,
                    "outsider {path}"
                );
                let (status, body) = super::request(base, &path, &[]);
                assert_eq!(status, 404, "anonymous {path}");
                assert_eq!(
                    serde_json::from_str::<Value>(&body).ok().as_ref(),
                    Some(&expected),
                    "anonymous {path}"
                );
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_error_body_identifies_missing_refs_for_reporter() {
    fixture(|base, scope, _, owner, reporter| {
        grant_reporter(base, scope, owner, reporter);
        for project in ["/api/v4/projects/owner%2Fhistory", scope] {
            for (resource, suffix, message) in [
                ("branches", "", "404 Branch Not Found"),
                ("commits", "", "404 Commit Not Found"),
                ("commits", "/sequence", "404 Commit Not Found"),
                ("commits", "/refs", "404 Commit Not Found"),
                ("commits", "/diff", "404 Commit Not Found"),
                ("commits", "/comments", "404 Commit Not Found"),
                ("commits", "/merge_requests", "404 Commit Not Found"),
            ] {
                let route = format!("{project}/repository/{resource}");
                api(
                    base,
                    &format!("{route}/main{suffix}"),
                    reporter,
                    "GET",
                    None,
                    200,
                );
                let path = format!("{route}/unknown{suffix}");
                assert_eq!(
                    get_error(base, &path, reporter, 404),
                    json!({"message":message}),
                    "{path}"
                );
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_error_body_validates_branch_names_after_project_access() {
    fixture(|base, scope, _, owner, reader| {
        let paths = ["/api/v4/projects/owner%2Fhistory", scope]
            .map(|project| format!("{project}/repository/branches/branch%2A"));
        for path in &paths {
            assert_eq!(
                get_error(base, path, reader, 404),
                json!({"message":"404 Project Not Found"}),
                "{path}"
            );
        }
        grant_reporter(base, scope, owner, reader);
        for path in &paths {
            assert_eq!(
                get_error(base, path, reader, 400),
                json!({"message":"The branch refname is invalid"}),
                "{path}"
            );
        }
        let nested = "segment%2F".repeat(128) + "x";
        let path = format!("{scope}/repository/branches/{nested}");
        assert_eq!(
            get_error(base, &path, reader, 404),
            json!({"message":"404 Branch Not Found"})
        );
    });
}

fn assert_page_links(
    headers: &str,
    endpoint: &str,
    filters: &str,
    per_page: &str,
    prev: &str,
    next: &str,
    last: &str,
) {
    let header = |name| super::header_value(headers, name);
    assert_eq!(header("X-Prev-Page"), Some(prev));
    assert_eq!(header("X-Next-Page"), Some(next));
    assert_eq!(header("X-Per-Page"), Some(per_page));
    assert_eq!(header("X-Total-Pages"), (!last.is_empty()).then_some(last));
    if last.is_empty() {
        assert!(header("X-Total").is_none());
    }
    let pairs = |query: &str| {
        let mut pairs: Vec<_> = url::form_urlencoded::parse(query.as_bytes())
            .into_owned()
            .collect();
        pairs.sort_unstable();
        pairs
    };
    let links: Vec<_> = header("Link")
        .into_iter()
        .flat_map(|s| s.split(','))
        .collect();
    let prefix = format!("<{endpoint}?");
    let mut count = 0;
    for (rel, page) in [
        ("first", "1"),
        ("prev", prev),
        ("next", next),
        ("last", last),
    ] {
        if !page.is_empty() {
            count += 1;
            let suffix = format!(">; rel=\"{rel}\"");
            let query = links
                .iter()
                .find_map(|s| s.trim().strip_prefix(&prefix)?.strip_suffix(&suffix));
            let expected = format!("{filters}&page={page}&per_page={per_page}");
            assert_eq!(query.map(pairs), Some(pairs(&expected)), "{endpoint} {rel}");
        }
    }
    assert_eq!(links.len(), count, "{endpoint}");
}

fn grant_reporter(base: &str, scope: &str, owner: &NamedTempFile, reader: &NamedTempFile) {
    let user = api(base, "/api/v4/user", reader, "GET", None, 200);
    api(
        base,
        &format!("{scope}/members"),
        owner,
        "POST",
        Some(json!({"user_id":user["id"],"access_level":20})),
        201,
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_page_links_include_route_parameters_and_defaults() {
    fixture(|base, scope, _, owner, reader| {
        grant_reporter(base, scope, owner, reader);
        for project in ["/api/v4/projects/owner%2Fhistory", scope] {
            let id = project.trim_start_matches("/api/v4/projects/");
            let defaults = "&order=default&trailers=false&pagination=legacy";
            let explicit = "&ref_name=main&order=topo&trailers=true";
            for (route, query, extra, next, total) in [
                ("branches", "&sort=name_asc", "", "2", Some("2")),
                ("commits", "&ref_name=main", defaults, "2", None),
                ("commits", explicit, "&pagination=legacy", "2", None),
                (
                    "commits/main/diff",
                    "",
                    "&sha=main&unidiff=false",
                    "",
                    Some("1"),
                ),
                (
                    "commits/main/diff",
                    "&unidiff=true",
                    "&sha=main",
                    "",
                    Some("1"),
                ),
                ("commits/main/comments", "", "&sha=main", "", Some("0")),
                (
                    "commits/main/merge_requests",
                    "",
                    "&sha=main",
                    "",
                    Some("0"),
                ),
            ] {
                let path = format!("{project}/repository/{route}");
                let per_page = if project != scope && route == "branches" {
                    "01"
                } else {
                    "1"
                };
                let target = format!("{path}?page=1&per_page={per_page}{query}");
                let (headers, _) = web(base, &target, reader, None, 200);
                assert_eq!(super::header_value(&headers, "X-Page"), Some("1"));
                assert_eq!(super::header_value(&headers, "X-Total"), total, "{route}");
                let last = match total {
                    None => "",
                    Some("0") => "1",
                    Some(n) => n,
                };
                let filters = format!("id={id}{query}{extra}");
                assert_page_links(
                    &headers,
                    &format!("{base}{path}"),
                    &filters,
                    "1",
                    "",
                    next,
                    last,
                );
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_page_links_for_refs_omit_totals_and_last() {
    fixture(|base, scope, _, owner, reader| {
        grant_reporter(base, scope, owner, reader);
        for project in ["/api/v4/projects/owner%2Fhistory", scope] {
            let id = project.trim_start_matches("/api/v4/projects/");
            let path = format!("{project}/repository/commits/main/refs");
            let feature = json!({"name":"feature","type":"branch"});
            let main = json!({"name":"main","type":"branch"});
            for (kind, page, prev, next, expected) in [
                ("branch", "1", "", "2", json!([feature])),
                ("branch", "2", "1", "", json!([main])),
                ("tag", "1", "", "", json!([])),
                ("all", "1", "", "", json!([feature, main])),
            ] {
                let (target, per_page) = if kind == "all" {
                    (path.clone(), "20")
                } else {
                    (format!("{path}?page={page}&per_page=1&type={kind}"), "1")
                };
                let (headers, body) = web(base, &target, reader, None, 200);
                assert_eq!(serde_json::from_str::<Value>(&body).ok(), Some(expected));
                assert_eq!(super::header_value(&headers, "X-Page"), Some(page));
                assert_page_links(
                    &headers,
                    &format!("{base}{path}"),
                    &format!("id={id}&sha=main&type={kind}"),
                    per_page,
                    prev,
                    next,
                    "",
                );
                if project != scope && next == "2" {
                    let linked = super::header_value(&headers, "Link")
                        .and_then(|links| {
                            links.split(',').find_map(|link| {
                                link.trim()
                                    .strip_prefix('<')?
                                    .strip_prefix(base)?
                                    .strip_suffix(">; rel=\"next\"")
                            })
                        })
                        .map(|url| api(base, url, reader, "GET", None, 200));
                    assert_eq!(linked, Some(json!([main])));
                }
            }
            if project != scope {
                let numeric_id = scope.trim_start_matches("/api/v4/projects/");
                let extra = "ref_name=main&ref_name=feature";
                let target = format!("{path}?id={numeric_id}&sha=feature&{extra}");
                let (headers, _) = web(base, &target, reader, None, 200);
                let filters = format!("id={id}&sha=main&type=all&{extra}");
                assert_page_links(
                    &headers,
                    &format!("{base}{path}"),
                    &filters,
                    "20",
                    "",
                    "",
                    "",
                );
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn commit_history_links_full_final_and_empty_offset_pages() {
    fixture(|base, scope, sha, owner, reader| {
        grant_reporter(base, scope, owner, reader);
        let commits = format!("{scope}/repository/commits");
        let updated = api(
            base,
            &commits,
            owner,
            "POST",
            Some(json!({
                "branch":"topic/part#1","start_branch":"feature","commit_message":"Edit guide",
                "actions":[{"action":"update","file_path":"docs/qa scenario.txt","content":"two\n"}]
            })),
            201,
        );
        let id = scope.trim_start_matches("/api/v4/projects/");
        let query = "ref_name=topic%2Fpart%231&path=docs%2Fqa+scenario.txt";
        let path = format!("{commits}?{query}&per_page=1");
        let filters = format!("id={id}&{query}&order=default&trailers=false&pagination=legacy");
        let file = NamedTempFile::new().expect("headers");
        for user in [owner, reader] {
            for (page, prev, next, expected) in [
                (1, "", "2", Some(updated["id"].as_str().expect("tip"))),
                (2, "1", "3", Some(sha)),
                (3, "2", "", None),
            ] {
                let (status, headers, body) = super::request_with_headers(
                    base,
                    &format!("{path}&page={page}"),
                    &["-H", &format!("@{}", user.path().display())],
                    file.path(),
                );
                assert_eq!(status, 200);
                let items: Vec<Value> = serde_json::from_str(&body).expect("commit page");
                assert_eq!(items.len(), usize::from(expected.is_some()));
                assert_eq!(items.first().and_then(|item| item["id"].as_str()), expected);
                assert_page_links(
                    &headers,
                    &format!("{base}{commits}"),
                    &filters,
                    "1",
                    prev,
                    next,
                    "",
                );
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_health_requires_push_access_and_caches_a_rate_limited_report() {
    fixture_with_db(|db, base, scope, _, owner, other| {
        let path = format!("{scope}/repository/health");
        let generate = format!("{path}?generate=true");
        let read =
            |path: &str, user: &NamedTempFile, status| api(base, path, user, "GET", None, status);
        read(&path, owner, 404);
        read(&generate, other, 404);
        let id = read("/api/v4/user", other, 200)["id"].clone();
        let members = format!("{scope}/members");
        api(
            base,
            &members,
            owner,
            "POST",
            Some(json!({"user_id":id,"access_level":20})),
            201,
        );
        read(&generate, other, 403);
        read(&path, owner, 404);
        let report = read(&generate, owner, 200);
        assert!(report["size"].as_u64().is_some_and(|size| size > 0));
        assert!(
            report["objects"]["size"]
                .as_u64()
                .is_some_and(|size| size > 0)
        );
        assert!(report["references"]["loose_count"].is_u64());
        assert_eq!(
            report["references"]["reference_backend"],
            "REFERENCE_BACKEND_FILES"
        );
        assert_eq!(report["references"].get("packed_size"), Some(&Value::Null));
        assert_eq!(report.get("is_object_pool"), Some(&Value::Null));
        for field in [
            "packfile_count",
            "reverse_index_count",
            "cruft_count",
            "keep_count",
        ] {
            assert_eq!(report["objects"].get(field), Some(&Value::Null), "{field}");
        }
        assert_eq!(report["objects"]["recent_size"], report["objects"]["size"]);
        let repacked = report["last_full_repack"]["seconds"]
            .as_i64()
            .expect("repack timestamp");
        assert!(repacked > 0);
        chrono::DateTime::parse_from_rfc3339(
            report["updated_at"].as_str().expect("report timestamp"),
        )
        .expect("RFC 3339");
        read(&path, other, 403);
        assert_eq!(read(&path, owner, 200), report);
        api(
            base,
            &format!("{members}/{id}"),
            owner,
            "PUT",
            Some(json!({"access_level":30})),
            200,
        );
        assert_eq!(read(&path, other, 200), report);
        assert_eq!(read(&generate, other, 200), report);

        // A hit counts against the generation quota but must not extend the TTL.
        let age_report = |minutes: u32| {
            super::checked(std::process::Command::new("psql").args([
                "-Xq",
                "-v",
                "ON_ERROR_STOP=1",
                db.dsn.as_str(),
                "-c",
                &format!(
                    "UPDATE project_repository_health SET report=jsonb_set(report,'{{updated_at}}',
                    to_jsonb(clock_timestamp()-interval '{minutes} minutes'))"
                ),
            ]));
        };
        age_report(479);
        let fresh = read(&path, owner, 200);
        assert_ne!(fresh["updated_at"], report["updated_at"]);
        assert_eq!(read(&generate, other, 200), fresh);
        age_report(481);
        read(&path, owner, 404);
        let cached = read(&generate, owner, 200);
        assert_ne!(cached["updated_at"], fresh["updated_at"]);
        assert_eq!(cached["last_full_repack"], report["last_full_repack"]);
        assert_eq!(
            cached["objects"]["recent_size"],
            report["objects"]["recent_size"]
        );
        assert_eq!(read(&generate, other, 200), cached);
        assert_eq!(
            get_error(base, &generate, owner, 429),
            json!({"error":"Repository health has been requested too many times. Try again later."})
        );
        assert_eq!(read(&path, owner, 200), cached);
    });
}
