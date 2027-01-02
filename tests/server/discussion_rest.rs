#[path = "discussion_rest/merge_request_graphql.rs"]
mod merge_request_graphql;

use super::{Api, GitAccount, Postgres, serve};
use serde_json::{Value, json};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merged_at_is_explicit_and_survives_repeated_reads() {
    with_project(|owner, reader, project| {
        let commit = owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide","content":"topic"}]
            }),
        );
        let list = format!("{project}/merge_requests");
        let mr = owner.post(
            &list,
            json!({"title":"Add guide","source_branch":"topic","target_branch":"main"}),
        );
        let path = format!("{list}/{}", mr["iid"]);
        let unmerged = |row: &Value, state: &str| {
            assert_eq!(row["state"], state);
            for key in ["merged_at", "merge_user", "merged_by"] {
                assert_eq!(row.get(key), Some(&Value::Null), "{key}");
            }
        };
        unmerged(&mr, "opened");
        reader.expect("GET", &path, None, 404);
        let owner_id = owner.get("/api/v4/user")["id"].as_i64().unwrap();
        let reader_id = reader.get("/api/v4/user")["id"].as_i64().unwrap();
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader_id,"access_level":20}),
        );
        unmerged(&reader.get(&path), "opened");
        for (event, state) in [("close", "closed"), ("reopen", "opened")] {
            unmerged(&owner.put(&path, json!({"state_event":event})), state);
            unmerged(&owner.get(&path), state);
            let rows = reader.get(&list);
            assert_eq!(rows[0]["id"], mr["id"]);
            assert_eq!(rows[0]["state"], state);
            assert_eq!(rows[0].get("merged_at"), Some(&Value::Null), "{state}");
        }
        let merged = owner.put(&format!("{path}/merge"), json!({"sha":commit["id"]}));
        assert_eq!(merged["state"], "merged");
        let parse =
            |value: &Value| chrono::DateTime::parse_from_rfc3339(value.as_str().unwrap()).unwrap();
        assert!(parse(&merged["merged_at"]) >= parse(&mr["created_at"]));
        for row in [owner.get(&path), reader.get(&path), owner.get(&path)] {
            assert_eq!(row["state"], "merged");
            assert_eq!(row["merged_at"], merged["merged_at"]);
            assert_eq!(row["merge_user"]["id"], owner_id);
            assert_eq!(row["merged_by"], row["merge_user"]);
        }
        owner.expect(
            "DELETE",
            &format!("{project}/members/{reader_id}"),
            None,
            204,
        );
        reader.expect("GET", &path, None, 404);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn native_merge_user_is_the_actor_who_accepted_the_request() {
    with_project(|owner, developer, project| {
        let merger = owner.get("/api/v4/user");
        let author = developer.get("/api/v4/user");
        assert_ne!(merger["id"], author["id"]);
        let commit = owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide","content":"topic"}]
            }),
        );
        let list = format!("{project}/merge_requests");
        developer.expect("GET", &list, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":author["id"],"access_level":30}),
        );
        let mr = developer.post(
            &list,
            json!({"title":"Add guide","source_branch":"topic","target_branch":"main"}),
        );
        assert_eq!(mr["author"]["id"], author["id"]);
        let path = format!("{list}/{}", mr["iid"]);
        let pending = |row: &Value, state: &str| {
            assert_eq!(row["state"], state);
            for key in ["merge_user", "merged_by"] {
                assert_eq!(row.get(key), Some(&Value::Null), "{key}");
            }
        };
        pending(&mr, "opened");
        pending(&owner.get(&path), "opened");
        for (event, state) in [("close", "closed"), ("reopen", "opened")] {
            pending(&owner.put(&path, json!({"state_event":event})), state);
            pending(&developer.get(&path), state);
            let rows = developer.get(&list);
            assert_eq!(rows[0]["id"], mr["id"]);
            pending(&rows[0], state);
        }
        let merged = owner.put(&format!("{path}/merge"), json!({"sha":commit["id"]}));
        for row in [
            merged,
            developer.get(&path),
            owner.get(&path),
            developer.get(&path),
        ] {
            assert_eq!(row["state"], "merged");
            assert!(row["merged_at"].is_string());
            assert_eq!(row["author"]["id"], author["id"]);
            let user = &row["merge_user"];
            assert_eq!(user, &row["merged_by"]);
            assert_eq!(user["id"], merger["id"]);
            assert_eq!(user["username"], merger["username"]);
            assert_eq!(user["state"], "active");
            assert_eq!(user["locked"], false);
            assert!(user.get("public_email").is_some());
            for private in ["email", "last_sign_in_at", "current_sign_in_at"] {
                assert!(user.get(private).is_none());
            }
        }
    });
}

fn with_project(run: impl FnOnce(Api, Api, &str)) {
    with_project_db(|api, other, project, _| run(api, other, project));
}

fn with_project_db(run: impl FnOnce(Api, Api, &str, &Postgres)) {
    let dir = tempfile::tempdir().unwrap();
    let db = Postgres::start(dir.path());
    let (_server, base) = serve(db.forge(), dir.path());
    let owner = GitAccount::create(&db, dir.path(), &base, "owner");
    let other = GitAccount::create(&db, dir.path(), &base, "other");
    let api = Api::new(&base, &owner);
    let project = api.post("/api/v4/projects", json!({
        "name":"thread-fixture", "visibility":"private", "initialize_with_readme":true, "default_branch":"main"
    }));
    run(
        api,
        Api::new(&base, &other),
        &format!("/api/v4/projects/{}", project["id"]),
        &db,
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn native_mr_creation_distinguishes_null_from_an_empty_string() {
    with_project(|owner, reader, project| {
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        let list = format!("{project}/merge_requests");
        for (branch, description) in [
            ("null-description", Value::Null),
            ("empty-description", json!("")),
        ] {
            owner.post(
                &format!("{project}/repository/commits"),
                json!({
                    "branch":branch,"start_branch":"main","commit_message":"Add work",
                    "actions":[{"action":"create","file_path":"work","content":branch}]
                }),
            );
            let mr = owner.post(
                &list,
                json!({
                    "title":"Review","description":description,
                    "source_branch":branch,"target_branch":"main"
                }),
            );
            assert_eq!(mr.get("description"), Some(&description));
            let path = format!("{list}/{}", mr["iid"]);
            for api in [reader, owner] {
                assert_eq!(api.get(&path).get("description"), Some(&description));
            }
            let rows = reader.get(&format!("{list}?scope=all&state=all"));
            let hit = rows
                .as_array()
                .unwrap()
                .iter()
                .find(|r| r["id"] == mr["id"])
                .unwrap();
            assert_eq!(hit.get("description"), Some(&description));
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn native_mr_preserves_an_omitted_description_until_text_is_supplied() {
    with_project(|owner, reader, project| {
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        let list = format!("{project}/merge_requests");
        let create = |branch: &str, description: Option<&str>| {
            owner.post(
                &format!("{project}/repository/commits"),
                json!({
                    "branch":branch,"start_branch":"main","commit_message":"Add work",
                    "actions":[{"action":"create","file_path":"work","content":branch}]
                }),
            );
            let mut params =
                json!({"title":"Review","source_branch":branch,"target_branch":"main"});
            if let Some(text) = description {
                params["description"] = json!(text);
            }
            owner.post(&list, params)
        };
        let mr = create("topic", None);
        let path = format!("{list}/{}", mr["iid"]);
        let check = |row: &Value, expected: Value| {
            assert_eq!(row.get("description"), Some(&expected));
            let items = reader.get(&format!("{list}?scope=all&state=all"));
            let hit = items
                .as_array()
                .unwrap()
                .iter()
                .find(|r| r["id"] == mr["id"])
                .unwrap();
            assert_eq!(hit.get("description"), Some(&expected));
            for api in [owner, reader, owner] {
                assert_eq!(api.get(&path).get("description"), Some(&expected));
            }
        };
        check(&mr, Value::Null);
        check(
            &owner.put(&path, json!({"state_event":"close"})),
            Value::Null,
        );
        check(
            &owner.put(&path, json!({"state_event":"reopen"})),
            Value::Null,
        );
        check(&owner.put(&path, json!({"title":"New title"})), Value::Null);
        check(
            &owner.put(&path, json!({"description":"Initial review"})),
            json!("Initial review"),
        );
        check(
            &owner.put(&path, json!({"title":"Other title"})),
            json!("Initial review"),
        );
        check(&owner.put(&path, json!({"description":""})), json!(""));
        check(
            &owner.put(&path, json!({"description":"Second edit"})),
            json!("Second edit"),
        );
        reader.expect("PUT", &path, Some(json!({"description":null})), 403);
        check(&owner.get(&path), json!("Second edit"));
        check(&owner.put(&path, json!({"description":null})), Value::Null);
        check(
            &owner.put(&path, json!({"title":"After clear"})),
            Value::Null,
        );
        check(&owner.put(&path, json!({"description":""})), json!(""));
        let empty = create("empty", Some(""));
        assert_eq!(empty.get("description"), Some(&json!("")));
        assert_eq!(
            reader
                .get(&format!("{list}/{}", empty["iid"]))
                .get("description"),
            Some(&json!(""))
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn native_merge_request_reports_origin_across_state_changes() {
    with_project(|owner, reader, project| {
        owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide","content":"topic"}]
            }),
        );
        let list = format!("{project}/merge_requests");
        let created = owner.post(
            &list,
            json!({"title":"Add guide","source_branch":"topic","target_branch":"main"}),
        );
        let detail = format!("{list}/{}", created["iid"]);
        let check = |row: &Value, state: &str| {
            assert_eq!(row["iid"], created["iid"]);
            assert_eq!(row["state"], state);
            assert_eq!(row["imported"], false);
            assert_eq!(row["imported_from"], "none");
        };
        check(&created, "opened");
        reader.expect("GET", &detail, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        check(&reader.get(&detail), "opened");
        for (event, state) in [("close", "closed"), ("reopen", "opened")] {
            check(&owner.put(&detail, json!({"state_event":event})), state);
            check(&reader.get(&detail), state);
            check(&owner.get(&detail), state);
            check(&owner.get(&list)[0], state);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn unmerged_reference_counts_follow_visibility_and_mr_state() {
    with_project(|owner, reader, project| {
        let list = format!("{project}/issues");
        let target = owner.post(&list, json!({"title":"Reference target"}));
        let other = owner.post(&list, json!({"title":"Mention only"}));
        let item = format!("{list}/{}", target["iid"]);
        reader.expect("GET", &item, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add work",
                "actions":[{"action":"create","file_path":"work","content":"one"}]
            }),
        );
        let mr = owner.post(
            &format!("{project}/merge_requests"),
            json!({
                "title":format!("Fix #{}",target["iid"]),
                "description":format!("Closes #{}\n\nSee #{}",target["iid"],other["iid"]),
                "source_branch":"topic","target_branch":"main"
            }),
        );
        let path = format!("{project}/merge_requests/{}", mr["iid"]);
        let check = |n: u64| {
            assert_eq!(reader.get(&item)["merge_requests_count"], n);
            let page = reader.get(&format!("{list}?scope=all&per_page=5"));
            let rows = page.as_array().unwrap();
            assert_eq!(rows.len(), 2);
            for (issue, expected) in [(&target, n), (&other, 0)] {
                let row = rows.iter().find(|r| r["id"] == issue["id"]).unwrap();
                assert_eq!(row["state"], "opened");
                assert_eq!(row["merge_requests_count"], expected);
            }
            assert_eq!(reader.get(&item)["merge_requests_count"], n);
        };
        check(1);
        reader.expect("PUT", &path, Some(json!({"description":"Unlink"})), 403);
        check(1);
        for (event, state) in [("close", "closed"), ("reopen", "opened")] {
            assert_eq!(
                owner.put(&path, json!({"state_event":event}))["state"],
                state
            );
            check(1);
        }
        owner.put(project, json!({"merge_requests_access_level":"disabled"}));
        check(0);
        owner.put(project, json!({"merge_requests_access_level":"enabled"}));
        check(1);
        owner.put(
            &path,
            json!({"title":"New title","description":"No references"}),
        );
        check(0);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_issues_count_visible_recorded_merge_closures_by_issue() {
    with_project(|owner, reader, project| {
        let list = format!("{project}/issues");
        let first = owner.post(&list, json!({"title":"Fix the guide"}));
        let other = owner.post(&list, json!({"title":"Unrelated work"}));
        let count = |row: &Value, n: i64| {
            assert_eq!(row.get("merge_requests_count"), Some(&json!(n)));
        };
        count(&first, 0);
        count(&other, 0);
        let path = format!("{list}/{}", first["iid"]);
        reader.expect("GET", &path, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        count(&reader.get(&path), 0);
        for event in ["close", "reopen"] {
            count(&owner.put(&path, json!({"state_event":event})), 0);
        }
        let commit = owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide","content":"topic"}]
            }),
        );
        let mrs = format!("{project}/merge_requests");
        let mr = owner.post(
            &mrs,
            json!({
                "title":"Add guide","source_branch":"topic","target_branch":"main",
                "description":format!("Closes #{}\n\nSee also #{}",first["iid"],other["iid"])
            }),
        );
        let merged = owner.put(
            &format!("{mrs}/{}/merge", mr["iid"]),
            json!({"sha":commit["id"]}),
        );
        assert_eq!(merged["state"], "merged");
        let after = reader.get(&path);
        assert_eq!(after["state"], "closed");
        count(&after, 1);
        for (page, issue, expected) in [(1, &first, 1), (2, &other, 0)] {
            let rows = reader.get(&format!(
                "{list}?order_by=created_at&sort=asc&per_page=1&page={page}"
            ));
            assert_eq!(rows.as_array().unwrap().len(), 1);
            assert_eq!(rows[0]["id"], issue["id"]);
            count(&rows[0], expected);
        }
        count(&owner.put(&path, json!({"state_event":"reopen"})), 1);
        owner.put(project, json!({"merge_requests_access_level":"disabled"}));
        count(&reader.get(&path), 0);
        owner.put(project, json!({"merge_requests_access_level":"enabled"}));
        count(&reader.get(&path), 1);
    });
}

fn issue(api: Api, project: &str) -> String {
    let issues = format!("{project}/issues");
    let issue = api.post(&issues, json!({"title":"Question"}));
    format!("{issues}/{}", issue["iid"])
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_error_is_present_in_new_and_edited_requests() {
    with_project(|owner, _, project| {
        owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide","content":"topic"}]
            }),
        );
        let list = format!("{project}/merge_requests");
        let mr = owner.post(
            &list,
            json!({"title":"Add guide","source_branch":"topic","target_branch":"main"}),
        );
        let path = format!("{list}/{}", mr["iid"]);
        let check = |row: &Value| {
            assert_eq!(row.get("merge_error"), Some(&Value::Null));
            assert!(row.get("rebase_in_progress").is_none());
        };
        check(&mr);
        check(&owner.get(&path));
        for event in ["close", "reopen"] {
            check(&owner.put(&path, json!({"state_event":event})));
            check(&owner.get(&path));
        }
        let merged = owner.put(&format!("{path}/merge"), json!({"sha":mr["sha"]}));
        assert_eq!(merged["state"], "merged");
        check(&merged);
        check(&owner.get(&path));
        let listed = owner.get(&format!("{list}?state=merged"));
        assert_eq!(listed[0]["iid"], mr["iid"]);
        assert!(listed[0].get("merge_error").is_none());
    });
}

fn discussion(api: Api, parent: &str) -> String {
    let path = format!("{parent}/discussions");
    let created = api.post(&path, json!({"body":"First"}));
    format!("{path}/{}", created["id"].as_str().unwrap())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn unmerged_detail_counts_prior_merges_by_author_and_project() {
    with_project(|owner, peer, project| {
        let list = format!("{project}/merge_requests");
        let open = |actor: Api<'_>, topic: &str| {
            owner.post(
                &format!("{project}/repository/commits"),
                json!({
                    "branch":topic,"start_branch":"main","commit_message":"Add work",
                    "actions":[{"action":"create","file_path":topic,"content":"one"}]
                }),
            );
            let created = actor.post(
                &list,
                json!({"title":"Add work","source_branch":topic,"target_branch":"main"}),
            );
            assert!(created.get("first_contribution").is_none());
            format!("{list}/{}", created["iid"])
        };
        let earlier = open(owner, "earlier");
        peer.expect("GET", &earlier, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":peer.get("/api/v4/user")["id"],"access_level":30}),
        );
        let later = open(owner, "later");
        let check = |path: &str, expected: bool| {
            for actor in [owner, peer] {
                assert_eq!(actor.get(path)["first_contribution"], expected);
            }
        };
        check(&earlier, true);
        let poll = owner.get(&format!("{earlier}?include_rebase_in_progress=true"));
        assert_eq!(poll["first_contribution"], true);
        assert_eq!(poll["rebase_in_progress"], false);
        assert_eq!(poll.get("merge_error"), Some(&Value::Null));
        check(&later, true);
        let closed = owner.put(&earlier, json!({"state_event":"close"}));
        assert!(closed.get("first_contribution").is_none());
        check(&earlier, true);
        check(&later, true);
        assert_eq!(
            owner.put(&format!("{later}/merge"), json!({}))["state"],
            "merged"
        );
        assert!(owner.get(&later).get("first_contribution").is_none());
        check(&earlier, false);
        owner.put(&earlier, json!({"state_event":"reopen"}));
        check(&earlier, false);
        let independent = open(peer, "independent");
        check(&independent, true);
        for row in owner.get(&list).as_array().unwrap() {
            assert!(row.get("first_contribution").is_none());
        }
    });
}

async fn review_history_before_defaults(db: &Postgres) -> anyhow::Result<sqlx::PgConnection> {
    use sqlx::{Connection, PgConnection};

    let mut conn = PgConnection::connect(db.dsn.as_str()).await?;
    let mut schema = gitcrab_schema::migrator();
    schema
        .migrations
        .to_mut()
        .retain(|m| matches!(m.version, 401 | 402));
    schema.run(&mut conn).await?;
    // Account defaults read instance_settings, which is seeded in 403.
    sqlx::raw_sql(
        "INSERT INTO accounts(username,token_digest,projects_limit,can_create_group,color_scheme_id)
             VALUES('owner',sha256('owner'::bytea),10,true,1);
         INSERT INTO public.forge_projects(id,name,owner,ready) VALUES(gen_random_uuid(),'fixture','owner',true);",
    )
    .execute(&mut conn)
    .await?;
    Ok(conn)
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn baseline_preserves_review_history_and_contribution_index() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let db = Postgres::start(dir.path());
    let mut conn = review_history_before_defaults(&db).await?;
    sqlx::raw_sql(
        "INSERT INTO reviews(id,project_id,iid,author,title,source_branch,target_branch,imported_state)
             SELECT gen_random_uuid(),id,n,'owner','Review','topic'||n,'main',
                    CASE WHEN n=1 THEN 'merged' END
             FROM public.forge_projects CROSS JOIN generate_series(1,2) n;",
    )
    .execute(&mut conn)
    .await?;
    let history = "SELECT id::text,iid,imported_state FROM reviews ORDER BY iid";
    let before: Vec<(String, i64, Option<String>)> =
        sqlx::query_as(history).fetch_all(&mut conn).await?;
    assert_eq!(before.len(), 2);
    assert_eq!(before[0].2.as_deref(), Some("merged"));
    assert_eq!(before[1].2, None);
    for _ in 0..2 {
        gitcrab_schema::migrator().run(&mut conn).await?;
        let after: Vec<(String, i64, Option<String>)> =
            sqlx::query_as(history).fetch_all(&mut conn).await?;
        assert_eq!(before, after);
    }
    // Guard the lookup shape without relying on a plan chosen for a two-row table.
    let available: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM pg_index i
         WHERE i.indrelid='reviews'::regclass AND i.indisvalid AND i.indisready
           AND i.indpred IS NULL AND i.indnkeyatts >= 2
           AND pg_get_indexdef(i.indexrelid,1,true)='project_id'
           AND pg_get_indexdef(i.indexrelid,2,true)='author')",
    )
    .fetch_one(&mut conn)
    .await?;
    assert!(available);
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_reply_paths_check_the_thread_and_share_edits_and_deletes() {
    with_project(|api, other, project| {
        let issue = issue(api, project);
        let thread = discussion(api, &issue);
        let notes = format!("{thread}/notes");
        let reply: Value = api.post(&notes, json!({"body":"Reply"}));
        let id = &reply["id"];
        let url = format!("{notes}/{id}");
        let direct = format!("{issue}/notes/{id}");
        assert_eq!(api.get(&url)["body"], "Reply");
        other.expect("DELETE", &url, None, 404);
        let wrong = format!("{}/notes/{id}", discussion(api, &issue));
        api.expect("PUT", &wrong, Some(json!({"body":"Wrong"})), 404);
        assert_eq!(api.get(&direct)["body"], "Reply");
        assert_eq!(api.put(&url, json!({"body":"Edited"}))["body"], "Edited");
        assert_eq!(api.get(&notes)[1]["body"], "Edited");
        assert_eq!(api.get(&direct)["body"], "Edited");
        api.expect("DELETE", &url, None, 204);
        assert_eq!(api.get(&notes).as_array().unwrap().len(), 1);
        for path in [&url, &direct] {
            api.expect("GET", path, None, 404);
        }
        api.expect("DELETE", &url, None, 404);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn ordinary_issues_include_an_explicit_null_service_desk_reply_address() {
    with_project(|owner, reader, project| {
        let listing = format!("{project}/issues");
        let row = owner.post(&listing, json!({"title":"Ordinary issue"}));
        let issue = format!("{listing}/{}", row["iid"]);
        let check = |value: &Value| {
            assert_eq!(value["id"], row["id"]);
            assert_eq!(value.get("service_desk_reply_to"), Some(&Value::Null));
        };
        check(&row);
        reader.expect("GET", &issue, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        check(&reader.get(&issue));
        for event in ["close", "reopen"] {
            check(&owner.put(&issue, json!({"state_event":event})));
            check(&reader.get(&issue));
            check(&owner.get(&listing)[0]);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_discussion_resolution_persists_for_every_reply() {
    with_project(|api, other, project| {
        let thread = discussion(api, &issue(api, project));
        api.post(&format!("{thread}/notes"), json!({"body":"Reply"}));
        other.expect("PUT", &thread, Some(json!({"resolved":true})), 404);
        assert_eq!(api.get(&thread)["notes"][0]["resolved"], false);
        for resolved in [true, false] {
            let changed = api.put(&thread, json!({"resolved":resolved}));
            assert_eq!(api.put(&thread, json!({"resolved":resolved})), changed);
            let fresh = api.get(&thread);
            assert_eq!(fresh, changed);
            assert_eq!(fresh["notes"].as_array().unwrap().len(), 2);
            for note in fresh["notes"].as_array().unwrap() {
                assert_eq!(note["resolved"], resolved);
                assert_eq!(note["resolved_at"].is_string(), resolved);
                assert_eq!(note["resolved_by"]["username"] == "owner", resolved);
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_mr_reports_null_head_pipeline_to_members_when_ci_is_disabled() {
    with_project(|owner, reader, project| {
        let settings = owner.put(project, json!({"builds_access_level":"disabled"}));
        assert_eq!(settings["builds_access_level"], "disabled");
        owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide","content":"topic"}]
            }),
        );
        let list = format!("{project}/merge_requests");
        let mr = owner.post(
            &list,
            json!({"title":"Add guide","source_branch":"topic","target_branch":"main"}),
        );
        let path = format!("{list}/{}", mr["iid"]);
        assert_eq!(mr.get("head_pipeline"), Some(&Value::Null));
        reader.expect("GET", &path, None, 404);
        let id = reader.get("/api/v4/user")["id"].as_i64().unwrap();
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":id,"access_level":20}),
        );
        reader.post(&format!("{path}/notes"), json!({"body":"Review note"}));
        for (event, state) in [("close", "closed"), ("reopen", "opened")] {
            let row = owner.put(&path, json!({"state_event":event}));
            assert_eq!(row["state"], state);
            assert_eq!(row.get("head_pipeline"), Some(&Value::Null));
            assert_eq!(reader.get(&path).get("head_pipeline"), Some(&Value::Null));
        }
        for actor in [owner, reader] {
            assert_eq!(actor.get(&format!("{path}/pipelines")), json!([]));
            for _ in 0..2 {
                let row = actor.get(&path);
                assert_eq!(row["iid"], mr["iid"]);
                assert_eq!(row.get("head_pipeline"), Some(&Value::Null));
            }
        }
        owner.expect("DELETE", &format!("{project}/members/{id}"), None, 204);
        reader.expect("GET", &path, None, 404);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn snippet_comments_and_discussions_share_visibility_and_storage() {
    with_project(|api, other, project| {
        let snippet=api.post(&format!("{project}/snippets"), json!({
            "title":"Recipe","visibility":"private","files":[{"file_path":"note.txt","content":"Simple text\n"}]
        }));
        let path = format!("{project}/snippets/{}", snippet["id"]);
        let notes = format!("{path}/notes");
        let threads = format!("{path}/discussions");
        other.expect("POST", &notes, Some(json!({"body":"Denied"})), 404);
        other.expect("GET", &threads, None, 404);
        assert_eq!(api.get(&notes), json!([]));
        let note = api.post(&notes, json!({"body":"Separate"}));
        let thread = api.post(&threads, json!({"body":"First"}));
        let comments = api.get(&notes);
        assert_eq!(comments[0]["id"], thread["notes"][0]["id"]);
        assert_eq!(comments[1]["id"], note["id"]);
        let groups = api.get(&threads);
        assert_eq!(groups[0]["individual_note"], true);
        assert_eq!(groups[0]["notes"][0]["id"], note["id"]);
        assert_eq!(groups[1]["id"], thread["id"]);
        assert_eq!(groups[1]["individual_note"], false);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_issue_time_stats_follow_edits_logs_and_resets() {
    with_project(|owner, reader, project| {
        let collection = format!("{project}/issues");
        let first = owner.post(&collection, json!({"title":"First"}));
        let other = owner.post(&collection, json!({"title":"Second"}));
        let path = format!("{collection}/{}", first["iid"]);
        let empty = json!({
            "time_estimate":0,"total_time_spent":0,
            "human_time_estimate":null,"human_total_time_spent":null
        });
        assert_eq!(first["time_stats"], empty);
        assert_eq!(other["time_stats"], empty);
        reader.expect("GET", &path, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        let check = |expected: &Value| {
            assert_eq!(&reader.get(&format!("{path}/time_stats")), expected);
            for actor in [reader, owner] {
                assert_eq!(&actor.get(&path)["time_stats"], expected);
            }
            let rows = reader.get(&format!("{collection}?order_by=created_at&sort=asc"));
            assert_eq!(rows[0]["id"], first["id"]);
            assert_eq!(&rows[0]["time_stats"], expected);
            assert_eq!(rows[1]["id"], other["id"]);
            assert_eq!(rows[1]["time_stats"], empty);
            let page = reader.get(&format!(
                "{collection}?order_by=created_at&sort=desc&per_page=1&page=2"
            ));
            assert_eq!(page[0]["id"], first["id"]);
            assert_eq!(&page[0]["time_stats"], expected);
        };
        check(&empty);
        let write = |action: &str, body: Value, status: u16| {
            let response = owner.expect("POST", &format!("{path}/{action}"), Some(body), status);
            serde_json::from_str::<Value>(&response).unwrap()
        };
        let estimate = write("time_estimate", json!({"duration":"1d"}), 200);
        assert_eq!(estimate["time_estimate"], 28800);
        write("add_spent_time", json!({"duration":"1h30m"}), 201);
        let actual = write("add_spent_time", json!({"duration":"-15m"}), 201);
        assert_eq!(actual["total_time_spent"], 4500);
        assert_eq!(actual["human_total_time_spent"], "1h 15m");
        check(&actual);
        for event in ["close", "reopen"] {
            let changed = owner.put(&path, json!({"state_event":event}));
            assert_eq!(changed["time_stats"], actual);
        }
        check(&actual);
        assert_eq!(write("reset_spent_time", json!({}), 200), estimate);
        check(&estimate);
        assert_eq!(write("reset_time_estimate", json!({}), 200), empty);
        check(&empty);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn non_incident_project_issues_report_unknown_severity() {
    with_project(|owner, reader, project| {
        let listing = format!("{project}/issues");
        reader.expect("GET", &listing, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        for kind in ["issue", "task"] {
            let created = owner.post(
                &listing,
                json!({"title":"Ordinary work","issue_type":kind,"severity":"high"}),
            );
            let path = format!("{listing}/{}", created["iid"]);
            let check = |row: &Value| {
                assert_eq!(row["id"], created["id"]);
                assert_eq!(row["issue_type"], kind);
                assert_eq!(row["severity"], "UNKNOWN");
            };
            check(&created);
            check(&reader.get(&path));
            check(&owner.put(&path, json!({"title":"Updated work","severity":"critical"})));
            check(&reader.get(&path));
        }
        let rows = owner.get(&listing);
        let rows = rows.as_array().unwrap();
        assert_eq!(rows.len(), 2);
        for row in rows {
            assert_eq!(row["severity"], "UNKNOWN");
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_note_type_and_resolution_match_through_both_paths() {
    with_project(|api, _, project| {
        let issue = issue(api, project);
        let thread = discussion(api, &issue);
        let notes = format!("{issue}/notes");
        let reply = api.post(&format!("{thread}/notes"), json!({"body":"Reply"}));
        let url = format!("{notes}/{}", reply["id"]);
        for resolved in [false, true] {
            if resolved {
                api.put(&thread, json!({"resolved":true}));
            }
            let direct = api.get(&url);
            assert_eq!(direct["type"], "DiscussionNote");
            assert_eq!(direct["resolvable"], true);
            assert_eq!(direct["resolved"], resolved);
            let nested = api.get(&format!("{thread}/notes"));
            assert_eq!(nested[1]["id"], reply["id"]);
            for key in [
                "type",
                "resolvable",
                "resolved",
                "resolved_by",
                "resolved_at",
            ] {
                assert_eq!(direct[key], nested[1][key]);
            }
        }
        let plain = api.post(&notes, json!({"body":"Separate"}));
        let url = format!("{notes}/{}", plain["id"]);
        for note in [
            plain,
            api.get(&url),
            api.put(&url, json!({"body":"Edited"})),
            api.get(&notes)[0].clone(),
        ] {
            assert_eq!(note["resolvable"], false);
            assert!(note["type"].is_null());
            assert!(note.get("resolved").is_none());
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_merge_request_simple_view_has_only_the_ce_fields() {
    with_project(|api, outsider, project| {
        let mr = merge_request(api, project, "Review the guide");
        let list = format!("{project}/merge_requests");
        let simple = format!("{list}?view=simple");
        outsider.expect("GET", &simple, None, 404);
        let full = api.get(&list);
        let detail = api.get(&mr);
        assert_eq!(full[0]["id"], detail["id"]);
        assert_eq!(detail.get("discussion_locked"), Some(&Value::Null));
        assert_eq!(full[0].get("discussion_locked"), Some(&Value::Null));
        assert!(full[0].get("author").is_some());
        let keys = [
            "id",
            "iid",
            "project_id",
            "title",
            "description",
            "state",
            "created_at",
            "updated_at",
            "web_url",
        ];
        for _ in 0..2 {
            let rows = api.get(&simple);
            assert_eq!(rows.as_array().unwrap().len(), 1);
            let item = rows[0].as_object().unwrap();
            assert_eq!(item.len(), keys.len());
            for key in keys {
                assert_eq!(item.get(key).unwrap(), &full[0][key], "{key}");
            }
        }
        let restored = api.get(&list);
        assert_eq!(restored[0]["id"], full[0]["id"]);
        assert_eq!(restored[0]["author"], full[0]["author"]);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn fork_merge_requests_snapshot_the_source_preference_without_deletion_rights() {
    with_project(|owner, author, target| {
        owner.post(
            &format!("{target}/members"),
            json!({"user_id":author.get("/api/v4/user")["id"],"access_level":20}),
        );
        let target_id = owner.get(target)["id"].clone();
        let fork = author.post(&format!("{target}/fork"), json!({}));
        let source = format!("/api/v4/projects/{}", fork["id"]);
        owner.post(
            &format!("{target}/repository/branches"),
            json!({"branch":"release","ref":"main"}),
        );
        let create = |branch: &str, destination: &str, choice: Option<bool>| {
            author.post(
                &format!("{source}/repository/commits"),
                json!({
                    "branch":branch,"start_branch":"main","commit_message":"Add work",
                    "actions":[{"action":"create","file_path":"work","content":branch}]
                }),
            );
            let mut input = json!({
                "title":branch,"source_branch":branch,"target_branch":destination,
                "target_project_id":target_id
            });
            if let Some(remove) = choice {
                input["remove_source_branch"] = json!(remove);
            }
            author.post(&format!("{source}/merge_requests"), input)
        };
        let settings = |remove: bool| {
            author.put(&source, json!({"remove_source_branch_after_merge":remove}));
            owner.put(target, json!({"remove_source_branch_after_merge":!remove}));
        };
        settings(true);
        let inherited = create("inherited", "main", None);
        let keep = create("keep", "release", Some(false));
        settings(false);
        let reversed = create("reversed", "main", None);

        let list = format!("{target}/merge_requests");
        let rows = owner.get(&list);
        for (created, expected) in [(&inherited, true), (&keep, false), (&reversed, false)] {
            let detail = owner.get(&format!("{list}/{}", created["iid"]));
            let listed = rows
                .as_array()
                .expect("merge requests")
                .iter()
                .find(|row| row["iid"] == created["iid"])
                .expect("listed fork request");
            for row in [created, &detail, listed] {
                assert_eq!(row["force_remove_source_branch"], expected);
                assert_eq!(row.get("should_remove_source_branch"), Some(&Value::Null));
            }
        }
        let merge = format!("{list}/{}/merge", inherited["iid"]);
        owner.expect(
            "PUT",
            &merge,
            Some(json!({"sha":inherited["sha"], "should_remove_source_branch":true})),
            400,
        );
        let detail = format!("{list}/{}", inherited["iid"]);
        assert_eq!(
            owner.get(&detail).get("should_remove_source_branch"),
            Some(&Value::Null)
        );
        let check_merge = |created: &Value, input: Value, expected: Value| {
            let path = format!("{list}/{}", created["iid"]);
            let merged = owner.put(&format!("{path}/merge"), input);
            let detail = owner.get(&path);
            let rows = owner.get(&format!("{list}?state=merged"));
            let listed = rows
                .as_array()
                .expect("merged requests")
                .iter()
                .find(|row| row["iid"] == created["iid"])
                .expect("merged request on list");
            for row in [&merged, &detail, listed] {
                assert_eq!(row["state"], "merged");
                assert_eq!(row.get("should_remove_source_branch"), Some(&expected));
            }
        };
        check_merge(&inherited, json!({"sha":inherited["sha"]}), Value::Null);
        check_merge(
            &keep,
            json!({"sha":keep["sha"],"should_remove_source_branch":false}),
            Value::Null,
        );
        for created in [&inherited, &keep] {
            let name = created["source_branch"].as_str().expect("fork branch");
            let branch = author.get(&format!("{source}/repository/branches/{name}"));
            assert_eq!(branch["commit"]["id"], created["sha"]);
        }

        let local = owner.get(&merge_request(owner, target, "same-project control"));
        check_merge(
            &local,
            json!({"sha":local["sha"],"should_remove_source_branch":false}),
            Value::Bool(false),
        );
        assert_eq!(
            owner.get(&format!("{target}/repository/branches/topic"))["commit"]["id"],
            local["sha"]
        );
    });
}

fn merge_request(api: Api, project: &str, description: &str) -> String {
    api.post(
        &format!("{project}/repository/commits"),
        json!({
            "branch":"topic","start_branch":"main","commit_message":"Update guide",
            "actions":[{"action":"create","file_path":"guide","content":"topic"}]
        }),
    );
    let path = format!("{project}/merge_requests");
    let mr=api.post(&path,json!({"title":"Update guide","source_branch":"topic","target_branch":"main","description":description}));
    format!("{path}/{}", mr["iid"])
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn closed_merge_request_list_matches_the_saved_close_time() {
    with_project(|owner, reader, project| {
        let path = merge_request(owner, project, "");
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        owner.put(&path, json!({"state_event":"close"}));
        let saved = reader.get(&path);
        assert_eq!(saved["state"], "closed");
        assert!(saved["closed_at"].is_string());
        let list = format!("{project}/merge_requests?state=closed&order_by=updated_at");
        for viewer in [owner, reader] {
            let rows = viewer.get(&list);
            assert_eq!(rows[0]["id"], saved["id"]);
            assert_eq!(rows[0]["closed_at"], saved["closed_at"]);
        }
        let simple = reader.get(&format!("{list}&view=simple"));
        assert_eq!(simple[0]["id"], saved["id"]);
        assert!(simple[0].get("closed_at").is_none());
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_detail_replaces_the_closer_after_reopening() {
    with_project(|owner, author, project| {
        let listing = format!("{project}/merge_requests");
        let owner_id = owner.get("/api/v4/user")["id"].clone();
        let author_id = author.get("/api/v4/user")["id"].clone();
        assert_ne!(owner_id, author_id);
        author.expect("GET", &listing, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":author_id,"access_level":30}),
        );
        owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Guide",
                "actions":[{"action":"create","file_path":"guide","content":"one"}]
            }),
        );
        let mr = author.post(
            &listing,
            json!({"title":"Review","source_branch":"topic","target_branch":"main"}),
        );
        let path = format!("{listing}/{}", mr["iid"]);
        let empty = |row: &Value| assert_eq!(row.get("closed_by"), Some(&Value::Null));
        let closed = |row: &Value, expected: &Value| {
            assert_eq!(row["state"], "closed");
            assert_eq!(row["closed_by"]["id"], *expected);
            assert!(row["closed_by"]["username"].is_string());
            assert!(row["closed_by"].get("email").is_none());
        };
        empty(&mr);
        empty(&owner.get(&path));
        closed(&owner.put(&path, json!({"state_event":"close"})), &owner_id);
        closed(&author.get(&path), &owner_id);
        empty(&owner.put(&path, json!({"state_event":"reopen"})));
        empty(&author.get(&path));
        closed(
            &author.put(&path, json!({"state_event":"close"})),
            &author_id,
        );
        closed(&owner.get(&path), &author_id);
        owner.expect(
            "DELETE",
            &format!("{project}/members/{author_id}"),
            None,
            204,
        );
        author.expect("GET", &path, None, 404);
        closed(&owner.get(&path), &author_id);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_merge_request_conflicts_follow_branch_contents() {
    with_project(|api, reader, project| {
        let commits = format!("{project}/repository/commits");
        api.post(
            &commits,
            json!({"branch":"topic","start_branch":"main","commit_message":"Add topic guide",
                   "actions":[{"action":"create","file_path":"guide","content":"topic"}]}),
        );
        let created = api.post(
            &format!("{project}/merge_requests"),
            json!({"title":"Review guide","source_branch":"topic","target_branch":"main"}),
        );
        let mr = format!("{project}/merge_requests/{}", created["iid"]);
        let check = |row: &Value, state: &str, conflicts: bool| {
            assert_eq!(row["id"], created["id"]);
            assert_eq!(row["iid"], created["iid"]);
            assert_eq!(row["state"], state);
            assert_eq!(row["has_conflicts"].as_bool(), Some(conflicts));
            assert!(row["merge_status"].is_string());
            assert_eq!(row["merge_status"] == "cannot_be_merged", conflicts);
        };
        check(&created, "opened", false);
        reader.expect("GET", &mr, None, 404);
        api.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        check(&reader.get(&mr), "opened", false);
        check(
            &api.put(&mr, json!({"state_event":"close"})),
            "closed",
            false,
        );
        check(
            &api.put(&mr, json!({"state_event":"reopen"})),
            "opened",
            false,
        );
        check(&api.get(&mr), "opened", false);

        let draft = |conflicts| {
            let row = api.put(&mr, json!({"title":"Draft: Review guide"}));
            assert_eq!(row["detailed_merge_status"], "draft_status");
            check(&row, "opened", conflicts);
            check(&reader.get(&mr), "opened", conflicts);
            check(
                &api.put(&mr, json!({"title":"Review guide"})),
                "opened",
                conflicts,
            );
        };
        draft(false);
        api.put(
            project,
            json!({"only_allow_merge_if_all_discussions_are_resolved":true}),
        );
        let thread = discussion(api, &mr);
        let blocked = |conflicts| {
            let row = reader.get(&mr);
            assert_eq!(row["blocking_discussions_resolved"], false);
            assert_eq!(row["detailed_merge_status"], "discussions_not_resolved");
            check(&row, "opened", conflicts);
        };
        blocked(false);

        // Both branches add the same previously absent file with different contents.
        api.post(
            &commits,
            json!({"branch":"main","commit_message":"Add competing guide",
                   "actions":[{"action":"create","file_path":"guide","content":"main"}]}),
        );
        blocked(true);
        api.put(&thread, json!({"resolved":true}));
        draft(true);
        for row in [reader.get(&mr), api.get(&mr)] {
            assert_eq!(row["detailed_merge_status"], "conflict");
            check(&row, "opened", true);
        }
        let linear = |conflicts| {
            api.put(project, json!({"merge_method":"ff"}));
            let row = reader.get(&mr);
            assert_eq!(row["detailed_merge_status"], "need_rebase");
            check(&row, "opened", conflicts);
            api.put(project, json!({"merge_method":"merge"}));
        };
        linear(true);
        let closed = api.put(&mr, json!({"state_event":"close"}));
        assert_eq!(closed["detailed_merge_status"], "not_open");
        check(&closed, "closed", true);
        // Keep a useful source change after resolving the add/add conflict.
        api.post(
            &commits,
            json!({"branch":"topic","commit_message":"Resolve guide and keep supplement",
                   "actions":[{"action":"update","file_path":"guide","content":"main"},
                              {"action":"create","file_path":"supplement","content":"topic details"}]}),
        );
        check(&reader.get(&mr), "closed", true);
        check(
            &api.put(&mr, json!({"state_event":"reopen"})),
            "opened",
            false,
        );
        for row in [reader.get(&mr), api.get(&mr)] {
            assert_eq!(row["detailed_merge_status"], "mergeable");
            check(&row, "opened", false);
        }
        linear(false);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn plain_issue_and_merge_request_notes_return_empty_commands_changes() {
    with_project(|api, outsider, project| {
        for parent in [issue(api, project), merge_request(api, project, "")] {
            let path = format!("{parent}/notes");
            let created = api.post(&path, json!({"body":"Checked the guide"}));
            outsider.expect("GET", &path, None, 404);
            let notes = api.get(&path);
            let listed = notes
                .as_array()
                .unwrap()
                .iter()
                .find(|note| note["id"] == created["id"])
                .unwrap();
            for note in [&created, listed] {
                assert_eq!(note["body"], "Checked the guide");
                assert_eq!(note["commands_changes"], json!({}), "{path}");
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn local_issue_and_merge_request_notes_report_their_origin() {
    with_project(|owner, reporter, project| {
        let parents = [issue(owner, project), merge_request(owner, project, "")];
        for parent in &parents {
            reporter.expect("GET", &format!("{parent}/notes"), None, 404);
        }
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reporter.get("/api/v4/user")["id"],"access_level":20}),
        );
        for parent in parents {
            let notes = format!("{parent}/notes");
            for (author, reader) in [(owner, reporter), (reporter, owner)] {
                let mut created = author.post(&notes, json!({"body":"Local comment"}));
                assert_eq!(created["imported"], false);
                assert_eq!(created["imported_from"], "none");
                assert!(reader.get(&notes).as_array().unwrap().contains(&created));
                let direct = format!("{notes}/{}", created["id"]);
                assert_eq!(
                    created.as_object_mut().unwrap().remove("commands_changes"),
                    Some(json!({}))
                );
                assert_eq!(reader.get(&direct), created);
                assert_eq!(author.put(&direct, json!({})), created);
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_diff_reply_keeps_the_line_position() {
    with_project(|owner, peer, project| {
        let mr = merge_request(owner, project, "");
        let refs = owner.get(&mr)["diff_refs"].clone();
        let position = json!({
            "position_type":"text", "old_path":"guide", "new_path":"guide",
            "base_sha":refs["base_sha"], "start_sha":refs["start_sha"],
            "head_sha":refs["head_sha"], "old_line":null, "new_line":1
        });
        let discussions = format!("{mr}/discussions");
        let thread = super::wait_for(8, "the repository to accept a line note", || {
            let note = json!({"body":"Review this line","position":position});
            let (status, body) = owner.send("POST", &discussions, Some(note));
            if status == 409 && body.contains("Repository is busy") {
                return None;
            }
            assert_eq!(status, 201);
            Some(serde_json::from_str::<Value>(&body).unwrap())
        });
        let root = &thread["notes"][0];
        assert_eq!(root["type"], "DiffNote");
        assert_eq!(root["position"], position);
        let path = format!("{discussions}/{}", thread["id"].as_str().unwrap());
        let notes = format!("{path}/notes");
        let user = peer.get("/api/v4/user");
        let body = json!({"body":"Follow-up"});
        peer.expect("POST", &notes, Some(body.clone()), 404);
        peer.expect("GET", &notes, None, 404);
        assert_eq!(owner.get(&path), thread);

        owner.post(
            &format!("{project}/members"),
            json!({"user_id":user["id"],"access_level":30}),
        );
        let reply = peer.post(&notes, body);
        assert_eq!(reply["type"], "DiffNote");
        assert_eq!(reply["position"], position);
        assert_eq!(reply["author"]["id"], user["id"]);
        assert_ne!(reply["id"], root["id"]);
        let direct = format!("{notes}/{}", reply["id"]);
        assert_eq!(owner.get(&direct), reply);
        assert_eq!(peer.get(&notes), json!([root, reply]));
        for resolved in [true, false] {
            let updated = owner.put(&path, json!({"resolved":resolved}));
            let saved = peer.get(&direct);
            assert_eq!(saved["resolved"], resolved);
            assert_eq!(saved["type"], "DiffNote");
            assert_eq!(saved["position"], position);
            assert_eq!(updated["notes"][1], saved);
            assert_eq!(peer.get(&notes), updated["notes"]);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_discussion_resolution_follows_replies() {
    with_project(|api, _, project| {
        let mr = merge_request(api, project, "");
        let path = format!("{mr}/discussions");
        api.post(&format!("{mr}/notes"), json!({"body":"Separate"}));
        let plain = &api.get(&path)[0];
        assert_eq!(plain["individual_note"], true);
        assert_eq!(plain["resolvable"], false);
        assert!(plain.get("resolved").is_none());
        let thread = api.post(&path, json!({"body":"Review"}));
        assert_eq!(thread["resolvable"], true);
        assert_eq!(thread["resolved"], false);
        let url = format!("{path}/{}", thread["id"].as_str().unwrap());
        for resolved in [true, false] {
            let changed = api.put(&url, json!({"resolved":resolved}));
            assert_eq!(changed["resolved"], resolved);
            let reply = api.post(&format!("{url}/notes"), json!({"body":"Reply"}));
            assert_eq!(reply["type"], "DiscussionNote");
            assert!(reply.get("position").is_none());
            assert_eq!(reply["resolved"], resolved);
            let current = api.get(&url);
            assert_eq!(current["resolvable"], true);
            assert_eq!(current["resolved"], resolved);
            assert!(api.get(&path).as_array().unwrap().contains(&current));
            for note in current["notes"].as_array().unwrap() {
                assert_eq!(note["resolved"], resolved);
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_discussion_returns_all_notes_even_at_page_boundary() {
    with_project(|api, _, project| {
        let mr = merge_request(api, project, "");
        let thread = discussion(api, &mr);
        let path = format!("{thread}/notes");
        let mut ids = vec![api.get(&thread)["notes"][0]["id"].clone()];
        for number in 2..=21 {
            ids.push(api.post(&path, json!({"body":format!("Note {number}")}))["id"].clone());
            if number >= 20 {
                let read = api.get(&path);
                assert_eq!(api.get(&thread)["notes"], read);
                assert_eq!(
                    read.as_array()
                        .unwrap()
                        .iter()
                        .map(|n| &n["id"])
                        .collect::<Vec<_>>(),
                    ids.iter().collect::<Vec<_>>()
                );
                assert_eq!(api.get(&format!("{path}?page=2&per_page=1")), read);
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_comments_and_replies_include_visibility_booleans() {
    with_project(|api, _, project| {
        let mr = merge_request(api, project, "");
        let first = api.post(&format!("{mr}/notes"), json!({"body":"Separate"}));
        let url = format!("{mr}/notes/{}", first["id"]);
        let thread = discussion(api, &mr);
        for note in [
            first,
            api.get(&url),
            api.put(&url, json!({"body":"Updated"})),
            api.get(&url),
            api.post(&format!("{thread}/notes"), json!({"body":"Reply"})),
            api.get(&thread)["notes"][1].clone(),
        ] {
            assert_eq!(note["internal"], false);
            assert_eq!(note["confidential"], false);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_drafts_only_become_notes_on_publication() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let notes = format!("{mr}/notes");
        let drafts = format!("{mr}/draft_notes");
        let bulk = format!("{drafts}/bulk_publish");
        api.expect("POST", &bulk, Some(json!({})), 204);
        assert_eq!(api.get(&drafts), json!([]));
        let draft = api.post(&drafts, json!({"note":"First"}));
        let url = format!("{drafts}/{}", draft["id"]);
        assert_eq!(api.get(&drafts), json!([draft]));
        let user = other.get("/api/v4/user");
        api.post(
            &format!("{project}/members"),
            json!({"user_id":user["id"],"access_level":30}),
        );
        assert_eq!(other.get(&drafts), json!([]));
        other.expect("GET", &url, None, 404);
        other.expect("PUT", &format!("{url}/publish"), None, 404);
        assert_eq!(api.put(&url, json!({"note":"Updated"}))["note"], "Updated");
        assert_eq!(api.get(&url)["note"], "Updated");
        assert_eq!(api.get(&notes), json!([]));
        api.expect("PUT", &format!("{url}/publish"), None, 204);
        assert_eq!(api.get(&drafts), json!([]));
        assert_eq!(api.get(&notes)[0]["body"], "Updated");
        api.expect("POST", &bulk, Some(json!({})), 204);
        assert_eq!(api.get(&notes).as_array().unwrap().len(), 1);
        let id = api.post(&drafts, json!({"note":"Discard"}))["id"].clone();
        api.expect("DELETE", &format!("{drafts}/{id}"), None, 204);
        assert_eq!(api.get(&drafts), json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_merge_request_can_merge_depends_on_target_access_not_state() {
    with_project(|owner, reader, project| {
        owner.post(
            &format!("{project}/repository/branches"),
            json!({"branch":"release","ref":"main"}),
        );
        owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide","content":"topic"}]
            }),
        );
        let list = format!("{project}/merge_requests");
        let created = owner.post(
            &list,
            json!({"title":"Add guide","source_branch":"topic","target_branch":"release"}),
        );
        let detail = format!("{list}/{}", created["iid"]);
        assert_eq!(created["user"]["can_merge"], true);
        reader.expect("GET", &detail, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        let check = |state: &str| {
            let mine = owner.get(&detail);
            assert_eq!(mine["state"], state);
            assert_eq!(mine["user"]["can_merge"], true);
            assert_eq!(reader.get(&detail)["user"]["can_merge"], false);
        };
        check("opened");
        for (event, state) in [("close", "closed"), ("reopen", "opened")] {
            let changed = owner.put(&detail, json!({"state_event":event}));
            assert_eq!(changed["user"]["can_merge"], true);
            check(state);
        }
        let rules = format!("{project}/protected_branches");
        owner.post(
            &rules,
            json!({"name":"release","push_access_level":0,"merge_access_level":0}),
        );
        assert_eq!(owner.get(&detail)["user"]["can_merge"], false);
        owner.expect("DELETE", &format!("{rules}/release"), None, 204);
        check("opened");
        owner.expect("POST", &format!("{project}/archive"), None, 201);
        assert_eq!(owner.get(&detail)["user"]["can_merge"], false);
        assert!(owner.get(&list)[0].get("user").is_none());
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn review_drawer_publishes_two_drafts_without_a_summary_or_approval() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let notes = format!("{mr}/notes");
        let drafts = format!("{mr}/draft_notes");
        let iid = &api.get(&mr)["iid"];
        let drawer = format!("/owner/thread-fixture/-/merge_requests/{iid}/drafts");
        let publish = format!("{drawer}/publish");
        for note in ["First", "Second"] {
            api.expect(
                "POST",
                &drawer,
                Some(json!({"draft_note":{"note":note}})),
                200,
            );
        }
        let pending = api.get(&drafts);
        assert_eq!(pending.as_array().unwrap().len(), 2);
        let input = json!({
            "ids":[pending[0]["id"],pending[1]["id"]],
            "reviewer_state":"reviewed","approve":false,"note":""
        });
        other.expect("POST", &publish, Some(input.clone()), 404);
        for invalid in [
            json!({"approve":true,"reviewer_state":"reviewed"}),
            json!({"reviewer_state":"requested_changes"}),
        ] {
            api.expect("POST", &publish, Some(invalid), 400);
        }
        assert_eq!(api.get(&drafts), pending);
        assert_eq!(api.get(&notes), json!([]));
        let result = api.expect("POST", &publish, Some(input.clone()), 200);
        assert_eq!(
            serde_json::from_str::<Value>(&result).unwrap(),
            json!({"summary_note_id":null})
        );
        assert_eq!(api.get(&drafts), json!([]));
        assert_eq!(api.get(&drawer), json!([]));
        api.expect("POST", &publish, Some(input), 404);
        let published = api.get(&notes);
        let rows = published.as_array().unwrap();
        assert_eq!(rows.len(), 2);
        for body in ["First", "Second"] {
            let note = rows.iter().find(|row| row["body"] == body).unwrap();
            assert_eq!(note["author"]["username"], "owner");
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_merge_request_references_follow_the_target_iid() {
    with_project(|api, other, project| {
        // Allocate another global ID first. The two projects share the same first IID.
        let first = api.get(&merge_request(api, project, ""));
        let parent = api.post(
            "/api/v4/groups",
            json!({"name":"Team","path":"team","visibility":"private"}),
        );
        let child = api.post(
            "/api/v4/groups",
            json!({"name":"Delivery","path":"delivery","visibility":"private","parent_id":parent["id"]}),
        );
        let target = api.post(
            "/api/v4/projects",
            json!({"name":"target-fixture","visibility":"private","namespace_id":child["id"],
                   "initialize_with_readme":true,"default_branch":"main"}),
        );
        let root = format!("/api/v4/projects/{}", target["id"]);
        let mr = merge_request(api, &root, "");
        other.expect("GET", &mr, None, 404);
        other.expect("GET", &format!("{root}/merge_requests"), None, 404);
        api.post(
            &format!("{root}/members"),
            json!({"user_id":other.get("/api/v4/user")["id"],"access_level":20}),
        );
        let row = other.get(&mr);
        assert_ne!(row["id"], first["id"]);
        assert_eq!(row["iid"], first["iid"]);
        let iid = row["iid"].as_i64().unwrap();
        let check = |value: &Value| {
            let short = format!("!{}", value["iid"].as_i64().unwrap());
            assert_eq!(value["reference"], short);
            assert_eq!(
                value["references"],
                json!({"short":short,"relative":short,"full":format!("team/delivery/target-fixture{short}")})
            );
        };
        check(&row);
        other.post(&format!("{mr}/notes"), json!({"body":"Checked"}));
        for event in ["close", "reopen"] {
            check(&api.put(&mr, json!({"state_event":event})));
        }
        check(&api.get(&mr));

        api.post(
            &format!("{root}/repository/commits"),
            json!({"branch":"next","start_branch":"main","commit_message":"Second change",
                   "actions":[{"action":"create","file_path":"next","content":"next"}]}),
        );
        let created = api.post(
            &format!("{root}/merge_requests"),
            json!({"title":"Second change","source_branch":"next","target_branch":"main"}),
        );
        let next = created["iid"].as_i64().unwrap();
        assert_ne!(next, iid);
        check(&created);
        check(&other.get(&format!("{root}/merge_requests/{next}")));
        let listed = other.get(&format!("{root}/merge_requests"));
        let listed = listed.as_array().unwrap();
        assert_eq!(listed.len(), 2);
        for value in listed {
            check(value);
        }

        for (group, prefix) in [
            (&child, "target-fixture"),
            (&parent, "team/delivery/target-fixture"),
        ] {
            let path = format!("/api/v4/groups/{}/merge_requests", group["id"]);
            let rows = api.get(&path);
            let rows = rows.as_array().unwrap();
            assert_eq!(rows.len(), 2);
            for item in rows {
                let short = format!("!{}", item["iid"]);
                assert_eq!(item["reference"], short);
                assert_eq!(item["references"]["short"], short);
                assert_eq!(item["references"]["relative"], format!("{prefix}{short}"));
                assert_eq!(
                    item["references"]["full"],
                    format!("team/delivery/target-fixture{short}")
                );
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_counters_follow_published_notes_and_parent_votes() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let check = |row: &Value, notes: i64, up: i64, down: i64| {
            assert_eq!(row["user_notes_count"], notes);
            assert_eq!(row["upvotes"], up);
            assert_eq!(row["downvotes"], down);
        };
        check(&api.get(&mr), 0, 0, 0);
        let drafts = format!("{mr}/draft_notes");
        let draft = api.post(&drafts, json!({"note":"Unpublished"}));
        let thread = discussion(api, &mr);
        api.post(&format!("{thread}/notes"), json!({"body":"Reply"}));
        let awards = format!("{mr}/award_emoji");
        api.post(&awards, json!({"name":"heart"}));
        let up = api.post(&awards, json!({"name":"thumbsup"}));
        other.expect("GET", &mr, None, 404);
        api.post(
            &format!("{project}/members"),
            json!({"user_id":other.get("/api/v4/user")["id"],"access_level":20}),
        );
        check(&other.get(&mr), 2, 1, 0);
        let note = other.post(&format!("{mr}/notes"), json!({"body":"Standalone"}));
        let note = format!("{mr}/notes/{}", note["id"]);
        api.post(&format!("{note}/award_emoji"), json!({"name":"thumbsup"}));
        other.post(&awards, json!({"name":"thumbsdown"}));
        check(&api.get(&format!("{project}/merge_requests"))[0], 3, 1, 1);
        check(&api.put(&mr, json!({"state_event":"close"})), 3, 1, 1);
        check(&api.put(&mr, json!({"state_event":"reopen"})), 3, 1, 1);
        api.expect("DELETE", &format!("{awards}/{}", up["id"]), None, 204);
        other.expect("DELETE", &note, None, 204);
        check(&api.get(&mr), 2, 0, 1);
        api.expect(
            "PUT",
            &format!("{drafts}/{}/publish", draft["id"]),
            None,
            204,
        );
        check(&other.get(&mr), 3, 0, 1);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_note_reactions_are_separate_from_parent_reactions() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let notes = format!("{mr}/notes");
        let note = api.post(&notes, json!({"body":"React"}));
        let path = format!("{notes}/{}/award_emoji", note["id"]);
        let parent = format!("{mr}/award_emoji");
        let heart = json!({"name":"heart"});
        api.post(&parent, heart.clone());
        assert_eq!(api.get(&path), json!([]));
        other.expect("POST", &path, Some(heart.clone()), 404);
        let award = api.post(&path, heart);
        assert_eq!(award["awardable_id"], note["id"]);
        assert_eq!(award["awardable_type"], "Note");
        assert_eq!(api.get(&path), json!([award]));
        let item = format!("{path}/{}", award["id"]);
        assert_eq!(api.get(&item)["name"], "heart");
        other.expect("DELETE", &item, None, 404);
        api.expect("DELETE", &item, None, 204);
        assert_eq!(api.get(&path), json!([]));
        assert_eq!(api.get(&parent).as_array().unwrap().len(), 1);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_closed_by_lists_only_visible_closing_merge_requests() {
    with_project(|owner, reader, project| {
        let issues = format!("{project}/issues");
        let target = owner.post(&issues, json!({"title":"Reference target"}));
        let other = owner.post(&issues, json!({"title":"Mention only"}));
        let path = format!("{issues}/{}/closed_by", target["iid"]);
        let mention = format!("{issues}/{}/closed_by", other["iid"]);
        reader.expect("GET", &path, None, 404);
        owner.expect("GET", &format!("{issues}/0/closed_by"), None, 404);
        assert_eq!(owner.get(&path), json!([]));
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        let list = format!("{project}/merge_requests");
        let create = |branch: &str| {
            owner.post(
                &format!("{project}/repository/commits"),
                json!({
                    "branch":branch,"start_branch":"main","commit_message":"Add work",
                    "actions":[{"action":"create","file_path":"work","content":branch}]
                }),
            );
            owner.post(
                &list,
                json!({
                    "title":"Related work","source_branch":branch,"target_branch":"main",
                    "description":format!("Closes #{}\n\nSee #{}",target["iid"],other["iid"])
                }),
            )
        };
        let first = create("topic-a");
        let second = create("topic-b");
        assert_eq!(reader.get(&mention), json!([]));
        let rows = reader.get(&path);
        assert_eq!(rows.as_array().unwrap().len(), 2);
        for (row, mr) in [(0, &second), (1, &first)] {
            for field in [
                "id",
                "iid",
                "project_id",
                "title",
                "source_branch",
                "target_branch",
                "state",
                "web_url",
            ] {
                assert!(rows[row].get(field).is_some());
                assert_eq!(rows[row][field], mr[field]);
            }
        }
        let temp = tempfile::tempdir().unwrap();
        let (status, headers, body) = super::request_with_headers(
            reader.base,
            &format!("{path}?per_page=1&page=1"),
            &["--header", &reader.user.private],
            &temp.path().join("page-headers"),
        );
        assert_eq!(status, 200);
        for (field, expected) in [
            ("x-total", "2"),
            ("x-total-pages", "2"),
            ("x-page", "1"),
            ("x-next-page", "2"),
        ] {
            assert_eq!(super::header_value(&headers, field), Some(expected));
        }
        let page: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(page.as_array().unwrap().len(), 1);
        assert_eq!(page[0]["id"], second["id"]);
        assert_eq!(
            reader.get(&format!("{path}?per_page=1&page=2"))[0]["id"],
            first["id"]
        );
        assert_eq!(reader.get(&format!("{path}?per_page=1&page=3")), json!([]));
        let newer = format!("{list}/{}", second["iid"]);
        for (event, state) in [("close", "closed"), ("reopen", "opened")] {
            owner.put(&newer, json!({"state_event":event}));
            let rows = reader.get(&path);
            assert_eq!(rows[0]["id"], second["id"]);
            assert_eq!(rows[0]["state"], state);
        }
        owner.put(
            &newer,
            json!({"description":format!("See #{}",target["iid"])}),
        );
        let remaining = reader.get(&path);
        assert_eq!(remaining.as_array().unwrap().len(), 1);
        assert_eq!(remaining[0]["id"], first["id"]);
        owner.put(project, json!({"merge_requests_access_level":"disabled"}));
        assert_eq!(reader.get(&path), json!([]));
        owner.put(project, json!({"merge_requests_access_level":"enabled"}));
        assert_eq!(reader.get(&path)[0]["id"], first["id"]);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_mentions_link_issues_both_ways_and_follow_edits() {
    with_project(|api, other, project| {
        let issue = issue(api, project);
        let number = api.get(&issue)["iid"].clone();
        let hidden = api.post(
            &format!("{project}/issues"),
            json!({"title":"Confidential","confidential":true}),
        );
        let mr = merge_request(
            api,
            project,
            &format!("See #{number} and #{}", hidden["iid"]),
        );
        let path = format!("{mr}/related_issues");
        let linked = api.get(&path);
        let links = |items: &Value| {
            items
                .as_array()
                .unwrap()
                .iter()
                .map(|item| item["iid"].clone())
                .collect::<Vec<_>>()
        };
        assert_eq!(links(&linked), vec![number.clone(), hidden["iid"].clone()]);
        assert_eq!(
            links(&api.get(&format!("{issue}/related_merge_requests"))),
            vec![api.get(&mr)["iid"].clone()]
        );
        other.expect("GET", &path, None, 404);
        api.put(&mr, json!({"description":format!("Example `#{number}`")}));
        assert_eq!(api.get(&path), json!([]));
    });
}

fn events(api: Api, parent: &str, resource: &str, kind: &str) -> Vec<Value> {
    let path = format!("{parent}/resource_{kind}_events");
    let list = api.get(&path);
    assert_eq!(api.get(&path), list);
    let id = api.get(parent)["id"].clone();
    let rows = list.as_array().unwrap().clone();
    for row in &rows {
        assert_eq!(row["resource_id"], id);
        assert_eq!(row["resource_type"], resource);
        assert_eq!(row["user"]["username"], "owner");
        assert_eq!(api.get(&format!("{path}/{}", row["id"])), *row);
    }
    rows
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_label_replacement_records_additions_before_removals() {
    with_project(|api, other, project| {
        let path = issue(api, project);
        let create = |name| {
            api.post(
                &format!("{project}/labels"),
                json!({"name":name,"color":"#113366"}),
            )
        };
        let a = create("Alpha");
        let b = create("Beta");
        api.put(&path, json!({"labels":"Alpha"}));
        other.expect("PUT", &path, Some(json!({"labels":"Beta"})), 404);
        for _ in 0..2 {
            let updated = api.put(&path, json!({"labels":"Beta"}));
            assert_eq!(updated["labels"], json!(["Beta"]));
        }
        let rows = events(api, &path, "Issue", "label");
        assert_eq!(rows.len(), 3);
        for (row, (action, label)) in rows.iter().zip([("add", &a), ("add", &b), ("remove", &a)]) {
            assert_eq!(row["action"], action);
            assert_eq!(row["label"]["id"], label["id"]);
        }
        assert_eq!(
            api.get(&format!("{path}/resource_label_events?page=2&per_page=1")),
            json!([rows[1]])
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn review_history_records_actual_changes_in_order() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let label = api.post(
            &format!("{project}/labels"),
            json!({"name":"Review","color":"#223355"}),
        );
        let milestone = api.post(&format!("{project}/milestones"), json!({"title":"Beta"}));
        for change in [
            json!({"labels":"Review"}),
            json!({"milestone_id":milestone["id"]}),
            json!({"state_event":"close"}),
            json!({"state_event":"reopen"}),
        ] {
            api.put(&mr, change.clone());
            api.put(&mr, change);
        }
        let history = |kind| events(api, &mr, "MergeRequest", kind);
        for (kind, item) in [("label", label), ("milestone", milestone)] {
            let rows = history(kind);
            assert_eq!(rows.len(), 1);
            assert_eq!(rows[0][kind]["id"], item["id"]);
            assert_eq!(rows[0]["action"], "add");
            other.expect("GET", &format!("{mr}/resource_{kind}_events"), None, 404);
        }
        let states = history("state");
        assert_eq!(states.len(), 2);
        assert_eq!(states[0]["state"], "closed");
        assert_eq!(states[1]["state"], "reopened");
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn prospective_merge_is_a_readable_two_parent_commit_and_leaves_branches_alone() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let commit = |key: &str| api.get(&format!("{project}/repository/commits/{key}"));
        let base = commit("main")["id"].clone();
        let topic = commit("topic")["id"].clone();
        let preview = format!("{mr}/merge_ref");
        other.expect("GET", &preview, None, 404);
        let first = api.get(&preview);
        assert_eq!(api.get(&preview), first);
        let merged = commit(first["commit_id"].as_str().unwrap());
        assert_eq!(merged["parent_ids"], json!([base, topic]));
        assert_eq!(api.get(&mr)["state"], "opened");
        assert_eq!(commit("main")["id"], base);
        assert_eq!(commit("topic")["id"], topic);
        api.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","commit_message":"Second",
                "actions":[{"action":"update","file_path":"guide","content":"new"}]
            }),
        );
        let next = api.get(&preview);
        assert_ne!(first, next);
        assert_eq!(
            commit(next["commit_id"].as_str().unwrap())["parent_ids"],
            json!([base, commit("topic")["id"]])
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn owner_can_delete_a_merge_request_without_deleting_the_branch() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let user = other.get("/api/v4/user");
        api.post(
            &format!("{project}/members"),
            json!({"user_id":user["id"],"access_level":40}),
        );
        let thread = discussion(api, &mr);
        api.post(&format!("{thread}/notes"), json!({"body":"Review"}));
        api.get(&format!("{mr}/merge_ref"));
        other.expect("DELETE", &mr, None, 403);
        assert_eq!(api.get(&mr)["state"], "opened");
        api.expect("DELETE", &mr, None, 204);
        api.expect("GET", &mr, None, 404);
        api.expect("DELETE", &mr, None, 404);
        assert_eq!(api.get(&format!("{project}/merge_requests")), json!([]));
        assert_eq!(
            api.get(&format!("{project}/repository/branches/topic"))["name"],
            "topic"
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn native_unmerged_mr_has_no_merge_time_branch_removal_choice() {
    with_project(|owner, reader, project| {
        let commit = owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide","content":"topic"}]
            }),
        );
        let list = format!("{project}/merge_requests");
        let mr = owner.post(
            &list,
            json!({"title":"Review guide","source_branch":"topic","target_branch":"main"}),
        );
        let path = format!("{list}/{}", mr["iid"]);
        let check = |row: &Value, state: &str| {
            assert_eq!(row["id"], mr["id"]);
            assert_eq!(row["state"], state);
            assert_eq!(row["merge_when_pipeline_succeeds"], false);
            assert_eq!(row.get("should_remove_source_branch"), Some(&Value::Null));
        };
        check(&mr, "opened");
        reader.expect("GET", &path, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        check(&reader.get(&path), "opened");
        for (event, state) in [("close", "closed"), ("reopen", "opened")] {
            check(&owner.put(&path, json!({"state_event":event})), state);
            check(&reader.get(&path), state);
            check(&owner.get(&path), state);
        }
        let preference = owner.put(&path, json!({"remove_source_branch":true}));
        assert_eq!(preference["force_remove_source_branch"], true);
        check(&preference, "opened");
        check(&reader.get(&path), "opened");
        let branch = owner.get(&format!("{project}/repository/branches/topic"));
        assert_eq!(branch["commit"]["id"], commit["id"]);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn close_updates_the_source_branch_preference_without_deleting_the_branch() {
    with_project(|owner, reader, project| {
        let path = merge_request(owner, project, "");
        let branch = format!("{project}/repository/branches/topic");
        let head = owner.get(&branch)["commit"]["id"].clone();
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        let check = |row: &Value, state: &str, remove: bool| {
            assert_eq!(row["state"], state);
            assert_eq!(row["force_remove_source_branch"], remove);
            assert_eq!(row.get("should_remove_source_branch"), Some(&Value::Null));
        };
        check(
            &owner.put(&path, json!({"remove_source_branch":true})),
            "opened",
            true,
        );
        for remove in [false, true] {
            let update = json!({"state_event":"close","remove_source_branch":remove});
            check(&owner.put(&path, update), "closed", remove);
            check(&owner.get(&path), "closed", remove);
            check(&reader.get(&path), "closed", remove);
            assert_eq!(owner.get(&branch)["commit"]["id"], head);
            check(
                &owner.put(&path, json!({"state_event":"reopen"})),
                "opened",
                remove,
            );
        }
        let close = |remove: bool| json!({"state_event":"close","remove_source_branch":remove});
        let first = owner.put(&path, close(true));
        let events = format!("{path}/resource_state_events");
        let before = owner.get(&events);
        assert!(before.as_array().is_some_and(|events| {
            events
                .iter()
                .filter(|event| event["state"] == "closed")
                .count()
                == 3
        }));
        assert!(first["closed_at"].is_string());
        reader.expect("PUT", &path, Some(close(false)), 403);
        check(&owner.get(&path), "closed", true);
        for remove in [true, false, false] {
            let saved = owner.put(&path, close(remove));
            check(&saved, "closed", remove);
            assert_eq!(saved["closed_at"], first["closed_at"]);
            check(&reader.get(&path), "closed", remove);
        }
        assert_eq!(owner.get(&events), before);
        assert_eq!(owner.get(&branch)["commit"]["id"], head);
        check(
            &owner.put(&path, json!({"state_event":"reopen"})),
            "opened",
            false,
        );
        reader.expect("PUT", &path, Some(close(true)), 403);
        check(&owner.get(&path), "opened", false);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn rejected_auto_merge_keeps_the_merge_request_unscheduled() {
    with_project(|api, other, project| {
        api.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide","content":"topic"}]
            }),
        );
        let requests = format!("{project}/merge_requests");
        let created = api.post(
            &requests,
            json!({"title":"Add guide","source_branch":"topic","target_branch":"main"}),
        );
        assert_eq!(created["merge_when_pipeline_succeeds"], false);
        let path = format!("{requests}/{}", created["iid"]);
        other.expect("GET", &path, None, 404);
        for options in [
            json!({"auto_merge":true}),
            json!({"merge_when_pipeline_succeeds":true}),
        ] {
            api.expect("PUT", &format!("{path}/merge"), Some(options), 400);
            let saved = api.get(&path);
            assert_eq!(saved["state"], "opened");
            assert_eq!(saved["merge_when_pipeline_succeeds"], false);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn context_commits_are_ordered_and_can_be_removed_idempotently() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let commit =
            |key: &str| api.get(&format!("{project}/repository/commits/{key}"))["id"].clone();
        let base = commit("main");
        let head = commit("topic");
        let url = format!("{mr}/context_commits");
        let input = json!({"commits":[base,head]});
        assert_eq!(api.get(&url), json!([]));
        api.expect("DELETE", &url, Some(input.clone()), 204);
        other.expect("POST", &url, Some(input.clone()), 404);
        api.expect("POST", &url, Some(json!({"commits":[base,"invalid"]})), 400);
        assert_eq!(api.get(&url), json!([]));
        let created = api.post(&url, input.clone());
        assert_eq!(created[0]["id"], base);
        assert_eq!(created[1]["id"], head);
        api.expect("POST", &url, Some(input.clone()), 400);
        let saved = api.get(&url);
        assert_eq!(saved[0]["id"], base);
        assert_eq!(saved[1]["id"], head);
        assert_eq!(api.get(&format!("{url}?per_page=1&page=2"))[0]["id"], head);
        api.expect("DELETE", &url, Some(input), 204);
        assert_eq!(api.get(&url), json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn replacing_an_issue_milestone_records_only_the_new_assignment() {
    with_project(|api, other, project| {
        let path = issue(api, project);
        let milestones = format!("{project}/milestones");
        let first = api.post(&milestones, json!({"title":"Alpha"}));
        let second = api.post(&milestones, json!({"title":"Beta"}));
        api.put(&path, json!({"milestone_id":first["id"]}));
        let replace = json!({"milestone_id":second["id"]});
        other.expect("PUT", &path, Some(replace.clone()), 404);
        assert_eq!(api.get(&path)["milestone"]["id"], first["id"]);
        api.put(&path, replace.clone());
        api.put(&path, replace);
        assert_eq!(api.get(&path)["milestone"]["id"], second["id"]);

        let rows = events(api, &path, "Issue", "milestone");
        assert_eq!(rows.len(), 2);
        for (row, milestone) in rows.iter().zip([first, second]) {
            assert_eq!(row["action"], "add");
            assert_eq!(row["milestone"]["id"], milestone["id"]);
            assert_eq!(row["state"], "opened");
        }
        let page = format!("{path}/resource_milestone_events?page=2&per_page=1");
        assert_eq!(api.get(&page), json!([rows[1]]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_resource_history_preserves_add_remove_and_restricts_confidential_items() {
    with_project(|api, other, project| {
        let path = issue(api, project);
        let label = api.post(
            &format!("{project}/labels"),
            json!({"name":"Design","description":"Notes","color":"#113366"}),
        );
        let milestone = api.post(&format!("{project}/milestones"), json!({"title":"Beta"}));
        for (kind, item, add, remove) in [
            (
                "label",
                &label,
                json!({"labels":"Design"}),
                json!({"labels":""}),
            ),
            (
                "milestone",
                &milestone,
                json!({"milestone_id":milestone["id"]}),
                json!({"milestone_id":0}),
            ),
        ] {
            assert!(events(api, &path, "Issue", kind).is_empty());
            api.put(&path, add.clone());
            api.put(&path, add);
            let added = events(api, &path, "Issue", kind);
            assert_eq!(added.len(), 1);
            assert_eq!(added[0]["action"], "add");
            assert_eq!(added[0][kind]["id"], item["id"]);
            api.put(&path, remove);
            let removed = events(api, &path, "Issue", kind);
            assert_eq!(removed.len(), 2);
            assert_eq!(removed[0], added[0]);
            assert_eq!(removed[1]["action"], "remove");
            assert_eq!(removed[1][kind]["id"], item["id"]);
            if kind == "milestone" {
                assert_eq!(removed[1]["state"], "opened");
            }
        }
        let hidden = api.post(
            &format!("{project}/issues"),
            json!({"title":"Restricted","confidential":true,"labels":"Design"}),
        );
        let list = format!("{project}/issues/{}/resource_label_events", hidden["iid"]);
        let id = api.get(&list)[0]["id"].clone();
        assert!(id.is_number());
        api.expect(
            "GET",
            &format!("{path}/resource_label_events/{id}"),
            None,
            404,
        );
        let user = other.get("/api/v4/user");
        api.post(
            &format!("{project}/members"),
            json!({"user_id":user["id"],"access_level":10}),
        );
        other.expect("GET", &list, None, 404);
        other.expect("GET", &format!("{list}/{id}"), None, 404);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn deleted_milestones_leave_no_issue_events_in_pages_or_detail() -> std::io::Result<()> {
    let file = tempfile::NamedTempFile::new()?;
    with_project(|api, _, project| {
        let path = issue(api, project);
        let feed = format!("{path}/resource_milestone_events");
        let check_page = |url: &str, total: &str, expected: &[Value]| {
            let (status, headers, body) = super::request_with_headers(
                api.base,
                url,
                &["--header", &api.user.private],
                file.path(),
            );
            assert_eq!(status, 200);
            assert_eq!(super::header_value(&headers, "X-Total"), Some(total));
            assert!(
                matches!(serde_json::from_str::<Vec<Value>>(&body), Ok(rows) if rows == expected)
            );
            headers
        };
        let milestones = format!("{project}/milestones");
        let first = api.post(&milestones, json!({"title":"Alpha"}));
        api.put(&path, json!({"milestone_id":first["id"]}));
        let added = events(api, &path, "Issue", "milestone");
        assert_eq!(added.len(), 1);
        let detail = format!("{feed}/{}", added[0]["id"]);

        let milestone = format!("{milestones}/{}", first["id"]);
        api.expect("DELETE", &milestone, None, 204);
        api.expect("GET", &milestone, None, 404);
        assert!(api.get(&path)["milestone"].is_null());
        check_page(&feed, "0", &[]);
        api.expect("GET", &detail, None, 404);

        let second = api.post(&milestones, json!({"title":"Beta"}));
        api.put(&path, json!({"milestone_id":second["id"]}));
        let current = events(api, &path, "Issue", "milestone");
        assert_eq!(current.len(), 1);
        assert_eq!(current[0]["milestone"]["id"], second["id"]);
        let headers = check_page(&format!("{feed}?per_page=1"), "1", &current);
        assert_eq!(super::header_value(&headers, "X-Total-Pages"), Some("1"));
        assert_eq!(api.get(&format!("{feed}?per_page=1&page=2")), json!([]));
        api.expect("GET", &detail, None, 404);
    });
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_issue_checklist_fields_follow_ce_semantics() {
    with_project(|api, reader, project| {
        let listing = format!("{project}/issues");
        let created = api.post(&listing, json!({"title":"Verify guide"}));
        let issue = format!("{listing}/{}", created["iid"]);
        let check = |row: &Value, status: Option<&str>, count: i32| {
            assert_eq!(row["id"], created["id"]);
            assert_eq!(row["has_tasks"].as_bool(), Some(count == 0));
            assert_eq!(row.get("task_status"), status.map(|s| json!(s)).as_ref());
            assert_eq!(row["task_completion_status"]["count"], count);
        };
        check(&created, Some(""), 0);
        reader.expect("GET", &issue, None, 404);
        api.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        check(&reader.get(&issue), Some(""), 0);
        for (description, status, count) in [
            (
                "No remaining checklist",
                Some("0 of 0 checklist items completed"),
                0,
            ),
            ("- [x] Build\n- [ ] Verify", None, 2),
            ("- [x] Build\n- [x] Verify", None, 2),
            ("", Some(""), 0),
        ] {
            let changed = api.put(&issue, json!({"description":description}));
            check(&changed, status, count);
            check(&reader.get(&issue), status, count);
            let rows = api.get(&listing);
            check(&rows[0], status, count);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_issues_expose_a_null_move_destination_until_moved() {
    with_project(|owner, reader, project| {
        let listing = format!("{project}/issues");
        let first = owner.post(&listing, json!({"title":"Verify guide"}));
        let path = format!("{listing}/{}", first["iid"]);
        let check = |row: &Value, original: &Value| {
            assert_eq!(row["id"], original["id"]);
            // Indexing a missing serde_json key also yields null.
            assert_eq!(row.get("moved_to_id"), Some(&Value::Null));
        };
        check(&first, &first);
        reader.expect("GET", &path, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        check(&reader.get(&path), &first);
        for event in ["close", "reopen"] {
            let changed = owner.put(&path, json!({"state_event":event}));
            check(&changed, &first);
            check(&reader.get(&path), &first);
        }
        let second = owner.post(&listing, json!({"title":"Check permissions"}));
        check(&second, &second);
        for (page, original) in [(1, &first), (2, &second)] {
            let rows = owner.get(&format!(
                "{listing}?order_by=created_at&sort=asc&per_page=1&page={page}"
            ));
            check(&rows[0], original);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_and_merge_request_progress_tracks_description_tasks() {
    with_project(|api, outsider, project| {
        let empty = json!({"count":0,"completed_count":0});
        for parent in [issue(api, project), merge_request(api, project, "")] {
            outsider.expect("GET", &parent, None, 404);
            assert_eq!(api.get(&parent)["task_completion_status"], empty);
            for (description, expected) in [
                (
                    "- [x] Build\n- [ ] Verify",
                    json!({"count":2,"completed_count":1}),
                ),
                (
                    "- [x] Build\n- [x] Verify",
                    json!({"count":2,"completed_count":2}),
                ),
                (
                    "| Done | Work |\n| --- | --- |\n| [ ] | Verify |\n| [x] | Build |",
                    json!({"count":2,"completed_count":1}),
                ),
                (
                    "| Done | Work |\n| --- | --- |\n| \\[x] | Escaped |\n| `[x]` | Code |",
                    empty.clone(),
                ),
                ("No remaining checklist", empty.clone()),
            ] {
                let changed = api.put(&parent, json!({"description":description}));
                assert_eq!(changed["task_completion_status"], expected);
                assert_eq!(api.get(&parent)["task_completion_status"], expected);
                let collection = parent.rsplit_once('/').unwrap().0;
                let rows = api.get(collection);
                assert_eq!(rows[0]["id"], changed["id"]);
                assert_eq!(rows[0]["task_completion_status"], expected);
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn unscheduled_native_mr_has_explicit_null_merge_after_except_in_simple_view() {
    with_project(|owner, reader, project| {
        let commit = owner.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide","content":"topic"}]
            }),
        );
        let list = format!("{project}/merge_requests");
        let mr = owner.post(
            &list,
            json!({"title":"Review guide","source_branch":"topic","target_branch":"main"}),
        );
        let path = format!("{list}/{}", mr["iid"]);
        reader.expect("GET", &path, None, 404);
        owner.post(
            &format!("{project}/members"),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        let detail = reader.get(&path);
        let closed = owner.put(&path, json!({"state_event":"close"}));
        let reopened = owner.put(&path, json!({"state_event":"reopen"}));
        let again = owner.get(&path);
        assert!(again["prepared_at"].is_string());
        assert_eq!(again["diff_refs"]["head_sha"], commit["id"]);

        let rows = reader.get(&list);
        let simple = reader.get(&format!("{list}?view=simple"));
        assert_eq!(simple[0]["id"], mr["id"]);
        assert!(simple[0].get("merge_after").is_none());
        for (stage, row) in [
            ("create", &mr),
            ("reporter", &detail),
            ("close", &closed),
            ("reopen", &reopened),
            ("reload", &again),
            ("list", &rows[0]),
        ] {
            assert_eq!(row["id"], mr["id"], "{stage}");
            assert_eq!(row.get("merge_after"), Some(&Value::Null), "{stage}");
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn source_removal_preference_snapshots_project_default_at_creation() {
    with_project(|owner, other, project| {
        let field = "remove_source_branch_after_merge";
        assert_eq!(owner.get(project)[field], true);
        let create = |branch: &str, choice: Option<bool>| {
            owner.post(
                &format!("{project}/repository/commits"),
                json!({
                    "branch":branch,"start_branch":"main","commit_message":"Add work",
                    "actions":[{"action":"create","file_path":"work","content":branch}]
                }),
            );
            let mut input = json!({"title":branch,"source_branch":branch,"target_branch":"main"});
            if let Some(remove) = choice {
                input["remove_source_branch"] = json!(remove);
            }
            owner.post(&format!("{project}/merge_requests"), input)
        };
        let inherited = create("inherited", None);
        let path = format!("{project}/merge_requests/{}", inherited["iid"]);
        assert_eq!(inherited["force_remove_source_branch"], true);
        assert_eq!(
            create("keep", Some(false))["force_remove_source_branch"],
            false
        );
        let update = json!({"remove_source_branch_after_merge":false});
        other.expect("PUT", project, Some(update.clone()), 404);
        assert_eq!(owner.get(project)[field], true);
        assert_eq!(owner.put(project, update)[field], false);
        assert_eq!(
            create("keep-default", None)["force_remove_source_branch"],
            false
        );
        assert_eq!(
            create("remove", Some(true))["force_remove_source_branch"],
            true
        );
        for event in ["close", "reopen"] {
            owner.put(&path, json!({"state_event":event}));
            let saved = owner.get(&path);
            assert_eq!(saved["force_remove_source_branch"], true);
            assert_eq!(saved.get("should_remove_source_branch"), Some(&Value::Null));
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn missing_merge_request_discussion_fields_reject_writes_without_changes() {
    with_project(|api, _, project| {
        let mr = merge_request(api, project, "");
        let list = format!("{mr}/discussions");
        let thread = discussion(api, &mr);
        let notes = format!("{thread}/notes");
        let before = api.get(&list);
        for (method, path, field) in [
            ("POST", &list, "body"),
            ("POST", &notes, "body"),
            ("PUT", &thread, "resolved"),
        ] {
            for payload in [None, Some(json!({}))] {
                let body = api.expect(method, path, payload, 400);
                assert_eq!(
                    serde_json::from_str::<Value>(&body).expect("JSON API error"),
                    json!({"error":format!("{field} is missing")})
                );
                assert_eq!(api.get(&list), before);
            }
            api.expect(method, path, Some(json!({(field):42})), 422);
            assert_eq!(api.get(&list), before);
        }
        api.post(&notes, json!({"body":"Reply"}));
        let changed = api.put(&thread, json!({"resolved":true}));
        assert_eq!(changed["notes"].as_array().map(Vec::len), Some(2));
        assert_eq!(changed["notes"][0]["resolved"], true);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merged_description_links_readable_issues_only_in_prose() {
    with_project(|owner, developer, project| {
        owner.post(
            &format!("{project}/members"),
            json!({
                "user_id":developer.get("/api/v4/user")["id"], "access_level":30,
            }),
        );
        let issues = format!("{project}/issues");
        owner.post(&issues, json!({"title":"First"}));
        let issue = owner.post(&issues, json!({"title":"Related work"}));
        let source = "Related to #2, `#2`, and #404";
        let path = merge_request(developer, project, source);
        let merged = owner.put(&format!("{path}/merge"), json!({}));
        assert_eq!(merged["state"], "merged");
        for viewer in [owner, developer] {
            assert_eq!(viewer.get(&path)["description"], source);
            let page = viewer.expect("GET", "/owner/thread-fixture/-/merge_requests/1", None, 200);
            let description = page
                .split_once(r#"data-testid="description-content""#)
                .expect("description")
                .1
                .split_once("<textarea")
                .expect("task source")
                .0;
            let link = format!(
                r#"href="{}">#2</a>"#,
                issue["web_url"].as_str().expect("issue link")
            );
            assert!(description.contains(&link), "{description}");
            assert_eq!(description.matches("gfm-issue").count(), 1);
            assert!(description.contains("<code>#2</code>"));
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn replacing_a_merge_request_milestone_only_removes_on_clear() {
    with_project(|api, _, project| {
        let path = merge_request(api, project, "");
        let milestones = format!("{project}/milestones");
        let first = api.post(&milestones, json!({"title":"Alpha"}));
        let second = api.post(&milestones, json!({"title":"Beta"}));
        for milestone in [&first, &second, &second] {
            api.put(&path, json!({"milestone_id":milestone["id"]}));
        }
        let history = || events(api, &path, "MergeRequest", "milestone");
        let rows = history();
        assert_eq!(rows.len(), 2);
        for (row, milestone) in rows.iter().zip([&first, &second]) {
            assert_eq!(row["action"], "add");
            assert_eq!(row["milestone"]["id"], milestone["id"]);
        }
        let page = format!("{path}/resource_milestone_events?page=2&per_page=1");
        let file = tempfile::NamedTempFile::new().expect("headers");
        let (status, headers, body) = super::request_with_headers(
            api.base,
            &page,
            &["--header", &api.user.private],
            file.path(),
        );
        assert_eq!(status, 200);
        assert_eq!(super::header_value(&headers, "X-Total"), Some("2"));
        assert_eq!(
            serde_json::from_str::<Value>(&body).expect("second page"),
            json!([rows[1]])
        );
        api.put(&path, json!({"milestone_id":0}));
        let cleared = history();
        assert_eq!(cleared.len(), 3);
        assert_eq!(cleared[2]["action"], "remove");
        assert_eq!(cleared[2]["milestone"]["id"], second["id"]);
    });
}
