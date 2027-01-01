use super::{Api, discussion, merge_request, with_project};
use serde_json::{Value, json};

const PROJECT: &str = "owner/thread-fixture";
const WIDGET: &str = include_str!(
    "../../../tools/frontend/vendor/gitlab/vue_merge_request_widget/queries/states/draft.query.graphql"
);

fn graphql(api: Api<'_>, query: &str, variables: Value) -> Value {
    serde_json::from_str(&api.expect(
        "POST",
        "/api/graphql",
        Some(json!({"query":query,"variables":variables})),
        200,
    ))
    .unwrap()
}

fn data(api: Api<'_>, query: &str, variables: Value) -> Value {
    let result = graphql(api, query, variables);
    assert!(result["errors"].is_null(), "{result}");
    result["data"].clone()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn accepted_merge_time_agrees_with_rest_to_the_millisecond() {
    use crate::{GitAccount, Postgres, checked, serve};
    use std::process::Command;

    let dir = tempfile::tempdir().unwrap();
    let db = Postgres::start(dir.path());
    let (_server, base) = serve(db.forge(), dir.path());
    let owner = GitAccount::create(&db, dir.path(), &base, "owner");
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"clock","initialize_with_readme":true,"default_branch":"main"}),
    );
    let path = merge_request(api, &format!("/api/v4/projects/{}", project["id"]), "");
    let mr = api.get(&path);
    let vars = json!({"path":project["path_with_namespace"],"iid":mr["iid"].to_string()});
    let query = "query($path: ID!, $iid: String!) {
        project(fullPath: $path) { mergeRequest(iid: $iid) { mergedAt } }
    }";
    let read = || data(api, query, vars.clone())["project"]["mergeRequest"]["mergedAt"].clone();
    let merged = api.put(&format!("{path}/merge"), json!({"sha":mr["sha"]}));
    assert_eq!(merged["state"], "merged");
    assert_eq!(read(), merged["merged_at"]);

    // Exercise sub-millisecond truncation independently of the system clock.
    checked(Command::new("psql").args([
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE review_activity SET created_at='2030-02-03T04:05:06.123987Z'
         WHERE action='accepted'",
    ]));
    let stored = api.get(&path);
    assert_eq!(stored["merged_at"], "2030-02-03T04:05:06.123Z");
    assert_eq!(read(), stored["merged_at"]);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_progress_counts_markdown_table_cells() {
    with_project(|api, other, project| {
        // GitLab FOSS spec/models/concerns/taskable_spec.rb, table task items.
        let table = "|     | Action       | When    |
| --- | ------------ | ------- |
| [ ] | Do something | Soon    |
| [x] | Do nothing   | **Now** |";
        let mr = merge_request(api, project, table);
        let vars = json!({"path":PROJECT,"iid":api.get(&mr)["iid"].to_string()});
        let query = "query($path: ID!, $iid: String!) {
            project(fullPath: $path) {
                mergeRequest(iid: $iid) {
                    taskCompletionStatus { completedCount count }
                }
            }
        }";
        assert!(data(other, query, vars.clone())["project"].is_null());
        let progress = || {
            data(api, query, vars.clone())["project"]["mergeRequest"]["taskCompletionStatus"]
                .clone()
        };
        assert_eq!(progress(), json!({"completedCount":1,"count":2}));

        let edited = r#"- [x] regular item

| Task | Done |
| --- | --- |
| checked | [X] |
| code | `[x]` |
| escaped | \[x] |
| extra | [ ] later |
| inapplicable | [~] |

```
| Task | Done |
| --- | --- |
| code | [x] |
```"#;
        api.put(&mr, json!({"description":edited}));
        assert_eq!(progress(), json!({"completedCount":2,"count":2}));
        api.put(&mr, json!({"description":"No remaining checklist"}));
        assert_eq!(progress(), json!({"completedCount":0,"count":0}));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn widget_respects_the_project_discussion_policy() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let row = api.get(&mr);
        let vars = json!({"projectPath":PROJECT,"iid":row["iid"].to_string()});
        assert!(data(other, WIDGET, vars.clone())["project"].is_null());
        let check = |mergeable: bool| {
            let result = data(api, WIDGET, vars.clone());
            let item = &result["project"]["mergeRequest"];
            assert_eq!(
                item["id"],
                format!("gid://gitlab/MergeRequest/{}", row["id"])
            );
            assert_eq!(item["title"], "Update guide");
            assert_eq!(item["draft"], false);
            assert_eq!(item["userPermissions"]["updateMergeRequest"], true);
            assert_eq!(item["mergeableDiscussionsState"], mergeable);
        };
        check(true);
        let thread = discussion(api, &mr);
        check(true);
        api.put(
            project,
            json!({"only_allow_merge_if_all_discussions_are_resolved":true}),
        );
        check(false);
        api.put(&thread, json!({"resolved":true}));
        check(true);
        api.put(&thread, json!({"resolved":false}));
        check(false);
    });
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn upgrade_preserves_rest_ids_and_disambiguates_legacy_notes() {
    use crate::Postgres;
    use sqlx::{Connection, PgConnection};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let mut conn = PgConnection::connect(db.dsn.as_str()).await.unwrap();
    let mut older = gitcrab_schema::migrator();
    older.migrations.to_mut().retain(|m| m.version < 323);
    older.run(&mut conn).await.unwrap();
    sqlx::raw_sql(
        "INSERT INTO accounts(username,token_digest) VALUES('owner',sha256('owner'::bytea));
         INSERT INTO projects(id,name,owner,ready) VALUES(gen_random_uuid(),'fixture','owner',true);
         INSERT INTO issues(project_id,iid,author,title) SELECT id,1,'owner','Issue' FROM projects;
         INSERT INTO issue_notes(issue_id,author,body) SELECT id,'owner','Original' FROM issues;
         INSERT INTO reviews(id,project_id,iid,author,title,source_branch,target_branch)
            SELECT gen_random_uuid(),id,1,'owner','Review','topic','main' FROM projects;
         INSERT INTO review_comments(review_id,author,body)
            SELECT id,'owner','Comment' FROM reviews CROSS JOIN generate_series(1,2);",
    )
    .execute(&mut conn)
    .await
    .unwrap();
    // Restoring source addresses for new imports must not reassign existing links.
    let links = "SELECT id,discussion_id FROM review_comment_details ORDER BY id";
    let before: Vec<(i64, String)> = sqlx::query_as(links).fetch_all(&mut conn).await.unwrap();
    assert_eq!(before.len(), 2);
    gitcrab_schema::migrator().run(&mut conn).await.unwrap();
    let after: Vec<(i64, String)> = sqlx::query_as(links).fetch_all(&mut conn).await.unwrap();
    assert_eq!(after, before);
    let ids: Vec<(i64, i64)> =
        sqlx::query_as("SELECT id,coalesce(legacy_graphql_id,id) FROM review_comments ORDER BY id")
            .fetch_all(&mut conn)
            .await
            .unwrap();
    assert_eq!(ids, [(1, 3), (2, 2)]);
    let id: i64 = sqlx::query_scalar(
        "INSERT INTO review_comments(review_id,author,body)
         SELECT id,'owner','New' FROM reviews RETURNING id",
    )
    .fetch_one(&mut conn)
    .await
    .unwrap();
    assert_eq!(id, 4);
    let id: i64 = sqlx::query_scalar(
        "INSERT INTO issue_notes(issue_id,author,body)
         SELECT id,'owner','New' FROM issues RETURNING id",
    )
    .fetch_one(&mut conn)
    .await
    .unwrap();
    assert_eq!(id, 5);
}

const NOTES: &str = include_str!(
    "../../../tools/frontend/vendor/gitlab/app/graphql/queries/mcp/merge_requests/get_merge_request_notes.query.graphql"
);

fn query_notes(api: Api<'_>, iid: &str, mut vars: Value) -> Value {
    vars["fullPath"] = json!(PROJECT);
    vars["iid"] = json!(iid);
    data(api, NOTES, vars)["project"]["mergeRequest"].clone()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn notes_query_pages_through_rest_comments_and_replies() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let iid = api.get(&mr)["iid"].to_string();
        let comments = format!("{mr}/notes");
        let page = |vars| query_notes(api, &iid, vars)["notes"].clone();
        let empty = page(json!({"first":10}));
        assert_eq!(empty["count"], 0);
        assert_eq!(empty["nodes"], json!([]));
        assert!(empty["pageInfo"]["endCursor"].is_null());
        let note = api.post(&comments, json!({"body":"Rest note"}));
        let saved = page(json!({"first":10}));
        assert_eq!(saved["count"], 1);
        let first = &saved["nodes"][0];
        assert_eq!(first["id"], format!("gid://gitlab/Note/{}", note["id"]));
        assert_eq!(first["author"]["username"], "owner");
        assert_eq!(first["author"]["name"], note["author"]["name"]);
        assert_eq!(first["body"], "Rest note");
        assert_eq!(first["internal"], false);
        assert_eq!(first["system"], false);
        assert!(first["position"].is_null());
        assert_eq!(first["discussion"]["resolvable"], false);
        assert!(first["webUrl"].as_str().unwrap().ends_with(&format!(
            "/{PROJECT}/-/merge_requests/{iid}#note_{}",
            note["id"]
        )));
        let thread = discussion(api, &mr);
        api.post(&format!("{thread}/notes"), json!({"body":"Reply"}));
        let first_page = page(json!({"first":1}));
        assert_eq!(first_page["count"], 3);
        assert_eq!(first_page["nodes"], saved["nodes"]);
        assert_eq!(first_page["pageInfo"]["hasNextPage"], true);
        assert_eq!(first_page["pageInfo"]["hasPreviousPage"], false);
        let next = page(json!({"first":2,"after":first_page["pageInfo"]["endCursor"]}));
        assert_eq!(next["pageInfo"]["hasPreviousPage"], true);
        assert_eq!(next["pageInfo"]["hasNextPage"], false);
        assert_eq!(next["nodes"][0]["body"], "First");
        assert_eq!(next["nodes"][1]["body"], "Reply");
        let group = &next["nodes"][0]["discussion"];
        assert_eq!(group, &next["nodes"][1]["discussion"]);
        assert_eq!(
            group["id"],
            format!(
                "gid://gitlab/Discussion/{}",
                api.get(&thread)["id"].as_str().unwrap()
            )
        );
        assert_eq!(group["resolvable"], true);
        assert_eq!(group["resolved"], false);
        assert_eq!(
            page(json!({"last":1,"before":next["pageInfo"]["startCursor"]})),
            first_page
        );
        assert!(query_notes(other, &iid, json!({"first":10})).is_null());
        let invalid = graphql(
            api,
            NOTES,
            json!({"fullPath":PROJECT,"iid":iid,"after":"bad"}),
        );
        assert!(invalid["errors"].is_array(), "{invalid}");
    });
}

const CREATE: &str = include_str!(
    "../../../tools/frontend/vendor/gitlab/app/graphql/queries/mcp/merge_requests/create_note.mutation.graphql"
);

fn denied(api: Api<'_>, query: &str, input: Value) {
    let result = graphql(api, query, json!({"input":input}));
    assert!(
        result["errors"]
            .as_array()
            .is_some_and(|errors| !errors.is_empty()),
        "{result}"
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn create_note_inherits_the_diff_position_of_a_resolved_discussion() {
    const REPLY: &str = "mutation($input: CreateNoteInput!) {
        createNote(input: $input) {
            errors
            note { id resolved discussion { id } position { oldPath newPath oldLine newLine } }
        }
    }";
    super::with_project_db(|api, peer, project, db| {
        let mr = merge_request(api, project, "");
        let details = api.get(&mr);
        let iid = details["iid"].to_string();
        let refs = &details["diff_refs"];
        let position = json!({
            "position_type":"text", "old_path":"guide", "new_path":"guide",
            "base_sha":refs["base_sha"], "start_sha":refs["start_sha"],
            "head_sha":refs["head_sha"], "new_line":1
        });
        let path = format!("{mr}/discussions");
        let root = crate::wait_for(8, "the repository to accept a line note", || {
            let input = json!({"body":"Review","position":position});
            let (status, body) = api.send("POST", &path, Some(input));
            if status == 409 && body.contains("Repository is busy") {
                return None;
            }
            assert_eq!(status, 201);
            Some(serde_json::from_str::<Value>(&body).unwrap())
        });
        let thread = format!("{path}/{}", root["id"].as_str().unwrap());
        let resolved = api.put(&thread, json!({"resolved":true}));
        let item = query_notes(api, &iid, json!({"first":10}));
        let first = &item["notes"]["nodes"][0];
        assert_eq!(
            first["position"],
            json!({"oldPath":"guide","newPath":"guide","oldLine":null,"newLine":1})
        );
        let input = json!({
            "noteableId":item["id"], "discussionId":first["discussion"]["id"], "body":"Reply"
        });
        // Subscribe after creating the root. Hold deliveries inside this disposable
        // database so the worker cannot contact a receiver or race the assertions.
        let sql = |statement: &str| {
            crate::checked(std::process::Command::new("psql").args([
                "-XAtq",
                "-v",
                "ON_ERROR_STOP=1",
                db.dsn.as_str(),
                "-c",
                statement,
            ]))
        };
        sql(
            "CREATE FUNCTION hold_note_event() RETURNS trigger LANGUAGE plpgsql AS $$
             BEGIN NEW.available_at := 'infinity'; RETURN NEW; END $$;
             CREATE TRIGGER hold_note_event BEFORE INSERT ON pipeline_webhook_deliveries
             FOR EACH ROW EXECUTE FUNCTION hold_note_event();
             INSERT INTO project_webhooks(project_id,url,pipeline_events,
                                          enable_ssl_verification,extra_events)
             SELECT id,'http://127.0.0.1:1/hooks',false,true,ARRAY['note'] FROM projects
             WHERE name='thread-fixture'",
        );
        denied(peer, REPLY, input.clone());
        let notes = format!("{thread}/notes");
        peer.expect("POST", &notes, Some(json!({"body":"Reply"})), 404);
        assert_eq!(crate::webhook_queue::queue_state(db), "0|0");
        let peer_id = peer.get("/api/v4/user")["id"].clone();
        assert_eq!(api.get(&thread), resolved);
        api.post(
            &format!("{project}/members"),
            json!({"user_id":peer_id,"access_level":30}),
        );
        let result = data(peer, REPLY, json!({"input":input}));
        assert_eq!(result["createNote"]["errors"], json!([]));
        let reply = &result["createNote"]["note"];
        assert_eq!(reply["discussion"]["id"], first["discussion"]["id"]);
        assert_eq!(reply["resolved"], true);
        assert_eq!(reply["position"], first["position"]);
        let saved = api.get(&notes);
        assert_eq!(saved.as_array().unwrap().len(), 2);
        assert_eq!(saved[0], resolved["notes"][0]);
        assert_eq!(saved[1]["type"], "DiffNote");
        assert_eq!(saved[1]["position"], position);
        assert_eq!(reply["id"], format!("gid://gitlab/Note/{}", saved[1]["id"]));
        let current = query_notes(peer, &iid, json!({"first":10}));
        assert_eq!(current["notes"]["nodes"][1]["position"], first["position"]);

        assert_eq!(crate::webhook_queue::queue_state(db), "1|0");
        let rest = peer.post(&notes, json!({"body":"REST reply"}));
        assert_ne!(saved[1]["id"], rest["id"]);
        assert_eq!(crate::webhook_queue::queue_state(db), "2|0");
        let rows = sql("SELECT jsonb_agg(payload->'object_attributes' ORDER BY id)
             FROM pipeline_webhook_deliveries WHERE event_type='note'
             AND available_at='infinity' AND attempts=0");
        let events: Vec<Value> = serde_json::from_slice(&rows).unwrap();
        let mut expected = position.clone();
        expected["old_line"] = Value::Null;
        expected["line_range"] = Value::Null;
        assert_eq!(events.len(), 2);
        assert_eq!(events[0]["note"], "Reply");
        assert_eq!(events[1]["note"], "REST reply");
        for (event, note) in events.iter().zip([&saved[1], &rest]) {
            assert_eq!(event["action"], "create");
            assert_eq!(event["type"], "DiffNote");
            assert_eq!(event["noteable_type"], "MergeRequest");
            assert_eq!(event["noteable_id"], details["id"]);
            assert_eq!(event["note"], note["body"]);
            assert_eq!(event["discussion_id"], root["id"]);
            assert_eq!(event["id"], note["id"]);
            assert_eq!(event["author_id"], note["author"]["id"]);
            assert_eq!(event["author_id"], peer_id);
            assert_eq!(event["position"], expected);
            assert_eq!(event["original_position"], expected);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn create_note_uses_the_returned_merge_request_id_and_persists_in_rest() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let comments = format!("{mr}/notes");
        let iid = api.get(&mr)["iid"].to_string();
        let item = query_notes(api, &iid, json!({"first":10}));
        let mut input = json!({"noteableId":item["id"],"body":"Gql note","internal":false});
        denied(other, CREATE, input.clone());
        denied(
            api,
            CREATE,
            json!({"noteableId":item["id"],"body":"hidden","internal":true}),
        );
        denied(api, CREATE, json!({"noteableId":item["id"],"body":"  "}));
        assert_eq!(api.get(&comments), json!([]));
        let result = data(api, CREATE, json!({"input":input}));
        assert_eq!(result["createNote"]["errors"], json!([]));
        let saved = &result["createNote"]["note"];
        let rows = api.get(&comments);
        assert_eq!(rows.as_array().unwrap().len(), 1);
        assert_eq!(saved["id"], format!("gid://gitlab/Note/{}", rows[0]["id"]));
        assert_eq!(saved["author"]["username"], "owner");
        assert_eq!(saved["internal"], false);
        assert_eq!(saved["body"], "Gql note");
        assert_eq!(rows[0]["body"], saved["body"]);
        let group = &saved["discussion"]["id"];
        input["discussionId"] = group.clone();
        input["body"] = json!("Reply");
        let reply = data(api, CREATE, json!({"input":input}));
        assert_eq!(&reply["createNote"]["note"]["discussion"]["id"], group);
        let discussions = api.get(&format!("{mr}/discussions"));
        assert_eq!(discussions.as_array().unwrap().len(), 1);
        assert_eq!(discussions[0]["notes"][1]["body"], "Reply");

        api.put(project, json!({"merge_requests_access_level":"disabled"}));
        denied(api, CREATE, input);
        api.put(project, json!({"merge_requests_access_level":"enabled"}));
        assert_eq!(api.get(&comments).as_array().unwrap().len(), 2);
    });
}

const UPDATE: &str = include_str!(
    "../../../tools/frontend/vendor/gitlab/app/graphql/queries/mcp/merge_requests/update_note.mutation.graphql"
);

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn update_note_edits_only_the_authorized_rest_comment() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let comments = format!("{mr}/notes");
        let issue = super::issue(api, project);
        let issue_note = api.post(&format!("{issue}/notes"), json!({"body":"Keep this"}));
        let note = api.post(&comments, json!({"body":"Rest note"}));
        let url = format!("{comments}/{}", note["id"]);
        let gid = format!("gid://gitlab/Note/{}", note["id"]);
        let input = json!({"id":gid,"body":"Revised by GraphQL"});
        assert_ne!(issue_note["id"], note["id"]);
        denied(other, UPDATE, input.clone());
        api.post(
            &format!("{project}/members"),
            json!({"user_id":other.get("/api/v4/user")["id"],"access_level":20}),
        );
        denied(other, UPDATE, input.clone());
        denied(api, UPDATE, json!({"id":gid,"body":" "}));
        denied(
            api,
            UPDATE,
            json!({"id":gid,"body":"Hidden","confidential":true}),
        );
        assert_eq!(api.get(&url)["body"], "Rest note");
        for _ in 0..2 {
            let result = data(api, UPDATE, json!({"input":input}));
            assert_eq!(result["updateNote"]["errors"], json!([]));
            let edited = &result["updateNote"]["note"];
            assert_eq!(edited["id"], gid);
            assert!(edited["discussion"]["id"].is_string());
            let saved = api.get(&url);
            assert_eq!(saved["id"], note["id"]);
            assert_eq!(saved["author"], note["author"]);
            assert_eq!(saved["body"], "Revised by GraphQL");
        }
        assert_eq!(api.get(&format!("{issue}/notes"))[0]["body"], "Keep this");
        api.put(&url, json!({"body":"Revised by REST"}));
        let iid = api.get(&mr)["iid"].to_string();
        let item = query_notes(api, &iid, json!({"first":1}));
        assert_eq!(item["notes"]["nodes"][0]["body"], "Revised by REST");
    });
}

const RESOLVE: &str = include_str!(
    "../../../tools/frontend/vendor/gitlab/app/graphql/queries/mcp/merge_requests/discussion_toggle_resolve.mutation.graphql"
);

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn resolve_and_reopen_rest_discussions_with_the_graphql_id() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let iid = api.get(&mr)["iid"].to_string();
        let thread = discussion(api, &mr);
        api.post(&format!("{thread}/notes"), json!({"body":"Second"}));
        let initial = api.get(&thread);
        let id = format!(
            "gid://gitlab/Discussion/{}",
            initial["id"].as_str().unwrap()
        );
        let read = || query_notes(api, &iid, json!({"first":10}));
        assert_eq!(read()["notes"]["nodes"][0]["discussion"]["id"], id);
        let input = |resolved: bool| json!({"id":id,"resolve":resolved});
        denied(other, RESOLVE, input(true));
        api.post(
            &format!("{project}/members"),
            json!({"user_id":other.get("/api/v4/user")["id"],"access_level":20}),
        );
        denied(other, RESOLVE, input(true));
        assert_eq!(api.get(&thread), initial);
        assert_eq!(read()["resolvedDiscussionsCount"], 0);
        for resolved in [true, true, false] {
            let result = data(api, RESOLVE, json!({"input":input(resolved)}));
            let payload = &result["discussionToggleResolve"];
            assert_eq!(payload["errors"], json!([]));
            let discussion = &payload["discussion"];
            assert_eq!(discussion["id"], id);
            assert_eq!(discussion["replyId"], id);
            assert_eq!(discussion["resolvable"], true);
            assert_eq!(discussion["resolved"], resolved);
            let fresh = api.get(&thread);
            let mr = read();
            assert_eq!(mr["resolvableDiscussionsCount"], 1);
            assert_eq!(mr["resolvedDiscussionsCount"], i32::from(resolved));
            for i in 0..2 {
                let note = &fresh["notes"][i];
                assert_eq!(note["resolved"], resolved);
                let node = &discussion["notes"]["nodes"][i];
                assert_eq!(node["id"], format!("gid://gitlab/Note/{}", note["id"]));
                assert_eq!(node["url"], mr["notes"]["nodes"][i]["webUrl"]);
                let group = &mr["notes"]["nodes"][i]["discussion"];
                assert_eq!(group["resolved"], resolved);
                assert_eq!(group["resolvedBy"]["username"] == "owner", resolved);
            }
        }
        api.post(&format!("{mr}/notes"), json!({"body":"Standalone"}));
        let plain = &read()["notes"]["nodes"][2]["discussion"];
        assert_eq!(plain["resolvable"], false);
        denied(api, RESOLVE, json!({"id":plain["id"],"resolve":true}));
        assert_eq!(read()["resolvedDiscussionsCount"], 0);
    });
}
