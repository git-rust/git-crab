use super::{
    GitAccount, Postgres, checked, header_value, request, request_with_headers, serve, wait_for,
};
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::Duration,
};

#[track_caller]
fn sql(db: &Postgres, statement: &str) -> String {
    String::from_utf8(checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        statement,
    ])))
    .unwrap()
    .trim()
    .to_owned()
}

// Interrupt a real merge after the Git receipt is published but before
// PostgreSQL can close the matched issues: the killed request leaves the
// journal row behind, startup closes the matched issues once, the operator's
// manual close-and-reopen of issue 2 survives the transition guard, and a
// replayed merge plus the merge event log stay intact.
#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn interrupted_merge_reconciles_closures_once_after_restart() {
    let root = tempfile::Builder::new()
        .prefix("forge-issue-recovery-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let postgres = Postgres::start(root);
    let token = String::from_utf8(checked(postgres.forge().args(["create-user", "alice"])))
        .unwrap()
        .trim()
        .to_owned();
    let (mut app, base) = serve(postgres.forge(), root);
    let alice = GitAccount::with_token(root, &base, "alice", &token);
    let issues = "/api/v4/projects/alice%2Fdemo/issues";
    let mrs = "/api/v4/projects/alice%2Fdemo/merge_requests";
    // The compatibility creation route is the driver's own entry point.
    assert_eq!(
        request(
            &base,
            "/api/projects",
            &["--header", &alice.basic, "--json", r#"{"name":"demo"}"#]
        )
        .0,
        201
    );
    let bare = fs::read_dir(root.join("repos"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| path.extension().and_then(|ext| ext.to_str()) == Some("git"))
        .expect("the project repository");
    for number in 1..=6 {
        let (status, body) = request(
            &base,
            issues,
            &[
                "--header",
                &alice.private,
                "--json",
                &format!(r#"{{"title":"Issue {number}"}}"#),
            ],
        );
        assert_eq!(status, 201, "{body}");
        let issue: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(issue["iid"], json!(number));
    }
    let copy = root.join("copy");
    let remote = format!("{base}/alice/demo.git");
    checked(
        alice
            .git(root)
            .args(["init", "-b", "main", copy.to_str().unwrap()]),
    );
    checked(
        alice
            .git(&copy)
            .args(["commit", "--allow-empty", "-m", "Base"]),
    );
    // The first push creates both the staging and the main branch.
    checked(
        alice
            .git(&copy)
            .args(["push", &remote, "main", "HEAD:refs/heads/staging"]),
    );
    checked(alice.git(&copy).args([
        "commit",
        "--allow-empty",
        "-m",
        "Changes",
        "-m",
        "Implements issue #5",
    ]));
    let head = String::from_utf8(checked(alice.git(&copy).args(["rev-parse", "HEAD"])))
        .unwrap()
        .trim()
        .to_owned();
    checked(
        alice
            .git(&copy)
            .args(["push", &remote, "HEAD:refs/heads/feature"]),
    );
    let data = json!({
        "title": "Resolves #6",
        "source_branch": "feature",
        "target_branch": "staging",
        "description": "Fixes issues #1, #2 and #3. See #4 and other/project#4.",
    });
    let (status, body) = request(
        &base,
        mrs,
        &["--header", &alice.private, "--json", &data.to_string()],
    );
    assert_eq!(status, 201, "{body}");
    let side: Value = serde_json::from_str(&body).unwrap();
    let (status, body) = request(
        &base,
        &format!("{mrs}/{}/closes_issues", side["iid"]),
        &["--header", &alice.private],
    );
    assert_eq!(status, 200, "{body}");
    let closes: Vec<Value> = serde_json::from_str(&body).unwrap();
    assert!(closes.is_empty());
    let (status, body) = request(
        &base,
        &format!("{mrs}/{}/merge", side["iid"]),
        &[
            "--header",
            &alice.private,
            "--request",
            "PUT",
            "--json",
            &json!({"sha": head}).to_string(),
        ],
    );
    assert_eq!(status, 200, "{body}");
    let (status, body) = request(&base, &format!("{issues}/1"), &["--header", &alice.private]);
    assert_eq!(status, 200, "{body}");
    let first: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(first["state"], json!("opened"));
    let mut main_payload = data.as_object().unwrap().clone();
    main_payload.insert("target_branch".into(), json!("main"));
    let (status, body) = request(
        &base,
        mrs,
        &[
            "--header",
            &alice.private,
            "--json",
            &Value::Object(main_payload).to_string(),
        ],
    );
    assert_eq!(status, 201, "{body}");
    let main_mr: Value = serde_json::from_str(&body).unwrap();
    let path = format!("{mrs}/{}", main_mr["iid"]);
    let closing_iids = |base: &str| -> Vec<i64> {
        let (status, body) = request(
            base,
            &format!("{path}/closes_issues"),
            &["--header", &alice.private],
        );
        assert_eq!(status, 200, "{body}");
        serde_json::from_str::<Vec<Value>>(&body)
            .unwrap()
            .iter()
            .map(|issue| issue["iid"].as_i64().unwrap())
            .collect()
    };
    assert_eq!(closing_iids(&base), [1, 2, 3, 5, 6]);
    // Pagination keeps the total stable across pages.
    let headers_file = root.join("closes-headers");
    let (status, headers, body) = request_with_headers(
        &base,
        &format!("{path}/closes_issues?per_page=2&page=2"),
        &["--header", &alice.private],
        &headers_file,
    );
    assert_eq!(status, 200, "{body}");
    assert_eq!(header_value(&headers, "x-total"), Some("5"));
    let page: Vec<Value> = serde_json::from_str(&body).unwrap();
    let iids: Vec<i64> = page
        .iter()
        .map(|issue| issue["iid"].as_i64().unwrap())
        .collect();
    assert_eq!(iids, [3, 5]);
    // A stale sha cannot start a merge and must not queue a reconciliation job.
    let (status, body) = request(
        &base,
        &format!("{path}/merge"),
        &[
            "--header",
            &alice.private,
            "--request",
            "PUT",
            "--json",
            r#"{"sha":"0000000000000000000000000000000000000000"}"#,
        ],
    );
    assert_eq!(status, 409, "{body}");
    assert_eq!(sql(&postgres, "SELECT count(*) FROM merge_issue_jobs"), "0");
    let main_id = main_mr["id"].as_i64().unwrap();
    let review_uuid = sql(
        &postgres,
        &format!("SELECT id FROM reviews WHERE api_id={main_id}"),
    );
    // A SHARE lock on issues allows the merge snapshot but blocks the closing
    // UPDATE; the Git receipt appears before the block.
    let mut locker = Command::new("psql")
        .args(["-XAtq", "-v", "ON_ERROR_STOP=1", postgres.dsn.as_str()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut locker_stdin = locker.stdin.take().unwrap();
    let mut locker_stdout = BufReader::new(locker.stdout.take().unwrap());
    locker_stdin
        .write_all(b"BEGIN; LOCK TABLE issues IN SHARE MODE; SELECT pg_backend_pid();\n")
        .unwrap();
    locker_stdin.flush().unwrap();
    let mut line = String::new();
    locker_stdout.read_line(&mut line).unwrap();
    let locker_pid: i32 = line.trim().parse().expect("the issues lock holder's PID");
    let merge_url = format!("{base}{path}/merge");
    let payload = json!({"sha": head}).to_string();
    let (tx, rx) = mpsc::channel();
    let request_credential = alice.private.clone();
    let call = thread::spawn(move || {
        let output = Command::new("curl")
            .args([
                "--silent",
                "--show-error",
                "--noproxy",
                "*",
                "--max-time",
                "25",
                "--request",
                "PUT",
                "--header",
                &request_credential,
                "--json",
                &payload,
                &merge_url,
            ])
            .output();
        let _ = tx.send(output);
    });
    let receipt = format!("refs/forge/merged/{review_uuid}/issues-*");
    let waiting = format!(
        "SELECT EXISTS(SELECT FROM pg_locks JOIN pg_stat_activity USING (pid)
         WHERE datname=current_database() AND application_name='{}'
         AND locktype='relation' AND relation='issues'::regclass
         AND mode='RowExclusiveLock' AND NOT granted AND {locker_pid}=ANY(pg_blocking_pids(pid)))",
        app.1.as_ref().unwrap().name
    );
    wait_for(20, "the Git receipt and blocked issue update", || {
        if let Ok(outcome) = rx.try_recv() {
            panic!("merge request returned before the closing update: {outcome:?}");
        }
        let refs = String::from_utf8(checked(
            Command::new("git")
                .args(["--git-dir", bare.to_str().unwrap()])
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .args(["for-each-ref", "--format=%(refname)", &receipt]),
        ))
        .unwrap();
        (!refs.trim().is_empty() && sql(&postgres, &waiting) == "t").then_some(())
    });
    assert_eq!(sql(&postgres, "SELECT count(*) FROM merge_issue_jobs"), "1");
    let (status, body) = request(&base, &format!("{issues}/1"), &["--header", &alice.private]);
    assert_eq!(status, 200, "{body}");
    let blocked: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(blocked["state"], json!("opened"));
    app.0.kill().unwrap();
    app.0.wait().unwrap();
    let output = rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the interrupted merge never returns");
    let output = output.expect("curl runs");
    assert!(
        !output.status.success(),
        "interrupted merge unexpectedly returned: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    call.join().unwrap();
    // Closing the locker stdin releases the held table lock.
    drop(locker_stdin);
    assert!(locker.wait().unwrap().success());
    // The blocked backend can resume its UPDATE before it notices the client
    // has died. Let it roll back before the operator touches the same issues.
    wait_for(10, "the interrupted server's sessions to close", || {
        let sessions = sql(
            &postgres,
            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
             AND backend_type='client backend' AND pid<>pg_backend_pid()",
        );
        (sessions == "0").then_some(())
    });
    assert_eq!(sql(&postgres, "SELECT count(*) FROM merge_issue_jobs"), "1");
    // The operator closes and reopens issue 2 while the server is down; the
    // catalog transition guard must see both moves.
    sql(
        &postgres,
        "UPDATE issues SET closed_at=now(),closed_by='alice' WHERE iid=2",
    );
    sql(
        &postgres,
        "UPDATE issues SET closed_at=NULL,closed_by=NULL WHERE iid=2",
    );
    assert_eq!(
        sql(&postgres, "SELECT state_version FROM issues WHERE iid=2"),
        "2"
    );
    let (_restart_app, base) = serve(postgres.forge(), root);
    wait_for(20, "startup to close the matched issues", || {
        let (status, body) = request(&base, &format!("{issues}/1"), &["--header", &alice.private]);
        if status != 200 {
            return None;
        }
        let issue: Value = serde_json::from_str(&body).unwrap();
        (issue["state"] == json!("closed")).then_some(())
    });
    let (status, body) = request(&base, &format!("{issues}/1"), &["--header", &alice.private]);
    assert_eq!(status, 200, "{body}");
    let closed: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(closed["closed_by"]["username"], json!("alice"));
    for (iid, expected) in [(2, "opened"), (3, "closed"), (4, "opened")] {
        let (status, body) = request(
            &base,
            &format!("{issues}/{iid}"),
            &["--header", &alice.private],
        );
        assert_eq!(status, 200, "{body}");
        let issue: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(issue["state"], json!(expected));
    }
    assert_eq!(sql(&postgres, "SELECT count(*) FROM merge_issue_jobs"), "0");
    assert_eq!(closing_iids(&base), [1, 2, 3, 5, 6]);
    for iid in [5, 6] {
        let (status, body) = request(
            &base,
            &format!("{issues}/{iid}"),
            &["--header", &alice.private],
        );
        assert_eq!(status, 200, "{body}");
        let issue: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(issue["state"], json!("closed"));
    }
    let (status, body) = request(
        &base,
        &format!("{issues}/5/related_merge_requests"),
        &["--header", &alice.private],
    );
    assert_eq!(status, 200, "{body}");
    let related: Vec<Value> = serde_json::from_str(&body).unwrap();
    assert_eq!(related.len(), 1, "{body}");
    assert_eq!(related[0]["iid"], main_mr["iid"]);
    assert_eq!(related[0]["state"], json!("merged"));
    // A manual reopen survives, and the replayed merge does not close it again.
    let (status, body) = request(
        &base,
        &format!("{issues}/1"),
        &[
            "--header",
            &alice.private,
            "--request",
            "PUT",
            "--json",
            r#"{"state_event":"reopen"}"#,
        ],
    );
    assert_eq!(status, 200, "{body}");
    let (status, body) = request(
        &base,
        &format!("{path}/merge"),
        &[
            "--header",
            &alice.private,
            "--request",
            "PUT",
            "--json",
            &json!({"sha": head}).to_string(),
        ],
    );
    assert_eq!(status, 200, "{body}");
    let (status, body) = request(&base, &format!("{issues}/1"), &["--header", &alice.private]);
    assert_eq!(status, 200, "{body}");
    let reopened: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(reopened["state"], json!("opened"));
    assert_eq!(request(&base, &path, &["--header", &alice.private]).0, 200);
    let (status, body) = request(
        &base,
        "/api/v4/projects/alice%2Fdemo/events?action=merged&target_type=merge_request",
        &["--header", &alice.private],
    );
    assert_eq!(status, 200, "{body}");
    let events: Vec<Value> = serde_json::from_str(&body).unwrap();
    let accepted: Vec<&Value> = events
        .iter()
        .filter(|event| event["target_iid"] == main_mr["iid"])
        .collect();
    assert_eq!(accepted.len(), 1);
    let accepted = accepted[0];
    assert_eq!(accepted["author_username"], json!("alice"));
    assert_eq!(accepted["action_name"], json!("accepted"));
    assert_eq!(accepted["target_title"], main_mr["title"]);
    assert!(accepted.get("push_data").is_none());
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_count_tracks_an_unmerged_local_closing_reference() {
    use super::Api;

    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let db = Postgres::start(root);
    let (_server, base) = serve(db.forge(), root);
    let author = GitAccount::create(&db, root, &base, "owner");
    let api = Api::new(&base, &author);
    let p = api.post(
        "/api/v4/projects",
        json!({
            "name":"before-merge","visibility":"private","default_branch":"main",
            "initialize_with_readme":true,"builds_access_level":"disabled"
        }),
    );
    let scope = format!("/api/v4/projects/{}", p["id"]);
    let target = api.post(&format!("{scope}/issues"), json!({"title":"Target"}));
    let issue = format!("{scope}/issues/{}", target["iid"]);
    assert_eq!(api.get(&issue)["merge_requests_count"], 0);
    api.post(
        &format!("{scope}/repository/commits"),
        json!({
            "branch":"topic","start_branch":"main","commit_message":"Add work",
            "actions":[{"action":"create","file_path":"work","content":"one"}]
        }),
    );
    let mr = api.post(
        &format!("{scope}/merge_requests"),
        json!({
            "title":"Related work","source_branch":"topic","target_branch":"main",
            "description":format!("Closes #{}",target["iid"])
        }),
    );
    let path = format!("{scope}/merge_requests/{}", mr["iid"]);
    let closes = format!("{path}/closes_issues");
    let rows = api.get(&closes);
    assert_eq!(rows.as_array().unwrap().len(), 1);
    assert_eq!(rows[0]["id"], target["id"]);
    let linked = api.get(&issue);
    api.put(
        &path,
        json!({"description":format!("See #{}",target["iid"])}),
    );
    assert_eq!(api.get(&closes), json!([]));
    let mentioned = api.get(&issue);
    assert_eq!(linked["state"], "opened");
    assert_eq!(mentioned["state"], "opened");
    assert_eq!(mentioned["merge_requests_count"], 0);
    assert_eq!(linked["merge_requests_count"], 1);
}
