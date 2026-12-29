use super::{Postgres, checked, request, serve};
use serde_json::{Value, json};
use std::fs;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn internal_issue_notes_are_visible_only_with_current_project_access() {
    let root = tempfile::Builder::new()
        .prefix("forge-issue-notes-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let authorization = |user: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", user]))).unwrap();
        let file = root.path().join(user);
        fs::write(&file, format!("Authorization: Bearer {}\n", token.trim())).unwrap();
        format!("@{}", file.display())
    };
    let owner = authorization("owner");
    let reporter = authorization("reporter");
    let (_app, base) = serve(postgres.forge(), root.path());
    let send = |auth: &str, method: &str, path: &str, payload: Option<Value>| {
        let mut options = vec!["--request", method];
        if !auth.is_empty() {
            options.extend(["--header", auth]);
        }
        let body = payload.map(|value| value.to_string());
        if let Some(body) = &body {
            options.extend(["--json", body]);
        }
        request(&base, path, &options)
    };
    let get = |auth: &str, path: &str| {
        let (status, body) = send(auth, "GET", path, None);
        assert_eq!(status, 200, "{path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let post = |auth: &str, path: &str, body: Value| {
        let (status, body) = send(auth, "POST", path, Some(body));
        assert_eq!(status, 201, "{path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let project = post(
        &owner,
        "/api/v4/projects",
        json!({"name":"notes","visibility":"public","initialize_with_readme":true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let reporter_id = get(&reporter, "/api/v4/user")["id"].as_i64().unwrap();
    post(
        &owner,
        &format!("{scope}/members"),
        json!({"user_id":reporter_id,"access_level":20}),
    );
    let issue = post(
        &owner,
        &format!("{scope}/issues"),
        json!({"title":"Public work item"}),
    );
    let issue = format!("{scope}/issues/{}", issue["iid"]);
    let before_type = get(&owner, &issue);
    assert_eq!(
        send(
            &owner,
            "PUT",
            &issue,
            Some(json!({"issue_type":"incident"}))
        )
        .0,
        200
    );
    let incident = get(&owner, &issue);
    assert_eq!(incident["id"], before_type["id"]);
    assert_eq!(incident["iid"], before_type["iid"]);
    assert_eq!(incident["issue_type"], "incident");
    assert_eq!(
        send(&owner, "PUT", &issue, Some(json!({"issue_type":"task"}))).0,
        400
    );
    let asset = root.path().join("internal.txt");
    fs::write(&asset, "Synthetic internal attachment\n").unwrap();
    let multipart = format!("file=@{}", asset.display());
    let (status, body) = request(
        &base,
        &format!("{issue}/uploads"),
        &["--header", &reporter, "--form", &multipart],
    );
    assert_eq!(status, 201, "{body}");
    let file: Value = serde_json::from_str(&body).unwrap();
    let download = file["full_path"].as_str().unwrap();
    assert_eq!(
        send(&reporter, "GET", download, None),
        (200, "Synthetic internal attachment\n".into())
    );
    assert_eq!(send("", "GET", download, None).0, 404);
    let notes = format!("{issue}/notes");
    let activity = format!("{issue}/activity");
    let related = format!("{issue}/related_merge_requests");
    let ordinary = post(&owner, &notes, json!({"body":"Ordinary fixture"}));
    assert_eq!(ordinary["internal"], false);
    let ordinary = format!("{notes}/{}", ordinary["id"]);

    post(
        &owner,
        &format!("{scope}/repository/files/change"),
        json!({"branch":"topic","start_branch":"main","content":"change","commit_message":"Start a review"}),
    );
    let mr = post(
        &owner,
        &format!("{scope}/merge_requests"),
        json!({"title":"Independent review","source_branch":"topic","target_branch":"main"}),
    );
    let internal = post(
        &reporter,
        &notes,
        json!({"body":format!("Internal fixture !{}",mr["iid"]),"internal":true}),
    );
    assert_eq!(internal["internal"], true);
    assert_eq!(internal["confidential"], true);
    let internal = format!("{notes}/{}", internal["id"]);
    assert_eq!(get(&owner, &internal)["internal"], true);
    assert_eq!(get(&reporter, &notes).as_array().unwrap().len(), 2);
    assert_eq!(get(&reporter, &activity).as_array().unwrap().len(), 2);
    assert_eq!(get(&reporter, &issue)["user_notes_count"], 2);
    assert_eq!(get("", &activity).as_array().unwrap().len(), 1);
    assert_eq!(get("", &issue)["user_notes_count"], 1);
    assert_eq!(send("", "GET", &internal, None).0, 401);
    assert_eq!(get(&owner, &related), json!([]));
    assert_eq!(get(&reporter, &related), json!([]));

    assert_eq!(
        send(
            &reporter,
            "PUT",
            &ordinary,
            Some(json!({"body":"Foreign edit"})),
        )
        .0,
        403
    );
    assert_eq!(
        send(
            &reporter,
            "PUT",
            &internal,
            Some(json!({"body":"Confidentiality stays fixed","internal":false})),
        )
        .0,
        400
    );
    assert_eq!(
        send(
            &owner,
            "PUT",
            &internal,
            Some(json!({"body":"Owner may moderate a member's note"})),
        )
        .0,
        200
    );
    assert_eq!(get(&reporter, &internal)["internal"], true);
    assert_eq!(
        get(&reporter, "/api/dashboard/projects?tab=contributed")["total"],
        1
    );
    assert!(
        get(&reporter, "/api/dashboard/activity?filter=your_activity")
            .as_array()
            .unwrap()
            .iter()
            .any(|item| item["action"] == "commented on issue")
    );

    let member = format!("{scope}/members/{reporter_id}");
    assert_eq!(send(&owner, "DELETE", &member, None).0, 204);
    assert_eq!(send(&reporter, "GET", download, None).0, 404);
    assert_eq!(send(&owner, "GET", download, None).0, 200);
    assert_eq!(send(&reporter, "GET", &internal, None).0, 404);
    assert_eq!(
        send(
            &reporter,
            "POST",
            &notes,
            Some(json!({"body":"An internal request stays unpublished","internal":true})),
        )
        .0,
        403
    );
    let visible = get(&reporter, &activity);
    assert_eq!(visible.as_array().unwrap().len(), 1);
    assert_eq!(visible[0]["body"], "Ordinary fixture");
    assert_eq!(get(&reporter, &issue)["user_notes_count"], 1);
    assert_eq!(
        get(&reporter, "/api/dashboard/projects?tab=contributed")["total"],
        0
    );
    assert_eq!(
        get(&reporter, "/api/dashboard/activity?filter=your_activity"),
        json!([])
    );
    assert_eq!(get(&owner, &issue)["user_notes_count"], 2);
    assert_eq!(send(&owner, "DELETE", &internal, None).0, 204);
    assert_eq!(get(&owner, &issue)["user_notes_count"], 1);
    let public = post(
        &reporter,
        &notes,
        json!({"body":"Signed public reader comment"}),
    );
    assert_eq!(public["internal"], false);
    assert_eq!(get("", &activity).as_array().unwrap().len(), 2);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn preserves_private_issue_history_and_commit_closures_across_replay_and_restore() {
    use super::{Api, GitAccount};

    let root = tempfile::tempdir().unwrap();
    let dir = root.path();
    let db = Postgres::start(dir);
    let (app, base) = serve(db.forge(), dir);
    let owner = GitAccount::create(&db, dir, &base, "owner");
    let reviewer = GitAccount::create(&db, dir, &base, "reviewer");
    let outsider = GitAccount::create(&db, dir, &base, "outsider");
    let api = Api::new(&base, &owner);
    let reviewer_id = Api::new(&base, &reviewer).get("/api/v4/user")["id"].clone();
    let users = dir.join("users.tsv");
    fs::write(&users, "1\towner\n2\treviewer\n").unwrap();
    let date = "2026-01-01T04:05:06Z";
    let import = |db: &Postgres, name: &str, project: i64, data: &Value| {
        let path = dir.join(format!("{name}.ndjson"));
        fs::write(&path, format!("{data}\n")).unwrap();
        checked(
            db.forge()
                .args([
                    "import-issues",
                    "--owner",
                    "owner",
                    "--name",
                    name,
                    "--source-project",
                    &project.to_string(),
                    "--include-confidential",
                    "--users",
                ])
                .arg(&users)
                .arg("--source")
                .arg(path),
        )
    };
    struct Fixture {
        name: &'static str,
        source_project: i64,
        data: Value,
        issue: String,
        sha: Value,
        issue_id: i64,
        note_id: i64,
        event_ids: [i64; 5],
    }
    let mut fixtures = Vec::new();
    for (name, project) in [("alpha", 41), ("beta", 42)] {
        let repo = api.post(
            "/api/v4/projects",
            json!({"name":name,"visibility":"public","initialize_with_readme":true}),
        );
        let scope = format!("/api/v4/projects/{}", repo["id"]);
        api.post(
            &format!("{scope}/members"),
            json!({"user_id":reviewer_id,"access_level":20}),
        );
        let sha = api.get(&format!("{scope}/repository/branches/main"))["commit"]["id"].clone();
        assert_eq!(sha.as_str().unwrap().len(), 40);
        let id = project * 100;
        let event = |offset: i64, user: i64, state: &str, commit: Value| {
            json!({
                "id":id+offset, "issue_id":id, "user_id":user, "state":state, "created_at":date,
                "source_commit":commit,"source_merge_request_id":null,
                "close_after_error_tracking_resolve":false,"close_auto_resolve_prometheus_alert":false
            })
        };
        // On beta the lowest CE note ID has the latest timestamp.
        let latest = if name == "beta" {
            "2026-01-01T04:05:07Z"
        } else {
            date
        };
        let ordinary = |offset: i64, address: &str, body: &str, stamp: &str| {
            json!({"id":id+offset,"project_id":project,"author_id":1,"noteable_id":id,
                "noteable_type":"Issue","discussion_id":address.repeat(40),"system":false,
                "internal":false,"created_at":stamp,"updated_at":stamp,"note":body})
        };
        let data = json!({
            "id":id,"iid":7,"project_id":project,"title":name,"author_id":1,"state":"closed",
            "confidential":true,"created_at":date,"updated_at":latest,"closed_at":date,"closed_by_id":2,
            "notes":[ordinary(3,"b","Before",latest),
                {"id":id+4,"project_id":project,"author_id":2,"noteable_id":id,"noteable_type":"Issue",
                "type":"DiscussionNote","discussion_id":"a".repeat(40),"resolved_at":date,"resolved_by_id":1,
                "system":false,"internal":true,"created_at":date,"updated_at":date,"note":format!("{name} internal")},
                ordinary(5,"c","After",date)],
            "resource_state_events":[event(3,2,"closed",sha.clone()),event(1,1,"closed",Value::Null),
                event(2,2,"reopened",Value::Null),event(5,2,"closed",json!("ambiguous")),
                event(6,1,"reopened",Value::Null),event(7,2,"closed",Value::Null)]
        });
        // The commit closure belongs between two manual transitions, but is inserted last.
        let mut manual = data.clone();
        manual["resource_state_events"]
            .as_array_mut()
            .unwrap()
            .remove(0);
        import(&db, name, project, &manual);
        let result = String::from_utf8(import(&db, name, project, &data)).unwrap();
        assert!(
            result.contains("1 state events imported, 1 unverified"),
            "{result}"
        );
        import(&db, name, project, &data);
        let issue = format!("{scope}/issues/7");
        let issue_id = api.get(&issue)["id"].as_i64().unwrap();
        let thread = api.get(&format!("{issue}/discussions/{}", "a".repeat(40)));
        let note_id = thread["notes"][0]["id"]
            .as_i64()
            .expect("internal discussion note ID");
        api.post(&format!("{issue}/notes"), json!({"body":"Local"}));
        api.post(&format!("{issue}/notes"), json!({"body":"Local backdated"}));
        let events = api.get(&format!("{issue}/resource_state_events"));
        assert_eq!(events.as_array().unwrap().len(), 5);
        let event_ids = [0usize, 1, 2, 3, 4].map(|i| events[i]["id"].as_i64().unwrap());
        assert!(event_ids[2] > event_ids[4]);
        fixtures.push(Fixture {
            name,
            source_project: project,
            data,
            issue,
            sha,
            issue_id,
            note_id,
            event_ids,
        });
    }
    // The later local ID has an earlier timestamp in both projects.
    checked(std::process::Command::new("psql").args([
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE issue_notes n SET created_at=v.stamp, updated_at=v.stamp
         FROM (VALUES ('Local', '2026-01-01T04:05:09Z'::timestamptz),
                      ('Local backdated', '2026-01-01T04:05:08Z'::timestamptz)) v(body,stamp)
         WHERE n.body=v.body",
    ]));
    let verify = |base: &str, revoked: bool| {
        for fixture in &fixtures {
            let issue = &fixture.issue;
            let notes = format!("{issue}/notes");
            let note = format!("{notes}/{}", fixture.note_id);
            let discussions = format!("{issue}/discussions");
            let events = format!("{issue}/resource_state_events");
            let event = format!("{events}/{}", fixture.event_ids[0]);
            for (user, allowed) in [
                (&owner, true),
                (&reviewer, !revoked || fixture.name != "alpha"),
                (&outsider, false),
            ] {
                let api = Api::new(base, user);
                if !allowed {
                    for path in [issue, &notes, &note, &discussions, &events, &event] {
                        api.expect("GET", path, None, 404);
                    }
                    continue;
                }
                let row = api.get(issue);
                assert_eq!(row["id"], fixture.issue_id);
                assert_eq!(row["title"], fixture.name);
                assert_eq!(row["confidential"], true);
                assert_eq!(row["iid"], 7);
                let listed = api.get(&format!("{notes}?sort=asc"));
                assert_eq!(listed.as_array().map(Vec::len), Some(5));
                assert_eq!(listed[0]["body"], "Before");
                assert_eq!(listed[2]["body"], "After");
                assert_eq!(listed[3]["body"], "Local");
                assert_eq!(listed[4]["body"], "Local backdated");
                let newest = api.get(&format!("{notes}?order_by=created_at&sort=desc&per_page=2"));
                assert_eq!(newest, json!([listed[4], listed[3]]));
                let edited = api.get(&format!("{notes}?order_by=updated_at&sort=desc&per_page=2"));
                assert_eq!(edited, json!([listed[3], listed[4]]));
                let internal = &listed[1];
                assert_eq!(internal["id"], fixture.note_id);
                assert_eq!(internal["noteable_id"], row["id"]);
                assert_eq!(internal["noteable_iid"], row["iid"]);
                assert_eq!(internal["project_id"], row["project_id"]);
                assert_eq!(api.get(&note)["body"], internal["body"]);
                assert_eq!(internal["body"], format!("{} internal", fixture.name));
                assert_eq!(internal["internal"], true);
                assert_eq!(internal["author"]["username"], "reviewer");
                assert_eq!(internal["resolved"], true);
                assert_eq!(internal["resolved_by"]["username"], "owner");
                for query in ["sort=asc&page=2", "page=4", "order_by=created_at&page=4"] {
                    let page = api.get(&format!("{notes}?per_page=1&{query}"));
                    assert_eq!(page, json!([internal]));
                }
                let (edited, thread) = if fixture.name == "beta" {
                    (5, 1)
                } else {
                    (4, 2)
                };
                let by_edit = format!("{notes}?order_by=updated_at&per_page=1&page={edited}");
                let page = api.get(&by_edit);
                assert_eq!(page, json!([internal]));
                let page = api.get(&format!("{discussions}?per_page=1&page={thread}"));
                assert_eq!(page[0]["id"], "a".repeat(40));
                assert_eq!(page[0]["notes"][0]["id"], fixture.note_id);
                assert_eq!(page[0]["notes"][0]["noteable_id"], fixture.issue_id);
                let history = api.get(&events);
                assert_eq!(history.as_array().unwrap().len(), 5);
                for (i, (user, state)) in [
                    ("owner", "closed"),
                    ("reviewer", "reopened"),
                    ("reviewer", "closed"),
                    ("owner", "reopened"),
                    ("reviewer", "closed"),
                ]
                .into_iter()
                .enumerate()
                {
                    let event = &history[i];
                    assert_eq!(event["id"], fixture.event_ids[i]);
                    assert_eq!(event["user"]["username"], user);
                    assert_eq!(event["state"], state);
                    assert_eq!(event["created_at"], date);
                    assert_eq!(event["resource_id"], row["id"]);
                    assert_eq!(
                        event["source_commit"],
                        if i == 2 {
                            fixture.sha.clone()
                        } else {
                            Value::Null
                        }
                    );
                    assert_eq!(&api.get(&format!("{events}/{}", event["id"])), event);
                }
            }
        }
        // One event per page isolates CE's (created_at, id) ordering at the cursor.
        let query = r#"query($sort: WorkItemDiscussionsSort!, $after: String) {
            namespace(fullPath: "owner/alpha") { workItem(iid: "7") { features { notes {
                discussions(first: 1, after: $after, sort: $sort, filter: ONLY_ACTIVITY) {
                    pageInfo { hasNextPage endCursor }
                    nodes { notes { nodes { body author { username } } } }
                }
            } } } }
        }"#;
        for (sort, users) in [
            ("CREATED_ASC", ["owner", "reviewer", "reviewer"]),
            ("CREATED_DESC", ["reviewer", "owner", "reviewer"]),
        ] {
            let mut after = Value::Null;
            for (user, state) in users.into_iter().zip(["closed", "reopened", "closed"]) {
                let vars = json!({"sort":sort,"after":after});
                let payload = Some(json!({"query":query,"variables":vars}));
                let body = Api::new(base, &owner).expect("POST", "/api/graphql", payload, 200);
                let result: Value = serde_json::from_str(&body).unwrap();
                assert!(result.get("errors").is_none());
                let item = &result["data"]["namespace"]["workItem"];
                let page = &item["features"]["notes"]["discussions"];
                assert_eq!(page["nodes"].as_array().unwrap().len(), 1);
                let note = &page["nodes"][0]["notes"]["nodes"][0];
                assert_eq!(note["author"]["username"], user);
                assert!(note["body"].as_str().unwrap().starts_with(state));
                assert_eq!(page["pageInfo"]["hasNextPage"], true);
                after = page["pageInfo"]["endCursor"].clone();
                assert!(after.is_string());
            }
        }
    };
    verify(&base, false);
    drop(app);
    let (restarted, base) = serve(db.forge(), dir);
    verify(&base, false);
    // Revoke the note author only on alpha. The same IID on beta stays readable.
    let api = Api::new(&base, &owner);
    let alpha = &fixtures[0];
    let project = api.get(&alpha.issue)["project_id"].as_i64().unwrap();
    api.expect(
        "DELETE",
        &format!("/api/v4/projects/{project}/members/{reviewer_id}"),
        None,
        204,
    );
    verify(&base, true);
    drop(restarted);
    let (restored, fresh) = restore_copy(&db, dir);
    let (_app, base) = serve(restored.forge(), &fresh);
    verify(&base, true);
    for fixture in &fixtures {
        import(
            &restored,
            fixture.name,
            fixture.source_project,
            &fixture.data,
        );
    }
    verify(&base, true);
    let api = Api::new(&base, &owner);
    let notes = format!("{}/notes", alpha.issue);
    let note = format!("{notes}/{}", alpha.note_id);
    api.expect("DELETE", &note, None, 204);
    import(&restored, alpha.name, alpha.source_project, &alpha.data);
    let remaining = api.get(&format!("{notes}?sort=asc"));
    assert_eq!(remaining.as_array().map(Vec::len), Some(4));
    assert_eq!(remaining[0]["body"], "Before");
    assert_eq!(remaining[1]["body"], "After");
    assert_eq!(remaining[2]["body"], "Local");
    assert_eq!(remaining[3]["body"], "Local backdated");
    api.expect("GET", &note, None, 404);
}

fn restore_copy(db: &Postgres, dir: &std::path::Path) -> (Postgres, std::path::PathBuf) {
    let backup = dir.join("backup");
    checked(
        db.forge()
            .args(["backup", "--repos"])
            .arg(dir.join("repos"))
            .arg("--destination")
            .arg(&backup),
    );
    let fresh = dir.join("fresh");
    fs::create_dir(&fresh).unwrap();
    let restored = Postgres::start(&fresh);
    checked(
        restored
            .forge()
            .args(["restore", "--source"])
            .arg(backup)
            .arg("--repos")
            .arg(fresh.join("repos")),
    );
    (restored, fresh)
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn guest_author_sees_only_ordinary_notes_after_backfill_and_restore() {
    use super::{Api, GitAccount};

    let root = tempfile::tempdir().unwrap();
    let dir = root.path();
    let db = Postgres::start(dir);
    let (app, base) = serve(db.forge(), dir);
    let owner = GitAccount::create(&db, dir, &base, "owner");
    let guest = GitAccount::create(&db, dir, &base, "guest");
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"history","visibility":"private","initialize_with_readme":true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let guest_id = Api::new(&base, &guest).get("/api/v4/user")["id"].clone();
    api.post(
        &format!("{scope}/members"),
        json!({"user_id":guest_id,"access_level":10}),
    );
    let issue = format!("{scope}/issues/7");
    let users = dir.join("users.tsv");
    fs::write(&users, "1\towner\n2\tguest\n").unwrap();
    let source = dir.join("issues.ndjson");
    let date = "2026-01-01T04:05:06Z";
    let note = |id: i64, internal: bool, address: &str, body: &str| {
        json!({"project_id":8,"noteable_type":"Issue","noteable_id":70,"id":id,"author_id":1,
               "created_at":date,"updated_at":date,"system":false,"internal":internal,
               "discussion_id":address,"note":body})
    };
    // Notes and state events have separate ID sequences in CE.
    let event = |id: i64, state: &str| {
        json!({"id":id,"issue_id":70,"user_id":1,"state":state,"created_at":date,
               "source_commit":null,"source_merge_request_id":null,
               "close_after_error_tracking_resolve":false,
               "close_auto_resolve_prometheus_alert":false})
    };
    let ordinary = "a".repeat(40);
    let internal = "b".repeat(40);
    let mut row = json!({
        "id":70,"iid":7,"project_id":8,"title":"Guest report","author_id":2,"state":"opened",
        "confidential":true,"created_at":date,"updated_at":date,
        "resource_state_events":[event(71, "closed"),event(73, "reopened")],
        "notes":[note(71, false, &ordinary, "Ordinary")]
    });
    let import = |db: &Postgres, row: &Value| {
        fs::write(&source, format!("{row}\n")).unwrap();
        checked(
            db.forge()
                .args(["import-issues", "--owner", "owner", "--name", "history"])
                .args(["--source-project", "8", "--include-confidential", "--users"])
                .arg(&users)
                .arg("--source")
                .arg(&source),
        );
    };
    import(&db, &row);
    assert_eq!(api.get(&issue)["user_notes_count"], 1);
    row["notes"]
        .as_array_mut()
        .unwrap()
        .push(note(72, true, &internal, "Internal"));
    import(&db, &row);

    let notes = format!("{issue}/notes");
    let discussions = format!("{issue}/discussions");
    let thread = format!("{discussions}/{internal}");
    let id = api.get(&thread)["notes"][0]["id"].as_i64().unwrap();
    let mixed_pages = |reader: Api<'_>, can_read_internal: bool, sort: &str| {
        let query = r#"query($after: String, $sort: WorkItemDiscussionsSort!) {
            namespace(fullPath: "owner/history") { workItem(iid: "7") { features { notes {
                discussions(first: 2, after: $after, sort: $sort, filter: ALL_NOTES) {
                    pageInfo { hasNextPage endCursor }
                    nodes { notes { nodes { body internal system } } }
                }
            } } } }
        }"#;
        // Both records numbered 71 share a page in either order.
        let tied = [("Ordinary", false, false), ("closed", false, true)];
        let mut later = vec![("reopened", false, true)];
        if can_read_internal {
            later.push(("Internal", true, false));
        }
        let mut pages = [tied.as_slice(), later.as_slice()];
        if sort == "CREATED_DESC" {
            pages.reverse();
        }
        let mut after = Value::Null;
        for expected in pages {
            let payload = Some(json!({"query":query,"variables":{"after":after,"sort":sort}}));
            let body = reader.expect("POST", "/api/graphql", payload, 200);
            let result: Value = serde_json::from_str(&body).unwrap();
            assert!(result.get("errors").is_none());
            let item = &result["data"]["namespace"]["workItem"];
            let page = &item["features"]["notes"]["discussions"];
            let nodes = page["nodes"].as_array().unwrap();
            assert_eq!(nodes.len(), expected.len());
            for &(body, internal, system) in expected {
                let note = json!([{"body":body,"internal":internal,"system":system}]);
                assert!(nodes.iter().any(|row| row["notes"]["nodes"] == note));
            }
            let more = after.is_null();
            assert_eq!(page["pageInfo"]["hasNextPage"], more);
            after = page["pageInfo"]["endCursor"].clone();
            assert_eq!(after.is_string(), more);
        }
    };
    let detail = format!("{notes}/{id}");
    let verify = |base: &str| {
        let owner = Api::new(base, &owner);
        assert_eq!(owner.get(&issue)["user_notes_count"], 2);
        assert_eq!(owner.get(&detail)["internal"], true);
        let hidden = owner.get(&thread);
        assert_eq!(hidden["notes"][0]["id"], id);
        assert_eq!(hidden["notes"][0]["body"], "Internal");

        mixed_pages(owner, true, "CREATED_ASC");
        mixed_pages(owner, true, "CREATED_DESC");

        // The Guest can read their own confidential issue, but not the internal thread.
        let author = Api::new(base, &guest);
        mixed_pages(author, false, "CREATED_ASC");
        let saved = author.get(&issue);
        assert_eq!(saved["author"]["id"], guest_id);
        assert_eq!(saved["confidential"], true);
        assert_eq!(saved["user_notes_count"], 1);
        let visible = author.get(&notes);
        assert_eq!(visible.as_array().unwrap().len(), 1);
        assert_eq!(visible[0]["body"], "Ordinary");
        assert_eq!(visible[0]["internal"], false);
        let threads = author.get(&discussions);
        assert_eq!(threads.as_array().unwrap().len(), 1);
        assert_eq!(threads[0]["id"], ordinary);
        let notes = threads[0]["notes"].as_array().unwrap();
        assert_eq!(notes.len(), 1);
        assert_eq!(notes[0]["id"], visible[0]["id"]);
        assert_eq!(notes[0]["body"], "Ordinary");
        assert_eq!(notes[0]["internal"], false);
        author.expect("GET", &detail, None, 404);
        author.expect("GET", &thread, None, 404);
    };
    verify(&base);
    drop(app);
    let (restored, fresh) = restore_copy(&db, dir);
    let (_app, base) = serve(restored.forge(), &fresh);
    verify(&base);
    import(&restored, &row);
    verify(&base);
}
