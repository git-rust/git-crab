use super::{GitAccount, Postgres, checked, request, serve, wait_for};
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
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

// A psql session that takes one advisory lock and stays until its stdin closes.
fn advisory_gate(db: &Postgres, lock: &str) -> (Child, ChildStdin, BufReader<ChildStdout>) {
    let mut child = Command::new("psql")
        .args(["-XAtq", db.dsn.as_str()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut stdin = child.stdin.take().unwrap();
    let stdout = BufReader::new(child.stdout.take().unwrap());
    writeln!(stdin, "SELECT pg_advisory_lock({lock});").unwrap();
    writeln!(stdin, "\\echo READY").unwrap();
    stdin.flush().unwrap();
    (child, stdin, stdout)
}

fn wait_ready(stdout: &mut BufReader<ChildStdout>) {
    for _ in 0..200 {
        let mut line = String::new();
        if stdout.read_line(&mut line).unwrap() == 0 || line.trim() == "READY" {
            assert_eq!(line.trim(), "READY", "the advisory lock gate died");
            return;
        }
    }
    panic!("the advisory lock gate never reported READY");
}

fn prepared_copies(stage: &Path) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(stage) else {
        return Vec::new();
    };
    entries
        .filter_map(Result::ok)
        .map(|entry| entry.path())
        .filter(|path| {
            path.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| name.starts_with("prepared-"))
        })
        .collect()
}

// Complete a pending fork receipt: the parked snapshot owns the copy, so the
// resume works even after the source branch is deleted.
fn resume(
    base: &str,
    dir: &Path,
    account: &GitAccount,
    project_id: i64,
    receipt_api: &str,
    sha: &str,
) {
    let (status, body) = request(
        base,
        &format!("/api/v4/projects/{project_id}/repository/branches/selected"),
        &["--header", &account.private, "--request", "DELETE"],
    );
    assert_eq!(status, 204, "{body}");
    let refs = String::from_utf8(checked(account.git(dir).args([
        "ls-remote",
        &format!("{base}/owner/origin.git"),
        "selected",
    ])))
    .unwrap();
    assert!(refs.trim().is_empty(), "{refs}");
    assert_eq!(
        request(
            base,
            &format!("/api/v4/projects/{receipt_api}"),
            &["--header", &account.private]
        )
        .0,
        404
    );
    let (status, body) = request(
        base,
        &format!("/api/v4/projects/{project_id}/fork"),
        &[
            "--header",
            &account.private,
            "--json",
            r#"{"path":"copy","branches":"selected"}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let fork: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(fork["id"], json!(receipt_api.parse::<i64>().unwrap()));
    assert_eq!(fork["default_branch"], json!("selected"));
    let served = String::from_utf8(checked(account.git(dir).args([
        "ls-remote",
        &format!("{base}/owner/copy.git"),
        "HEAD",
    ])))
    .unwrap();
    assert_eq!(
        served
            .split_whitespace()
            .next()
            .expect("the fork has a head"),
        sha
    );
}

// Stop the server on both sides of the durable fork reservation: a kill before
// the receipt commit leaves no row and the next startup clears the orphan, a
// kill after it retains exactly the parked copy with ready=false, and the
// pending backup restores and resumes even after the source branch deletion.
#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn fork_checkpoint_restores_pending_copy_and_survives_branch_deletion() {
    let root = tempfile::Builder::new()
        .prefix("forge-fork-checkpoint-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let live = root.join("live");
    let restored = root.join("restored");
    let backup = root.join("backup");
    fs::create_dir(&live).unwrap();
    fs::create_dir(&restored).unwrap();
    let token;
    let project_id;
    let sha;
    let mut receipt_uuid = String::new();
    let mut receipt_api = String::new();
    let mut parked = PathBuf::new();
    {
        let live_pg = Postgres::start(&live);
        token = String::from_utf8(checked(live_pg.forge().args(["create-user", "owner"])))
            .unwrap()
            .trim()
            .to_owned();
        let (setup_app, setup_base) = serve(live_pg.forge(), &live);
        let setup_account = GitAccount::with_token(&live, &setup_base, "owner", &token);
        let credential = setup_account.private.clone();
        let (status, body) = request(
            &setup_base,
            "/api/v4/projects",
            &[
                "--header",
                &credential,
                "--json",
                r#"{"name":"origin","initialize_with_readme":true}"#,
            ],
        );
        assert_eq!(status, 201, "{body}");
        let project: Value = serde_json::from_str(&body).unwrap();
        project_id = project["id"].as_i64().unwrap();
        let (status, body) = request(
            &setup_base,
            &format!("/api/v4/projects/{project_id}/repository/branches"),
            &[
                "--header",
                &credential,
                "--json",
                r#"{"branch":"selected","ref":"main"}"#,
            ],
        );
        assert_eq!(status, 201, "{body}");
        let heads = String::from_utf8(checked(setup_account.git(&live).args([
            "ls-remote",
            &format!("{setup_base}/owner/origin.git"),
            "HEAD",
        ])))
        .unwrap();
        sha = heads
            .split_whitespace()
            .next()
            .expect("the origin has a head")
            .to_owned();
        drop(setup_app);
        sql(
            &live_pg,
            "CREATE FUNCTION hold_receipt_commit() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_advisory_xact_lock(25486318); RETURN NEW; END $$; CREATE CONSTRAINT TRIGGER fork_receipt_commit AFTER INSERT ON project_forks DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION hold_receipt_commit()",
        );
        let stage = live.join("repos").join(".forge-fork-staging");
        for committed in [false, true] {
            let (mut app, base) = serve(live_pg.forge(), &live);
            assert!(
                prepared_copies(&stage).is_empty(),
                "startup must clear the orphan"
            );
            let (mut checkpoint_child, checkpoint_stdin, mut checkpoint_stdout) =
                advisory_gate(&live_pg, "25486318");
            wait_ready(&mut checkpoint_stdout);
            let payload = json!({"path":"copy","branches":"selected"}).to_string();
            let url = format!("{base}/api/v4/projects/{project_id}/fork");
            let (tx, rx) = mpsc::channel();
            let request_credential = credential.clone();
            let call = thread::spawn(move || {
                let output = Command::new("curl")
                    .args([
                        "--silent",
                        "--show-error",
                        "--noproxy",
                        "*",
                        "--max-time",
                        "25",
                        "--header",
                        &request_credential,
                        "--json",
                        &payload,
                        &url,
                    ])
                    .output();
                let _ = tx.send(output);
            });
            wait_for(5, "the fork to reach its durable receipt commit", || {
                if let Ok(outcome) = rx.try_recv() {
                    panic!("fork request returned before the receipt commit: {outcome:?}");
                }
                (sql(
                    &live_pg,
                    "SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' AND objid=25486318 AND NOT granted)",
                ) == "t")
                    .then_some(())
            });
            let copies = prepared_copies(&stage);
            assert_eq!(copies.len(), 1);
            parked = copies.into_iter().next().unwrap();
            let head = fs::read_to_string(parked.join("HEAD")).unwrap();
            assert_eq!(head.trim(), "ref: refs/heads/selected");
            assert_eq!(
                sql(
                    &live_pg,
                    "SELECT count(*) FROM public.forge_projects WHERE name='copy'"
                ),
                "0"
            );
            if committed {
                // The receipt transaction still owns the publisher gate; the
                // next session queues behind it.
                let (mut publish_child, publish_stdin, mut publish_stdout) =
                    advisory_gate(&live_pg, "734902,1");
                wait_for(5, "the next publisher gate to queue", || {
                    (sql(
                        &live_pg,
                        "SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' AND classid=734902 AND objid=1 AND NOT granted)",
                    ) == "t")
                        .then_some(())
                });
                // Closing the checkpoint session lets the deferred receipt
                // commit finish, which releases the publisher gate.
                drop(checkpoint_stdin);
                checkpoint_child.wait().unwrap();
                wait_ready(&mut publish_stdout);
                receipt_uuid = sql(
                    &live_pg,
                    "SELECT id FROM public.forge_projects WHERE name='copy'",
                );
                receipt_api = sql(
                    &live_pg,
                    "SELECT api_id FROM public.forge_projects WHERE name='copy'",
                );
                assert_eq!(
                    sql(
                        &live_pg,
                        "SELECT ready FROM public.forge_projects WHERE name='copy'"
                    ),
                    "f"
                );
                assert_eq!(
                    parked.file_name().and_then(|name| name.to_str()),
                    Some(format!("prepared-{receipt_uuid}").as_str())
                );
                assert!(
                    !live
                        .join("repos")
                        .join(format!("{receipt_uuid}.git"))
                        .exists()
                );
                assert_eq!(
                    request(
                        &base,
                        &format!("/api/v4/projects/{receipt_api}"),
                        &["--header", &credential]
                    )
                    .0,
                    404
                );
                app.0.kill().unwrap();
                app.0.wait().unwrap();
                let output = rx
                    .recv_timeout(Duration::from_secs(10))
                    .expect("the interrupted fork never returns");
                let output = output.expect("curl runs");
                assert!(
                    !output.status.success(),
                    "terminated publisher returned an HTTP response: {}",
                    String::from_utf8_lossy(&output.stderr)
                );
                call.join().unwrap();
                drop(publish_stdin);
                publish_child.wait().unwrap();
            } else {
                app.0.kill().unwrap();
                app.0.wait().unwrap();
                // PostgreSQL may finish an in-flight COMMIT after a client
                // disconnects; stop the waiting backend as well to exercise
                // the rollback outcome.
                assert_eq!(
                    sql(
                        &live_pg,
                        "SELECT pg_terminate_backend(pid,5000) FROM pg_locks WHERE locktype='advisory' AND objid=25486318 AND NOT granted"
                    ),
                    "t"
                );
                drop(checkpoint_stdin);
                checkpoint_child.wait().unwrap();
                let output = rx
                    .recv_timeout(Duration::from_secs(10))
                    .expect("the interrupted fork never returns");
                let output = output.expect("curl runs");
                assert!(
                    !output.status.success(),
                    "terminated publisher returned an HTTP response: {}",
                    String::from_utf8_lossy(&output.stderr)
                );
                call.join().unwrap();
            }
            assert!(parked.is_dir());
            if !committed {
                assert_eq!(sql(&live_pg, "SELECT count(*) FROM project_forks"), "0");
            }
        }
        sql(
            &live_pg,
            "DROP TRIGGER fork_receipt_commit ON project_forks; DROP FUNCTION hold_receipt_commit()",
        );
        checked(live_pg.forge().args([
            "backup",
            "--repos",
            live.join("repos").to_str().unwrap(),
            "--destination",
            backup.to_str().unwrap(),
        ]));
        assert!(
            backup
                .join("repositories")
                .join(format!("{receipt_uuid}.git"))
                .join("HEAD")
                .is_file()
        );
        let (resume_app, base) = serve(live_pg.forge(), &live);
        let owner = GitAccount::with_token(&live, &base, "owner", &token);
        assert!(parked.is_dir());
        resume(&base, &live, &owner, project_id, &receipt_api, &sha);
        assert!(!parked.exists());
        drop(resume_app);
    }
    let restored_pg = Postgres::start(&restored);
    checked(restored_pg.forge().args([
        "restore",
        "--source",
        backup.to_str().unwrap(),
        "--repos",
        restored.join("repos").to_str().unwrap(),
    ]));
    let (_app, base) = serve(restored_pg.forge(), &restored);
    let owner = GitAccount::with_token(&restored, &base, "owner", &token);
    resume(&base, &restored, &owner, project_id, &receipt_api, &sha);
}
