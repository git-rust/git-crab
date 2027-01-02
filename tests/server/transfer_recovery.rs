use super::{GitAccount, Postgres, checked, request, serve, wait_for};
use serde_json::{Value, json};
use std::{
    io::{BufRead, BufReader, Write},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::Duration,
};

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

// Interrupt PostgreSQL route updates in a real transfer and repeat after
// server restart: the request dies with the server, no redirect is recorded,
// and the retry keeps the project ID, the served Git history and the reader
// ACL intact.
#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn interrupted_transfer_rolls_back_and_retries_after_restart() {
    let root = tempfile::Builder::new()
        .prefix("forge-transfer-restart-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let postgres = Postgres::start(root);
    let owner_token = String::from_utf8(checked(postgres.forge().args(["create-user", "owner"])))
        .unwrap()
        .trim()
        .to_owned();
    let reader_token = String::from_utf8(checked(postgres.forge().args(["create-user", "reader"])))
        .unwrap()
        .trim()
        .to_owned();
    let (mut app, base) = serve(postgres.forge(), root);
    let owner = GitAccount::with_token(root, &base, "owner", &owner_token);
    let reader = GitAccount::with_token(root, &base, "reader", &reader_token);
    let (status, body) = request(
        &base,
        "/api/v4/groups",
        &[
            "--header",
            &owner.private,
            "--json",
            r#"{"name":"Destination","path":"dest"}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let group: Value = serde_json::from_str(&body).unwrap();
    let (status, body) = request(
        &base,
        &format!("/api/v4/groups/{}/members", group["id"]),
        &[
            "--header",
            &owner.private,
            "--json",
            r#"{"username":"reader","access_level":20}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let (status, body) = request(
        &base,
        "/api/v4/projects",
        &[
            "--header",
            &owner.private,
            "--json",
            r#"{"name":"code","initialize_with_readme":true}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let project: Value = serde_json::from_str(&body).unwrap();
    let project_path = format!("/api/v4/projects/{}", project["id"]);
    assert!(project["id"].is_i64());
    let issue = super::Api::new(&base, &owner).post(
        &format!("{project_path}/issues"),
        json!({"title":"Track the transfer"}),
    );
    assert!(issue["iid"].is_i64());
    let iid = &issue["iid"];
    let project_namespace = |path: &str| {
        sql(
            &postgres,
            &format!(
                "SELECT n.id FROM public.projects p
                 JOIN public.namespaces n ON n.id=p.project_namespace_id
                 JOIN public.namespaces parent ON parent.id=p.namespace_id AND parent.id=n.parent_id
                 JOIN public.issues i ON i.project_id=p.id AND i.namespace_id=n.id AND i.iid={iid}
                 WHERE p.id={} AND n.id<>parent.id AND n.full_path='{path}/code'
                   AND parent.full_path='{path}' AND n.traversal_ids=ARRAY[parent.id,n.id]",
                project["id"]
            ),
        )
    };
    let namespace_id = project_namespace("owner");
    assert!(namespace_id.parse::<i64>().is_ok_and(|id| id > 0));
    let url = format!("{base}/owner/code.git");
    let head =
        String::from_utf8(checked(owner.git(root).args(["ls-remote", &url, "HEAD"]))).unwrap();
    sql(
        &postgres,
        "CREATE FUNCTION hold_project_move() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.full_path='dest/code' THEN PERFORM pg_advisory_xact_lock(25486152); END IF; RETURN NEW; END $$; CREATE TRIGGER zz_hold_move AFTER UPDATE ON namespace_routes FOR EACH ROW EXECUTE FUNCTION hold_project_move()",
    );
    // A separate psql session holds the advisory lock until the server dies.
    let mut gate = Command::new("psql")
        .args(["-XAtq", postgres.dsn.as_str()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut gate_stdin = gate.stdin.take().unwrap();
    let mut gate_stdout = BufReader::new(gate.stdout.take().unwrap());
    gate_stdin
        .write_all(b"SELECT pg_advisory_lock(25486152);\n\\echo READY\n")
        .unwrap();
    gate_stdin.flush().unwrap();
    let mut ready = false;
    for _ in 0..150 {
        let mut line = String::new();
        if gate_stdout.read_line(&mut line).unwrap() == 0 {
            break;
        }
        if line.trim() == "READY" {
            ready = true;
            break;
        }
    }
    assert!(ready, "the lock gate never reported READY");
    let transfer_url = format!("{base}{project_path}/transfer");
    // The first attempt names the destination by ID, the retry by path.
    let payload = json!({"namespace": group["id"]}).to_string();
    let (tx, rx) = mpsc::channel();
    let header = owner.private.clone();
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
                &header,
                "--json",
                &payload,
                &transfer_url,
            ])
            .output();
        let _ = tx.send(output);
    });
    // The route UPDATE waits behind the gate while the transfer owns the
    // transaction; nothing is committed until the request completes.
    wait_for(20, "the transfer to reach the route update", || {
        if let Ok(outcome) = rx.try_recv() {
            panic!("transfer request returned before the route update: {outcome:?}");
        }
        let waiting = sql(
            &postgres,
            "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND objid=25486152 AND NOT granted",
        );
        (waiting == "1").then_some(())
    });
    // Readers observe only the committed URL and ACL.
    let (status, body) = request(&base, &project_path, &["--header", &owner.private]);
    assert_eq!(status, 200, "{body}");
    let shown: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(shown["path_with_namespace"], json!("owner/code"));
    assert_eq!(project_namespace("owner"), namespace_id);
    assert_eq!(
        request(&base, &project_path, &["--header", &reader.private]).0,
        404
    );
    let served =
        String::from_utf8(checked(owner.git(root).args(["ls-remote", &url, "HEAD"]))).unwrap();
    assert_eq!(served, head);
    app.0.kill().unwrap();
    app.0.wait().unwrap();
    // Releasing the gate after the kill mirrors closing the psql stdin.
    drop(gate_stdin);
    let _ = gate.wait();
    let output = rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the interrupted transfer never returns");
    let output = output.expect("curl runs");
    assert!(
        !output.status.success(),
        "terminated server unexpectedly returned an HTTP response: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    call.join().unwrap();
    sql(
        &postgres,
        "DROP TRIGGER zz_hold_move ON namespace_routes; DROP FUNCTION hold_project_move()",
    );
    assert_eq!(
        sql(&postgres, "SELECT count(*) FROM project_redirects"),
        "0"
    );
    let (restart_app, base) = serve(postgres.forge(), root);
    let (status, body) = request(&base, &project_path, &["--header", &owner.private]);
    assert_eq!(status, 200, "{body}");
    let shown: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(shown["path_with_namespace"], json!("owner/code"));
    assert_eq!(project_namespace("owner"), namespace_id);
    let owner_again = GitAccount::with_token(root, &base, "owner", &owner_token);
    let missing = owner_again
        .git(root)
        .args(["ls-remote", &format!("{base}/dest/code.git"), "HEAD"])
        .output()
        .unwrap();
    assert!(!missing.status.success());
    // The retry moves the project through the same committed route update.
    let (status, body) = request(
        &base,
        &format!("{project_path}/transfer"),
        &[
            "--header",
            &owner.private,
            "--request",
            "PUT",
            "--json",
            r#"{"namespace":"dest"}"#,
        ],
    );
    assert_eq!(status, 200, "{body}");
    // The old path redirects to the new one, as python-gitlab did.
    let (status, body) = request(
        &base,
        "/api/v4/projects/owner%2Fcode",
        &["--header", &owner.private, "--location"],
    );
    assert_eq!(status, 200, "{body}");
    let moved: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(moved["path_with_namespace"], json!("dest/code"));
    assert_eq!(project_namespace("dest"), namespace_id);
    let reader_again = GitAccount::with_token(root, &base, "reader", &reader_token);
    let served = String::from_utf8(checked(reader_again.git(root).args([
        "ls-remote",
        &format!("{base}/dest/code.git"),
        "HEAD",
    ])))
    .unwrap();
    assert_eq!(served, head);
    assert_eq!(
        sql(
            &postgres,
            "SELECT count(*) FROM project_redirects WHERE full_path='owner/code'"
        ),
        "1"
    );
    drop(restart_app);
    let (_app, base) = serve(postgres.forge(), root);
    assert_eq!(project_namespace("dest"), namespace_id);
    let shown = super::Api::new(&base, &reader).get(&format!("{project_path}/issues/{iid}"));
    assert_eq!(shown["id"], issue["id"]);
    assert_eq!(shown["project_id"], project["id"]);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn transferred_and_renamed_project_aliases_redirect_to_absolute_api_urls() {
    let scratch = tempfile::tempdir().expect("test directory");
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let (app, base) = serve(postgres.forge(), root);
    let owner = GitAccount::create(&postgres, root, &base, "owner");
    let api = super::Api::new(&base, &owner);
    let group = |name| {
        api.post(
            "/api/v4/groups",
            json!({"name":name,"path":name,"visibility":"private"}),
        )
    };
    let source = group("source");
    let target = group("target");
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"origin","namespace_id":source["id"],"visibility":"private"}),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let alias =
        |base: &str, group: &str| {
            let query = "?license=true&fixture=x%2Fy&fixture=%2B";
            let old = format!("/api/v4/projects/{group}%2Forigin{query}");
            let location = format!("{base}{path}{query}");
            let (status, headers, body) = super::request_with_headers(
                base,
                &old,
                &["--header", &owner.private],
                &root.join("headers"),
            );
            assert_eq!(status, 301);
            let mut fields = headers.lines().filter_map(|line| line.split_once(':'));
            assert!(fields.clone().any(
                |(key, value)| key.eq_ignore_ascii_case("location") && value.trim() == location
            ));
            assert!(!fields.any(|(key, _)| key.eq_ignore_ascii_case("content-type")));
            assert_eq!(
                body,
                format!("This resource has been moved permanently to {location}")
            );
        };
    api.put(
        &format!("{path}/transfer"),
        json!({"namespace":target["id"]}),
    );
    alias(&base, "source");
    api.put(&path, json!({"name":"renamed","path":"renamed"}));
    alias(&base, "source");
    alias(&base, "target");
    drop(app);
    let (_app, base) = serve(postgres.forge(), root);
    alias(&base, "source");
    alias(&base, "target");
    let shown = super::Api::new(&base, &owner).get(&path);
    assert_eq!(shown["id"], project["id"]);
    assert_eq!(shown["path_with_namespace"], "target/renamed");
}
