use super::{Postgres, checked, request, serve};
use serde_json::{Value, json};
use std::fs;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_discussions_keep_reply_order_and_current_visibility() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let authorization = |name: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", name]))).unwrap();
        let path = root.join(name);
        fs::write(&path, format!("Authorization: Bearer {}\n", token.trim())).unwrap();
        format!("@{}", path.display())
    };
    let owner = authorization("owner");
    let reporter = authorization("reporter");
    let outsider = authorization("outsider");
    let (_app, base) = serve(postgres.forge(), root);
    let api = |auth: &str, method: &str, path: &str, data: Option<Value>, expected| -> Value {
        let mut options = vec!["--request", method];
        if !auth.is_empty() {
            options.extend(["--header", auth]);
        }
        let json = data.map(|value| value.to_string());
        if let Some(body) = &json {
            options.extend(["--json", body]);
        }
        let (status, body) = request(&base, path, &options);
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
        "/api/v4/projects",
        Some(json!({"name":"discussion","visibility":"private","initialize_with_readme":true})),
        201,
    );
    let project_id = project["id"].as_i64().unwrap();
    let project = format!("/api/v4/projects/{project_id}");
    let reporter_id = api(&reporter, "GET", "/api/v4/user", None, 200)["id"].clone();
    api(
        &owner,
        "POST",
        &format!("{project}/members"),
        Some(json!({"user_id": reporter_id, "access_level": 20})),
        201,
    );
    let issue = |title: &str| {
        let created = api(
            &owner,
            "POST",
            &format!("{project}/issues"),
            Some(json!({"title":title})),
            201,
        );
        format!("{project}/issues/{}", created["iid"])
    };
    let issue_url = issue("Discussion fixture");
    let other_issue = issue("Other issue");
    let notes = format!("{issue_url}/notes");
    let discussions = format!("{issue_url}/discussions");
    // The v4 client distinguishes parameter errors, model validation and hidden resources.
    let issues = format!("{project}/issues");
    assert_eq!(
        api(&outsider, "GET", &issue_url, None, 404),
        json!({"message":"404 Project Not Found"})
    );
    assert_eq!(
        api(&owner, "GET", &format!("{issues}/999"), None, 404),
        json!({"message":"404 Not found"})
    );
    assert_eq!(
        api("", "GET", &notes, None, 401),
        json!({"message":"401 Unauthorized"})
    );
    assert_eq!(
        api(&owner, "POST", &issues, Some(json!({})), 400),
        json!({"error":"title is missing"})
    );
    assert_eq!(
        api(
            &owner,
            "PUT",
            &issue_url,
            Some(json!({"title":null,"state_event":"close"})),
            400
        ),
        json!({"message":{"title":["can't be blank"]}})
    );
    assert_eq!(api(&owner, "GET", &issue_url, None, 200)["state"], "opened");
    let title = "Я".repeat(255);
    let (status, body) = request(
        &base,
        &other_issue,
        &[
            "-H",
            &owner,
            "-X",
            "PUT",
            "--data-urlencode",
            &format!("title={title}"),
        ],
    );
    assert_eq!(status, 200, "{body}");
    assert_eq!(
        serde_json::from_str::<Value>(&body).unwrap()["title"],
        title
    );
    assert_eq!(
        api(&owner, "POST", &notes, Some(json!({})), 400),
        json!({"error":"body is missing"})
    );
    let mut ordinary = api(
        &owner,
        "POST",
        &notes,
        Some(json!({"body":"Ordinary root"})),
        201,
    );
    // Creation reports quick-action effects. Compare the no-op update
    // against the complete stored note, including the original timestamps.
    assert_eq!(
        ordinary.as_object_mut().unwrap().remove("commands_changes"),
        Some(json!({}))
    );
    let note_url = format!("{notes}/{}", ordinary["id"]);
    assert_eq!(api(&owner, "GET", &note_url, None, 200), ordinary);
    assert_eq!(
        api(&owner, "PUT", &note_url, Some(json!({"body":""})), 400),
        json!({"error":"body is empty"})
    );
    assert_eq!(
        api(&owner, "PUT", &note_url, Some(json!({})), 200),
        ordinary
    );
    api(
        &owner,
        "POST",
        &notes,
        Some(json!({"body":"Internal root","internal":true})),
        201,
    );
    let first_page = api(
        &reporter,
        "GET",
        &format!("{discussions}?per_page=1"),
        None,
        200,
    );
    let second_page = api(
        &reporter,
        "GET",
        &format!("{discussions}?per_page=1&page=2"),
        None,
        200,
    );
    assert_eq!(first_page[0]["individual_note"], true);
    assert_eq!(first_page[0]["notes"][0]["id"], ordinary["id"]);
    assert_eq!(second_page[0]["notes"][0]["internal"], true);
    let page = |after: &Value| {
        let query = r#"query($iid: String!, $after: String) {
            namespace(fullPath: "owner/discussion") {
                workItem(iid: $iid) {
                    userPermissions { adminParentLink moveWorkItem setWorkItemMetadata updateWorkItem deleteWorkItem }
                    features { notes { discussions(first: 1, after: $after, sort: CREATED_ASC) {
                        pageInfo { startCursor endCursor hasNextPage hasPreviousPage }
                        nodes { notes { nodes { body author { username } lastEditedAt lastEditedBy { username } } } }
                    } } }
                }
            }
        }"#;
        let variables = json!({"iid":issue_url.rsplit('/').next().unwrap(),"after":after});
        let response = api(
            &reporter,
            "POST",
            "/api/graphql",
            Some(json!({"query":query,"variables":variables})),
            200,
        );
        assert!(response.get("errors").is_none(), "{response}");
        let item = &response["data"]["namespace"]["workItem"];
        assert_eq!(
            item["userPermissions"],
            json!({
                "adminParentLink":true,"moveWorkItem":true,"setWorkItemMetadata":true,
                "updateWorkItem":true,"deleteWorkItem":false
            })
        );
        item["features"]["notes"]["discussions"].clone()
    };
    let first = page(&Value::Null);
    assert_eq!(
        first["nodes"][0]["notes"]["nodes"][0]["body"],
        "Ordinary root"
    );
    assert!(first["nodes"][0]["notes"]["nodes"][0]["lastEditedBy"].is_null());
    assert!(first["pageInfo"]["startCursor"].is_null());
    assert_eq!(first["pageInfo"]["hasPreviousPage"], false);
    assert_eq!(first["pageInfo"]["hasNextPage"], true);
    let second = page(&first["pageInfo"]["endCursor"]);
    assert_eq!(
        second["nodes"][0]["notes"]["nodes"][0]["body"],
        "Internal root"
    );
    assert!(second["pageInfo"]["endCursor"].is_null());
    assert_eq!(second["pageInfo"]["hasNextPage"], false);
    assert_eq!(second["pageInfo"]["hasPreviousPage"], true);
    assert!(second["pageInfo"]["startCursor"].is_string());
    assert_eq!(page(&second["pageInfo"]["startCursor"]), first);
    let ordinary_discussion = first_page[0]["id"].as_str().unwrap();
    let internal_discussion = second_page[0]["id"].as_str().unwrap();
    let public_thread = format!("{discussions}/{ordinary_discussion}");
    let internal_thread = format!("{discussions}/{internal_discussion}");
    api("", "GET", &discussions, None, 401);
    api(&outsider, "GET", &discussions, None, 404);
    api(
        &reporter,
        "GET",
        &format!("{other_issue}/discussions/{ordinary_discussion}"),
        None,
        404,
    );
    std::thread::scope(|scope| {
        for body in ["First reply", "Second reply"] {
            let api = &api;
            let reporter = &reporter;
            let public_thread = &public_thread;
            scope.spawn(move || {
                let reply = api(
                    reporter,
                    "POST",
                    &format!("{public_thread}/notes"),
                    Some(json!({"body":body})),
                    201,
                );
                assert_eq!(reply["type"], "DiscussionNote");
                assert_eq!(reply["internal"], false);
            });
        }
    });
    let threaded = api(&owner, "GET", &public_thread, None, 200);
    assert_eq!(threaded["id"], ordinary_discussion);
    assert_eq!(threaded["individual_note"], false);
    assert_eq!(threaded["notes"][0]["id"], ordinary["id"]);
    assert_eq!(threaded["notes"][0]["type"], "DiscussionNote");
    assert_eq!(threaded["notes"].as_array().unwrap().len(), 3);
    // Editing someone else's reply preserves its author and attributes the
    // change to the maintainer. Repeating the same body cannot steal credit.
    let reply = &threaded["notes"][1];
    let correction = "Maintainer correction";
    let edited = api(
        &owner,
        "POST",
        "/api/graphql",
        Some(json!({
            "query": "mutation updateWorkItemNote($input:UpdateNoteInput!){updateNote(input:$input){note {body author {username} lastEditedAt lastEditedBy {username}} errors}}",
            "variables":{"input":{"id":format!("gid://gitlab/Note/{}",reply["id"]), "body":correction}}
        })),
        200,
    );
    assert_eq!(
        edited["data"]["updateNote"]["errors"],
        json!([]),
        "{edited}"
    );
    let row = &edited["data"]["updateNote"]["note"];
    assert_eq!(row["body"], correction);
    assert_eq!(row["author"]["username"], "reporter");
    assert_eq!(row["lastEditedBy"]["username"], "owner");
    assert!(row["lastEditedAt"].is_string());
    let unchanged = api(
        &reporter,
        "PUT",
        &format!("{notes}/{}", reply["id"]),
        Some(json!({"body":correction})),
        200,
    );
    assert!(unchanged.get("editor").is_none());
    let restored = api(&reporter, "GET", &public_thread, None, 200);
    assert!(restored["notes"][1].get("editor").is_none());
    assert_eq!(&page(&Value::Null)["nodes"][0]["notes"]["nodes"][1], row);

    let confidential_reply = api(
        &reporter,
        "POST",
        &format!("{internal_thread}/notes"),
        Some(json!({"body":"Confidential reply"})),
        201,
    );
    assert_eq!(confidential_reply["internal"], true);
    assert_eq!(confidential_reply["confidential"], true);
    let explicit = api(
        &reporter,
        "POST",
        &discussions,
        Some(json!({"body":"Explicit thread"})),
        201,
    );
    assert_eq!(explicit["individual_note"], false);
    assert_eq!(explicit["notes"][0]["body"], "Explicit thread");

    let file = root.join("fixture.md");
    fs::write(&file, "Editor attachment").unwrap();
    let multipart = format!("file=@{}", file.display());
    let upload = || {
        request(
            &base,
            "/owner/discussion/uploads",
            &["--header", &reporter, "--form", &multipart],
        )
    };
    let (status, body) = upload();
    assert_eq!(status, 200, "{body}");
    let uploaded: Value = serde_json::from_str(&body).unwrap();
    let url = uploaded["link"]["url"].as_str().unwrap();
    assert!(url.starts_with("/uploads/") && url.ends_with("/fixture.md"));
    let markdown = format!("[fixture.md]({url})");
    assert_eq!(
        uploaded,
        json!({"link":{"alt":"fixture.md","url":url,"markdown":markdown}})
    );
    let download = format!("/-/project/{project_id}{url}");
    assert_eq!(
        request(&base, &download, &["--header", &reporter]),
        (200, "Editor attachment".into())
    );

    // GitLab CE app/graphql/queries/mcp/notes/create_note.mutation.graphql.
    let other = api(&reporter, "GET", &other_issue, None, 200);
    let add_note = || {
        let query = "mutation createNote($input: CreateNoteInput!) {
            createNote(input: $input) {
                note { id body bodyHtml internal createdAt updatedAt url author { id name username } discussion { id } }
                errors
            }
        }";
        let input = json!({
            "noteableId":format!("gid://gitlab/WorkItem/{}", other["id"]),
            "body":markdown
        });
        api(
            &reporter,
            "POST",
            "/api/graphql",
            Some(json!({"query":query,"variables":{"input":input}})),
            200,
        )
    };
    let created = add_note();
    assert!(created.get("errors").is_none(), "{created}");
    let note = &created["data"]["createNote"]["note"];
    assert_eq!(note["body"], markdown);
    assert!(note["bodyHtml"].as_str().unwrap().contains(&download));
    assert_eq!(note["author"]["username"], "reporter");
    assert!(note["createdAt"].is_string() && note["updatedAt"].is_string());
    api(
        &owner,
        "DELETE",
        &format!("{project}/members/{reporter_id}"),
        None,
        204,
    );
    api(&reporter, "GET", &internal_thread, None, 404);
    assert_eq!(upload().0, 404);
    assert_eq!(request(&base, &download, &["--header", &reporter]).0, 404);
    let denied = add_note();
    assert_eq!(denied["data"], json!({"createNote":null}));
    assert_eq!(denied["errors"][0]["path"], json!(["createNote"]));
    // CE returns a nullable awardEmojiToggle field after membership revocation.
    let denied = {
        let query = "mutation updateWorkItemAwardEmojiWidget($input: AwardEmojiToggleInput!) {
            awardEmojiToggle(input: $input) { errors toggledOn }
        }";
        let input = json!({
            "awardableId":format!("gid://gitlab/WorkItem/{}", other["id"]),
            "name":"rocket"
        });
        api(
            &reporter,
            "POST",
            "/api/graphql",
            Some(json!({"query":query,"variables":{"input":input}})),
            200,
        )
    };
    assert_eq!(denied["data"], json!({"awardEmojiToggle":null}));
    assert_eq!(denied["errors"][0]["path"], json!(["awardEmojiToggle"]));
    assert_eq!(
        api(
            &owner,
            "GET",
            &format!("{other_issue}/award_emoji"),
            None,
            200
        ),
        json!([])
    );
    assert_eq!(
        api(&owner, "GET", &other_issue, None, 200)["user_notes_count"],
        1
    );
    api(
        &owner,
        "PUT",
        &project,
        Some(json!({"visibility":"public"})),
        200,
    );
    api(
        &reporter,
        "POST",
        &format!("{internal_thread}/notes"),
        Some(json!({"body":"Revoked user reply"})),
        404,
    );
    api(&reporter, "GET", &internal_thread, None, 404);
    let visible = api(&reporter, "GET", &discussions, None, 200);
    assert_eq!(visible.as_array().unwrap().len(), 2);
    assert_eq!(visible[0]["id"], ordinary_discussion);
    assert_eq!(visible[1]["id"], explicit["id"]);
    let internal_notes = api(
        &owner,
        "GET",
        &format!("{internal_thread}/notes"),
        None,
        200,
    );
    assert_eq!(internal_notes.as_array().unwrap().len(), 2);
    assert_eq!(internal_notes[1]["id"], confidential_reply["id"]);
    api(
        &owner,
        "DELETE",
        &format!("{notes}/{}", ordinary["id"]),
        None,
        204,
    );
    let remaining = api(&owner, "GET", &public_thread, None, 200);
    assert_eq!(remaining["id"], ordinary_discussion);
    assert_eq!(remaining["notes"].as_array().unwrap().len(), 2);

    let edited = issue("Original <title>");
    // The preceding thread checks made the project public. A non-author
    // can see that issue but cannot rename it. Once private it must vanish.
    api(
        &outsider,
        "PUT",
        &edited,
        Some(json!({"title":"Denied"})),
        403,
    );
    api(
        &owner,
        "PUT",
        &project,
        Some(json!({"visibility":"private"})),
        200,
    );
    let history = |auth: &str, after: &Value| {
        let query = r#"query($iid: String!, $after: String) {
            namespace(fullPath: "owner/discussion") { workItem(iid: $iid) {
                features { notes { discussions(first: 1, after: $after, sort: CREATED_ASC) {
                    pageInfo { endCursor hasNextPage }
                    nodes { notes { nodes { id body bodyHtml system createdAt lastEditedAt
                        author { username avatarUrl } authorIsContributor maxAccessLevelOfAuthor
                        systemNoteIconName systemNoteMetadata { id } userPermissions { adminNote awardEmoji }
                    } } }
                } } }
            } }
        }"#;
        let variables = json!({"iid":edited.rsplit('/').next().unwrap(),"after":after});
        let response = api(
            auth,
            "POST",
            "/api/graphql",
            Some(json!({"query":query,"variables":variables})),
            200,
        );
        assert!(response.get("errors").is_none(), "{response}");
        response["data"]["namespace"].clone()
    };
    for _ in 0..2 {
        api(
            &owner,
            "PUT",
            &edited,
            Some(json!({"title":"Reviewed & ready"})),
            200,
        );
    }
    api(
        &outsider,
        "PUT",
        &edited,
        Some(json!({"title":"Denied"})),
        404,
    );
    assert_eq!(history(&outsider, &Value::Null), Value::Null);
    api(&outsider, "GET", &format!("{edited}/activity"), None, 404);
    let path = "/workItem/features/notes/discussions";
    let before = history(&owner, &Value::Null);
    let events = before.pointer(path).unwrap();
    assert_eq!(
        events["pageInfo"],
        json!({"endCursor":null,"hasNextPage":false})
    );
    let note = &events["nodes"][0]["notes"]["nodes"][0];
    let text = r#"changed title from <code class="idiff"><span class="idiff left right deletion">Original &lt;title&gt;</span></code> to <code class="idiff"><span class="idiff left right addition">Reviewed &amp; ready</span></code>"#;
    assert_eq!(note["body"], format!("<p>{text}</p>"));
    assert_eq!(note["bodyHtml"], format!(r#"<p dir="auto">{text}</p>"#));
    assert_eq!(note["system"], true);
    assert_eq!(note["systemNoteIconName"], "pencil");
    assert!(note["systemNoteMetadata"]["id"].is_string());
    assert_eq!(note["author"], json!({"username":"owner","avatarUrl":null}));
    assert_eq!(note["authorIsContributor"], false);
    assert_eq!(note["maxAccessLevelOfAuthor"], "Owner");
    assert_eq!(note["createdAt"], note["lastEditedAt"]);
    assert_eq!(
        note["userPermissions"],
        json!({"adminNote":false,"awardEmoji":true})
    );
    for _ in 0..2 {
        api(
            &owner,
            "PUT",
            &edited,
            Some(json!({"description":"A description"})),
            200,
        );
    }
    let after = history(&owner, &Value::Null);
    let first = after.pointer(path).unwrap();
    assert_eq!(first["nodes"], events["nodes"]);
    assert_eq!(first["pageInfo"]["hasNextPage"], true);
    let next = history(&owner, &first["pageInfo"]["endCursor"]);
    let last = next.pointer(path).unwrap();
    assert_eq!(
        last["nodes"][0]["notes"]["nodes"][0]["body"],
        "changed the description"
    );
    assert_eq!(
        last["pageInfo"],
        json!({"endCursor":null,"hasNextPage":false})
    );
    assert_eq!(
        api(&owner, "GET", &format!("{edited}/notes"), None, 200),
        json!([])
    );
    assert_eq!(
        api(&owner, "GET", &edited, None, 200)["user_notes_count"],
        0
    );
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
async fn backup_preserves_issue_project_keys_for_the_same_iid() -> anyhow::Result<()> {
    use super::deploy_keys::{api, auth_for};
    use sqlx::{Connection, PgConnection};

    async fn bindings(db: &Postgres) -> anyhow::Result<Vec<(i64, uuid::Uuid, String)>> {
        let mut conn = PgConnection::connect(db.dsn.as_str()).await?;
        let rows = sqlx::query_as(
            "SELECT i.project_id,i.project_storage_id,i.title FROM public.issues i
             JOIN public.projects p ON p.id=i.project_id AND p.storage_id=i.project_storage_id
             WHERE p.visibility='private' AND i.iid=1 ORDER BY i.project_id",
        )
        .fetch_all(&mut conn)
        .await?;
        conn.close().await?;
        Ok(rows)
    }

    let source = tempfile::tempdir()?;
    let db = Postgres::start(source.path());
    let alice = auth_for(&db, "alice");
    let bob = auth_for(&db, "bob");
    let cases = [
        (5_000_000_001_i64, "First", &alice, &bob),
        (5_000_000_002, "Second", &bob, &alice),
    ];
    let mut conn = PgConnection::connect(db.dsn.as_str()).await?;
    sqlx::query("ALTER SEQUENCE public.projects_id_seq RESTART WITH 5000000001")
        .execute(&mut conn)
        .await?;
    conn.close().await?;
    let (app, base) = serve(db.forge(), source.path());
    for (id, title, owner, _) in cases {
        let project = api(
            &base,
            "/api/v4/projects",
            owner,
            "POST",
            Some(json!({"name":"demo","visibility":"private","initialize_with_readme":true})),
            201,
        );
        assert_eq!(project["id"], id);
        let issue = api(
            &base,
            &format!("/api/v4/projects/{id}/issues"),
            owner,
            "POST",
            Some(json!({"title":title})),
            201,
        );
        assert_eq!(issue["iid"], 1);
    }
    drop(app);
    let before = bindings(&db).await?;
    assert_eq!(before.len(), cases.len());
    let backup = source.path().join("backup");
    checked(
        db.forge()
            .args(["backup", "--repos"])
            .arg(source.path().join("repos"))
            .arg("--destination")
            .arg(&backup),
    );
    drop(db);
    let target = tempfile::tempdir()?;
    let restored = Postgres::start(target.path());
    let repos = target.path().join("repos");
    checked(
        restored
            .forge()
            .args(["restore", "--source"])
            .arg(backup)
            .arg("--repos")
            .arg(&repos),
    );
    assert_eq!(bindings(&restored).await?, before);
    let (_app, base) = serve(restored.forge(), target.path());
    for ((id, storage, stored_title), (expected, title, owner, other)) in
        before.into_iter().zip(cases)
    {
        assert_eq!(id, expected);
        assert_eq!(stored_title, title);
        assert!(repos.join(format!("{storage}.git/HEAD")).is_file());
        let route = format!("/api/v4/projects/{id}/issues/1");
        let issue = api(&base, &route, owner, "GET", None, 200);
        assert_eq!(issue["project_id"], id);
        assert_eq!(issue["title"], title);
        api(&base, &route, other, "GET", None, 404);
    }
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_activity_tracks_visible_review_mentions_once_before_pagination() {
    use super::{Api, GitAccount};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let guest = GitAccount::create(&db, root.path(), &base, "guest");
    let api = Api::new(&base, &owner);
    let guest = Api::new(&base, &guest);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"references","visibility":"private",
        "initialize_with_readme":true,"default_branch":"main"}),
    );
    let project = format!("/api/v4/projects/{}", project["id"]);
    api.post(
        &format!("{project}/members"),
        json!({"user_id":guest.get("/api/v4/user")["id"],"access_level":10}),
    );
    let create = |title: &str| api.post(&format!("{project}/issues"), json!({"title":title}));
    assert_eq!(create("First")["iid"], 1);
    assert_eq!(create("Second")["iid"], 2);
    let issue = format!("{project}/issues/1");
    for description in [json!(""), json!("content"), Value::Null] {
        api.put(&issue, json!({"description":description}));
    }
    let initial = api.get(&issue);
    let page = |reader: Api<'_>, iid: &str, first: i32, filter: &str| {
        let query = r#"query($iid: String!, $first: Int!) {
            namespace(fullPath: "owner/references") { workItem(iid: $iid) {
                features { notes { discussions(first: $first, sort: CREATED_ASC, filter: FILTER) {
                    pageInfo { hasNextPage endCursor }
                    nodes { id notes { nodes { body system systemNoteIconName author { username }
                        authorIsContributor maxAccessLevelOfAuthor lastEditedAt updatedAt systemNoteMetadata { id } } } }
                } } }
            } }
        }"#.replace("FILTER",filter);
        let response = reader.expect(
            "POST",
            "/api/graphql",
            Some(json!({"query":query,"variables":{"iid":iid,"first":first}})),
            200,
        );
        let result: Value = serde_json::from_str(&response).unwrap();
        assert!(result.get("errors").is_none());
        let page = &result["data"]["namespace"]["workItem"]["features"]["notes"]["discussions"];
        assert!(page["nodes"].is_array());
        page.clone()
    };
    assert_eq!(
        page(api, "1", 15, "ALL_NOTES")["nodes"]
            .as_array()
            .unwrap()
            .len(),
        3
    );
    api.post(&format!("{project}/repository/commits"),json!({"branch":"topic","start_branch":"main",
        "commit_message":"Example","actions":[{"action":"create","file_path":"example.txt","content":"test"}]}));
    let mr = api.post(
        &format!("{project}/merge_requests"),
        json!({"title":"Review","description":"Closes #1, also #1. `#2` other/project#2",
        "source_branch":"topic","target_branch":"main"}),
    );
    let address = format!("{project}/merge_requests/{}", mr["iid"]);
    let all = page(api, "1", 15, "ALL_NOTES");
    assert_eq!(all["nodes"].as_array().unwrap().len(), 4);
    let mention = &all["nodes"][3]["notes"]["nodes"][0];
    assert!(mention["lastEditedAt"].is_string());
    assert!(mention["systemNoteMetadata"]["id"].is_string());
    assert_eq!(
        all["nodes"][3]["notes"]["nodes"],
        json!([{"body":format!("mentioned in merge request !{}",mr["iid"]),
        "system":true,"systemNoteIconName":"comment-dots","author":{"username":"owner"},
        "authorIsContributor":false,"maxAccessLevelOfAuthor":"Owner",
        "lastEditedAt":mention["updatedAt"],"updatedAt":mention["updatedAt"],
        "systemNoteMetadata":mention["systemNoteMetadata"]}])
    );
    assert_eq!(api.get(&issue)["updated_at"], initial["updated_at"]);
    assert_eq!(page(api, "1", 15, "ONLY_COMMENTS")["nodes"], json!([]));
    assert_eq!(page(api, "2", 15, "ALL_NOTES")["nodes"], json!([]));
    assert_eq!(
        page(api, "1", 3, "ONLY_ACTIVITY")["pageInfo"]["hasNextPage"],
        true
    );
    // The guest can see edits, but hidden mentions cannot create an extra page.
    let visible = page(guest, "1", 3, "ALL_NOTES");
    assert_eq!(visible["nodes"].as_array().unwrap().len(), 3);
    assert_eq!(
        visible["pageInfo"],
        json!({"hasNextPage":false,"endCursor":null})
    );
    api.put(&address, json!({"description":"See #2"}));
    assert_eq!(page(api, "1", 15, "ALL_NOTES"), all);
    assert_eq!(
        page(api, "2", 15, "ALL_NOTES")["nodes"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    api.put(&address, json!({"description":"Closes #1"}));
    assert_eq!(page(api, "1", 15, "ALL_NOTES"), all);
    api.put(&project, json!({"merge_requests_access_level":"disabled"}));
    assert_eq!(
        page(api, "1", 3, "ONLY_ACTIVITY")["pageInfo"]["hasNextPage"],
        false
    );
    api.put(
        &project,
        json!({"repository_access_level":"disabled","builds_access_level":"disabled"}),
    );
    assert_eq!(
        page(api, "1", 3, "ALL_NOTES")["pageInfo"]["hasNextPage"],
        false
    );
    api.put(
        &project,
        json!({"repository_access_level":"enabled","merge_requests_access_level":"enabled"}),
    );
    assert_eq!(page(api, "1", 15, "ALL_NOTES"), all);
    api.expect("DELETE", &address, None, 204);
    assert_eq!(page(api, "2", 15, "ALL_NOTES")["nodes"], json!([]));
}
